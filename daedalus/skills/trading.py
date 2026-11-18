"""Trading & logistics: docking, mission turn-in/acceptance, exchange sales, refuelling, relocation.

Idempotency: every sale, mission turn-in and mission acceptance goes through ``GameClient.act_once``
with a deterministic key, and ambiguous outcomes are reconciled against fresh game state
(``reconcile_pending``) before anything new is attempted for that pilot.
"""
from __future__ import annotations

import json
import time

from daedalus import parse
from daedalus.config import SETTINGS
from daedalus.game import AmbiguousOutcome, GameClient, GameError, GameResult, summarize_obs
from daedalus.llm import Decision, decide
from scripts.evidence import record


# --------------------------------------------------------------------------- reconciliation
async def reconcile_pending(game: GameClient, task_id: str | None = None) -> list[dict]:
    """Resolve journaled actions whose outcome is unknown (crash / timeout mid-call).

    Never re-sends them. Instead reads fresh game state and records what actually happened.
    """
    rows = game.store.actions_with_status('pending', 'unknown', pilot=game.pilot)
    if not rows:
        return []
    obs = await game.observe(task_id=task_id)
    active_ids = {m['id'] for m in obs.get('missions', [])}
    done_txt = (await game.query('completed_missions', task_id=task_id)).text
    out = []
    for row in rows:
        pre = json.loads(row.get('precheck') or '{}')
        if row['action'] in ('sell', 'create_sell_order'):
            now_qty = (obs.get('cargo_items') or {}).get(pre.get('item'), 0)
            executed = now_qty <= pre.get('qty_before', 0) - pre.get('qty', 0)
        elif row['action'] == 'complete_mission':
            executed = pre.get('mission_id') not in active_ids
            if executed:
                game.store.mark_mission_completed(pre['mission_id'], game.pilot, row['task_id'])
        elif row['action'] == 'accept_mission':
            executed = any(pre.get('name') == m['name'] for m in obs.get('missions', [])) or pre.get('mission_id') in done_txt
        else:
            executed = None   # refuel/jump: harmless to re-plan from fresh state
        status = 'failed' if executed is False else 'done'   # None = harmless to re-plan (refuel/jump)
        game.store.action_finish(row['key'], status, {'reconciled': True, 'executed': executed})
        record('recovery.reconciled_action', agent=game.agent, task_id=task_id, data={
            'pilot': game.pilot, 'key': row['key'], 'action': row['action'], 'executed': executed,
            'recovery': 'state read from server; action NOT re-sent'})
        out.append({'key': row['key'], 'executed': executed})
    return out


def _result(res: GameResult | dict) -> tuple[bool, str]:
    if isinstance(res, dict):   # idempotency journal row: already executed earlier
        return res.get('status') == 'done', f"already journaled ({res.get('status')})"
    return res.ok, res.confirmation(300)


# --------------------------------------------------------------------------- dock
async def dock(game: GameClient, env: dict) -> dict:
    """Skill ``dock``: travel to a station in the current system and dock. params: station (optional)."""
    task_id = env['task_id']
    await reconcile_pending(game, task_id)
    obs = await game.observe(task_id=task_id)
    station = env.get('params', {}).get('station')
    if obs.get('docked_at') and (not station or obs['docked_at'] == station):
        return {'status': 'noop', 'summary': f"already docked at {obs['docked_at']}", 'observation': summarize_obs(obs)}
    if not station:
        sys_txt = await game.query('get_system', task_id=task_id)
        bases = [p for p in parse.parse_system(sys_txt.text).get('pois', []) if p.get('base')]
        if not bases:
            return {'status': 'precondition_failed', 'summary': 'no station in this system', 'error_code': 'no_station'}
        station = bases[0]['id']
    if (obs.get('fuel') or 0) < 3:
        return {'status': 'precondition_failed', 'summary': 'fuel critically low; cannot travel', 'error_code': 'low_fuel'}
    if obs.get('poi_id') not in (station, station.replace('_station', '')):
        r = await game.act('travel', id=station, task_id=task_id, rationale='return to station to unload/sell/turn in')
        if not r.ok:
            return {'status': 'failed', 'summary': f'travel failed: {r.confirmation(200)}', 'error_code': r.error_code}
    r = await game.act('dock', task_id=task_id, rationale='dock to trade and complete missions')
    if not r.ok and r.error_code not in ('already_docked',):
        return {'status': 'failed', 'summary': f'dock failed: {r.confirmation(200)}', 'error_code': r.error_code}
    after = await game.observe(task_id=task_id)
    ok = bool(after.get('docked_at'))
    return {'status': 'succeeded' if ok else 'failed', 'summary': f"docked at {after.get('docked_at')}" if ok
            else 'dock not confirmed by fresh status', 'server_confirmations': [r.confirmation(200)],
            'observation': summarize_obs(after)}


# --------------------------------------------------------------------------- missions
async def complete_missions(game: GameClient, env: dict) -> dict:
    """Skill ``complete_missions``: turn in missions whose objectives the server shows as met."""
    task_id = env['task_id']
    await reconcile_pending(game, task_id)
    obs = await game.observe(task_id=task_id)
    if not obs.get('docked_at'):
        return {'status': 'precondition_failed', 'summary': 'must be docked to complete missions', 'error_code': 'not_docked'}
    wanted = set(env.get('params', {}).get('mission_ids') or [])
    completed, skipped, earned, confirmations = [], [], 0, []
    for m in obs.get('missions', []):
        if wanted and m['id'] not in wanted:
            continue
        if game.store.mission_completed(m['id']):
            skipped.append({'id': m['id'], 'reason': 'already completed (memory)'})
            continue
        if not parse.mission_done(m):
            skipped.append({'id': m['id'], 'reason': 'objectives not met per fresh server state'})
            continue
        credits_before = obs.get('credits') or 0
        try:
            res = await game.act_once(f'complete:{m["id"]}', 'complete_mission', id=m['id'], task_id=task_id,
                                      rationale=f'objectives met for {m["name"]}',
                                      precheck={'mission_id': m['id'], 'credits_before': credits_before})
        except AmbiguousOutcome:
            await reconcile_pending(game, task_id)
            continue
        ok, conf = _result(res)
        confirmations.append(conf)
        if ok:
            game.store.mark_mission_completed(m['id'], game.pilot, task_id)
            completed.append({'id': m['id'], 'name': m['name'], 'reward': m.get('reward_credits')})
            earned += m.get('reward_credits') or 0
        else:
            skipped.append({'id': m['id'], 'reason': conf[:200]})
    after = await game.observe(task_id=task_id)
    status = 'succeeded' if completed else 'noop'
    return {'status': status, 'summary': f'completed {len(completed)} mission(s), +{earned}cr posted rewards',
            'completed': completed, 'skipped': skipped, 'server_confirmations': confirmations,
            'credits_before': obs.get('credits'), 'credits_after': after.get('credits'),
            'observation': summarize_obs(after)}


async def accept_missions(game: GameClient, env: dict) -> dict:
    """Skill ``accept_missions``: accept board missions chosen by the coordinator (re-validated here)."""
    task_id = env['task_id']
    ids = list(env.get('params', {}).get('mission_ids') or [])
    obs = await game.observe(task_id=task_id, include_board=True)
    if not obs.get('docked_at'):
        return {'status': 'precondition_failed', 'summary': 'must be docked to accept missions', 'error_code': 'not_docked'}
    board = {m['id']: m for m in obs.get('board', [])}
    slots = 5 - len(obs.get('missions', []))
    accepted, rejected = [], []
    for mid in ids:
        if slots <= 0:
            rejected.append({'id': mid, 'reason': 'no free mission slot'}); continue
        if mid not in board:
            rejected.append({'id': mid, 'reason': 'no longer on the board (stale plan)'}); continue
        try:
            res = await game.act_once(f'accept:{task_id}:{mid}', 'accept_mission', id=mid, task_id=task_id,
                                      rationale=f"accept {board[mid]['name']} ({board[mid].get('reward_credits')}cr)",
                                      precheck={'mission_id': mid, 'name': board[mid]['name']})
        except AmbiguousOutcome:
            await reconcile_pending(game, task_id)
            continue
        ok, conf = _result(res)
        if ok:
            accepted.append({'id': mid, 'name': board[mid]['name'], 'reward': board[mid].get('reward_credits')})
            slots -= 1
        else:
            rejected.append({'id': mid, 'reason': conf[:200]})
    after = await game.observe(task_id=task_id)
    return {'status': 'succeeded' if accepted else 'noop', 'summary': f'accepted {len(accepted)}, rejected {len(rejected)}',
            'accepted': accepted, 'rejected': rejected, 'observation': summarize_obs(after)}


# --------------------------------------------------------------------------- selling
def _sell_candidates(cargo: dict[str, int], market: dict[str, dict], reserve: dict[str, int]) -> list[dict]:
    """Cargo items with a standing bid. ``unreserved`` excludes units kept for unfinished mining missions."""
    cands = []
    for item, qty in cargo.items():
        bid = (market.get(item) or {}).get('best_buy')
        depth = (market.get(item) or {}).get('buy_qty') or 0
        if qty > 0 and bid and bid > 0 and depth > 0:
            cands.append({'item_id': item, 'in_cargo': qty, 'reserved_for_missions': min(qty, reserve.get(item, 0)),
                          'unreserved': max(0, qty - reserve.get(item, 0)), 'best_bid': bid, 'bid_depth': depth})
    return sorted(cands, key=lambda c: -c['best_bid'] * c['in_cargo'])


async def sell(game: GameClient, env: dict, *, use_llm: bool = True) -> dict:
    """Skill ``sell``: instant-sell cargo into standing station bids (a real exchange transaction).

    params: reserve {item_id: units to keep for missions}, min_units (units the selling mission still needs),
            mission_rewards {mission name: credits} (context for the market assessment)
    """
    task_id = env['task_id']
    p = env.get('params', {})
    reserve = {k: int(v) for k, v in (p.get('reserve') or {}).items()}
    await reconcile_pending(game, task_id)
    obs = await game.observe(task_id=task_id, include_market=True)
    if not obs.get('docked_at'):
        return {'status': 'precondition_failed', 'summary': 'must be docked to sell', 'error_code': 'not_docked'}
    cargo = obs.get('cargo_items') or {}
    market = obs.get('market') or {}
    cands = _sell_candidates(cargo, market, reserve)
    if not cands:
        return {'status': 'noop', 'summary': 'nothing sellable: no cargo item has a standing bid here',
                'cargo': cargo, 'reserve': reserve, 'observation': summarize_obs(obs)}

    # Deterministic default (conservative): sell only unreserved units, capped by bid depth.
    default = [{'item_id': c['item_id'], 'quantity': min(c['unreserved'], c['bid_depth'])} for c in cands
               if c['unreserved'] > 0]
    fallback = Decision(default, 'rule: sell all unreserved cargo into standing bids; never touch mission reserves',
                        'rule')
    if use_llm:
        # The LLM may sell RESERVED units: a genuine trade-off (e.g. the selling mission pays 1000cr now vs.
        # iron needed for a slow 1500cr mining mission). Quantities are still clipped to cargo and bid depth.
        allowed = {c['item_id']: min(c['in_cargo'], c['bid_depth']) for c in cands}

        need = int(p.get('min_units', 0) or 0)
        sellable_total = sum(allowed.values())

        def validate(obj: dict) -> list[dict]:
            plan = []
            for s in obj.get('sell', []):
                iid, q = s['item_id'], int(s['quantity'])
                if iid not in allowed:
                    raise ValueError(f'{iid} not a sellable candidate')
                if q > 0:
                    plan.append({'item_id': iid, 'quantity': min(q, allowed[iid])})
            # Guardrail: the selling objective (reward paid on turn-in) must not be skipped when reachable.
            if need and sellable_total >= need and sum(x['quantity'] for x in plan) < need:
                raise ValueError(f'plan sells {sum(x["quantity"] for x in plan)} < {need} units needed for the '
                                 'selling objective although enough sellable units exist')
            return plan

        decision = await decide(
            agent=game.agent, purpose='market_assessment', pilot=game.pilot, task_id=task_id, fallback=fallback,
            validate=validate, store=game.store,
            system=('You are the trading agent of a SpaceMolt fleet deciding what cargo to instant-sell into the '
                    "station's standing bids (each sale is a real exchange transaction). Verified facts: (1) mining "
                    'missions count units MINED, turning them in does not consume cargo, so ore in the hold is not '
                    'needed for missions; (2) every unit sold advances the "Market Participation: Selling" '
                    f"objective, which still needs {p.get('min_units', 0)} units and pays its reward on turn-in; "
                    '(3) cargo space is limited (mining continues after this), and items without bids cannot be '
                    'sold here. Group targets: >=2000 credits earned and >=1 exchange sale. Decide items and '
                    'quantities; you may keep some units if a bid is far below the ask and the objective is met. '
                    'Return {"sell":[{"item_id":str,"quantity":int}],"rationale":str}.'),
            context={'candidates': cands,
                     'best_asks': {c['item_id']: market.get(c['item_id'], {}).get('best_sell') for c in cands},
                     'active_mission_rewards': p.get('mission_rewards', {}),
                     'recent_mining_mix_at_belt': p.get('mining_mix', {}),
                     'credits': obs.get('credits'), 'selling_objective_units_remaining': p.get('min_units', 0)})
        plan, rationale = decision.choice, decision.rationale
    else:
        plan, rationale = default, fallback.rationale
        game.store.save_decision(game.agent, 'market_assessment', 'rule', plan, rationale, game.pilot, task_id)

    sold, failed, confirmations, proceeds = [], [], [], 0
    for s in plan:
        item, qty = s['item_id'], s['quantity']
        before = cargo.get(item, 0)
        credits_before = obs.get('credits') or 0
        try:
            res = await game.act_once(f'sell:{task_id}:{item}', 'sell', id=item, quantity=qty, task_id=task_id,
                                      rationale=rationale[:200],
                                      precheck={'item': item, 'qty': qty, 'qty_before': before, 'credits_before': credits_before})
        except AmbiguousOutcome:
            await reconcile_pending(game, task_id)
            continue
        ok, conf = _result(res)
        confirmations.append(conf)
        if ok:
            sold.append({'item_id': item, 'quantity': qty})
        else:
            failed.append({'item_id': item, 'reason': conf[:200]})
    after = await game.observe(task_id=task_id)
    proceeds = (after.get('credits') or 0) - (obs.get('credits') or 0)
    # Verify against the server: cargo must actually have decreased.
    verified = [s for s in sold if (after.get('cargo_items') or {}).get(s['item_id'], 0) < cargo.get(s['item_id'], 0)]
    status = 'succeeded' if verified else ('noop' if not plan else 'failed')
    return {'status': status, 'summary': f'sold {verified} for +{proceeds}cr (wallet delta); rationale: {rationale[:160]}',
            'sold': verified, 'unverified': [s for s in sold if s not in verified], 'failed': failed,
            'credits_delta': proceeds, 'server_confirmations': confirmations, 'observation': summarize_obs(after)}


async def list_items(game: GameClient, env: dict, *, use_llm: bool = True) -> dict:
    """Skill ``list_items``: when no standing bid exists for our cargo, post a sell order slightly under the
    best ask so the next buyer fills ours first. A fill is a genuine exchange sale to another player.

    params: min_units (units the selling objective still needs)
    """
    task_id = env['task_id']
    p = env.get('params', {})
    need = int(p.get('min_units', 0) or 0)
    await reconcile_pending(game, task_id)
    obs = await game.observe(task_id=task_id, include_market=True)
    if not obs.get('docked_at'):
        return {'status': 'precondition_failed', 'summary': 'must be docked to list items', 'error_code': 'not_docked'}
    orders = await game.query('view_orders', tool='spacemolt_market', task_id=task_id, order_type='sell')
    open_text = orders.text.lower() if (orders.ok and 'no active orders' not in orders.text.lower()) else ''
    cargo = obs.get('cargo_items') or {}
    market = obs.get('market') or {}
    # Never stack a second order on an item we already listed here (wait for fills instead). Our own durable
    # listing memory is authoritative; the order-book text is only a secondary hint.
    station = obs.get('docked_at')
    memo = game.store.kv_get(f'listings:{game.pilot}:{station}', {}) or {}
    recent = {k for k, t in memo.items() if time.time() - t < 6 * 3600}
    already = recent | {k for k in cargo if open_text and (k in open_text or
                                                           (market.get(k) or {}).get('name', '~').lower() in open_text)}
    cands = [{'item_id': k, 'in_cargo': v, 'best_ask': market[k]['best_sell'], 'ask_depth': market[k]['sell_qty']}
             for k, v in cargo.items() if v > 0 and k not in already and (market.get(k) or {}).get('best_sell')]
    if not cands:
        return {'status': 'noop', 'summary': f'nothing new to list (already listed: {sorted(already)}; '
                'other cargo has no reference ask)', 'orders': orders.confirmation(400) if open_text else None}
    cands.sort(key=lambda c: -c['best_ask'])
    top = cands[0]
    target = int(p.get('free_space_target', 0) or 0)
    qty = min(top['in_cargo'], max(need, target, 1))
    default = [{'item_id': top['item_id'], 'quantity': qty, 'price_each': max(1, int(top['best_ask'] * 0.9))}]
    fallback = Decision(default, 'rule: list the highest-value item at 90% of the best ask, enough units for the '
                        'selling objective', 'rule')
    by_id = {c['item_id']: c for c in cands}

    def validate(obj: dict) -> list[dict]:
        plan = []
        for o in obj.get('list', []):
            c = by_id[o['item_id']]
            q, price = int(o['quantity']), int(o['price_each'])
            if not (1 <= q <= c['in_cargo']):
                raise ValueError(f"quantity {q} outside 1..{c['in_cargo']}")
            if not (max(1, c['best_ask'] * 0.5) <= price <= c['best_ask']):
                raise ValueError(f"price {price} outside 50%..100% of best ask {c['best_ask']}")
            plan.append({'item_id': o['item_id'], 'quantity': q, 'price_each': price})
        if not plan:
            raise ValueError('empty listing plan')
        return plan

    if use_llm:
        d = await decide(agent=game.agent, purpose='market_listing', pilot=game.pilot, task_id=task_id,
                         fallback=fallback, validate=validate, store=game.store,
                         system=('You are the trading agent of a SpaceMolt fleet. None of our cargo has a standing '
                                 'buy order at this station, so we post SELL ORDERS (1% listing fee; items are '
                                 'escrowed and sold when another player buys). Buyers take the cheapest ask first, '
                                 'so pricing slightly under the best ask gets filled sooner; pricing too low wastes '
                                 f'value. The selling objective still needs {need} units sold (reward on turn-in). '
                                 f'Free-space goal: about {p.get("free_space_target", 0)} units (0 = none), so mining '
                                 'can continue. '
                                 'Price must be between 50% and 100% of the best ask. Return {"list":[{"item_id":'
                                 'str,"quantity":int,"price_each":int}],"rationale":str}.'),
                         context={'candidates': cands, 'selling_objective_units_remaining': need,
                                  'credits': obs.get('credits')})
        plan, rationale = d.choice, d.rationale
    else:
        plan, rationale = default, fallback.rationale
        game.store.save_decision(game.agent, 'market_listing', 'rule', plan, rationale, game.pilot, task_id)
    listed, confirmations = [], []
    for o in plan:
        try:
            res = await game.act_once(f"list:{task_id}:{o['item_id']}", 'create_sell_order', tool='spacemolt_market',
                                      task_id=task_id, rationale=rationale[:200], item_id=o['item_id'],
                                      quantity=o['quantity'], price_each=o['price_each'],
                                      precheck={'item': o['item_id'], 'qty': o['quantity'],
                                                'qty_before': cargo.get(o['item_id'], 0)})
        except AmbiguousOutcome:
            await reconcile_pending(game, task_id)
            continue
        ok, conf = _result(res)
        confirmations.append(conf)
        if ok:
            listed.append(o)
            memo[o['item_id']] = time.time()
    if listed:
        game.store.kv_set(f'listings:{game.pilot}:{station}', memo)
    return {'status': 'succeeded' if listed else 'failed',
            'summary': f'listed {listed} (sale happens when a buyer fills the order); rationale: {rationale[:160]}',
            'listed': listed, 'server_confirmations': confirmations}


# --------------------------------------------------------------------------- fuel & relocation
async def refuel(game: GameClient, env: dict) -> dict:
    task_id = env['task_id']
    obs = await game.observe(task_id=task_id)
    if not obs.get('docked_at'):
        return {'status': 'precondition_failed', 'summary': 'must be docked to refuel', 'error_code': 'not_docked'}
    missing = (obs.get('fuel_max') or 0) - (obs.get('fuel') or 0)
    price = obs.get('fuel_price') or 20
    if missing <= 0:
        return {'status': 'noop', 'summary': 'tank already full'}
    qty = min(missing, max(1, SETTINGS.max_spend_per_refuel // price))
    spent = game.store.kv_get('spend_estimate', 0)
    if spent + qty * price > SETTINGS.group_spend_cap:
        return {'status': 'precondition_failed', 'summary': f'spend cap: estimated lifetime spend {spent}cr',
                'error_code': 'spend_cap'}
    try:
        res = await game.act_once(f'refuel:{task_id}', 'refuel', quantity=qty, task_id=task_id,
                                  rationale=f'fuel {obs.get("fuel")}/{obs.get("fuel_max")} below threshold')
    except AmbiguousOutcome:
        return {'status': 'failed', 'summary': 'refuel outcome unknown; will re-check fuel next cycle'}
    ok, conf = _result(res)
    after = await game.observe(task_id=task_id)
    cost = max(0, (obs.get('credits') or 0) - (after.get('credits') or 0))
    if ok:
        game.store.kv_set('spend_estimate', spent + cost)
    return {'status': 'succeeded' if ok else 'failed', 'summary': f'refuel +{(after.get("fuel") or 0) - (obs.get("fuel") or 0)} '
            f'fuel for {cost}cr', 'credits_spent': cost, 'server_confirmations': [conf], 'observation': summarize_obs(after)}


async def relocate(game: GameClient, env: dict) -> dict:
    """Skill ``relocate``: jump to an adjacent system (explores it) within the distance safety cap."""
    task_id = env['task_id']
    target = env.get('params', {}).get('system_id')
    obs = await game.observe(task_id=task_id)
    if not target or target not in (obs.get('connections') or []):
        return {'status': 'precondition_failed', 'summary': f'{target} is not adjacent ({obs.get("connections")})',
                'error_code': 'invalid_target'}
    dist = (obs.get('stats') or {}).get('distance') or 0
    if dist >= SETTINGS.group_distance_cap_au:
        return {'status': 'precondition_failed', 'summary': f'distance {dist} AU at safety cap', 'error_code': 'distance_cap'}
    if (obs.get('fuel') or 0) < SETTINGS.min_fuel_to_travel:
        return {'status': 'precondition_failed', 'summary': 'fuel below reserve for a jump', 'error_code': 'low_fuel'}
    if obs.get('docked_at'):
        await game.act('undock', task_id=task_id, rationale='undock to jump')
    t0 = time.time()
    try:
        res = await game.act_once(f'jump:{task_id}', 'jump', id=target, task_id=task_id,
                                  rationale=env.get('rationale', 'relocate for resources/exploration'))
    except AmbiguousOutcome:
        res = None
    after = await game.observe(task_id=task_id)
    arrived = target.replace('_', ' ').lower() in (after.get('system_name') or '').lower() or \
        target in (after.get('system_name') or '').lower()
    return {'status': 'succeeded' if arrived else 'failed',
            'summary': f"now in {after.get('system_name')} after {round(time.time() - t0)}s",
            'server_confirmations': [_result(res)[1]] if res is not None else [],
            'distance_before': dist, 'distance_after': (after.get('stats') or {}).get('distance'),
            'observation': summarize_obs(after)}


async def scan_market(game: GameClient, env: dict) -> dict:
    obs = await game.observe(task_id=env['task_id'], include_market=True, include_board=True)
    if not obs.get('docked_at'):
        return {'status': 'precondition_failed', 'summary': 'must be docked to read the market', 'error_code': 'not_docked'}
    cargo = obs.get('cargo_items') or {}
    mk = obs.get('market') or {}
    return {'status': 'succeeded', 'summary': f'market has {len(mk)} items; board {len(obs.get("board", []))} missions',
            'bids_for_cargo': {k: mk.get(k) for k in cargo}, 'observation': summarize_obs(obs)}


async def run_skill(game: GameClient, env: dict, *, use_llm: bool = True) -> dict:
    kind = env['kind']
    try:
        if kind == 'dock':
            return await dock(game, env)
        if kind == 'complete_missions':
            return await complete_missions(game, env)
        if kind == 'accept_missions':
            return await accept_missions(game, env)
        if kind == 'sell':
            return await sell(game, env, use_llm=use_llm)
        if kind == 'refuel':
            return await refuel(game, env)
        if kind == 'list_items':
            return await list_items(game, env, use_llm=use_llm)
        if kind == 'relocate':
            return await relocate(game, env)
        if kind == 'scan_market':
            return await scan_market(game, env)
    except GameError as e:
        return {'status': 'failed', 'summary': f'{e.code}: {e.message}'[:300], 'error_code': e.code}
    return {'status': 'failed', 'summary': f'unknown trading skill {kind}'}
