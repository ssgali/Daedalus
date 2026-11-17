# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

Daedalus is a university group assignment (FAST-NUCES Agentic AI): an autonomous multi-agent system that plays the live online game **SpaceMolt** with two fresh pilots (`AI26-Gxx-A`, `AI26-Gxx-B`, `nebula` empire). The full spec is `SpaceMolt_MAS_Assignment_Seven_Day_a3.pdf`; `README_START_HERE.md` is the instructor's starter guide.

The repo currently holds only the **instructor starter kit**: protocol demos and utilities, not the MAS. The examples are deliberately non-functional for gameplay (the A2A worker returns `acknowledged_only`, and MCP discovery never logs in). The real system still has to be built on top of them.

## Commands

The target platform is Windows, Python 3.11+. Run everything **from the repo root as modules** (`python -m ...`), because files import each other as `scripts.budget`, `scripts.evidence`, and so on.

```cmd
py -3.11 -m venv .venv && .venv\Scripts\activate
python -m pip install -r requirements.txt
python -m scripts.verify_local      # offline QA: AST-parses every .py, runs self_test, checks pinned API usages
python -m scripts.self_test         # offline unit checks only (budget ledger, redaction, score bands)
python -m scripts.preflight         # read-only network/SDK check
python -m examples.mcp_discover     # list SpaceMolt MCP v2 tools + input schemas (no auth, no mutation)
python -m examples.a2a_worker --role mining --port 9999   # one per terminal
python -m examples.a2a_client --url http://127.0.0.1:9999
python -m examples.groq_plan        # one real LLM call (needs GROQ_API_KEY env var); consumes budget
python -m scripts.budget            # show LLM usage vs caps
python -m scripts.runtime start|stop|status   # assessed-session ledger (8h cap)
python -m scripts.platform_score --earned N --spent N --ore N --trades N --exchange-sales N --distance N --systems N
```

There is no pytest or linter. Tests are plain `assert`s in `scripts/self_test.py`. Keep `verify_local` passing: it asserts that `examples/a2a_worker.py` contains `from a2a.helpers import get_message_text` and that `examples/mcp_discover.py` contains `as (read,write):` and `tool.input_schema`.

`examples/pilot_setup.py register` **permanently creates a real game account**. Never run it or retry it without explicit user instruction.

## Architecture and pinned-API gotchas

- **Gameplay must go through authenticated SpaceMolt MCP v2** (`https://game.spacemolt.com/mcp/v2`). Direct REST (`https://game.spacemolt.com/api/v2`, used by `pilot_setup.py`) is allowed only for account setup and cross-checking. Discover real tool names and parameters with `mcp_discover`; never invent parameter names.
- `mcp==2.3.0`: `streamable_http_client(url)` yields `(read, write)` (2-tuple, not 3), and the schema attribute is `tool.input_schema` (not `inputSchema`).
- `a2a-sdk` v1 API: `get_message_text` / `new_text_message` / `new_task_from_user_message` come from `a2a.helpers`; servers are built with `create_agent_card_routes` + `create_jsonrpc_routes` on Starlette/uvicorn; task states are `TaskState.TASK_STATE_*`; clients use `A2ACardResolver` + `create_client`.
- Pilot passwords live in the OS keyring under service name `spacemolt-course-test`, keyed by username.
- **Shared ledgers (SQLite under `logs/`, gitignored):**
  - `scripts/budget.py` → `logs/budget.sqlite3`. All agents and processes must call `reserve(model)` before every LLM call and `complete(id, in, out, ok)` after it, including on failure (see `examples/groq_plan.py`). Caps are group-wide: 300 requests, 250k tokens, 2 requests per rolling 60s. `reserve` uses `BEGIN IMMEDIATE` so it is safe across processes.
  - `scripts/runtime.py` → `logs/runtime.sqlite3`. Start/stop log for assessed autonomous sessions (8h aggregate cap).
- **Logging:** `scripts/evidence.record(event, agent=, task_id=, data=)` appends to `logs/events.jsonl` and redacts any key containing password/token/api_key/session_id/secret/cookie, plus `gsk_...` Groq keys. Route all agent and MCP events through it.

## Requirements the MAS must meet (from the assignment PDF)

- At least 3 substantive roles: coordinator/planner, mining/resource acquisition, trading/logistics. At least 2 **separate processes** exchanging real tasks and results over A2A (separate prompts in one script do not count).
- LLM used for real planning, market, or recovery decisions, within the budget above. Routine validation and dedup can be deterministic.
- Durable state (tasks, assignments, observations, outcomes, completed mission IDs) that survives killing and restarting any worker or the coordinator, **without replaying completed transactions** (idempotency for sells and missions). Handle timeouts, stale observations, invalid params, expired sessions, and missing workers.
- Logs must show: timestamp, initiating agent, A2A task ID, MCP action with sanitized args, server confirmation, errors, recovery, and a short rationale.
- A single-agent/deterministic baseline for comparison.
- Safety: no combat, no transfers between pilots or external accounts, no fake trades. Never turn a failed API response into a fake success.
- Score targets (sum of both pilots' public profiles): ≥2000 credits earned, ≤1500 spent, ≥30 ore mined, ≥1 trade or exchange sale, ≤1500 AU traveled, ≥2 systems explored. Spend and travel points only count if the productive gate is met (earned ≥500, ore ≥10, ≥1 sale). Keep these in mind when designing strategy.
- Never write secrets (Groq key, pilot passwords, registration codes) to files, logs, or commits. `.env.example` is a template only.
