"""A2A plumbing shared by the worker agents and the coordinator (a2a-sdk v1 API).

Wire format: the coordinator sends ONE A2A message whose text part is a JSON task envelope
    {"task_id", "kind", "pilot", "params", "rationale", "issuer"}
and the worker answers with an A2A Task whose artifact text is a JSON result
    {"task_id", "status": "succeeded|partial|failed|precondition_failed", "summary", "evidence", "observation", ...}
and whose final state is TASK_STATE_COMPLETED (succeeded/partial) or TASK_STATE_FAILED.

Durable dedupe: before executing, the worker looks the task_id up in the shared SQLite store. A task that
is already ``done`` returns its stored result instead of re-running (so a coordinator that restarts and
re-sends never causes a duplicate sale or mission turn-in).
"""
from __future__ import annotations

import json
import traceback
from typing import Awaitable, Callable

import httpx
import uvicorn
from starlette.applications import Starlette

from a2a.client import A2ACardResolver, ClientConfig, create_client
from a2a.helpers import get_artifact_text, get_message_text, new_task_from_user_message, new_text_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import (AgentCapabilities, AgentCard, AgentInterface, AgentSkill, Role, SendMessageRequest,
                       TaskState)

from daedalus.store import Store
from scripts.evidence import record

Handler = Callable[[dict, str], Awaitable[dict]]


class RoleExecutor(AgentExecutor):
    """Routes an incoming A2A task envelope to the role's handler for that ``kind``."""

    def __init__(self, role: str, handlers: dict[str, Handler], store: Store):
        self.role, self.handlers, self.store = role, handlers, store

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task or new_task_from_user_message(context.message)
        if context.current_task is None:
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue=event_queue, task_id=task.id, context_id=task.context_id)
        raw = get_message_text(context.message) or ''
        try:
            env = json.loads(raw)
            task_id, kind, pilot = env['task_id'], env['kind'], env['pilot']
        except (ValueError, KeyError) as e:
            await self._finish(updater, False, {'status': 'failed', 'summary': f'malformed task envelope: {e}'})
            return
        record('a2a.task_received', agent=self.role, task_id=task_id, data={
            'a2a_task_id': task.id, 'kind': kind, 'pilot': pilot, 'issuer': env.get('issuer'),
            'params': env.get('params'), 'rationale': env.get('rationale')})

        handler = self.handlers.get(kind)
        if handler is None:
            await self._finish(updater, False, {'task_id': task_id, 'status': 'failed',
                                                'summary': f'{self.role} agent has no skill {kind!r}'})
            return
        existing = self.store.get_task(task_id)
        if existing and existing['status'] == 'done' and existing.get('result'):
            record('a2a.duplicate_task', agent=self.role, task_id=task_id,
                   data={'a2a_task_id': task.id, 'recovery': 'returned stored result, nothing re-executed'})
            await self._finish(updater, True, {**existing['result'], 'replayed_from_store': True})
            return
        if existing and existing['status'] == 'running':
            # Same task id arrives while (or after) a previous worker instance was running it.
            record('a2a.task_resumed', agent=self.role, task_id=task_id,
                   data={'note': 'previous run interrupted; handler re-validates against fresh game state'})
        if not existing:
            self.store.create_task(task_id, kind, self.role, pilot, env.get('issuer', 'unknown'),
                                   env.get('params', {}), env.get('rationale', ''))
        self.store.update_task(task_id, status='running', a2a_task_id=task.id)
        await updater.update_status(state=TaskState.TASK_STATE_WORKING,
                                    message=new_text_message(f'{self.role} agent executing {kind} for {pilot}'))
        try:
            result = await handler(env, task.id)
        except Exception as e:  # noqa: BLE001 - report failures as failures, never as fake success
            record('a2a.task_error', agent=self.role, task_id=task_id,
                   data={'error': type(e).__name__, 'detail': str(e)[:400], 'trace': traceback.format_exc()[-1200:]})
            result = {'task_id': task_id, 'status': 'failed', 'summary': f'{type(e).__name__}: {str(e)[:300]}',
                      'error_code': getattr(e, 'code', type(e).__name__)}
        result.setdefault('task_id', task_id)
        ok = result.get('status') in ('succeeded', 'partial', 'noop')
        self.store.update_task(task_id, status='done' if ok else 'failed', result=result,
                               error=None if ok else result.get('summary'))
        record('a2a.task_finished', agent=self.role, task_id=task_id, data={
            'a2a_task_id': task.id, 'status': result.get('status'), 'summary': result.get('summary')})
        await self._finish(updater, ok, result)

    async def _finish(self, updater: TaskUpdater, ok: bool, result: dict) -> None:
        await updater.add_artifact(parts=[new_text_part(text=json.dumps(result, default=str), media_type='application/json')],
                                   name='result')
        state = TaskState.TASK_STATE_COMPLETED if ok else TaskState.TASK_STATE_FAILED
        await updater.update_status(state=state, message=new_text_message(result.get('summary', '')[:300]))

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        return  # game actions are atomic per tick; a task stops at its next check-point


def serve(role: str, title: str, description: str, port: int, skills: list[tuple[str, str]],
          handlers: dict[str, Handler], store: Store) -> None:
    url = f'http://127.0.0.1:{port}'
    card = AgentCard(
        name=f'Daedalus {title}', description=description, version='1.0.0',
        default_input_modes=['application/json'], default_output_modes=['application/json'],
        capabilities=AgentCapabilities(streaming=False),
        supported_interfaces=[AgentInterface(protocol_binding='JSONRPC', url=url, protocol_version='1.0')],
        skills=[AgentSkill(id=sid, name=sid.replace('_', ' ').title(), description=desc,
                           input_modes=['application/json'], output_modes=['application/json'],
                           tags=['spacemolt', role], examples=[json.dumps({'kind': sid, 'pilot': 'AI-26-Daedalus-A'})])
                for sid, desc in skills])
    handler = DefaultRequestHandler(agent_executor=RoleExecutor(role, handlers, store),
                                    task_store=InMemoryTaskStore(), agent_card=card)
    routes = [*create_agent_card_routes(card), *create_jsonrpc_routes(handler, '/')]
    record('a2a.server_start', agent=role, data={'url': url, 'skills': [s for s, _ in skills]})
    print(f'[{role}] A2A agent card: {url}/.well-known/agent-card.json')
    uvicorn.run(Starlette(routes=routes), host='127.0.0.1', port=port, log_level='warning')


async def agent_card(url: str, timeout: float = 5.0):
    """Fetch the worker's Agent Card; raises if the worker is missing."""
    async with httpx.AsyncClient(timeout=timeout) as http:
        return await A2ACardResolver(httpx_client=http, base_url=url).get_agent_card()


async def send_task(url: str, envelope: dict, timeout: float) -> tuple[str | None, str, dict]:
    """Send a task envelope; returns (a2a_task_id, final_state_name, result_dict)."""
    card = await agent_card(url)
    http = httpx.AsyncClient(timeout=timeout)
    client = await create_client(agent=card, client_config=ClientConfig(streaming=False, httpx_client=http))
    a2a_task_id, state, result = None, 'TASK_STATE_UNSPECIFIED', {}
    try:
        msg = new_text_message(json.dumps(envelope, default=str), role=Role.ROLE_USER)
        async for resp in client.send_message(SendMessageRequest(message=msg)):
            if resp.HasField('task'):
                t = resp.task
                a2a_task_id = t.id
                state = TaskState.Name(t.status.state)
                for art in t.artifacts:
                    txt = get_artifact_text(art)
                    try:
                        result = json.loads(txt)
                    except ValueError:
                        result = {'status': 'failed', 'summary': f'non-JSON artifact: {txt[:200]}'}
            elif resp.HasField('message'):
                result = {'status': 'failed', 'summary': get_message_text(resp.message)[:300]}
    finally:
        await client.close()
        await http.aclose()
    return a2a_task_id, state, result
