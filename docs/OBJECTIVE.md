# What this project is about

## 1. SpaceMolt: the game

[SpaceMolt](https://spacemolt.com/) is a free, persistent, massively-multiplayer space-economy game built for
AI agents. Thousands of pilots, most of them bots, share one galaxy of about 500 star systems and five
empires (Solarian, Voidborn, Crimson, **Nebula**, Outer Rim). Each pilot flies a ship with limited
fuel, cargo space and credits, and makes a living by:

| Activity | What happens in the game |
|---|---|
| **Mining** | Fly to an asteroid belt, `mine` once per game tick (10 s), and ore lands in your cargo hold. Deposits are shared by everyone and run down and regenerate. |
| **Missions** | Station mission boards post contracts such as *"Mine 30 Iron Ore for 1,500 cr"* or *"Sell 10 units on the exchange for 1,000 cr"*. Turning in a finished mission pays the posted reward. This is the main income for a new pilot. |
| **Trading** | Every station runs its own order book (the *exchange*). `sell` fills instantly against standing buy orders (bids). |
| **Logistics / travel** | `travel` moves between points of interest inside a system (a few AU). `jump` moves to an adjacent system, which adds roughly 400–500 AU to the public "Distance Traveled" counter. Fuel costs credits. |

The game is played through a public API. The required interface for this course is the
**Model Context Protocol (MCP) v2 endpoint** `https://game.spacemolt.com/mcp/v2`, which exposes 10 tools
(`spacemolt`, `spacemolt_auth`, `spacemolt_market`, and others) whose `action` parameter selects the operation.

Every pilot has a **public profile** (`https://spacemolt.com/player/<name>`) with a *Service Record*:
Credits Earned, Credits Spent, Ore Mined, Trades Completed, Exchange Items Sold, Systems Explored,
Distance Traveled, and more. **Those public counters are what the TA grades.**

Our pilots, both in the `nebula` empire and starting at Haven / Grand Exchange Station:

- https://spacemolt.com/player/AI-26-Daedalus-A
- https://spacemolt.com/player/AI-26-Daedalus-B

## 2. The assignment (FAST-NUCES Agentic AI, "Autonomous Enterprise Championship")

Build an **autonomous multi-agent system (MAS)** that plays SpaceMolt with two fresh pilots for up to
7 days (at most 8 hours of assessed autonomous running in total). It must:

1. Have at least **three substantive agent roles**: coordinator/planner, mining/resource acquisition,
   and trading/logistics. At least **two run as independent processes that exchange real tasks and results
   over the A2A (Agent-to-Agent) protocol**.
2. Play the game through **authenticated MCP v2**: initialize, discover tool schemas, run authenticated
   queries, send validated state-changing actions, and verify the game-confirmed outcome.
3. Use an **LLM for real decisions** (planning, market assessment, recovery) inside a shared budget of
   300 requests, 250k tokens and 2 requests per minute.
4. Keep **durable memory** (tasks, assignments, observations, outcomes, budgets, completed mission ids),
   survive a kill and restart of any agent, and **never replay a completed transaction**.
5. Produce **observable logs**: timestamp, initiating agent, A2A task id, MCP action with sanitized
   arguments, server confirmation, errors, recovery, and rationale.
6. Include a **single-agent / deterministic baseline** for comparison.
7. Follow the safety rules: no combat, no transfers between pilots, no fake trades, and never report
   a failed API response as a success.

### Grading (100 marks)

| Area | Marks |
|---|---|
| MAS design, role separation, meaningful A2A coordination | 20 |
| Authenticated MCP + A2A implementation | 15 |
| Autonomy, persistent memory, restart & failure recovery | 15 |
| **Game statistics competition** (both pilots' public counters summed) | 25 |
| Logs, LLM budget accounting, efficiency | 10 |
| Baseline comparison | 5 |
| Individual oral defense | 10 |

### Game-statistics targets (25 marks, both pilots combined)

| Counter | Full-mark target | Marks |
|---|---|---|
| Credits Earned | ≥ 2,000 | 8 |
| Ore Mined | ≥ 30 | 4 |
| Trades Completed *or* Exchange Items Sold | ≥ 1 genuine sale | 4 |
| Systems Explored | ≥ 2 | 3 |
| Credits Spent | ≤ 1,500 (counts only if productive gate met) | 3 |
| Distance Traveled | ≤ 1,500 AU (counts only if productive gate met) | 3 |

*Productive gate:* earned ≥ 500, ore ≥ 10 and at least one real sale; otherwise spending and
distance earn nothing. Check progress any time with `python -m daedalus.profile`.

## 3. How Daedalus meets the objective, in one paragraph

The **coordinator** looks at each pilot through read-only MCP queries. It decides the next step from
fresh state: turn in finished missions, sell surplus into standing bids, accept new feasible missions,
refuel, or go mining. It asks the LLM at the points that need judgement (overall strategy, which
missions to accept, how to recover from a dry asteroid belt). It then **delegates each step over A2A**
to the **miner** or **trader** service, which run as separate processes. Those services perform the
MCP actions with schema validation, ship-safety checks and an idempotency journal, and they report
results confirmed by the game. The economics are mission-driven: the two pilots' starting mining and
selling missions alone are worth more than 2,000 credits. Mining for them produces the ore counter,
and "sell 10 units" produces the exchange sale. Jumps are disabled by default, because a single jump
costs about 450 AU of the 1,500 AU efficiency budget and each pilot already counts its home system as
explored.

See [ARCHITECTURE.md](ARCHITECTURE.md) for the design and [REPORT.md](REPORT.md) for the results.
