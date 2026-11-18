"""Automatically bracket autonomous runs with the assessed-session ledger (scripts/runtime.py DB).

* Opens a session when the first autonomous process starts (refusing to start once the 8-hour cap is
  used up) and closes it when the LAST one exits, including on Ctrl+C. Concurrent processes (e.g. the
  coordinator and the baseline running side by side) share one wall-clock session, so time is never
  double-counted or under-counted.
* A session opened by hand (``python -m scripts.runtime start``) is reused and left for its owner to close.
* Holders that died without cleanup (hard kill) are detected by PID and ignored.
"""
from __future__ import annotations

import os
import time
import uuid

from scripts import runtime
from scripts.evidence import record


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


class AssessedSession:
    def __init__(self, agent: str, enabled: bool = True):
        self.agent, self.enabled, self.row_id, self.hid = agent, enabled, None, uuid.uuid4().hex

    @staticmethod
    def _db():
        db = runtime.conn()
        db.execute('CREATE TABLE IF NOT EXISTS holders(hid TEXT, pid INTEGER, session_id INTEGER, agent TEXT, started REAL)')
        db.execute('CREATE TABLE IF NOT EXISTS manual(session_id INTEGER PRIMARY KEY)')
        return db

    def used_seconds(self) -> float:
        db = self._db()
        try:
            used = db.execute('SELECT COALESCE(SUM(ended-started),0) FROM sessions WHERE ended IS NOT NULL').fetchone()[0]
            open_row = db.execute('SELECT started FROM sessions WHERE ended IS NULL ORDER BY id DESC LIMIT 1').fetchone()
            return used + (time.time() - open_row[0] if open_row else 0)
        finally:
            db.close()

    def remaining_seconds(self) -> float:
        return max(0.0, runtime.CAP - self.used_seconds())

    def __enter__(self) -> 'AssessedSession':
        if not self.enabled:
            return self
        db = self._db()
        try:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT id FROM sessions WHERE ended IS NULL ORDER BY id DESC LIMIT 1').fetchone()
            if row:
                self.row_id = row[0]
                live = [h for h in db.execute('SELECT pid FROM holders WHERE session_id=?', (row[0],)) if _pid_alive(h[0])]
                if not live:   # opened by hand (scripts.runtime start): never auto-close it
                    db.execute('INSERT OR IGNORE INTO manual(session_id) VALUES(?)', (row[0],))
            else:
                if self.remaining_seconds() <= 0:
                    db.execute('ROLLBACK')
                    raise SystemExit('Eight-hour assessed execution cap reached; refusing to start.')
                cur = db.execute('INSERT INTO sessions(started,ended) VALUES(?,NULL)', (time.time(),))
                self.row_id = cur.lastrowid
            db.execute('INSERT INTO holders(hid,pid,session_id,agent,started) VALUES(?,?,?,?,?)',
                       (self.hid, os.getpid(), self.row_id, self.agent, time.time()))
            db.commit()
        finally:
            db.close()
        record('runtime.session_start', agent=self.agent, data={'session_row': self.row_id,
                                                                 'remaining_min': round(self.remaining_seconds() / 60, 1)})
        return self

    def __exit__(self, *exc) -> None:
        if not self.enabled or self.row_id is None:
            return
        db = self._db()
        closed = False
        try:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM holders WHERE hid=?', (self.hid,))
            others = [h for h in db.execute('SELECT pid FROM holders WHERE session_id=?', (self.row_id,)) if _pid_alive(h[0])]
            manual = db.execute('SELECT 1 FROM manual WHERE session_id=?', (self.row_id,)).fetchone()
            if not others and not manual:
                db.execute('UPDATE sessions SET ended=? WHERE id=? AND ended IS NULL', (time.time(), self.row_id))
                db.execute('DELETE FROM holders WHERE session_id=?', (self.row_id,))
                closed = True
            db.commit()
        finally:
            db.close()
        record('runtime.session_stop' if closed else 'runtime.session_left', agent=self.agent, data={
            'session_row': self.row_id, 'closed': closed, 'remaining_min': round(self.remaining_seconds() / 60, 1)})
