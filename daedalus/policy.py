"""Deterministic next-step policy (no LLM). Used directly by the baseline and as the coordinator's
backbone; the coordinator replaces the steps marked ``decision_point`` with LLM decisions.

The policy is a pure function of a FRESH observation plus small per-pilot memory, so there is never a
stale multi-step plan to go wrong: every step is re-derived from what the server says right now.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from daedalus import parse
from daedalus.config import SETTINGS

MAX_ACTIVE_MISSIONS = 5
DEFAULT_BELT_ORES = {'iron_ore', 'copper_ore', 'nickel_ore', 'silicon_ore', 'trade_crystal'}


@dataclass
class PilotMemory:
    """Short-term memory per pilot (persisted by the coordinator in the kv table)."""
    belt: str = SETTINGS.home_belt
    keep_mining: bool = True
    noop_fp: dict = field(default_factory=dict)      # kind -> state fingerprint where that step was a no-op
    stalled_until: float = 0.0                       # don't retry a stalled belt before this time
    last_recovery: str = ''

    def to_json(self) -> dict:
        return self.__dict__.copy()

    @classmethod
    def from_json(cls, d: dict | None) -> 'PilotMemory':
        m = cls()
        for k, v in (d or {}).items():
            if hasattr(m, k):
                setattr(m, k, v)
        return m


def fingerprint(obs: dict, kind: str | None = None) -> str:
    """State signature used to avoid repeating a step that was a no-op in the same relevant state.

    Selling/listing only depends on where we are and what is in the hold; accepting missions only on
    where we are and which missions are active.
    """
    where = [obs.get('docked_at'), obs.get('poi_id')]
    cargo = sorted((obs.get('cargo_items') or {}).items())
    missions = [(m['id'], [o.get('current') for o in m['objectives']]) for m in obs.get('missions', [])]
    if kind in ('sell', 'list_items'):
        return json.dumps([where, cargo])
    if kind == 'accept_missions':
        return json.dumps([where, sorted(m[0] for m in missions)])
    return json.dumps([where, cargo, missions])


def mission_reserve(obs: dict) -> dict[str, int]:
    """Cargo units to keep for unfinished missions at turn-in.

    Observed live (task B-0014, 2026-11-18): completing a mining mission ("Mine N units of X") does NOT
    consume cargo; progress counts units mined. So mining missions need no reserve. Only explicit
    delivery objectives ("Deliver N ...") would, and we never accept those.
    """
    reserve: dict[str, int] = {}
    return reserve
    # (kept for delivery-style objectives if they are ever enabled)
    for m in obs.get('missions', []):
        if parse.mission_done(m):
            continue
        for o in m['objectives']:
            if o.get('verb') == 'mine' and o.get('item_id'):
                reserve[o['item_id']] = reserve.get(o['item_id'], 0) + (o.get('required') or 0)
    return reserve


def belt_ores(store, belt: str) -> set[str]:
    res = store.kv_get(f'belt_resources:{belt}') if store else None
    if not res:
        return set(DEFAULT_BELT_ORES)
    return {r['item_id'] for r in res if r.get('workable')}


def step(kind: str, role: str, rationale: str, **params) -> dict:
    return {'kind': kind, 'role': role, 'params': params, 'rationale': rationale}


def next_step(obs: dict, mem: PilotMemory, store=None) -> dict | None:
    skip = lambda kind: mem.noop_fp.get(kind) == fingerprint(obs, kind)  # noqa: E731 - tried in this state
    missions = obs.get('missions', [])
    needs = parse.mining_needs(missions)
    ores_here = belt_ores(store, mem.belt)
    local_needs = {k: v for k, v in needs.items() if k in ores_here}
    cargo_used, cargo_max = obs.get('cargo') or 0, obs.get('cargo_max') or 1
    free = cargo_max - cargo_used
    done = [m for m in missions if parse.mission_done(m) and not (store and store.mission_completed(m['id']))]

    if obs.get('docked_at'):
        if done and not skip('complete_missions'):
            return step('complete_missions', 'trader', f"{len(done)} mission(s) show all objectives met: "
                        f"{[m['name'] for m in done]}", mission_ids=[m['id'] for m in done])
        reserve = mission_reserve(obs)
        surplus = {k: v - reserve.get(k, 0) for k, v in (obs.get('cargo_items') or {}).items() if v - reserve.get(k, 0) > 0}
        sell_need = parse.selling_needs(missions)
        has_cargo = bool(obs.get('cargo_items'))
        if has_cargo and not skip('sell') and (sell_need > 0 or (surplus and (cargo_used >= 0.5 * cargo_max
                                                                              or not local_needs))):
            return step('sell', 'trader', f'surplus cargo {surplus or "none"}; selling objective needs {sell_need} '
                        'more units', reserve=reserve, min_units=sell_need,
                        mission_rewards={m['name']: m.get('reward_credits') for m in missions},
                        mining_mix=(store.kv_get('mining_mix', {}) if store else {}))
        hold_full = free <= 0.1 * cargo_max
        if has_cargo and skip('sell') and not skip('list_items') and (sell_need > 0 or hold_full):
            why = (f'selling objective needs {sell_need} more units' if sell_need > 0
                   else f'hold nearly full ({cargo_used}/{cargo_max}) and nothing has a standing bid')
            return step('list_items', 'trader', f'no standing bids for our cargo; post sell orders ({why})',
                        min_units=sell_need, free_space_target=int(0.5 * cargo_max) if hold_full else 0)
        if len(missions) < MAX_ACTIVE_MISSIONS and not skip('accept_missions'):
            s = step('accept_missions', 'trader', f'{MAX_ACTIVE_MISSIONS - len(missions)} free mission slot(s)')
            s['decision_point'] = 'mission_selection'
            return s
        fuel, fuel_max = obs.get('fuel') or 0, obs.get('fuel_max') or 1
        if fuel < SETTINGS.refuel_below_fraction * fuel_max and not skip('refuel'):
            return step('refuel', 'trader', f'fuel {fuel}/{fuel_max} below {int(SETTINGS.refuel_below_fraction * 100)}%')
        if time.time() < mem.stalled_until:
            s = step('wait', 'coordinator', f'belt {mem.belt} stalled; waiting for deposits to regenerate')
            s['decision_point'] = 'recovery'
            return s
        if free > 5 and (local_needs or mem.keep_mining):
            return step('mine', 'miner', f'mission ore still needed {local_needs or "(none) - mining for sale/ore stat"}',
                        belt=mem.belt, targets=local_needs, max_cycles=SETTINGS.max_mine_cycles_per_task)
        return None

    # Undocked
    if done:   # cash finished missions now instead of waiting for a full hold
        return step('dock', 'trader', f"mission(s) complete {[m['name'] for m in done]}; dock to turn in",
                    station=SETTINGS.home_station if obs.get('system_name') == 'Haven' else None)
    at_belt = obs.get('poi_type') == 'asteroid_belt'
    if at_belt and free > 2 and time.time() >= mem.stalled_until and (local_needs or mem.keep_mining):
        return step('mine', 'miner', f'at belt with {free} free cargo; ore needed {local_needs or "for sale/ore stat"}',
                    belt=obs.get('poi_id') or mem.belt, targets=local_needs, max_cycles=SETTINGS.max_mine_cycles_per_task)
    reason = 'cargo nearly full' if free <= 2 else ('belt stalled' if time.time() < mem.stalled_until else
                                                     'return to station to turn in / sell')
    return step('dock', 'trader', reason, station=SETTINGS.home_station if obs.get('system_name') == 'Haven' else None)
