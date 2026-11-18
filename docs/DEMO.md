# TA demonstration script

This follows section 8 of the assignment PDF. Allow about 15 minutes. Open four Anaconda Prompt
windows in the repo folder with `.venv` activated, and set `GROQ_API_KEY` in the coordinator's window
(or rely on `.env`).

## 0. Before the TA arrives
```cmd
python -m scripts.verify_local
python -m daedalus.offline_test
python -m scripts.runtime status        :: assessed minutes left
python -m scripts.budget                :: LLM requests/tokens left
python -m daedalus.profile              :: live public counters + mark preview
```

## 1. Public profiles (TA step 1)
Open https://spacemolt.com/player/AI-26-Daedalus-A and https://spacemolt.com/player/AI-26-Daedalus-B.
Point out: `nebula` empire, the six counters, and the sale under *Trades Completed* or *Exchange
Items Sold*. `python -m daedalus.profile` prints the same numbers summed with the band preview.

## 2. Start the MAS (TA step 2)
```cmd
:: window 1
python -m daedalus.agents.miner --port 9101
:: window 2
python -m daedalus.agents.trader --port 9102
:: window 3
python -m daedalus.agents.coordinator --max-minutes 15
:: window 4
python -m daedalus.show_log --follow --only a2a,mcp.action,decision,recovery,coordinator
```
What to point at in window 4 (each line has timestamp, agent and task id):

| You say | Log line |
|---|---|
| "The coordinator observed the pilot and decided" | `coordinator.decision  {"pilot":..., "next":"mine", "rationale":...}` |
| "This decision came from the LLM" | `decision {"purpose":"mission_selection","source":"llm","rationale":...}` |
| "Delegated over A2A to a separate process" | `a2a.delegate B-0007-mine-...` → `miner a2a.task_received {"a2a_task_id": ...}` |
| "Authenticated MCP state-changing action" | `miner mcp.action {"action":"mine","ok":true,"server_confirmation":"Mined 1 Copper Ore..."}` |
| "Game-confirmed result back to the coordinator" | `coordinator a2a.result {"state":"TASK_STATE_COMPLETED","summary":"mined 6 units..."}` |

Also show the Agent Cards: http://127.0.0.1:9101/.well-known/agent-card.json and
http://127.0.0.1:9102/.well-known/agent-card.json.

MCP schema discovery: `python -m examples.mcp_discover` (or `mcp.initialized` events list the tools).
Every call is validated against `tool.input_schema` in `daedalus/game.py::_validate`.

## 3. Controlled failure (TA step 3)

**a) Kill a worker mid-task.** Close the miner window, or Ctrl+C it, while a `mine` task is running.
- Coordinator: `a2a.task_lost ... "recovery": "re-observe game state and re-plan"`.
- Restart: `python -m daedalus.agents.miner --port 9101`. It logs `recovery.task_interrupted`,
  then the coordinator sends a **new** task built from fresh state. Ore already mined is still in the
  hold, and mission progress stays on the server.

**b) Kill the trader during a sale or turn-in, then restart it.** Any action journaled as
`pending`/`unknown` is reconciled against the server (`recovery.reconciled_action`, with
`"action NOT re-sent"`). To show duplicate prevention directly, re-send a finished task id:
```cmd
python -m daedalus.replay_task <task_id_of_a_done_sell_or_complete_task>
```
The worker answers from the store (`a2a.duplicate_task`, `replayed_from_store: true`) and **no MCP
action is sent**.

**c) Kill the coordinator** (Ctrl+C) and restart it. `recover_inflight()` waits for or abandons its
open tasks (`recovery.await_inflight` / `recovery.task_abandoned`). Memory (`kv memory:<pilot>`)
is restored.

**d) Adjust a constraint live.** For example, create `logs\STOP` to stop gracefully, or restart the
coordinator with `--config my.json` where `"max_mine_cycles_per_task": 4` or `"allow_jumps": true`.
The next decisions use the new limits.

**e) Missing worker.** Stop the trader and leave it down. The coordinator logs `a2a.worker_missing`
and backs off without crashing. Pilots that need the miner keep working.

## 4. Questions to be ready for (TA step 4)

* *Why this belt or mission?* `python -m daedalus.show_log --only decision` prints every LLM and rule
  decision with its rationale. The `decisions` table in `logs/daedalus.sqlite3` has the same data.
* *Where is the idempotency?* `daedalus/game.py::act_once` together with the `actions` table (keys
  `sell:<task>:<item>`, `complete:<mission_id>`), and `skills/trading.py::reconcile_pending`.
* *How are secrets handled?* Keyring for passwords, env for the Groq key, `scrub` + `redact` in logs.
* *How is the LLM budget enforced?* `scripts/budget.reserve()` before each call, `complete()` after it
  (also on failure), a soft cap of 270, and the rolling 2/min window shared across processes.
* *Why no jumps?* One jump adds about 450 AU (measured from the public data feed). Two would cost
  most of the 1,500 AU efficiency band, and each pilot already counts its home system as explored.
* *Live behaviour change.* Edit `daedalus/config.py` (for example the refuel threshold or
  `max_mine_cycles_per_task`) or `policy.next_step`, then restart one agent. State persists.

## 5. After the demo
```cmd
python -m daedalus.report --json logs\run_summary.json
python -m scripts.runtime status
```
