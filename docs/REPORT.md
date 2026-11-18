# Daedalus: strategy, results and baseline comparison

*Group pilots:* [AI-26-Daedalus-A](https://spacemolt.com/player/AI-26-Daedalus-A) ·
[AI-26-Daedalus-B](https://spacemolt.com/player/AI-26-Daedalus-B) (empire `nebula`, home Haven / Grand Exchange Station)

> All numbers here come from `python -m daedalus.report`, `python -m daedalus.profile` and
> `logs/events.jsonl`. The submission copies are in `submission/` (`python -m daedalus.export`).

## 1. Strategy

### What we learned about the environment (before choosing a strategy)
| Observation | Source | Consequence |
|---|---|---|
| Both pilots start with 250 cr, a *Prospect* (110 cargo, 130 fuel, `mining_laser_i`), docked at Grand Exchange | authenticated `get_status` / `get_ship` | No upgrades are needed to mine |
| Haven's **Commerce Fields** belt (≈2–3 AU from the station) holds iron, copper, nickel, silicon and trade crystal, but is *99.99 % depleted* by other players. Each `mine` tick yields 1 unit or `depleted` | `get_poi`, `mine` structured `details` | Throughput is about 3–4 units/min/pilot. Iron is about 10 % of yields, copper about 35 % |
| The starting mission board offers mining supply runs (Iron 30 → 1,500 cr, Copper 25 → 1,800 cr, First Cargo: copper 15 → 1,000 cr) and **"Market Participation: Selling – sell 10 units" → 1,000 cr** | `get_missions` | Missions pay **far more than raw ore** (iron bid 4 cr, copper and nickel have no bids) |
| Mission progress counts *mined units* | `get_active_missions` before and after mining | One mining trip advances all of a pilot's ore missions at once |
| One `jump` adds about 400–500 AU to *Distance Traveled* | public data feed: classmates with 1–4 jumps, median 474 AU/jump | Two jumps would take most of the 1,500 AU band. Jumps are disabled by default |
| Each pilot already counts its home system as explored (`get_player` → `explored:1`) | live profile | Combined *Systems Explored* is already 2 without any jump |
| API cap: **60 requests/min per IP** for the whole fleet | HTTP 429 body + `Retry-After` | Cross-process limiter, plus requests saved wherever possible |

### Resulting plan (what the agents actually do)
1. **Mission-driven mining.** The coordinator derives ore targets from the server's live mission
   progress and delegates 12-tick mining tasks to the miner. Both pilots mine in parallel.
2. **Turn in as soon as a mission is complete.** The pilot docks immediately instead of waiting for a
   full hold, so credits arrive early. Every turn-in is idempotent (`complete:<mission_id>`).
3. **One genuine exchange sale per pilot** through the "sell 10 units" mission, which pays 1,000 cr
   on top of the sale. The trader's LLM market assessment decides what to sell, including whether
   to give up reserved (scarce) iron for the 1,000 cr reward.
4. **Refill mission slots** with feasible local missions chosen by the LLM.
5. **No spending except fuel, no jumps.** Credits Spent stays near 0 and Distance near 10 AU, both far
   inside the efficiency bands, as long as the productive gate (earned ≥ 500, ore ≥ 10, ≥ 1 sale) is met.

## 2. Results

<!-- RESULTS:START (filled from the live runs) -->
### Platform counters after the first day (2026-11-18, 73 assessed minutes of 480)

Authoritative values from the live game API (`spacemolt get_player`, read-only, 17:06 UTC):

| Counter | Pilot A | Pilot B | **Combined** | Target | Band |
|---|---|---|---|---|---|
| Credits Earned | 5,514 | 3,701 | **9,215** | ≥ 2,000 | 8/8 |
| Credits Spent | 221 (listing fees) | 12 | **233** | ≤ 1,500 | 3/3 |
| Ore Mined | 196 | 138 | **334** | ≥ 30 | 4/4 |
| Trades Completed | 4 | 3 | **7** | ≥ 1 | 4/4 |
| Systems Explored | 1 | 1 | **2** | ≥ 2 | 3/3 |
| Distance Traveled | 14 AU | 26 AU | **40 AU** | ≤ 1,500 | 3/3 |
| Productive gate (earned ≥ 500, ore ≥ 10, ≥ 1 sale) | | | met | | |
| **Preview** (`scripts.platform_score`) | | | | | **25 / 25** |

The public profile pages lag the live API and round values (for example "3K Credits Earned"). At 17:10
they already showed 4,100 earned, 266 ore, 6 trades, 2 systems and 27 AU, which is also 25/25. The TA
checks the live pages. `python -m daedalus.profile` reads them.

### Missions completed (each server-confirmed, each journaled once)
| Pilot | Mission | Reward | Task |
|---|---|---|---|
| B | First Cargo (15 copper) | 1,000 | B-0014-complete_missions |
| A | Copper Requisition (25 copper) | 1,800 | A-0018-complete_missions |
| A | Market Participation: Selling (10 units) | 1,000 | A-0020-complete_missions |
| A | Iron Supply Run (30 iron) | 1,500 | A-0036-complete_missions |
| A | First Cargo (15 copper, second accept) | 1,000 | A-0036-complete_missions |
| B | Market Participation: Selling | 1,000 | B-0042 (worker killed mid-call, then **reconciled, not re-sent**) |
| B | Iron Supply Run (30 iron) | 1,500 | B-0048-complete_missions |

### System activity (all runs, from `logs/events.jsonl`)
* **83 A2A delegations** from the coordinator to the miner/trader services, and 74 results returned.
  The remainder are tasks lost to deliberate worker kills during recovery testing, re-planned automatically.
* **510 authenticated MCP state-changing actions**: 332 successful `mine` ticks, 122 `mine` ticks
  rejected by the contested belt (`depleted`, counted as stalls), 16 travel, 8 undock, 8 dock, 7 instant
  sales, 9 sell orders, 6 turn-ins, 2 accepts.
* **LLM: 27 requests / 25,990 tokens** in total (9 % / 10 % of the group caps): 10 strategy reviews,
  7 market assessments, 5 listing-price decisions, 3 mission selections, 1 recovery decision. Another
  8 mission-selection points needed no LLM call because no feasible candidate existed (rule, logged).
* **Recovery exercised live:** 3 `a2a.task_lost` (workers killed mid-task), 8 `recovery.task_interrupted`,
  1 `recovery.reconciled_action` (an interrupted mission turn-in was detected as already executed and
  not repeated), 1 `a2a.duplicate_task` (a deliberately replayed sale returned from memory, no second
  sale), 47 fleet rate-limit waits, 2 server 429s (both before the limiter's GET fix), 19 transport
  errors retried.

### LLM decisions that changed outcomes (examples from `decisions` table)
* *Market assessment, A-0019:* composed the 10-unit selling objective from 4 silicon (10 cr) and 6 copper
  (4 cr): "This completes the 10-unit requirement…". That earned the 1,000 cr selling reward.
* *Market assessment, A-0021:* sold 22 copper the moment a bid appeared, because "the fleet already exceeds
  the 2000-credit earning target", which freed cargo for more mining.
* *Listing, A-0033:* with no bids for the hold, listed everything just under the best ask
  (58 trade crystal at 241 cr). Fills by other players are real exchange revenue.
* *Recovery, B (17:03):* the belt had no workable deposits. The LLM chose `wait_and_retry` over spending
  distance on a jump.
* *A counter-example, logged honestly:* B-0015/B-0017. Before we verified that turn-ins don't consume ore,
  the LLM held all cargo. This was fixed by giving it the verified facts and adding a validator guardrail
  (a plan that leaves a reachable selling objective unmet is rejected and the rule runs instead).
<!-- RESULTS:END -->

## 3. Baseline comparison

<!-- BASELINE:START -->
**Setup.** A simultaneous split run on 2026-11-18, 16:24–16:45 UTC (20 minutes, one shared assessed session):

* **MAS** (`daedalus.agents.coordinator --pilots AI-26-Daedalus-A` + miner and trader A2A services + LLM)
  controlled pilot A.
* **Baseline** (`daedalus.baseline --pilot AI-26-Daedalus-B`): one process, no A2A, no LLM, fixed rules
  (highest-reward missions, sell everything that has a bid, list the top item at 90 % of the ask, always
  wait on a stalled belt). It uses the *same* skills and safety code, so the comparison isolates the
  architecture and the decision-making.

Both pilots used the same belt, the same station market and the same time window. Metrics are
computed from `logs/events.jsonl` (server confirmations only).

| Metric (20 min) | MAS: pilot A | Baseline: pilot B |
|---|---|---|
| Ore mined (server-confirmed units) | 47 | 42 |
| Exchange sales: transactions / units / credits | 4 / 33 / 162 cr | 1 / 4 / 40 cr |
| Missions completed / reward credits | 2 / 2,800 cr | 0 / 0 |
| **Credits earned in window** | **2,962 cr** | **40 cr** |
| Game actions sent / rejected by server (mostly `depleted` on the contested belt) | 73 / 13 | 61 / 11 |
| Delegated tasks (MAS) or steps (baseline): succeeded / no-op | 13 / 3 | 9 / 5 |
| Idle cycles (nothing useful to do) | 3 | 5 |
| LLM calls / tokens | 5 / 3,750 | 0 / 0 |

**Interpretation, with honest caveats.**
* *Raw mining throughput is the same* (47 vs 42 units). Both share the miner skill, and the belt
  limits the rate to about 1 unit per tick.
* *The credit gap is mostly not caused by the architecture.* Pilot A entered the window with Copper
  Requisition at 21/25, while B had just accepted a fresh one, so A could turn in 1,800 cr + 1,000 cr
  inside the window. This is one short, confounded sample, not a controlled experiment.
* *Differences that do come from the decision-making:* (1) the LLM market assessment sold 22 copper
  the moment a 4 cr bid appeared, combining a sale with freeing cargo space, and it composed the
  10-unit selling objective from two items. The baseline's rule is to sell only on its scheduled dock,
  so it missed the bid window and ended the run **with a full hold and no legal move** (5 idle cycles).
  (2) The LLM mission selection re-filled slots with overlapping copper missions. (3) The LLM cost was
  5 requests and 3,750 tokens for the whole window, about 1.7 % of the request budget.
* *What the MAS adds beyond score:* crash isolation (killing a worker leaves the coordinator and the
  other pilot running), parallel pilots, durable cross-process task records with dedupe, and an
  explanation (rationale) for every decision. The baseline can provide none of these.
<!-- BASELINE:END -->

## 4. Engineering problems found live, and how the system handles them

| Problem (found in live runs) | Fix |
|---|---|
| `travel` while docked **auto-undocks** and moves the ship. There is no harmless "probe" call for actions | Policy and skills never issue an action without a precondition check, and the coordinator cannot issue actions at all |
| HTTP 429 *"public API requests are capped at 60/min for your IP"* when 3 processes × 2 pilots started | `daedalus/ratelimit.py`: a cross-process SQLite sliding window (50/min) applied as an httpx request hook, plus a fleet-wide pause on `Retry-After`. A 429 means *not executed*, so actions retry safely |
| The MCP client's idle SSE `GET` stream reconnects every second (about 60 requests/min wasted per connection) | `GameClient` refuses standalone GET streams locally (Daedalus is request/response only) |
| A rate-limit wait inside the call timeout made queries time out | The slot is reserved *before* the timeout clock starts |
| Contested belt: frequent `depleted` | Counted as stalls. After 4 consecutive stalls the miner reports `stalled` and the coordinator's LLM recovery decides between waiting and stopping mining |
| Worker killed mid-task (exercised several times) | `a2a.task_lost` leads to re-planning from fresh state. The new worker marks orphaned tasks `interrupted`, and ore already mined stays on the server |
