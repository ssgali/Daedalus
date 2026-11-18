"""Coordinator / strategic planner: an independent process that delegates work over A2A.

Start (after the miner and trader agents are running):
    python -m daedalus.agents.coordinator --max-minutes 30

Loop per pilot (both pilots run concurrently):
    1. observe   - fresh authenticated MCP read-only snapshot (this agent CANNOT send state-changing actions)
    2. decide    - deterministic policy proposes the next step; at decision points the LLM decides
                   (strategy review, mission selection, recovery after a stalled belt / failure)
    3. delegate  - send the task over A2A to the miner or trader service; persist task + A2A task id
    4. learn     - record the game-confirmed result, update per-pilot memory, back off on failures
Nothing is planned from a stale snapshot: every delegation is preceded by a new observation, and workers
re-validate their own preconditions against the server before acting.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import signal
import time

from daedalus import policy
from daedalus.a2a_bus import agent_card, send_task
from daedalus.config import LOGS, SETTINGS, load_overrides
from daedalus.game import GameClient, summarize_obs
from daedalus.llm import Decision, decide
from daedalus.runtime_guard import AssessedSession
from daedalus.store import Store
from scripts.evidence import record

AGENT = 'coordinator'
STOP_FILE = LOGS / 'STOP'
SCORE_TARGETS = {'credits_earned': '>=2000 (8 marks)', 'ore_mined': '>=30 (4)', 'sales': '>=1 trade or exchange sale (4)',
                 'systems_explored': '>=2 combined (3)', 'credits_spent': '<=1500 (3, only if productive gate met)',
                 'distance_au': '<=1500 (3, only if productive gate met)'}


class Coordinator:
    def __init__(self, pilots: list[str], max_minutes: float, use_llm: bool, store: Store):
        self.pilots, self.use_llm, self.store = pilots, use_llm, store
        self.deadline = time.time() + max_minutes * 60
        self.memory: dict[str, policy.PilotMemory] = {}
        self.latest: dict[str, dict] = {}
        self.idle_streak: dict[str, int] = {p: 0 for p in pilots}
        self.last_strategy = 0.0
        self.stop_reason: str | None = None

    # ------------------------------------------------------------------ control
    def request_stop(self, *_):
        """First Ctrl+C: finish the current step, close MCP sessions cleanly. Second Ctrl+C: hard exit."""
        if self.stop_reason:
            raise KeyboardInterrupt
        self.stop_reason = 'operator requested stop (Ctrl+C)'
        print('\n[coordinator] stopping after the current step... (Ctrl+C again to force)', flush=True)

    def should_stop(self) -> str | None:
        if self.stop_reason:
            return self.stop_reason
        if time.time() >= self.deadline:
            return 'time limit reached'
        if STOP_FILE.exists():
            return f'stop file {STOP_FILE} present'
        return None

    def mem(self, pilot: str) -> policy.PilotMemory:
        if pilot not in self.memory:
            self.memory[pilot] = policy.PilotMemory.from_json(self.store.kv_get(f'memory:{pilot}'))
        return self.memory[pilot]

    def save_mem(self, pilot: str) -> None:
        self.store.kv_set(f'memory:{pilot}', self.memory[pilot].to_json())

    # ------------------------------------------------------------------ restart recovery
    async def recover_inflight(self) -> None:
        """Resolve tasks left open by a previous coordinator run (killed mid-delegation)."""
        for t in self.store.tasks_with_status('planned', 'dispatched', 'running'):
            if t['issuer'] != AGENT:
                continue
            if t['status'] == 'running':
                url = SETTINGS.miner_url if t['role'] == 'miner' else SETTINGS.trader_url
                record('recovery.await_inflight', agent=AGENT, task_id=t['task_id'], data={
                    'kind': t['kind'], 'pilot': t['pilot'], 'recovery': 'worker still executing; waiting for its stored result'})
                for _ in range(120):
                    cur = self.store.get_task(t['task_id'])
                    if cur['status'] != 'running':
                        break
                    try:
                        await agent_card(url)
                    except Exception:  # noqa: BLE001
                        self.store.update_task(t['task_id'], status='interrupted', error='worker gone while coordinator was down')
                        break
                    await asyncio.sleep(5)
                cur = self.store.get_task(t['task_id'])
                record('recovery.inflight_resolved', agent=AGENT, task_id=t['task_id'],
                       data={'final_status': cur['status'], 'result_summary': (cur.get('result') or {}).get('summary')
                             if isinstance(cur.get('result'), dict) else None})
            else:
                self.store.update_task(t['task_id'], status='abandoned', error='coordinator restarted before worker started it')
                record('recovery.task_abandoned', agent=AGENT, task_id=t['task_id'], data={
                    'kind': t['kind'], 'pilot': t['pilot'], 'recovery': 'never executed; will re-plan from fresh state'})

    # ------------------------------------------------------------------ LLM decision points
    async def strategy_review(self) -> None:
        """LLM: decide each pilot's focus given live progress toward the graded targets."""
        self.last_strategy = time.time()
        try:
            from daedalus.profile import combined
            prof = await asyncio.to_thread(combined, self.pilots)
            progress = prof['combined']
        except Exception as e:  # noqa: BLE001 - public page is optional
            progress = {'unavailable': type(e).__name__}
        summaries = {p: summarize_obs(self.latest[p]) for p in self.pilots if p in self.latest}
        default = {p: {'keep_mining': True} for p in self.pilots}

        def validate(obj: dict) -> dict:
            out = {}
            for p in self.pilots:
                v = obj['pilots'][p]
                out[p] = {'keep_mining': bool(v['keep_mining'])}
            return out

        d = await self._decide('strategy', None, Decision(default, 'rule: both pilots keep mining for mission ore', 'rule'),
                               validate,
                               system=('You are the strategic coordinator of a two-pilot SpaceMolt mining/trading '
                                       'fleet. Graded targets are the SUM of both pilots\' public counters. Decide for '
                                       'each pilot whether it should keep mining (true) or stop mining and only trade/'
                                       'turn in missions (false). Mining missions pay 1000-3500cr and are the main '
                                       'income; raw ore sells for little. Spending and distance are penalised above '
                                       'the caps. Return {"pilots":{"<name>":{"keep_mining":bool}},"rationale":str}.'),
                               context={'targets': SCORE_TARGETS, 'combined_public_counters': progress,
                                        'pilots': summaries})
        for p, v in d.choice.items():
            self.mem(p).keep_mining = v['keep_mining']
            self.save_mem(p)

    async def select_missions(self, pilot: str, obs: dict, s: dict) -> dict | None:
        mem = self.mem(pilot)
        ores = policy.belt_ores(self.store, mem.belt)
        free = policy.MAX_ACTIVE_MISSIONS - len(obs.get('missions', []))
        active_names = {m['name'] for m in obs.get('missions', [])}
        cands = []
        for m in obs.get('board', []):
            objs = m.get('objectives', [])
            if not objs or m['name'] in active_names:
                continue
            feasible = all((o.get('verb') == 'mine' and o.get('item_id') in ores) or o.get('verb') == 'sell' for o in objs)
            if feasible:
                cands.append({'id': m['id'], 'name': m['name'], 'kind': m['kind'], 'reward': m.get('reward_credits'),
                              'objectives': [o['text'] for o in objs], 'difficulty': m.get('difficulty')})
        if not cands:
            record('decision', agent=AGENT, data={'pilot': pilot, 'purpose': 'mission_selection', 'source': 'rule',
                                                  'choice': [], 'rationale': 'no feasible local mining/selling missions on board'})
            return None
        by_value = sorted(cands, key=lambda c: -(c['reward'] or 0))
        default = [c['id'] for c in by_value[:free]]
        ids = {c['id'] for c in cands}

        def validate(obj: dict) -> list[str]:
            picks = [i for i in obj['accept'] if i in ids]
            if len(picks) != len(obj['accept']):
                raise ValueError('picked a mission that is not a feasible candidate')
            return picks[:free]

        d = await self._decide('mission_selection', pilot,
                               Decision(default, 'rule: highest posted reward first', 'rule'), validate,
                               system=('You are the coordinator of a SpaceMolt fleet choosing missions to accept for '
                                       f'one pilot with {free} free slot(s). Candidates are already filtered to ones '
                                       'we can do locally (ore available at our belt, or exchange selling). Prefer '
                                       'high reward per unit of ore and missions whose ore overlaps with active '
                                       'missions (one mining trip advances both). Return {"accept":[mission ids],'
                                       '"rationale":str}.'),
                               context={'pilot': pilot, 'belt_ores': sorted(ores), 'candidates': cands,
                                        'active_missions': summarize_obs(obs)['missions']})
        if not d.choice:
            return None
        s['params'] = {'mission_ids': d.choice}
        s['rationale'] = f'{d.source}: {d.rationale[:240]}'
        return s

    async def recover(self, pilot: str, obs: dict, cause: str) -> dict | None:
        """LLM recovery decision after a stalled/depleted belt or repeated failures."""
        mem = self.mem(pilot)
        options = ['wait_and_retry', 'stop_mining']
        dist = (obs.get('stats') or {}).get('distance') or 0
        if SETTINGS.allow_jumps and dist < SETTINGS.group_distance_cap_au:
            options += [f"relocate:{c}" for c in obs.get('connections') or []]
        default = Decision('wait_and_retry', 'rule: deposits regenerate; wait instead of spending fuel/distance', 'rule')

        def validate(obj: dict) -> str:
            if obj['choice'] not in options:
                raise ValueError(f"{obj['choice']} not in options")
            return obj['choice']

        d = await self._decide('recovery', pilot, default, validate,
                               system=('You are the recovery planner of a SpaceMolt fleet. A pilot\'s mining run '
                                       'failed or the belt stalled. Choose ONE option. Jumping to an adjacent system '
                                       'adds distance (scored, cap 1500 AU combined) and fuel cost but may find richer '
                                       'deposits and counts as exploring a new system; waiting lets deposits '
                                       'regenerate. Return {"choice":str,"rationale":str}.'),
                               context={'cause': cause, 'options': options, 'pilot': summarize_obs(obs),
                                        'previous_recovery': mem.last_recovery, 'distance_au_so_far': dist})
        mem.last_recovery = d.choice
        if d.choice == 'wait_and_retry':
            mem.stalled_until = time.time() + 240
            self.save_mem(pilot)
            return policy.step('wait', AGENT, f'{d.source}: {d.rationale[:200]}', seconds=240)
        if d.choice == 'stop_mining':
            mem.keep_mining, mem.stalled_until = False, 0.0
            self.save_mem(pilot)
            return None
        system_id = d.choice.split(':', 1)[1]
        mem.stalled_until, mem.belt = 0.0, 'auto'
        self.save_mem(pilot)
        return policy.step('relocate', 'trader', f'{d.source}: {d.rationale[:200]}', system_id=system_id)

    async def _decide(self, purpose, pilot, fallback, validate, *, system, context) -> Decision:
        if not self.use_llm:
            self.store.save_decision(AGENT, purpose, 'rule', fallback.choice, fallback.rationale, pilot)
            record('decision', agent=AGENT, data={'pilot': pilot, 'purpose': purpose, 'source': 'rule',
                                                  'choice': fallback.choice, 'rationale': fallback.rationale})
            return fallback
        return await decide(agent=AGENT, purpose=purpose, system=system, context=context, fallback=fallback,
                            validate=validate, pilot=pilot, store=self.store)

    # ------------------------------------------------------------------ delegation
    async def dispatch(self, pilot: str, s: dict) -> dict:
        role = s['role']
        url = SETTINGS.miner_url if role == 'miner' else SETTINGS.trader_url
        try:
            await agent_card(url)
        except Exception as e:  # noqa: BLE001
            record('a2a.worker_missing', agent=AGENT, data={'pilot': pilot, 'role': role, 'url': url,
                                                            'error': type(e).__name__,
                                                            'recovery': 'task not sent; retry after backoff'})
            return {'status': 'failed', 'error_code': 'worker_missing', 'summary': f'{role} agent unreachable at {url}'}
        seq = self.store.next_task_seq(pilot)
        task_id = f"{pilot.split('-')[-1]}-{seq:04d}-{s['kind']}-{int(time.time()) % 100000}"
        env = {'task_id': task_id, 'kind': s['kind'], 'pilot': pilot, 'params': s['params'],
               'rationale': s['rationale'], 'issuer': AGENT}
        self.store.create_task(task_id, s['kind'], role, pilot, AGENT, s['params'], s['rationale'])
        self.store.update_task(task_id, status='dispatched')
        record('a2a.delegate', agent=AGENT, task_id=task_id, data={'to': role, 'url': url, 'pilot': pilot,
                                                                   'kind': s['kind'], 'params': s['params'],
                                                                   'rationale': s['rationale']})
        try:
            a2a_id, state, result = await send_task(url, env, SETTINGS.a2a_task_timeout_s)
        except Exception as e:  # noqa: BLE001 - worker died / timed out mid-task
            cur = self.store.get_task(task_id)
            if cur and cur['status'] in ('dispatched', 'running'):
                self.store.update_task(task_id, status='interrupted', error=f'A2A call failed: {type(e).__name__}')
            record('a2a.task_lost', agent=AGENT, task_id=task_id, data={
                'pilot': pilot, 'role': role, 'error': type(e).__name__, 'detail': str(e)[:200],
                'recovery': 're-observe game state and re-plan; worker reconciles journaled actions on restart'})
            return {'status': 'failed', 'error_code': 'worker_lost', 'summary': f'{role} lost mid-task'}
        cur = self.store.get_task(task_id)
        if cur and cur['status'] not in ('done', 'failed'):
            self.store.update_task(task_id, status='done' if state == 'TASK_STATE_COMPLETED' else 'failed', result=result)
        self.store.update_task(task_id, a2a_task_id=a2a_id)
        record('a2a.result', agent=AGENT, task_id=task_id, data={
            'a2a_task_id': a2a_id, 'state': state, 'from': role, 'pilot': pilot, 'status': result.get('status'),
            'summary': result.get('summary'), 'server_confirmations': result.get('server_confirmations', [])[:3]})
        return result

    def learn(self, pilot: str, s: dict, result: dict, obs: dict) -> None:
        mem = self.mem(pilot)
        status = result.get('status')
        if status in ('noop', 'precondition_failed') or (status == 'failed' and s['kind'] in ('accept_missions', 'sell')):
            mem.noop_fp[s['kind']] = policy.fingerprint(obs, s['kind'])
        if s['kind'] == 'mine':
            if result.get('stop_reason') == 'stalled' or result.get('error_code') in ('belt_stalled', 'belt_depleted'):
                mem.stalled_until = time.time() + 180
            elif result.get('mined_units'):
                mem.stalled_until = 0.0
            if result.get('mined'):
                mix = self.store.kv_get('mining_mix', {})
                for k, v in result['mined'].items():
                    mix[k] = mix.get(k, 0) + v
                self.store.kv_set('mining_mix', mix)
            if result.get('belt') and mem.belt == 'auto':
                mem.belt = result['belt']
        if s['kind'] == 'relocate' and status == 'succeeded':
            mem.noop_fp.clear()
        self.save_mem(pilot)

    # ------------------------------------------------------------------ main loop per pilot
    async def pilot_loop(self, pilot: str) -> None:
        game = GameClient(pilot, AGENT, read_only=True, store=self.store)
        backoff = 10
        failures = 0
        while not self.should_stop():
            await asyncio.sleep(3)    # floor between cycles; the fleet shares 60 MCP requests/min
            try:
                if game.session is None:
                    await game.connect()
                obs = await game.observe(include_board=True)
            except Exception as e:  # noqa: BLE001 - network / session problems
                record('coordinator.observe_failed', agent=AGENT, data={'pilot': pilot, 'error': type(e).__name__,
                                                                        'detail': str(e)[:200], 'recovery': f'retry in {backoff}s'})
                await game.close()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 120)
                continue
            backoff = 10
            self.latest[pilot] = obs
            if time.time() - obs['observed_at'] > SETTINGS.observation_max_age_s:
                record('coordinator.stale_observation', agent=AGENT, data={'pilot': pilot}); continue
            if time.time() - self.last_strategy > 30 * 60 and len(self.latest) == len(self.pilots):
                await self.strategy_review()

            mem = self.mem(pilot)
            s = policy.next_step(obs, mem, self.store)
            if s and s.get('decision_point') == 'mission_selection':
                s = await self.select_missions(pilot, obs, s)
                if s is None:
                    mem.noop_fp['accept_missions'] = policy.fingerprint(obs, 'accept_missions')
                    self.save_mem(pilot)
                    continue
            elif s and s.get('decision_point') == 'recovery':
                s = await self.recover(pilot, obs, f'belt {mem.belt} stalled (no ore for several cycles)')
            if s is None:
                self.idle_streak[pilot] += 1
                record('coordinator.idle', agent=AGENT, data={'pilot': pilot, 'observation': summarize_obs(obs),
                                                              'idle_streak': self.idle_streak[pilot]})
                if self.idle_streak[pilot] >= 3:
                    self.last_strategy = 0      # ask for a fresh strategy next cycle
                    self.idle_streak[pilot] = 0
                await asyncio.sleep(60)
                continue
            self.idle_streak[pilot] = 0
            if s['kind'] == 'wait':
                secs = s['params'].get('seconds', 120)
                record('coordinator.wait', agent=AGENT, data={'pilot': pilot, 'seconds': secs, 'rationale': s['rationale']})
                await self._sleep(secs)
                continue

            record('coordinator.decision', agent=AGENT, data={'pilot': pilot, 'next': s['kind'], 'role': s['role'],
                                                              'params': s['params'], 'rationale': s['rationale'],
                                                              'observation': summarize_obs(obs)})
            result = await self.dispatch(pilot, s)
            self.learn(pilot, s, result, obs)
            if result.get('status') == 'failed':
                failures += 1
                if result.get('error_code') in ('worker_missing', 'worker_lost'):
                    await asyncio.sleep(min(15 * failures, 120))
                elif failures >= 3:
                    rec = await self.recover(pilot, obs, f"{failures} consecutive failures; last: {result.get('summary')}")
                    failures = 0
                    if rec and rec['kind'] == 'relocate':
                        self.learn(pilot, rec, await self.dispatch(pilot, rec), obs)
                    elif rec and rec['kind'] == 'wait':
                        await self._sleep(rec['params']['seconds'])
                else:
                    await asyncio.sleep(10)
            else:
                failures = 0
        await game.close()
        record('coordinator.pilot_loop_end', agent=AGENT, data={'pilot': pilot, 'reason': self.should_stop()})

    async def _sleep(self, secs: float) -> None:
        end = time.time() + secs
        while time.time() < end and not self.should_stop():
            await asyncio.sleep(min(5, end - time.time()))

    async def run(self) -> None:
        record('coordinator.start', agent=AGENT, data={'pilots': self.pilots, 'llm': self.use_llm,
                                                       'deadline_utc': time.strftime('%H:%M:%S', time.gmtime(self.deadline))})
        await self.recover_inflight()
        await asyncio.gather(*(self.pilot_loop(p) for p in self.pilots))
        record('coordinator.stop', agent=AGENT, data={'reason': self.should_stop(), 'store': self.store.summary()})


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--max-minutes', type=float, default=30.0, help='stop this assessed run after N minutes')
    ap.add_argument('--pilots', nargs='*', help='default: both pilots from config')
    ap.add_argument('--no-llm', action='store_true', help='deterministic decisions only (ablation)')
    ap.add_argument('--config', help='JSON overrides, see templates/daedalus.config.example.json')
    ap.add_argument('--no-runtime-ledger', action='store_true', help='do not record an assessed session (dev only)')
    args = ap.parse_args()
    load_overrides(args.config)
    if STOP_FILE.exists():
        STOP_FILE.unlink()
    store = Store()
    with AssessedSession(AGENT, enabled=not args.no_runtime_ledger) as session:
        minutes = min(args.max_minutes, session.remaining_seconds() / 60) if session.enabled else args.max_minutes
        coord = Coordinator(args.pilots or SETTINGS.pilots, minutes, not args.no_llm, store)
        signal.signal(signal.SIGINT, coord.request_stop)
        try:
            asyncio.run(coord.run())
        except KeyboardInterrupt:
            record('coordinator.interrupted', agent=AGENT, data={'note': 'Ctrl+C; state is durable, restart resumes'})
    print(json.dumps(store.summary(), indent=1))


if __name__ == '__main__':
    main()
