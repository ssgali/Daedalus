"""Collect the sanitized evidence the assignment asks for into ./submission/.

    python -m daedalus.export

Writes: events.jsonl (already redacted at write time, re-scanned here), run_summary.json (tasks, actions,
missions, LLM usage, MAS vs baseline), llm_usage.json, runtime_sessions.json, decisions.json,
public_profiles.json (live counters + score preview). Aborts if anything resembling a secret is found.
"""
from __future__ import annotations

import json
import re
import sqlite3

from daedalus.config import LOGS, ROOT
from daedalus.report import load_events, summarize
from scripts import budget, runtime

OUT = ROOT / 'submission'
SECRET_PATTERNS = [re.compile(p) for p in (r'gsk_[A-Za-z0-9]{20,}', r'Session ID:\s*[0-9a-f]{16,}',
                                           r'"password"\s*:\s*"(?!\[REDACTED)', r'registration_code"\s*:\s*"(?!\[REDACTED)')]


def _scan(text: str, name: str) -> None:
    for pat in SECRET_PATTERNS:
        if pat.search(text):
            raise SystemExit(f'ABORT: {name} matches secret pattern {pat.pattern!r}; nothing exported')


def main() -> None:
    OUT.mkdir(exist_ok=True)
    events_text = (LOGS / 'events.jsonl').read_text(encoding='utf-8')
    _scan(events_text, 'events.jsonl')
    files: dict[str, str] = {'events.jsonl': events_text}

    files['run_summary.json'] = json.dumps(summarize(load_events()), indent=1, default=str)
    db = budget.connection()
    try:
        rows = db.execute('SELECT id, datetime(t,"unixepoch"), model, input_tokens, output_tokens, status FROM usage').fetchall()
        files['llm_usage.json'] = json.dumps({'totals': budget.usage(db), 'calls': rows}, indent=1)
    finally:
        db.close()
    rdb = runtime.conn()
    try:
        sessions = rdb.execute('SELECT id, datetime(started,"unixepoch"), datetime(ended,"unixepoch"), '
                               'ROUND((COALESCE(ended,started)-started)/60.0,2) FROM sessions').fetchall()
    finally:
        rdb.close()
    files['runtime_sessions.json'] = json.dumps({'sessions': sessions,
                                                  'total_minutes': round(sum(s[3] or 0 for s in sessions), 2)}, indent=1)
    sdb = sqlite3.connect(LOGS / 'daedalus.sqlite3')
    try:
        dec = sdb.execute('SELECT datetime(t,"unixepoch"), agent, pilot, task_id, purpose, source, choice, rationale '
                          'FROM decisions ORDER BY id').fetchall()
    finally:
        sdb.close()
    files['decisions.json'] = json.dumps(dec, indent=1)
    try:
        from daedalus.profile import combined
        files['public_profiles.json'] = json.dumps(combined(), indent=1)
    except Exception as e:  # noqa: BLE001 - network optional
        files['public_profiles.json'] = json.dumps({'error': f'could not fetch: {type(e).__name__}'})

    for name, text in files.items():
        _scan(text, name)
        (OUT / name).write_text(text, encoding='utf-8')
        print(f'wrote submission/{name} ({len(text):,} bytes)')
    print('Secret scan passed. Add docs/, source and requirements.txt to the ZIP; never include .env or logs/*.sqlite3.')


if __name__ == '__main__':
    main()
