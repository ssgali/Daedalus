"""Human-readable view of logs/events.jsonl (for the demo and debugging).

    python -m daedalus.show_log                 # last 60 events
    python -m daedalus.show_log -n 200 --task B-0003
    python -m daedalus.show_log --follow        # live tail
    python -m daedalus.show_log --only a2a,mcp.action,decision,recovery
"""
from __future__ import annotations

import argparse
import json
import time

from daedalus.config import LOGS

SKIP_KEYS = {'observation', 'tools', 'trace'}


def fmt(r: dict) -> str:
    d = {k: v for k, v in (r.get('data') or {}).items() if k not in SKIP_KEYS}
    return (f"{r['time_utc'][11:19]} {r['agent'][:11]:<11} {r['event']:<26} {(r.get('task_id') or '')[:26]:<26} "
            f"{json.dumps(d, default=str, ensure_ascii=False)[:260]}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('-n', type=int, default=60)
    ap.add_argument('--task', help='substring of task id')
    ap.add_argument('--only', help='comma-separated event prefixes')
    ap.add_argument('--follow', action='store_true')
    a = ap.parse_args()
    prefixes = tuple(a.only.split(',')) if a.only else None

    def keep(r):
        return (not a.task or a.task in (r.get('task_id') or '')) and (not prefixes or r['event'].startswith(prefixes))

    path = LOGS / 'events.jsonl'
    with path.open(encoding='utf-8') as f:
        rows = [r for r in (json.loads(x) for x in f if x.strip()) if keep(r)]
        for r in rows[-a.n:]:
            print(fmt(r))
        while a.follow:
            line = f.readline()
            if not line:
                time.sleep(1)
                continue
            r = json.loads(line)
            if keep(r):
                print(fmt(r), flush=True)


if __name__ == '__main__':
    main()
