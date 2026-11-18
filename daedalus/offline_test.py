"""Offline unit checks for Daedalus (no network, no game, no LLM). Run: python -m daedalus.offline_test"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from daedalus import parse, policy
from daedalus.game import GameClient, InvalidParams, PolicyViolation, redact
from daedalus.store import Store

ACTIVE = """Fixer network: debt 0cr; allowance 2,500cr; exposure 0cr; available 2,500cr.
Active missions (2/5):
--- Iron Supply Run [0fd558bf2b1dee8834db146cad77ebbd] (mining, difficulty 1) ---
The station needs a steady supply of iron ore.
Objectives:
  - Mine 30 units of Iron Ore: 30/30
Rewards: 1,500cr, +15 mining XP
Expires in: 13400 ticks
--- Market Participation: Selling [41e66cdc23396cc8bbb81c92ffa86a8b] (trading, difficulty 1) ---
Objectives:
  - Sell 10 units of any item on the exchange: 3/10
Rewards: 1,000cr, +15 trading XP
Expires in: 13410 ticks
"""
STATUS = """AI-26-Daedalus-B [nebula] | 250cr | Haven
Ship: Prospect (prospect) | Hull: 95/95 | Shield: 50/50 (+1/tick) | Armor: 4 | Speed: 1
Fuel: 128/130 | Cargo: 12/110 | CPU: 4/13 | Power: 10/26
Docked at: grand_exchange_station
Connections: market_prime, traders_rest
"""
MARKET = ("category\titem_id\titem_name\tbest_sell\tbest_buy\tspread\tsell_qty\tbuy_qty\n"
          "ore\tiron_ore\tIron Ore\t5cr\t4cr\t1cr\t43,711\t91\n"
          "ore\tcopper_ore\tCopper Ore\t5cr\t\t\t343,356\t0\n")
SCHEMA = {'spacemolt': {'properties': {'action': {'type': 'string'}, 'id': {'type': 'string'},
                                       'quantity': {'type': 'integer'}, 'session_id': {'type': 'string'}},
                        'required': ['session_id', 'action']}}


def main() -> None:
    ms = parse.parse_missions(ACTIVE)
    assert [m['id'][:6] for m in ms] == ['0fd558', '41e66c']
    assert parse.mission_done(ms[0]) and not parse.mission_done(ms[1])
    assert parse.mining_needs(ms) == {} and parse.selling_needs(ms) == 7
    st = parse.parse_status(STATUS)
    assert st['credits'] == 250 and st['fuel'] == 128 and st['cargo'] == 12 and st['docked_at'] == 'grand_exchange_station'
    mk = parse.parse_market(MARKET)
    assert mk['iron_ore']['best_buy'] == 4 and mk['copper_ore']['best_buy'] is None
    assert parse.parse_cargo('Cargo is empty. Capacity: 0/0') == {}
    assert parse.parse_cargo('item_id\tname\tquantity\niron_ore\tIron Ore\t7\n') == {'iron_ore': 7}
    done = parse.parse_missions('--- First Cargo [a6539f] (mining, difficulty 1) ---\nObjectives:\n'
                                '  - Mine 15 units of Copper Ore: 15/15 [DONE]\nRewards: 1,000cr\n')
    assert parse.mission_done(done[0]) and done[0]['objectives'][0]['item_id'] == 'copper_ore'
    st2 = parse.parse_player_stats('Stats: earned:5,514cr, spent:221cr, mined:196, trades:4, distance:14 AU')
    assert st2 == {'earned': 5514, 'spent': 221, 'mined': 196, 'trades': 4, 'distance': 14}, st2
    print('[PASS] SpaceMolt text parsers (incl. live "15/15 [DONE]" and "5,514cr" formats)')

    assert redact('Welcome! Session ID: 6cf939a6684e546943a01cba8ab20c64') == 'Welcome! Session ID: [REDACTED]'
    tmp_g = TemporaryDirectory()
    g = GameClient('p', 'test', read_only=True, store=Store(Path(tmp_g.name) / 'x.db'))
    g.schemas = SCHEMA
    for bad, exc in (({'action': 'sell', 'idd': 'x', 'session_id': 's'}, InvalidParams),
                     ({'action': 'sell', 'quantity': '3', 'session_id': 's'}, InvalidParams),
                     ({'id': 'x', 'session_id': 's'}, InvalidParams)):
        try:
            g._validate('spacemolt', bad); raise AssertionError('validation should fail')
        except exc:
            pass
    for tool, action in (('spacemolt', 'attack'), ('spacemolt', 'buy'), ('spacemolt_storage', 'gift'), ('spacemolt', 'sell')):
        try:
            g._check_policy(tool, action); raise AssertionError(f'{action} should be refused')
        except PolicyViolation:
            pass   # attack/buy/gift are never allowed; sell is refused because this client is read-only
    print('[PASS] schema validation, safety allowlist, read-only coordinator, session-id redaction')

    with TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / 'd.db')
        assert store.action_begin('sell:T1:iron_ore', 'T1', 'p', 'spacemolt', 'sell', {}) is None
        store.action_finish('sell:T1:iron_ore', 'done', {'ok': True})
        prior = store.action_begin('sell:T1:iron_ore', 'T1', 'p', 'spacemolt', 'sell', {})
        assert prior and prior['status'] == 'done'      # second attempt is refused: no duplicate sale
        store.mark_mission_completed('m1', 'p', 'T2')
        assert store.mission_completed('m1')
        store.create_task('T3', 'mine', 'miner', 'p', 'coordinator', {'a': 1})
        store.update_task('T3', status='done', result={'status': 'succeeded'})
        assert store.get_task('T3')['result']['status'] == 'succeeded'
        # A2A duplicate delivery: RoleExecutor returns the stored result for a 'done' task (see a2a_bus)
        print('[PASS] durable idempotency journal, completed-mission memory, task store')

        obs = {**st, 'poi_id': 'grand_exchange', 'missions': ms, 'cargo_items': {'iron_ore': 12}}
        s = policy.next_step(obs, policy.PilotMemory(), store)
        assert s['kind'] == 'complete_missions' and s['role'] == 'trader'
        store.mark_mission_completed(ms[0]['id'], 'p', 'T4')
        s = policy.next_step(obs, policy.PilotMemory(), store)
        assert s['kind'] == 'sell' and s['params']['min_units'] == 7
        at_belt = {**st, 'docked_at': None, 'poi_type': 'asteroid_belt', 'poi_id': 'commerce_fields',
                   'missions': [], 'cargo_items': {}}
        assert policy.next_step(at_belt, policy.PilotMemory(), store)['kind'] == 'mine'
        full = {**at_belt, 'cargo': 109}
        assert policy.next_step(full, policy.PilotMemory(), store)['kind'] == 'dock'
        print('[PASS] deterministic policy (turn-in before selling, mine at belt, dock when full)')
    print('DAEDALUS OFFLINE TEST PASS')


if __name__ == '__main__':
    main()
