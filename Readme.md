# Daedalus: autonomous multi-agent SpaceMolt fleet

FAST-NUCES Agentic AI, *Autonomous Enterprise Championship* (seven-day live SpaceMolt MAS assignment).

Daedalus runs two SpaceMolt pilots, **AI-26-Daedalus-A** and **AI-26-Daedalus-B** (`nebula` empire),
using three cooperating agents in **separate processes**. They talk to each other over **A2A** and
to the game over **authenticated MCP v2**:

| Agent | Command | Role |
|---|---|---|
| Coordinator | `python -m daedalus.agents.coordinator` | Strategic planner. Observes the game read-only, decides each pilot's next step (LLM at decision points), delegates over A2A, recovers from failures |
| Miner | `python -m daedalus.agents.miner` | Resource acquisition. Belt travel, deposit and safety checks, mining with server-confirmed yields |
| Trader | `python -m daedalus.agents.trader` | Trading and logistics. Dock, sell into exchange bids (LLM market assessment), complete and accept missions, refuel |

- **What is SpaceMolt, and what is the objective?** See [docs/OBJECTIVE.md](docs/OBJECTIVE.md)
- **How it works** (diagram, task flow, memory, recovery, security): [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- **Strategy, real results, baseline comparison:** [docs/REPORT.md](docs/REPORT.md)
- **TA demo script:** [docs/DEMO.md](docs/DEMO.md)
- Instructor's original starter-kit guide (pilot registration, protocol demos): [docs/STARTER_KIT_GUIDE.md](docs/STARTER_KIT_GUIDE.md)

Public pilot profiles (graded counters):
https://spacemolt.com/player/AI-26-Daedalus-A and https://spacemolt.com/player/AI-26-Daedalus-B

---

## 1. Install (Windows, Anaconda Prompt or CMD)

```cmd
cd /d C:\path\to\Daedalus
py -3.11 -m venv .venv
.venv\Scripts\activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m pip check
python -m scripts.verify_local
python -m daedalus.offline_test
```

Both checks are offline. `verify_local` is the instructor's QA. `daedalus.offline_test` covers the
parsers, schema validation, the safety allowlist, the idempotency journal and the policy.

## 2. Secrets (never in files you submit)

* **Pilot passwords** live in Windows Credential Manager (service `spacemolt-course-test`, one entry
  per username), put there by `examples\pilot_setup.py register`. Daedalus reads them at login and
  never logs them. To fix a wrong one:
  `python -c "import keyring, getpass; keyring.set_password('spacemolt-course-test', 'AI-26-Daedalus-A', getpass.getpass())"`
* **Groq key:** set it only in the current terminal:
  ```cmd
  set /p GROQ_API_KEY=Enter Groq key:
  ```
  (Hide the screen while typing, because input is visible.) As a local convenience, Daedalus also
  reads a git-ignored `.env` file. `.env.example` is the template; never submit a real `.env`.
  Without a key, every decision falls back to the deterministic rule and is logged as such.

## 3. Configuration

Defaults live in `daedalus/config.py`. To override, copy
[`templates/daedalus.config.example.json`](templates/daedalus.config.example.json) and pass `--config`.

| Setting | Default | Meaning |
|---|---|---|
| `pilots` | `AI-26-Daedalus-A`, `AI-26-Daedalus-B` | env `PILOT_1_USERNAME`/`PILOT_2_USERNAME` |
| `home_belt` / `home_station` | `commerce_fields` / `grand_exchange_station` | Haven, Nebula capital |
| `allow_jumps` | `false` | One jump adds about 450 AU (target ≤ 1,500), so relocation is opt-in |
| `min_fuel_to_travel`, `refuel_below_fraction`, `group_spend_cap` | 15, 0.35, 1,200 cr | Ship and economic safety |
| `max_mine_cycles_per_task` | 12 | One A2A mining task is at most 12 game ticks (about 2 minutes) |
| `llm_soft_request_cap` | 270 | Stays under the 300-request group cap |

## 4. Run the MAS (three terminals, `.venv` activated in each)

```cmd
REM Terminal 1
python -m daedalus.agents.miner --port 9101
REM Terminal 2
python -m daedalus.agents.trader --port 9102
REM Terminal 3 (opens/closes an assessed session in logs\runtime.sqlite3 automatically)
python -m daedalus.agents.coordinator --max-minutes 60
```

Or double-click `run_daedalus.cmd`, which opens all three windows. Stop gracefully with Ctrl+C in the
coordinator window, or create the file `logs\STOP`. The assessed-session ledger is closed on exit.

Useful views while it runs:

```cmd
python -m daedalus.show_log --follow                       :: live, human-readable event log
python -m daedalus.show_log --only a2a,mcp.action,decision :: delegation + game actions + reasons
python -m daedalus.report                                  :: tasks, missions, LLM usage, recovery summary
python -m daedalus.profile                                 :: live public counters + 25-mark preview
python -m scripts.budget                                   :: LLM requests/tokens vs caps
python -m scripts.runtime status                           :: assessed minutes used (8 h cap)
python -m daedalus.export                                  :: sanitized evidence -> submission\ (secret-scanned)
```

## 5. Baseline (single agent, no A2A, no LLM)

```cmd
python -m daedalus.baseline --pilot AI-26-Daedalus-B --max-minutes 20
```

The comparison is in [docs/REPORT.md](docs/REPORT.md).

## 6. Restart and failure demo

1. With everything running, close the **miner** window (or Ctrl+C) in the middle of a mining task.
   The coordinator logs `a2a.task_lost` and keeps going.
2. Restart it with `python -m daedalus.agents.miner --port 9101`. It logs `recovery.task_interrupted`,
   and the coordinator re-observes the game and delegates a fresh task. Mined ore is not lost, and no
   sale or mission turn-in is ever repeated: see the `actions` journal and `idempotency.skip` events.
3. Kill the **coordinator** and start it again. `recover_inflight()` adopts or abandons its open tasks.

More scenarios: [docs/DEMO.md](docs/DEMO.md).

## 7. Repository layout

```
daedalus/
  agents/coordinator.py   planner process (A2A client, read-only MCP, LLM decisions)
  agents/miner.py         mining A2A service
  agents/trader.py        trading/logistics A2A service
  agents/pool.py          per-pilot MCP sessions inside a worker + crash recovery
  skills/mining.py        mine skill (travel, deposit checks, yields)
  skills/trading.py       dock / sell / complete / accept / refuel / relocate + reconciliation
  game.py                 authenticated MCP v2 client: schema validation, allowlist, retries, idempotency
  a2a_bus.py              A2A server/client helpers (a2a-sdk v1), durable task dedupe
  policy.py               deterministic next-step policy (shared with the baseline)
  llm.py                  budgeted Groq decisions with validation + deterministic fallback
  store.py                SQLite durable memory
  ratelimit.py            fleet-wide 60 req/min/IP MCP limiter (cross-process)
  parse.py                parsers for SpaceMolt text responses
  profile.py              public Service Record reader + score preview
  baseline.py             single-agent deterministic baseline
  report.py, show_log.py  reporting / log viewer
  runtime_guard.py        automatic assessed-session ledger
examples/, scripts/       instructor starter kit (unchanged APIs; budget/evidence/runtime reused)
docs/                     objective, architecture, report, demo script
logs/                     events.jsonl, *.sqlite3 (git-ignored; sanitized copies go in the submission)
```

## 8. Rules we enforce in code

No combat, no buying, no gifts or transfers between pilots, no fake trades (see the allowlist in
`daedalus/game.py`). A failed server response is never turned into success: a sale counts only if
the server confirms it *and* the cargo actually went down. Every LLM call is reserved in, and
completed in, `scripts/budget.py`.

*Coding assistant disclosure:* parts of this code and documentation were written with an AI coding
assistant (Claude Code). Both group members reviewed it and can explain every module.
