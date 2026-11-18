"""Single-agent deterministic baseline (for the required comparison).

ONE process, ONE pilot, NO A2A, NO LLM: a fixed-rule loop that calls the same skill functions directly.
    observe -> policy.next_step (rules only) -> run skill inline -> repeat

    python -m daedalus.baseline --pilot AI-26-Daedalus-B --max-minutes 20

Differences from the MAS: no role separation or delegation, no LLM market/mission/recovery reasoning
(highest-reward missions, sell-everything-with-a-bid, always wait on a stalled belt), no parallelism
across pilots. It still uses the same safety checks and idempotency journal, so it is a fair, safe
comparison. Every event is tagged agent='baseline' for the report.
"""
from __future__ import annotations

import argparse
import asyncio
import time

from daedalus import policy
from daedalus.config import SETTINGS
from daedalus.game import GameClient, GameError, summarize_obs
from daedalus.runtime_guard import AssessedSession
from daedalus.skills import mining, trading
from daedalus.store import Store
from scripts.evidence import record

AGENT = 'baseline'


async def run(pilot: str, minutes: float, store: Store) -> None:
    deadline = time.time() + minutes * 60
    mem = policy.PilotMemory.from_json(store.kv_get(f'baseline_memory:{pilot}'))
    game = GameClient(pilot, AGENT, store=store)
    await game.connect()
    record('baseline.start', agent=AGENT, data={'pilot': pilot, 'minutes': minutes})
    try:
        while time.time() < deadline:
            obs = await game.observe(include_board=True)
            s = policy.next_step(obs, mem, store)
            if s is None:
                record('baseline.idle', agent=AGENT, data={'pilot': pilot, 'observation': summarize_obs(obs)})
                await asyncio.sleep(60)
                continue
            if s.get('decision_point') == 'mission_selection':
                ores = policy.belt_ores(store, mem.belt)
                free = policy.MAX_ACTIVE_MISSIONS - len(obs.get('missions', []))
                feasible = [m for m in obs.get('board', []) if m.get('objectives') and all(
                    (o.get('verb') == 'mine' and o.get('item_id') in ores) or o.get('verb') == 'sell' for o in m['objectives'])]
                ids = [m['id'] for m in sorted(feasible, key=lambda m: -(m.get('reward_credits') or 0))[:free]]
                if not ids:
                    mem.noop_fp['accept_missions'] = policy.fingerprint(obs, 'accept_missions')
                    continue
                s['params'] = {'mission_ids': ids}
            if s['kind'] == 'wait':
                await asyncio.sleep(180)
                mem.stalled_until = 0
                continue
            task_id = f"BL-{pilot.split('-')[-1]}-{store.next_task_seq(pilot):04d}-{s['kind']}"
            env = {'task_id': task_id, 'kind': s['kind'], 'pilot': pilot, 'params': s['params'],
                   'rationale': s['rationale'], 'issuer': AGENT}
            store.create_task(task_id, s['kind'], AGENT, pilot, AGENT, s['params'], s['rationale'])
            record('baseline.step', agent=AGENT, task_id=task_id, data={'kind': s['kind'], 'params': s['params'],
                                                                        'rationale': s['rationale']})
            try:
                if s['kind'] == 'mine':
                    result = await mining.mine(game, env)
                else:
                    result = await trading.run_skill(game, env, use_llm=False)
            except GameError as e:
                result = {'status': 'failed', 'summary': str(e), 'error_code': e.code}
                await game.close()
                await game.connect()
            store.update_task(task_id, status='done' if result.get('status') in ('succeeded', 'partial', 'noop') else 'failed',
                              result=result)
            record('baseline.result', agent=AGENT, task_id=task_id, data={'status': result.get('status'),
                                                                          'summary': result.get('summary')})
            if result.get('status') in ('noop', 'precondition_failed'):
                mem.noop_fp[s['kind']] = policy.fingerprint(obs, s['kind'])
            if s['kind'] == 'mine' and result.get('stop_reason') == 'stalled':
                mem.stalled_until = time.time() + 180
            store.kv_set(f'baseline_memory:{pilot}', mem.to_json())
    finally:
        await game.close()
        record('baseline.stop', agent=AGENT, data={'pilot': pilot})


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--pilot', default=SETTINGS.pilots[1])
    ap.add_argument('--max-minutes', type=float, default=20)
    ap.add_argument('--no-runtime-ledger', action='store_true')
    args = ap.parse_args()
    with AssessedSession(AGENT, enabled=not args.no_runtime_ledger):
        try:
            asyncio.run(run(args.pilot, args.max_minutes, Store()))
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
