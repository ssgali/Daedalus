"""Duplicate-delivery demo: re-send an already-executed task over A2A and show that nothing is re-executed.

    python -m daedalus.replay_task <task_id>
    python -m daedalus.replay_task --latest sell

The worker finds the task id 'done' in durable memory and returns the stored result
(``a2a.duplicate_task``, ``replayed_from_store: true``) without sending any MCP action.
"""
from __future__ import annotations

import argparse
import asyncio
import json

from daedalus.a2a_bus import send_task
from daedalus.config import SETTINGS
from daedalus.store import Store


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('task_id', nargs='?')
    ap.add_argument('--latest', metavar='KIND', help='replay the most recent done task of this kind')
    a = ap.parse_args()
    store = Store()
    if a.latest:
        done = [t for t in store.tasks_with_status('done') if t['kind'] == a.latest and t['role'] in ('miner', 'trader')]
        if not done:
            raise SystemExit(f'no done {a.latest} task yet')
        task = done[-1]
    else:
        task = store.get_task(a.task_id)
        if not task:
            raise SystemExit('unknown task id')
    url = SETTINGS.miner_url if task['role'] == 'miner' else SETTINGS.trader_url
    env = {'task_id': task['task_id'], 'kind': task['kind'], 'pilot': task['pilot'], 'params': task['params'],
           'rationale': 'DUPLICATE DELIVERY TEST (replay)', 'issuer': 'replay_task'}
    print(f"Re-sending {task['task_id']} ({task['kind']}, status in memory: {task['status']}) to {url}")
    a2a_id, state, result = asyncio.run(send_task(url, env, 60))
    print('A2A task id:', a2a_id, '| state:', state)
    print('replayed_from_store:', result.get('replayed_from_store', False))
    print(json.dumps({k: result.get(k) for k in ('status', 'summary', 'sold', 'completed')}, indent=1, default=str))


if __name__ == '__main__':
    main()
