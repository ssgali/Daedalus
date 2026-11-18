"""Trading / logistics agent: an independent A2A service.

Start:  python -m daedalus.agents.trader --port 9102
Skills: dock, complete_missions, accept_missions, sell (LLM market assessment), refuel, relocate, scan_market
"""
from __future__ import annotations

import argparse

from daedalus.a2a_bus import serve
from daedalus.agents.pool import PilotPool, startup_recovery
from daedalus.skills import trading
from daedalus.store import Store

ROLE = 'trader'
SKILLS = [
    ('dock', 'Travel to a station in the current system and dock'),
    ('complete_missions', 'Turn in missions whose objectives the server shows as met (never twice)'),
    ('accept_missions', 'Accept coordinator-selected missions after re-validating the board'),
    ('sell', 'Instant-sell surplus cargo into standing exchange bids (LLM market assessment, idempotent)'),
    ('list_items', 'Post a sell order under the best ask when no standing bid exists (LLM pricing)'),
    ('refuel', 'Refuel within the spending cap'),
    ('relocate', 'Jump to an adjacent system within the distance cap'),
    ('scan_market', 'Read-only market and mission-board scan'),
]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--port', type=int, default=9102)
    ap.add_argument('--no-llm', action='store_true', help='use the deterministic market rule only')
    args = ap.parse_args()
    store = Store()
    startup_recovery(ROLE, store)
    pool = PilotPool(ROLE, store)

    def make(kind: str):
        async def handler(env: dict, a2a_task_id: str) -> dict:
            async def fn(game, e):
                return await trading.run_skill(game, e, use_llm=not args.no_llm)
            return await pool.run(env['pilot'], fn, env)
        return handler

    serve(ROLE, 'Trading & Logistics Agent',
          'Docks, sells into station bids, completes and accepts missions, refuels and relocates SpaceMolt pilots.',
          args.port, SKILLS, {kind: make(kind) for kind, _ in SKILLS}, store)


if __name__ == '__main__':
    main()
