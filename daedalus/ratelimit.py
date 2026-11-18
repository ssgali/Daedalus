"""Fleet-wide MCP request limiter shared by ALL Daedalus processes on this machine.

SpaceMolt caps public API traffic at 60 HTTP requests per minute per IP, across the whole fleet
(HTTP 429, JSON-RPC -32029, with a Retry-After header). Every agent process and both pilots share that
budget, so the limiter lives in SQLite (``logs/ratelimit.sqlite3``) and is applied as an httpx request
hook, which counts every HTTP request the MCP client makes (initialize, login, tool calls, session close).
A 429 response sets a fleet-wide ``blocked_until`` so every process pauses for Retry-After.
"""
from __future__ import annotations

import asyncio
import sqlite3
import time

from daedalus.config import LOGS
from scripts.evidence import record

LIMIT_PER_MIN = 50          # stay under the server's 60/min with margin
DB = LOGS / 'ratelimit.sqlite3'


def _conn() -> sqlite3.Connection:
    DB.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB, timeout=30, isolation_level=None)
    db.execute('CREATE TABLE IF NOT EXISTS req(t REAL)')
    db.execute('CREATE TABLE IF NOT EXISTS block(id INTEGER PRIMARY KEY CHECK(id=1), until REAL)')
    return db


def _try_acquire() -> float:
    """Take a slot now (returns 0) or return seconds to wait."""
    db = _conn()
    try:
        db.execute('BEGIN IMMEDIATE')
        now = time.time()
        row = db.execute('SELECT until FROM block WHERE id=1').fetchone()
        if row and row[0] > now:
            db.execute('ROLLBACK')
            return row[0] - now
        db.execute('DELETE FROM req WHERE t < ?', (now - 60,))
        n, oldest = db.execute('SELECT COUNT(*), MIN(t) FROM req').fetchone()
        if n >= LIMIT_PER_MIN:
            db.execute('ROLLBACK')
            return max(0.2, oldest + 60 - now)
        db.execute('INSERT INTO req(t) VALUES(?)', (now,))
        db.execute('COMMIT')
        return 0.0
    finally:
        db.close()


async def acquire() -> None:
    waited = 0.0
    while True:
        wait = _try_acquire()
        if wait <= 0:
            if waited > 5:
                record('ratelimit.waited', agent='ratelimit', data={'seconds': round(waited, 1)})
            return
        wait = min(wait, 10.0)
        waited += wait
        await asyncio.sleep(wait)


def block_for(seconds: float, agent: str) -> None:
    db = _conn()
    try:
        db.execute('INSERT OR REPLACE INTO block(id, until) VALUES(1, ?)', (time.time() + seconds,))
    finally:
        db.close()
    record('ratelimit.server_429', agent=agent, data={'retry_after_s': seconds,
                                                      'recovery': 'fleet-wide pause for Retry-After'})


def usage() -> dict:
    db = _conn()
    try:
        n = db.execute('SELECT COUNT(*) FROM req WHERE t > ?', (time.time() - 60,)).fetchone()[0]
        row = db.execute('SELECT until FROM block WHERE id=1').fetchone()
    finally:
        db.close()
    return {'requests_last_60s': n, 'limit': LIMIT_PER_MIN, 'blocked_for_s': max(0, (row[0] - time.time()) if row else 0)}
