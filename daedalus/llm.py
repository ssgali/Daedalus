"""Budgeted LLM decisions (Groq) with validated JSON output and deterministic fallback.

Every call: scripts.budget.reserve() -> Groq -> scripts.budget.complete() (also on failure).
The LLM only ever chooses among options the caller generated deterministically; the answer is
validated and anything invalid falls back to the rule-based default. The LLM never sends game
actions itself, so a bad completion cannot cause an unsafe or fake action.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Callable

from daedalus.config import SETTINGS
from daedalus.store import Store
from scripts import budget
from scripts.evidence import record


@dataclass
class Decision:
    choice: Any
    rationale: str
    source: str          # 'llm' | 'rule' | 'fallback'
    tokens: int = 0


def _extract_json(text: str) -> dict | None:
    text = (text or '').strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    m = re.search(r'\{.*\}', text, re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except ValueError:
            return None
    return None


def _usage_requests() -> int:
    db = budget.connection()
    try:
        return budget.usage(db)['requests']
    finally:
        db.close()


async def decide(*, agent: str, purpose: str, system: str, context: dict, fallback: Decision,
                 validate: Callable[[dict], Any], pilot: str | None = None, task_id: str | None = None,
                 wait_s: float = 35.0, store: Store | None = None) -> Decision:
    """Ask the LLM for a JSON decision; return a validated Decision or the deterministic fallback.

    ``validate(obj)`` must return the normalized choice or raise ValueError.
    """
    store = store or Store()

    def finish(d: Decision, note: str = '') -> Decision:
        store.save_decision(agent, purpose, d.source, d.choice, d.rationale + (f' [{note}]' if note else ''), pilot, task_id)
        record('decision', agent=agent, task_id=task_id, data={
            'pilot': pilot, 'purpose': purpose, 'source': d.source, 'choice': d.choice,
            'rationale': d.rationale[:500], 'note': note, 'llm_tok_total': d.tokens})
        return d

    key = os.environ.get('GROQ_API_KEY')
    if not key:
        return finish(fallback, 'no GROQ_API_KEY; deterministic rule used')
    if _usage_requests() >= SETTINGS.llm_soft_request_cap:
        return finish(fallback, 'LLM soft request cap reached; deterministic rule used')

    # Reserve a slot in the shared, cross-process budget ledger (waits briefly for the 2/min window).
    deadline = time.monotonic() + wait_s
    reservation = None
    while reservation is None:
        try:
            reservation = budget.reserve(SETTINGS.llm_model)
        except RuntimeError as e:
            if time.monotonic() >= deadline:
                return finish(fallback, f'budget/rate window busy: {str(e)[:120]}')
            await asyncio.sleep(5)

    user = json.dumps(context, default=str, ensure_ascii=False)
    tin = tout = 0
    try:
        from groq import Groq
        client = Groq(api_key=key, timeout=60)
        resp = await asyncio.to_thread(
            client.chat.completions.create, model=SETTINGS.llm_model, reasoning_effort='low', temperature=0.2,
            max_completion_tokens=SETTINGS.llm_max_completion_tokens,
            messages=[{'role': 'system', 'content': system + '\nRespond with ONE JSON object only. No markdown.'},
                      {'role': 'user', 'content': user}])
        use = resp.usage
        tin, tout = getattr(use, 'prompt_tokens', 0) or 0, getattr(use, 'completion_tokens', 0) or 0
        budget.complete(reservation, tin, tout, ok=True)
        content = resp.choices[0].message.content or ''
    except Exception as e:  # noqa: BLE001 - provider errors must never stop the agents
        budget.complete(reservation, tin, tout, ok=False)
        record('llm.error', agent=agent, task_id=task_id, data={'purpose': purpose, 'error': type(e).__name__,
                                                                 'detail': str(e)[:200]})
        return finish(Decision(fallback.choice, fallback.rationale, 'fallback'), f'LLM error {type(e).__name__}')

    obj = _extract_json(content)
    record('llm.call', agent=agent, task_id=task_id, data={
        'purpose': purpose, 'model': SETTINGS.llm_model, 'llm_in': tin, 'llm_out': tout,
        'raw_response': content[:800]})
    if obj is None:
        return finish(Decision(fallback.choice, fallback.rationale, 'fallback', tin + tout), 'LLM returned non-JSON')
    try:
        choice = validate(obj)
    except (ValueError, KeyError, TypeError) as e:
        return finish(Decision(fallback.choice, fallback.rationale, 'fallback', tin + tout),
                      f'LLM answer rejected by validator: {str(e)[:150]}')
    return finish(Decision(choice, str(obj.get('rationale', ''))[:600], 'llm', tin + tout))
