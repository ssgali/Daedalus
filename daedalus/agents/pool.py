"""Per-pilot authenticated MCP connections inside one worker process, plus crash recovery on startup."""
from __future__ import annotations

import asyncio

from daedalus.game import GameClient, GameError
from daedalus.store import Store
from scripts.evidence import record


class PilotPool:
    def __init__(self, agent: str, store: Store):
        self.agent, self.store = agent, store
        self.clients: dict[str, GameClient] = {}
        self.locks: dict[str, asyncio.Lock] = {}

    def lock(self, pilot: str) -> asyncio.Lock:
        return self.locks.setdefault(pilot, asyncio.Lock())

    async def get(self, pilot: str) -> GameClient:
        client = self.clients.get(pilot)
        if client is None or client.session is None:
            client = GameClient(pilot, self.agent, store=self.store)
            await client.connect()
            self.clients[pilot] = client
        return client

    async def drop(self, pilot: str) -> None:
        client = self.clients.pop(pilot, None)
        if client:
            await client.close()

    async def run(self, pilot: str, fn, env: dict) -> dict:
        """Run a skill for a pilot: one task per pilot at a time; a broken connection is rebuilt once."""
        async with self.lock(pilot):
            for attempt in (1, 2):
                try:
                    game = await self.get(pilot)
                    return await fn(game, env)
                except GameError as e:
                    if attempt == 2 or not e.retryable:
                        raise
                    record('recovery.reconnect', agent=self.agent, task_id=env.get('task_id'),
                           data={'pilot': pilot, 'error': e.code, 'recovery': 'rebuild MCP session and re-run skill '
                                 '(skills re-validate fresh state; journaled actions are not repeated)'})
                    await self.drop(pilot)
            raise RuntimeError('unreachable')


def startup_recovery(role: str, store: Store) -> None:
    """Tasks this role was running when the process died are marked interrupted (never silently 'done')."""
    for t in store.tasks_with_status('running', role=role):
        store.update_task(t['task_id'], status='interrupted', error='worker process restarted mid-task')
        record('recovery.task_interrupted', agent=role, task_id=t['task_id'], data={
            'kind': t['kind'], 'pilot': t['pilot'],
            'recovery': 'coordinator will re-plan from fresh game state; pending actions get reconciled, not replayed'})
    pending = store.actions_with_status('pending', 'unknown')
    if pending:
        record('recovery.pending_actions', agent=role, data={
            'count': len(pending), 'keys': [p['key'] for p in pending][:20],
            'recovery': 'will reconcile against server state before the next trading action'})
