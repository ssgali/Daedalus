# Daedalus architecture

## 1. Processes and protocols

```mermaid
flowchart LR
    subgraph P1["Process 1: Coordinator (planner)"]
        C[Coordinator<br/>daedalus.agents.coordinator]
        POL[Deterministic policy<br/>daedalus.policy]
        LLM1[LLM decisions:<br/>strategy · mission selection · recovery]
        C --- POL
        C --- LLM1
    end
    subgraph P2["Process 2: Mining agent (A2A server :9101)"]
        M[Miner<br/>skill: mine]
    end
    subgraph P3["Process 3: Trading & logistics agent (A2A server :9102)"]
        T[Trader<br/>skills: dock, complete_missions,<br/>accept_missions, sell, refuel,<br/>relocate, scan_market]
        LLM2[LLM decision:<br/>market assessment]
        T --- LLM2
    end
    G[(SpaceMolt game server<br/>MCP v2 · game.spacemolt.com/mcp/v2)]
    DB[(Shared durable memory<br/>logs/daedalus.sqlite3<br/>tasks · actions journal · missions ·<br/>observations · decisions · kv)]
    LOG[(logs/events.jsonl<br/>redacted audit log)]
    BUD[(logs/budget.sqlite3<br/>LLM ledger)]
    RL[(logs/ratelimit.sqlite3<br/>fleet MCP request budget)]
    GROQ[(Groq LLM<br/>openai/gpt-oss-20b)]

    C -- "A2A task: mine {pilot, belt, targets}" --> M
    M -- "A2A result: mined units, server confirmations" --> C
    C -- "A2A task: sell / complete / accept / dock / refuel" --> T
    T -- "A2A result: sold, credits delta, missions completed" --> C
    C -- "read-only MCP queries" --> G
    M -- "authenticated MCP: travel, mine, get_cargo" --> G
    T -- "authenticated MCP: dock, sell, complete_mission, accept_mission, refuel" --> G
    C & M & T --> DB
    C & M & T --> LOG
    LLM1 & LLM2 --> BUD
    LLM1 & LLM2 --> GROQ
    C & M & T --> RL
```

ASCII version (for the PDF report):

```
                    +-----------------------------------------+
                    |  COORDINATOR (process 1)                |
                    |  observe (read-only MCP) -> policy ->   |
                    |  LLM at decision points -> delegate     |
                    +-----------+-------------------+---------+
                 A2A task/result|                   |A2A task/result
                 (JSON-RPC)     v                   v
        +-----------------------+--+   +------------+--------------------+
        | MINER (process 2, :9101) |   | TRADER (process 3, :9102)       |
        | skill: mine              |   | dock, complete_missions, sell,  |
        | safety checks, yields    |   | accept_missions, refuel, ...    |
        +------------+-------------+   +------------+--------------------+
                     | authenticated MCP v2         | authenticated MCP v2
                     v                              v
              +---------------------------------------------+
              |  SpaceMolt game server (MCP v2)             |
              +---------------------------------------------+
   all processes -> logs/daedalus.sqlite3 (memory), logs/events.jsonl (audit),
                    logs/budget.sqlite3 (LLM), logs/ratelimit.sqlite3 (60 req/min/IP)
```

## 2. Roles

| Agent | Process | Responsibility | Can mutate game state? | LLM use |
|---|---|---|---|---|
| **Coordinator** | `python -m daedalus.agents.coordinator` | Observes both pilots, chooses each pilot's next step, delegates over A2A, records outcomes, recovers from failures | **No.** Its MCP client is `read_only=True` and every state-changing action is refused locally. | Strategy review (keep mining?), mission selection, recovery planning |
| **Miner** | `python -m daedalus.agents.miner` | Travels to the belt, checks deposits and ship safety, mines until targets, cargo or stall, and reports yields read back from the server | Yes (`undock`, `travel`, `mine`) | none (deterministic is enough) |
| **Trader** | `python -m daedalus.agents.trader` | Docks, turns in missions, sells into standing bids, accepts missions, refuels, relocates | Yes (`dock`, `sell`, `complete_mission`, `accept_mission`, `refuel`, `jump`) | Market assessment (what and how much to sell) |

The two pilots are **resources**, not agents. Each role agent serves both pilots, and the coordinator
guarantees that at most one task runs per pilot at a time, since a pilot can only do one game action per tick.

## 3. Task flow (one coordinator cycle for one pilot)

```mermaid
sequenceDiagram
    participant C as Coordinator
    participant G as SpaceMolt MCP
    participant L as LLM (budgeted)
    participant T as Trader (A2A)
    participant DB as SQLite memory
    C->>G: get_status, get_poi, get_cargo, get_active_missions, get_missions (read-only)
    C->>DB: save observation (timestamped)
    C->>C: policy.next_step(fresh obs) e.g. "accept_missions" (decision point)
    C->>L: candidates = feasible missions; choose ids + rationale
    L-->>C: {"accept":["first_cargo"],"rationale":"..."}  (validated against candidates)
    C->>DB: task row (planned -> dispatched), decision row
    C->>T: A2A message: {"task_id","kind":"accept_missions","pilot","params","rationale"}
    T->>DB: dedupe on task_id (done -> return stored result)
    T->>G: get_missions (re-validate board: is it still there? free slot?)
    T->>DB: journal key accept:<task>:<id> = pending
    T->>G: accept_mission(id=first_cargo)
    G-->>T: server confirmation
    T->>DB: journal = done; task = done(result)
    T-->>C: A2A Task COMPLETED + JSON artifact (accepted, confirmations, fresh observation)
    C->>DB: result; memory update
```

**Fresh observations, not stale plans.** The coordinator never holds a multi-step plan. Every
delegation follows a new observation (`observation_max_age_s = 90`), and every worker re-checks its
preconditions against the server before acting (docked? mission still on the board? deposit
workable? fuel above reserve? cargo space?). If reality changed, the worker answers
`precondition_failed` with a fresh observation and the coordinator re-plans.

## 4. Durable memory (`logs/daedalus.sqlite3`, WAL mode, shared by all processes)

| Table | Contents | Used for |
|---|---|---|
| `tasks` | task id, kind, role, pilot, issuer, params, rationale, status, **A2A task id**, result | Delegation history, dedupe of re-sent A2A tasks, restart recovery |
| `actions` | **idempotency journal**: key (`sell:<task>:<item>`, `complete:<mission_id>`, `accept:<task>:<id>`, `refuel:<task>`, `jump:<task>`), status pending/done/failed/unknown, precheck snapshot, server response | Never replay a completed sale or mission turn-in, and reconcile ambiguous outcomes |
| `missions` | mission id, pilot, reward, status, `completed_by_task` | Completed mission ids |
| `observations` | timestamped parsed snapshots | Fresh-state planning, audit |
| `decisions` | purpose, source (`llm`/`rule`/`fallback`), choice, rationale | Explains why each action was chosen |
| `kv` | per-pilot coordinator memory (belt, stall timer, no-op fingerprints), belt resources, spend estimate | Survives restarts |

Separate ledgers: `logs/budget.sqlite3` (LLM requests/tokens, from the starter kit),
`logs/runtime.sqlite3` (assessed-session hours, opened and closed automatically by the coordinator),
and `logs/ratelimit.sqlite3` (fleet-wide 60 MCP requests per minute per IP).

## 5. Failure handling

| Failure | Detection | Recovery |
|---|---|---|
| **Worker killed mid-task** | Coordinator's A2A call raises; on restart the worker marks its `running` tasks `interrupted` | Coordinator logs `a2a.task_lost`, re-observes and re-plans. Journaled actions with unknown outcome are **reconciled from server state** (for example, cargo quantity versus the precheck), never re-sent |
| **Coordinator killed** | On start, `recover_inflight()` scans tasks it issued | `running` → waits for the worker's stored result. `planned`/`dispatched` → abandoned and re-planned |
| **Duplicate A2A delivery** | Worker finds the task id already `done` | Returns the stored result. Nothing is executed again |
| **Timeout on a state-changing call** | `asyncio.wait_for` | Marked `AmbiguousOutcome`. Journal set to `unknown` and reconciled against fresh state |
| **Timeout or transport error on a query** | same | Backoff and retry (queries are idempotent), then reconnect |
| **HTTP 429 (60 requests/min/IP)** | httpx response hook | Fleet-wide pause for `Retry-After`. The request was not executed, so a retry is safe, even for actions |
| **Expired session** | `session_invalid` / `session_required` error code | Log in again and retry once (the server rejected the call without executing it) |
| **Invalid parameters** | Local validation against the tool's published `input_schema` | Refused before sending (`InvalidParams`). Server-side `invalid_*` errors are reported as failures, never retried blindly |
| **Stale observation** | Worker precondition re-check | `precondition_failed` plus fresh observation, then the coordinator re-plans |
| **Missing worker** | Agent Card fetch fails before delegation | Task not sent. `a2a.worker_missing` logged, backoff, retry |
| **Depleted or contested belt** | Several zero-yield mining cycles (`stalled`) | LLM recovery decision: wait for regeneration, stop mining, or (only if enabled) jump to an adjacent system |
| **LLM unavailable or over budget** | `budget.reserve` refuses, provider error, or invalid JSON | Deterministic fallback decision, logged with source `fallback` |

## 6. Safety and security

* **Allowlist.** Only `travel, jump, dock, undock, mine, sell, accept_mission, complete_mission, refuel`
  can change state. Combat, buying, gifts, storage transfers and faction treasury actions are refused
  in `daedalus/game.py`, so there are no transfers between pilots and no fake trades.
* **Ship safety.** Fuel reserve before travel, hull at least 50% before mining, cargo space before
  mining, spending cap before refuelling, distance cap before jumping (jumps disabled by default).
* **Truthful outcomes.** Success requires server confirmation *and* a verified state change (cargo
  went down after a sale, the status shows docked, and so on). Failed responses stay failures.
* **Secrets.** Pilot passwords are read from the OS keyring at login time. `GROQ_API_KEY` comes
  from the environment. `scripts.evidence.scrub` redacts password/token/session/api-key fields, and
  `game.redact` removes session ids from server text. Nothing secret is written to logs or SQLite.

## 7. Where the LLM is used (and where it is deliberately not)

| Decision point | Agent | Options given to the LLM | Validation / fallback |
|---|---|---|---|
| Strategy review (start, every 30 min, after idling) | coordinator | per-pilot `keep_mining` given live public counters versus targets | must name both pilots; fallback: keep mining |
| Mission selection | coordinator | only *feasible* board missions (ore present at our belt, or exchange selling) | ids must be candidates and at most the free slots; fallback: highest reward |
| Recovery | coordinator | `wait_and_retry`, `stop_mining`, `relocate:<adjacent>` (if enabled) | must be one of the options; fallback: wait |
| Market assessment | trader | cargo items with standing bids (bid, depth, best ask), units **reserved** for unfinished mining missions, active mission rewards, the observed ore mix at our belt, selling-mission progress | items must be candidates and quantity is clipped to cargo and bid depth. The LLM may trade reserved ore for the selling mission (for example, scarce iron versus a 1,000 cr selling reward), while the deterministic fallback never touches reserves |

Routine checks (schema, safety, dedupe, reconciliation, turn-in-when-complete) are deterministic.
Typical cost is about 1,300 input + 200 output tokens per decision, so the 300-request / 250k-token
budget is enough for the full 8 hours.
