"""Mining / resource-acquisition agent: an independent A2A service.

Start:  python -m daedalus.agents.miner --port 9101
Skill:  mine  -> travel to the belt, validate deposits and ship safety, mine until targets/cargo/stall,
                 report game-confirmed yields (cargo deltas read back from the server).
"""
from __future__ import annotations

import argparse

from daedalus.a2a_bus import serve
from daedalus.agents.pool import PilotPool, startup_recovery
from daedalus.skills import mining
from daedalus.store import Store

ROLE = 'miner'


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--port', type=int, default=9101)
    args = ap.parse_args()
    store = Store()
    startup_recovery(ROLE, store)
    pool = PilotPool(ROLE, store)

    async def handle_mine(env: dict, a2a_task_id: str) -> dict:
        return await pool.run(env['pilot'], mining.mine, env)

    serve(ROLE, 'Mining Agent',
          'Acquires ore for a SpaceMolt pilot: belt travel, deposit checks, mining, confirmed yield reporting.',
          args.port, [('mine', 'Mine ore at an asteroid belt for given mission targets with safety checks')],
          {'mine': handle_mine}, store)


if __name__ == '__main__':
    main()
