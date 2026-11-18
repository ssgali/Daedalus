"""Resource acquisition: travel to an asteroid belt and mine with game-confirmed yields."""
from __future__ import annotations

from daedalus import parse
from daedalus.config import SETTINGS
from daedalus.game import GameClient, GameError, summarize_obs
from scripts.evidence import record

# Errors that mean "this deposit cannot give us more right now" (stall), as opposed to a bug.
_DEPLETION_CODES = ('deposit_too_sparse', 'depleted', 'no_resources', 'nothing_to_mine', 'too_sparse', 'no_deposit')


async def _cargo_snapshot(game: GameClient, task_id: str) -> tuple[dict[str, int], int | None, int | None]:
    """One get_cargo request per mining cycle (fleet budget is 60 requests/min); status only as fallback."""
    cargo = await game.query('get_cargo', task_id=task_id)
    items = parse.parse_cargo(cargo.text) if cargo.ok else {}
    used, cap = parse.parse_cargo_capacity(cargo.text) if cargo.ok else (None, None)
    if not cap or (used and not items):
        status = await game.query('get_status', task_id=task_id)
        st = parse.parse_status(status.text) if status.ok else {}
        used, cap = st.get('cargo'), st.get('cargo_max')
        if used and not items:
            record('mining.cargo_format_unknown', agent=game.agent, task_id=task_id,
                   data={'pilot': game.pilot, 'sample': cargo.confirmation(400) if cargo.ok else None})
    return items, used, cap


async def go_to(game: GameClient, poi: str, obs: dict, task_id: str, rationale: str) -> dict | None:
    """Undock (if needed) and travel to a POI in the current system. Returns a failure dict or None."""
    if obs.get('poi_id') == poi and not obs.get('docked_at'):
        return None
    if (obs.get('fuel') or 0) < SETTINGS.min_fuel_to_travel:
        return {'status': 'precondition_failed', 'summary': f"fuel {obs.get('fuel')} below safety reserve "
                f"{SETTINGS.min_fuel_to_travel}; refuel before travelling", 'error_code': 'low_fuel'}
    if obs.get('docked_at'):
        r = await game.act('undock', task_id=task_id, rationale='leave station to reach ' + poi)
        if not r.ok and r.error_code not in ('not_docked', 'already_undocked'):
            return {'status': 'failed', 'summary': f'undock failed: {r.confirmation(200)}', 'error_code': r.error_code}
    r = await game.act('travel', id=poi, task_id=task_id, rationale=rationale)
    if not r.ok and r.error_code not in ('already_here', 'already_at_poi'):
        return {'status': 'failed', 'summary': f'travel to {poi} failed: {r.confirmation(200)}', 'error_code': r.error_code}
    return None


async def mine(game: GameClient, env: dict) -> dict:
    """Skill ``mine``.

    params: belt (POI id), targets {item_id: units wanted} (optional), max_cycles, min_free_cargo
    """
    task_id = env['task_id']
    p = env.get('params', {})
    belt = p.get('belt') or SETTINGS.home_belt
    max_cycles = min(int(p.get('max_cycles', SETTINGS.max_mine_cycles_per_task)), 40)
    min_free = int(p.get('min_free_cargo', 1))
    targets: dict[str, int] = {k: int(v) for k, v in (p.get('targets') or {}).items() if int(v) > 0}

    obs = await game.observe(task_id=task_id)
    if belt == 'auto':   # after a relocation: pick an asteroid belt in the current system
        sys_txt = await game.query('get_system', task_id=task_id)
        belts = [p['id'] for p in parse.parse_system(sys_txt.text).get('pois', []) if p.get('type') == 'asteroid_belt']
        if not belts:
            return {'status': 'precondition_failed', 'summary': 'no asteroid belt in this system',
                    'error_code': 'no_belt', 'observation': summarize_obs(obs)}
        belt = belts[0]
    # ---- ship safety checks (fresh state, not the coordinator's plan) ----
    if obs.get('hull') and obs.get('hull_max') and obs['hull'] < 0.5 * obs['hull_max']:
        return {'status': 'precondition_failed', 'summary': 'hull below 50%; return to station for repair',
                'error_code': 'hull_low', 'observation': summarize_obs(obs)}
    if obs.get('cargo_max') and (obs['cargo_max'] - (obs.get('cargo') or 0)) < min_free:
        return {'status': 'precondition_failed', 'summary': 'cargo hold full; unload first',
                'error_code': 'cargo_full', 'observation': summarize_obs(obs)}

    fail = await go_to(game, belt, obs, task_id, f'mining run for {targets or "any ore"}')
    if fail:
        fail['observation'] = summarize_obs(obs)
        return fail

    poi_txt = await game.query('get_poi', task_id=task_id)
    poi = parse.parse_poi(poi_txt.text) if poi_txt.ok else {}
    resources = poi.get('resources') or []
    game.store.kv_set(f'belt_resources:{belt}', resources)
    workable = [r for r in resources if r['workable'] and (r.get('remaining') or 0) > 0]
    if not workable:
        return {'status': 'precondition_failed', 'summary': f'{belt} has no workable deposits right now',
                'error_code': 'belt_depleted', 'resources': resources}

    mined: dict[str, int] = {}
    mined_units = 0
    stall = 0
    stop_reason = 'max_cycles'
    confirmations = []
    items_before, used_before, cap = await _cargo_snapshot(game, task_id)
    for cycle in range(1, max_cycles + 1):
        if cap is not None and used_before is not None and cap - used_before < min_free:
            stop_reason = 'cargo_full'
            break
        try:
            r = await game.act('mine', task_id=task_id, rationale=f'cycle {cycle}/{max_cycles} at {belt}')
        except GameError as e:
            # Ambiguous outcome for mining is harmless: the next cargo snapshot tells us what happened.
            record('mining.recover', agent=game.agent, task_id=task_id,
                   data={'pilot': game.pilot, 'error': e.code, 'recovery': 'reconnect and re-read cargo'})
            await game._reconnect()
            r = None
        cargo_list = (r.structured or {}).get('cargo') if (r is not None and r.ok) else None
        if isinstance(cargo_list, list):
            # The mine response carries the post-action cargo: no extra query (fleet budget 60 req/min).
            items_after = {c['item_id']: int(c.get('quantity', 0)) for c in cargo_list if c.get('item_id')}
            used_after = sum(int(c.get('quantity', 0)) * int(c.get('size', 1) or 1) for c in cargo_list)
        elif r is not None and not r.ok:
            items_after, used_after = items_before, used_before   # rejected action: cargo unchanged
        else:
            items_after, used_after, cap = await _cargo_snapshot(game, task_id)
        delta_items = {k: v - items_before.get(k, 0) for k, v in items_after.items() if v - items_before.get(k, 0) > 0}
        delta_units = (used_after - used_before) if (used_after is not None and used_before is not None) else sum(delta_items.values())
        if r is not None and not r.ok:
            code = r.error_code or ''
            confirmations.append(r.confirmation(160))
            if any(c in code for c in _DEPLETION_CODES):
                stall += 1
            elif 'cargo' in code and 'full' in code:
                stop_reason = 'cargo_full'
                break
            else:
                stop_reason = f'error:{code}'
                break
        elif delta_units <= 0:
            stall += 1
        else:
            stall = 0
            mined_units += delta_units
            for k, v in delta_items.items():
                mined[k] = mined.get(k, 0) + v
            if r is not None and len(confirmations) < 4:
                confirmations.append(r.confirmation(160))
        items_before, used_before = items_after, used_after
        if stall >= SETTINGS.mine_stall_limit:
            stop_reason = 'stalled'
            break
        if targets and all(mined.get(k, 0) >= v for k, v in targets.items()):
            stop_reason = 'targets_met'
            break

    after = await game.observe(task_id=task_id)
    status = 'succeeded' if mined_units > 0 else ('precondition_failed' if stop_reason == 'stalled' else 'failed')
    summary = f'mined {mined_units} units at {belt} in {cycle} cycles ({stop_reason}): {mined or "no ore"}'
    return {'status': status, 'summary': summary, 'mined': mined, 'mined_units': mined_units, 'cycles': cycle,
            'stop_reason': stop_reason, 'belt': belt, 'resources': resources,
            'server_confirmations': confirmations, 'observation': summarize_obs(after),
            'error_code': 'belt_stalled' if stop_reason == 'stalled' else None}
