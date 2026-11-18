"""Run summary for the submission: tasks, game actions, missions, LLM usage, recovery events,
and a per-agent (MAS vs baseline) comparison computed from logs/events.jsonl.

    python -m daedalus.report                    # print summary
    python -m daedalus.report --json out.json    # also save it
    python -m daedalus.report --since 2026-11-18T16:00
"""
from __future__ import annotations

import argparse
import collections
import json
import re

from daedalus.config import LOGS
from daedalus.store import Store
from scripts import budget

MAS_AGENTS = {'coordinator', 'miner', 'trader'}


def load_events(since: str | None = None) -> list[dict]:
    rows = []
    with (LOGS / 'events.jsonl').open(encoding='utf-8') as f:
        for line in f:
            if line.strip():
                r = json.loads(line)
                if not since or r['time_utc'] >= since:
                    rows.append(r)
    return rows


def summarize(events: list[dict]) -> dict:
    by_event = collections.Counter(r['event'] for r in events)
    actions = collections.Counter()
    action_fail = collections.Counter()
    mined = collections.Counter()
    per_group = {'mas': collections.Counter(), 'baseline': collections.Counter()}
    for r in events:
        d = r.get('data') or {}
        group = 'baseline' if r['agent'] == 'baseline' else 'mas' if r['agent'] in MAS_AGENTS else None
        if r['event'] == 'mcp.action':
            key = d.get('action')
            actions[key] += 1
            if not d.get('ok'):
                action_fail[f"{key}:{d.get('error_code')}"] += 1
            if group:
                per_group[group]['game_actions'] += 1
            if key == 'mine' and d.get('ok'):
                m = re.search(r'Mined (\d+) (.+?)\.', d.get('server_confirmation') or '')
                if m:
                    mined[m.group(2)] += int(m.group(1))
                    if group:
                        per_group[group]['ore_units'] += int(m.group(1))
            if key == 'sell' and d.get('ok') and group:
                per_group[group]['sales'] += 1
            if key == 'complete_mission' and d.get('ok') and group:
                per_group[group]['missions_completed'] += 1
        if r['event'] in ('a2a.result', 'baseline.result') and group:
            per_group[group]['tasks'] += 1
            if (d.get('status') or '') in ('failed',):
                per_group[group]['task_failures'] += 1
        if r['event'].startswith('recovery.') or r['event'] in ('a2a.task_lost', 'mcp.session_expired',
                                                               'ratelimit.server_429', 'a2a.duplicate_task',
                                                               'idempotency.skip'):
            if group:
                per_group[group]['recovery_events'] += 1
        if r['event'] == 'decision' and group:
            per_group[group][f"decisions_{d.get('source')}"] += 1
    db = budget.connection()
    try:
        llm = budget.usage(db)
    finally:
        db.close()
    store = Store()
    return {
        'window': [events[0]['time_utc'] if events else None, events[-1]['time_utc'] if events else None],
        'event_counts': dict(by_event.most_common(25)),
        'game_actions': dict(actions), 'game_action_failures': dict(action_fail),
        'ore_mined_by_type (from server confirmations)': dict(mined),
        'mas_vs_baseline': {k: dict(v) for k, v in per_group.items()},
        'llm_budget': {**llm, 'caps': {'requests': budget.CAP_REQUESTS, 'tokens': budget.CAP_TOKENS,
                                       'per_60s': budget.MAX_PER_60_SECONDS}},
        'store': store.summary(),
        'completed_missions': [{k: m[k] for k in ('mission_id', 'pilot', 'name', 'reward', 'completed_by_task')}
                               for m in store.completed_missions()],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--since', help='ISO time prefix, e.g. 2026-11-18T16:00')
    ap.add_argument('--json', help='write the summary to this file')
    a = ap.parse_args()
    s = summarize(load_events(a.since))
    print(json.dumps(s, indent=1, default=str))
    if a.json:
        with open(a.json, 'w', encoding='utf-8') as f:
            json.dump(s, f, indent=1, default=str)


if __name__ == '__main__':
    main()
