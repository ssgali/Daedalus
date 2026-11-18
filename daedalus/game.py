"""Authenticated SpaceMolt MCP v2 client used by every Daedalus agent.

What this layer guarantees
  * MCP initialize + ``list_tools`` schema discovery on connect; every call is validated against the
    tool's published ``input_schema`` (required keys, unknown keys, types, enums) BEFORE it is sent.
  * A safety allowlist: only the game actions this MAS needs are permitted. Combat, buying, gifts,
    credit/item transfers, storage and faction treasury actions are refused locally.
  * ``read_only=True`` clients (the coordinator) cannot send any state-changing action.
  * Expired sessions (``session_invalid``/``session_required``) trigger a fresh login and ONE retry;
    that is safe because the server rejected the call without executing it.
  * Queries are retried with backoff on timeouts / HTTP 429. State-changing actions are NEVER blindly
    retried after a timeout: the outcome is "ambiguous" and the caller must reconcile from fresh state.
  * Every call is logged through scripts.evidence (timestamp, agent, task id, tool/action, sanitized
    args, server confirmation or error). Session ids in response text are redacted.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any

import httpx2
import keyring
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from daedalus import ratelimit
from daedalus.config import KEYRING_SERVICE, SETTINGS
from daedalus.store import Store
from scripts.evidence import record

QUERY_ACTIONS = {
    'spacemolt': {'get_status', 'get_state', 'get_player', 'get_location', 'get_system', 'get_poi', 'get_ship',
                  'get_cargo', 'get_missions', 'get_active_missions', 'completed_missions', 'get_nearby',
                  'get_queue', 'find_route', 'search_systems', 'get_map', 'inspect', 'get_guide', 'help',
                  'get_notifications', 'get_skills', 'get_base', 'survey_system_estimate'},
    'spacemolt_market': {'view_market', 'view_orders', 'estimate_purchase', 'analyze_market', 'help'},
    'spacemolt_auth': {'login', 'logout', 'help'},
}
# State-changing actions this MAS is allowed to perform (everything else is refused locally).
MUTATING_ACTIONS = {
    'spacemolt': {'travel', 'jump', 'dock', 'undock', 'mine', 'sell', 'accept_mission', 'complete_mission', 'refuel'},
    # Listing our OWN cargo on the public order book (escrowed from cargo; a fill is a real sale to another
    # player). Buy orders are deliberately NOT allowed (no spending on goods).
    'spacemolt_market': {'create_sell_order'},
}
_SESSION_ERRORS = ('session_invalid', 'session_required', 'not_logged_in', 'session_expired')
_SID_TEXT = re.compile(r'(Session ID:?\s*)[0-9a-fA-F-]{16,}')


class GameError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(f'{code}: {message}')
        self.code, self.message, self.retryable = code, message, retryable


class PolicyViolation(GameError):
    """Refused locally: action not allowed by the safety policy."""


class InvalidParams(GameError):
    """Refused locally: arguments do not match the tool's published input schema."""


class AmbiguousOutcome(GameError):
    """A state-changing call timed out / lost its connection; the server may or may not have executed it."""


@dataclass
class GameResult:
    ok: bool
    text: str
    structured: dict | None = None
    error_code: str | None = None
    tool: str = ''
    action: str = ''
    elapsed_s: float = 0.0
    extra: dict = field(default_factory=dict)

    def confirmation(self, limit: int = 600) -> str:
        return redact(self.text)[:limit]


def redact(text: str) -> str:
    return _SID_TEXT.sub(r'\1[REDACTED]', text or '')


def _error_code(text: str) -> str:
    m = re.match(r'\s*Error:\s*([\w.-]+)', text or '')
    return m.group(1) if m else 'error'


class GameClient:
    """One authenticated MCP v2 connection for one pilot, used by one agent process."""

    def __init__(self, pilot: str, agent: str, *, read_only: bool = False, store: Store | None = None):
        self.pilot, self.agent, self.read_only = pilot, agent, read_only
        self.store = store or Store()
        self.session: ClientSession | None = None
        self.schemas: dict[str, dict] = {}
        self._sid: str | None = None
        self._stack: AsyncExitStack | None = None
        self._last_call = 0.0
        self._last_429 = 0.0
        self._prepaid = 0
        self._stats: dict = {}
        self._stats_at = 0.0
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ lifecycle
    async def __aenter__(self) -> 'GameClient':
        await self.connect()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    async def connect(self) -> None:
        try:
            await self._connect()
        except GameError:
            await self.close()
            raise
        except Exception as e:  # noqa: BLE001 - e.g. HTTP 429 from the game edge during initialize
            await self.close()
            record('mcp.connect_failed', agent=self.agent, data={'pilot': self.pilot, 'error': type(e).__name__,
                                                                 'detail': str(e)[:200]})
            raise GameError(type(e).__name__, f'MCP connect failed: {str(e)[:150]}', retryable=True) from e

    async def _on_request(self, request) -> None:
        if request.method == 'GET':
            # The MCP client keeps a standalone SSE GET stream open for server-initiated messages and the
            # server closes it when idle, so it reconnects every second: ~60 wasted requests/min per
            # connection. Daedalus is strictly request/response, so the stream is refused locally (the
            # client gives up after two attempts and never sends it).
            raise RuntimeError('standalone SSE stream disabled by Daedalus')
        if self._prepaid > 0:              # slot already reserved by call() before its timeout started
            self._prepaid -= 1
            return
        await ratelimit.acquire()          # fleet-wide 60/min/IP budget shared by every process

    async def _on_response(self, response) -> None:
        if response.status_code == 429:
            self._last_429 = time.time()
            try:
                retry_after = float(response.headers.get('retry-after', 30))
            except ValueError:
                retry_after = 30.0
            ratelimit.block_for(retry_after, self.agent)

    async def _connect(self) -> None:
        self._stack = AsyncExitStack()
        http = httpx2.AsyncClient(timeout=httpx2.Timeout(30, read=300),
                                  event_hooks={'request': [self._on_request], 'response': [self._on_response]})
        await self._stack.enter_async_context(http)
        read, write = await self._stack.enter_async_context(streamable_http_client(SETTINGS.mcp_url, http_client=http))
        self.session = await self._stack.enter_async_context(ClientSession(read, write))
        init = await asyncio.wait_for(self.session.initialize(), SETTINGS.mcp_query_timeout_s)
        tools = await asyncio.wait_for(self.session.list_tools(), SETTINGS.mcp_query_timeout_s)
        self.schemas = {t.name: (t.input_schema or {}) for t in tools.tools}
        record('mcp.initialized', agent=self.agent, data={
            'pilot': self.pilot, 'server': getattr(init.server_info, 'name', None),
            'server_version': getattr(init.server_info, 'version', None), 'tools': sorted(self.schemas)})
        await self.login()

    async def close(self) -> None:
        if self._stack:
            try:
                await self._stack.aclose()
            except BaseException as e:  # noqa: BLE001 - closing a dead HTTP stream must not crash an agent
                record('mcp.close_error', agent=self.agent, data={'pilot': self.pilot, 'error': type(e).__name__})
            self._stack, self.session = None, None

    async def login(self) -> None:
        password = keyring.get_password(KEYRING_SERVICE, self.pilot)
        if not password:
            raise GameError('no_credentials', f'No keyring password for {self.pilot} under {KEYRING_SERVICE}')
        args = {'action': 'login', 'username': self.pilot, 'password': password}
        self._validate('spacemolt_auth', args)
        res = await asyncio.wait_for(self.session.call_tool('spacemolt_auth', args), SETTINGS.mcp_query_timeout_s)
        text = ' '.join(c.text for c in res.content if getattr(c, 'type', '') == 'text')
        sid = None
        if isinstance(res.structured_content, dict):
            sid = res.structured_content.get('session_id')
        if not sid:
            m = re.search(r'Session ID:?\s*([0-9a-fA-F-]{16,})', text)
            sid = m.group(1) if m else None
        if res.is_error or not sid:
            record('mcp.login_failed', agent=self.agent, data={'pilot': self.pilot, 'error': redact(text)[:300]})
            raise GameError(_error_code(text), 'login failed')
        self._sid = sid
        record('mcp.login', agent=self.agent, data={'pilot': self.pilot, 'confirmation': redact(text)[:160]})

    # ------------------------------------------------------------------ validation
    def _validate(self, tool: str, args: dict) -> None:
        schema = self.schemas.get(tool)
        if schema is None:
            raise InvalidParams('unknown_tool', f'{tool} not in discovered MCP tools')
        props = schema.get('properties', {})
        for req in schema.get('required', []):
            if req not in args:
                raise InvalidParams('missing_param', f'{tool}: required parameter {req!r} missing')
        for k, v in args.items():
            if k not in props:
                raise InvalidParams('unknown_param', f'{tool}: {k!r} is not in the published input schema')
            spec = props[k]
            typ = spec.get('type')
            ok = {'string': isinstance(v, str), 'integer': isinstance(v, int) and not isinstance(v, bool),
                  'boolean': isinstance(v, bool), 'array': isinstance(v, list), 'number': isinstance(v, (int, float)),
                  'object': isinstance(v, dict)}.get(typ, True)
            if not ok:
                raise InvalidParams('bad_type', f'{tool}.{k} must be {typ}, got {type(v).__name__}')
            if 'enum' in spec and v not in spec['enum']:
                raise InvalidParams('bad_enum', f'{tool}.{k}={v!r} not in {spec["enum"]}')
            if typ == 'integer' and k == 'quantity' and v <= 0:
                raise InvalidParams('bad_quantity', f'{tool}.quantity must be positive')

    def _check_policy(self, tool: str, action: str) -> bool:
        """Returns True if the action mutates game state; raises PolicyViolation if not allowed."""
        if action in QUERY_ACTIONS.get(tool, set()):
            return False
        if action in MUTATING_ACTIONS.get(tool, set()):
            if self.read_only:
                raise PolicyViolation('read_only_agent', f'{self.agent} may not perform state-changing {tool}.{action}')
            return True
        raise PolicyViolation('action_not_allowed', f'{tool}.{action} is outside the Daedalus safety allowlist')

    # ------------------------------------------------------------------ calls
    async def query(self, action: str, *, tool: str = 'spacemolt', task_id: str | None = None, log: bool = False,
                    **params: Any) -> GameResult:
        return await self.call(tool, action, task_id=task_id, log=log, **params)

    async def act(self, action: str, *, tool: str = 'spacemolt', task_id: str | None = None, rationale: str = '',
                  **params: Any) -> GameResult:
        return await self.call(tool, action, task_id=task_id, rationale=rationale, log=True, **params)

    async def call(self, tool: str, action: str, *, task_id: str | None = None, rationale: str = '',
                   log: bool = True, **params: Any) -> GameResult:
        mutating = self._check_policy(tool, action)
        args = {'action': action, **{k: v for k, v in params.items() if v is not None}}
        self._validate(tool, {**args, 'session_id': 'x'})
        attempts = 1 if mutating else 5
        relogged = False
        delay = 5.0
        async with self._lock:
            attempt = 0
            while True:
                attempt += 1
                await self._pace(mutating)
                # Reserve the fleet-wide request slot BEFORE the timeout clock starts, so waiting for
                # rate-limit budget can never turn a state-changing call into an ambiguous timeout.
                await ratelimit.acquire()
                self._prepaid = 1
                t0 = time.monotonic()
                t_wall = time.time()
                try:
                    res = await asyncio.wait_for(
                        self.session.call_tool(tool, {**args, 'session_id': self._sid}),
                        SETTINGS.mcp_action_timeout_s if mutating else SETTINGS.mcp_query_timeout_s)
                except (asyncio.TimeoutError, Exception) as e:  # noqa: BLE001 - network/protocol errors
                    if isinstance(e, (GameError, asyncio.CancelledError)):
                        raise
                    kind = 'timeout' if isinstance(e, asyncio.TimeoutError) else type(e).__name__
                    # HTTP 429 means the server rejected the request WITHOUT executing it: safe to retry,
                    # even for a state-changing action. Anything else on a mutation is ambiguous.
                    rate_limited = self._last_429 >= t_wall
                    detail = f"{getattr(e, 'code', '')} {getattr(e, 'message', '') or e} {getattr(e, 'data', '') or ''}"
                    record('mcp.transport_error', agent=self.agent, task_id=task_id, data={
                        'pilot': self.pilot, 'tool': tool, 'action': action, 'args': params,
                        'error': 'http_429_rate_limited' if rate_limited else kind, 'detail': detail[:300],
                        'attempt': attempt, 'mutating': mutating,
                        'recovery': ('wait for Retry-After then retry (request was not executed)' if rate_limited
                                     else 'ambiguous -> reconcile from fresh state' if mutating
                                     else f'backoff {delay:.0f}s and retry')})
                    if mutating and not rate_limited:
                        raise AmbiguousOutcome(kind, f'{action} outcome unknown; reconcile from fresh state') from e
                    if attempt >= max(attempts, 4 if rate_limited else 1):
                        raise GameError(kind, f'{action} failed after {attempt} attempts', retryable=True) from e
                    if rate_limited:
                        continue          # the request hook waits out the fleet-wide block
                    await asyncio.sleep(delay)
                    delay = min(delay * 2.5, 60)
                    if attempt == attempts - 1:
                        await self._reconnect()
                    continue
                elapsed = time.monotonic() - t0
                text = ' '.join(c.text for c in res.content if getattr(c, 'type', '') == 'text')
                structured = res.structured_content if isinstance(res.structured_content, dict) else None
                if res.is_error:
                    code = _error_code(text)
                    if any(s in code for s in _SESSION_ERRORS) and not relogged:
                        record('mcp.session_expired', agent=self.agent, task_id=task_id,
                               data={'pilot': self.pilot, 'action': action, 'recovery': 'login and retry once'})
                        relogged = True
                        await self.login()
                        continue
                    result = GameResult(False, text, structured, code, tool, action, elapsed)
                else:
                    result = GameResult(True, text, structured, None, tool, action, elapsed)
                break
        if log or not result.ok:
            record('mcp.action' if mutating else 'mcp.query', agent=self.agent, task_id=task_id, data={
                'pilot': self.pilot, 'tool': tool, 'action': action, 'args': params, 'ok': result.ok,
                'error_code': result.error_code, 'server_confirmation': result.confirmation(),
                'structured_keys': sorted(structured)[:20] if structured else None,
                'structured_preview': (redact(json.dumps(structured, default=str))[:1500]
                                       if (structured and mutating) else None),
                'elapsed_s': round(elapsed, 2), 'rationale': rationale})
        return result

    async def _pace(self, mutating: bool) -> None:
        gap = 0.3 if mutating else 1.0   # the fleet-wide limiter (daedalus.ratelimit) enforces the real budget
        wait = self._last_call + gap - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_call = time.monotonic()

    async def _reconnect(self) -> None:
        record('mcp.reconnect', agent=self.agent, data={'pilot': self.pilot})
        await self.close()
        try:
            await self.connect()
        except GameError:
            raise
        except Exception as e:  # noqa: BLE001
            raise GameError(type(e).__name__, f'reconnect failed: {str(e)[:150]}', retryable=True) from e

    # ------------------------------------------------------------------ idempotent actions
    async def act_once(self, key: str, action: str, *, task_id: str | None, rationale: str = '',
                       precheck: dict | None = None, tool: str = 'spacemolt', **params: Any) -> GameResult | dict:
        """Execute a state-changing action at most once per idempotency ``key``.

        Returns the GameResult, or the stored journal row (dict) if the key was already used.
        A journal row with status 'pending'/'unknown' means a previous attempt's outcome is ambiguous;
        the caller must reconcile it against fresh game state instead of re-sending.
        """
        prior = self.store.action_begin(key, task_id, self.pilot, tool, action, params, precheck)
        if prior is not None:
            record('idempotency.skip', agent=self.agent, task_id=task_id, data={
                'pilot': self.pilot, 'key': key, 'prior_status': prior['status'], 'reason': 'action already journaled'})
            return prior
        try:
            res = await self.act(action, tool=tool, task_id=task_id, rationale=rationale, **params)
        except AmbiguousOutcome as e:
            self.store.action_finish(key, 'unknown', {'error': e.code})
            raise
        except GameError as e:
            self.store.action_finish(key, 'failed', {'error': e.code, 'message': e.message})
            raise
        self.store.action_finish(key, 'done' if res.ok else 'failed',
                                 {'ok': res.ok, 'error_code': res.error_code, 'text': res.confirmation(1500),
                                  'structured': res.structured})
        return res

    # ------------------------------------------------------------------ observation helpers
    async def observe(self, *, task_id: str | None = None, include_board: bool = False,
                      include_market: bool = False) -> dict:
        """Fresh, parsed snapshot of the pilot. Only read-only queries."""
        from daedalus import parse
        status = await self.query('get_status', task_id=task_id)
        if not status.ok:
            raise GameError(status.error_code or 'status_failed', status.confirmation(200), retryable=True)
        obs = parse.parse_status(status.text)
        poi = await self.query('get_poi', task_id=task_id)
        if poi.ok:
            p = parse.parse_poi(poi.text)
            obs.update(poi_id=p.get('poi_id'), poi_type=p.get('poi_type'), fuel_price=p.get('fuel_price'))
            if p.get('resources'):
                obs['resources'] = p['resources']
        if (obs.get('cargo') or 0) == 0:
            obs['cargo_items'] = {}                       # status says the hold is empty: skip a request
            cargo = None
        else:
            cargo = await self.query('get_cargo', task_id=task_id)
            obs['cargo_items'] = parse.parse_cargo(cargo.text) if cargo.ok else None
        if cargo is not None and cargo.ok and obs['cargo_items'] == {} and (obs.get('cargo') or 0) > 0:
            obs['cargo_items_raw'] = redact(cargo.text)[:400]   # unknown format: keep for debugging, never guess
        act = await self.query('get_active_missions', task_id=task_id)
        obs['missions'] = parse.parse_missions(act.text) if act.ok else []
        if time.time() - self._stats_at > 600:          # stats change slowly; save rate-limit budget
            player = await self.query('get_player', task_id=task_id)
            if player.ok:
                self._stats, self._stats_at = parse.parse_player_stats(player.text), time.time()
        obs['stats'] = self._stats
        if include_board and obs.get('docked_at') and len(obs['missions']) < 5:
            board = await self.query('get_missions', task_id=task_id)
            obs['board'] = parse.parse_missions(board.text) if board.ok else []
        if include_market and obs.get('docked_at'):
            mk = await self.query('view_market', tool='spacemolt_market', task_id=task_id)
            obs['market'] = parse.parse_market(mk.text) if mk.ok else {}
        obs['observed_at'] = time.time()
        obs['pilot'] = self.pilot
        self.store.save_observation(self.pilot, self.agent, obs)
        for m in obs['missions']:
            self.store.upsert_mission(m['id'], self.pilot, m['name'], m['kind'], m.get('reward_credits') or 0)
        return obs


def summarize_obs(obs: dict) -> dict:
    """Compact, JSON-safe view of an observation for logs, A2A payloads and LLM prompts."""
    from daedalus import parse
    return {
        'pilot': obs.get('pilot'), 'credits': obs.get('credits'), 'system': obs.get('system_name'),
        'poi': obs.get('poi_id'), 'docked_at': obs.get('docked_at'), 'fuel': f"{obs.get('fuel')}/{obs.get('fuel_max')}",
        'hull': f"{obs.get('hull')}/{obs.get('hull_max')}", 'cargo': f"{obs.get('cargo')}/{obs.get('cargo_max')}",
        'cargo_items': obs.get('cargo_items'),
        'missions': [{'id': m['id'], 'name': m['name'], 'kind': m['kind'], 'reward': m.get('reward_credits'),
                      'progress': [f"{o['text']}: {o.get('current')}/{o.get('required')}" for o in m['objectives']],
                      'done': parse.mission_done(m)} for m in obs.get('missions', [])],
        'resources_here': [{k: r[k] for k in ('item_id', 'remaining', 'supports_power', 'workable')}
                           for r in obs.get('resources') or []],
        'stats': obs.get('stats'),
    }


def dumps(obj: Any) -> str:
    return json.dumps(obj, default=str, ensure_ascii=False)
