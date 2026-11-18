"""Durable shared memory (SQLite, WAL mode) used by every Daedalus process.

Tables
  tasks         every delegated task: who issued it, who executes it, A2A task id, status, result
  actions       idempotency journal for state-changing MCP calls (key -> pending/done/failed/unknown)
  missions      mission ids seen per pilot and whether they were completed (never complete twice)
  observations  timestamped game snapshots (the coordinator refuses to plan on stale ones)
  decisions     every planning/market/recovery decision with its source (llm/rule) and rationale

Connections are short-lived and use ``BEGIN IMMEDIATE`` for writes, so several processes can share
one file safely. Everything survives killing and restarting any process.
"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from daedalus.config import SETTINGS

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
  task_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  role TEXT NOT NULL,
  pilot TEXT NOT NULL,
  issuer TEXT NOT NULL,
  params TEXT NOT NULL,
  rationale TEXT,
  status TEXT NOT NULL,            -- planned|dispatched|running|done|failed|interrupted|abandoned
  a2a_task_id TEXT,
  result TEXT,
  error TEXT,
  created REAL NOT NULL,
  updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_pilot_status ON tasks(pilot,status);
CREATE TABLE IF NOT EXISTS actions(
  key TEXT PRIMARY KEY,
  task_id TEXT,
  pilot TEXT NOT NULL,
  tool TEXT NOT NULL,
  action TEXT NOT NULL,
  args TEXT,
  status TEXT NOT NULL,            -- pending|done|failed|unknown
  precheck TEXT,                   -- snapshot taken just before the call, used for reconciliation
  response TEXT,
  created REAL NOT NULL,
  updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS missions(
  mission_id TEXT PRIMARY KEY,
  pilot TEXT NOT NULL,
  name TEXT,
  kind TEXT,
  reward INTEGER,
  status TEXT NOT NULL,            -- active|completed|abandoned
  first_seen REAL,
  completed_at REAL,
  completed_by_task TEXT
);
CREATE TABLE IF NOT EXISTS observations(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  t REAL NOT NULL,
  pilot TEXT NOT NULL,
  agent TEXT NOT NULL,
  data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  t REAL NOT NULL,
  agent TEXT NOT NULL,
  pilot TEXT,
  task_id TEXT,
  purpose TEXT NOT NULL,
  source TEXT NOT NULL,            -- llm|rule|fallback
  choice TEXT,
  rationale TEXT
);
CREATE TABLE IF NOT EXISTS kv(
  k TEXT PRIMARY KEY,
  v TEXT,
  t REAL
);
"""


class Store:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path or SETTINGS.db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(SCHEMA)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._conn() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                yield db
                db.execute('COMMIT')
            except BaseException:
                db.execute('ROLLBACK')
                raise

    # ------------------------------------------------------------------ tasks
    def create_task(self, task_id: str, kind: str, role: str, pilot: str, issuer: str,
                    params: dict, rationale: str = '') -> None:
        now = time.time()
        with self.tx() as db:
            db.execute('INSERT OR IGNORE INTO tasks(task_id,kind,role,pilot,issuer,params,rationale,status,created,updated)'
                       ' VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (task_id, kind, role, pilot, issuer, json.dumps(params), rationale, 'planned', now, now))

    def update_task(self, task_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields['updated'] = time.time()
        for k in ('result', 'params'):
            if k in fields and not isinstance(fields[k], str):
                fields[k] = json.dumps(fields[k], default=str)
        cols = ','.join(f'{k}=?' for k in fields)
        with self.tx() as db:
            db.execute(f'UPDATE tasks SET {cols} WHERE task_id=?', (*fields.values(), task_id))

    def get_task(self, task_id: str) -> dict | None:
        with self._conn() as db:
            row = db.execute('SELECT * FROM tasks WHERE task_id=?', (task_id,)).fetchone()
        return _task_row(row)

    def tasks_with_status(self, *statuses: str, role: str | None = None, pilot: str | None = None) -> list[dict]:
        q = f'SELECT * FROM tasks WHERE status IN ({",".join("?" * len(statuses))})'
        args: list[Any] = list(statuses)
        if role:
            q += ' AND role=?'; args.append(role)
        if pilot:
            q += ' AND pilot=?'; args.append(pilot)
        with self._conn() as db:
            return [_task_row(r) for r in db.execute(q + ' ORDER BY created', args)]

    def recent_tasks(self, pilot: str, limit: int = 6) -> list[dict]:
        with self._conn() as db:
            rows = db.execute('SELECT * FROM tasks WHERE pilot=? ORDER BY created DESC LIMIT ?', (pilot, limit)).fetchall()
        return [_task_row(r) for r in rows]

    def next_task_seq(self, pilot: str) -> int:
        with self._conn() as db:
            return db.execute('SELECT COUNT(*) FROM tasks WHERE pilot=?', (pilot,)).fetchone()[0] + 1

    # ---------------------------------------------------------------- actions
    def action_begin(self, key: str, task_id: str | None, pilot: str, tool: str, action: str,
                     args: dict, precheck: dict | None = None) -> dict | None:
        """Reserve an idempotency key. Returns the existing row if the key was already used."""
        now = time.time()
        with self.tx() as db:
            row = db.execute('SELECT * FROM actions WHERE key=?', (key,)).fetchone()
            if row and row['status'] in ('done', 'pending', 'unknown'):
                return dict(row)
            db.execute('INSERT OR REPLACE INTO actions(key,task_id,pilot,tool,action,args,status,precheck,created,updated)'
                       ' VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (key, task_id, pilot, tool, action, json.dumps(args, default=str), 'pending',
                        json.dumps(precheck or {}, default=str), now, now))
        return None

    def action_finish(self, key: str, status: str, response: Any) -> None:
        with self.tx() as db:
            db.execute('UPDATE actions SET status=?, response=?, updated=? WHERE key=?',
                       (status, json.dumps(response, default=str)[:20000], time.time(), key))

    def actions_with_status(self, *statuses: str, pilot: str | None = None) -> list[dict]:
        q = f'SELECT * FROM actions WHERE status IN ({",".join("?" * len(statuses))})'
        args: list[Any] = list(statuses)
        if pilot:
            q += ' AND pilot=?'; args.append(pilot)
        with self._conn() as db:
            return [dict(r) for r in db.execute(q, args)]

    # --------------------------------------------------------------- missions
    def upsert_mission(self, mission_id: str, pilot: str, name: str, kind: str, reward: int) -> None:
        with self.tx() as db:
            db.execute('INSERT OR IGNORE INTO missions(mission_id,pilot,name,kind,reward,status,first_seen)'
                       ' VALUES(?,?,?,?,?,?,?)', (mission_id, pilot, name, kind, reward, 'active', time.time()))

    def mission_completed(self, mission_id: str) -> bool:
        with self._conn() as db:
            row = db.execute('SELECT status FROM missions WHERE mission_id=?', (mission_id,)).fetchone()
        return bool(row and row['status'] == 'completed')

    def mark_mission_completed(self, mission_id: str, pilot: str, task_id: str | None) -> None:
        with self.tx() as db:
            db.execute('INSERT OR IGNORE INTO missions(mission_id,pilot,status,first_seen) VALUES(?,?,?,?)',
                       (mission_id, pilot, 'active', time.time()))
            db.execute("UPDATE missions SET status='completed', completed_at=?, completed_by_task=? WHERE mission_id=?",
                       (time.time(), task_id, mission_id))

    def completed_missions(self) -> list[dict]:
        with self._conn() as db:
            return [dict(r) for r in db.execute("SELECT * FROM missions WHERE status='completed' ORDER BY completed_at")]

    # ----------------------------------------------------------- observations
    def save_observation(self, pilot: str, agent: str, data: dict) -> None:
        with self.tx() as db:
            db.execute('INSERT INTO observations(t,pilot,agent,data) VALUES(?,?,?,?)',
                       (time.time(), pilot, agent, json.dumps(data, default=str)))

    def latest_observation(self, pilot: str) -> tuple[float, dict] | None:
        with self._conn() as db:
            row = db.execute('SELECT t,data FROM observations WHERE pilot=? ORDER BY id DESC LIMIT 1', (pilot,)).fetchone()
        return (row['t'], json.loads(row['data'])) if row else None

    # -------------------------------------------------------------- decisions
    def save_decision(self, agent: str, purpose: str, source: str, choice: Any, rationale: str,
                      pilot: str | None = None, task_id: str | None = None) -> None:
        with self.tx() as db:
            db.execute('INSERT INTO decisions(t,agent,pilot,task_id,purpose,source,choice,rationale) VALUES(?,?,?,?,?,?,?,?)',
                       (time.time(), agent, pilot, task_id, purpose, source, json.dumps(choice, default=str), rationale))

    # --------------------------------------------------------------------- kv
    def kv_get(self, k: str, default: Any = None) -> Any:
        with self._conn() as db:
            row = db.execute('SELECT v FROM kv WHERE k=?', (k,)).fetchone()
        return json.loads(row['v']) if row else default

    def kv_set(self, k: str, v: Any) -> None:
        with self.tx() as db:
            db.execute('INSERT OR REPLACE INTO kv(k,v,t) VALUES(?,?,?)', (k, json.dumps(v, default=str), time.time()))

    def summary(self) -> dict:
        with self._conn() as db:
            by_status = {r[0]: r[1] for r in db.execute('SELECT status,COUNT(*) FROM tasks GROUP BY status')}
            by_kind = {r[0]: r[1] for r in db.execute('SELECT kind,COUNT(*) FROM tasks GROUP BY kind')}
            acts = {r[0]: r[1] for r in db.execute('SELECT action||":"||status,COUNT(*) FROM actions GROUP BY action,status')}
            dec = {r[0]: r[1] for r in db.execute('SELECT purpose||":"||source,COUNT(*) FROM decisions GROUP BY purpose,source')}
        return {'tasks_by_status': by_status, 'tasks_by_kind': by_kind, 'actions': acts, 'decisions': dec,
                'completed_missions': len(self.completed_missions())}


def _task_row(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    for k in ('params', 'result'):
        if d.get(k):
            try:
                d[k] = json.loads(d[k])
            except ValueError:
                pass
    return d
