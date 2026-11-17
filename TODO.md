# TODO: SpaceMolt Multi-Agent System Assignment

## Overview
Our two-person group builds a team of cooperating AI agents that play the live online game **SpaceMolt** on their own for a week. Two brand-new pilots (`AI26-Gxx-A`, `AI26-Gxx-B`, `nebula` empire) mine ore, travel between star systems and trade at stations. Our software finds opportunities, decides what to do, acts in the real game, checks the results and adapts when something fails. One script that mines over and over won't get full marks; the agents must hand work to each other.

## Setup
- [ ] Install Python 3.11+, create `.venv`, install `requirements.txt`, run `python -m scripts.verify_local`
- [ ] Get a free LLM API key (e.g. Groq) and keep it private
- [ ] Register 2 **new** pilots `AI26-Gxx-A` and `AI26-Gxx-B` (xx = group number) in `nebula`. Do not re-register if a previous attempt may have worked
- [ ] Run `python -m scripts.preflight` and `python -m examples.mcp_discover` to see the real MCP tools and their inputs
- [ ] Test the A2A demo worker and client
- [ ] Practice on **separate** pilots so practice doesn't inflate the graded profiles

## Build the system
- [ ] **Coordinator/planner agent:** decides the strategy and hands out tasks
- [ ] **Mining agent:** gathers ore and other resources
- [ ] **Trading/logistics agent:** sells goods and moves cargo
- [ ] **A2A protocol:** at least 2 agents run as **separate programs** and send each other real tasks and results (several prompts in one script doesn't count)
- [ ] **MCP v2 with a logged-in pilot** for all gameplay. Show: connecting, discovering the available tools, a query, an action that changes the game, and the game confirming it
- [ ] Check inputs against the tool's published input schema; check ship safety (fuel, cargo, location) before acting
- [ ] **LLM reasoning** for real decisions (planning, judging markets, recovering from errors). Once started, the system plays without anyone approving each step
- [ ] **Memory (SQLite):** tasks, assignments, observations, game results, LLM usage, finished mission IDs
- [ ] **Restart recovery:** after killing and restarting any agent, it carries on correctly without repeating finished actions (e.g. never sells the same cargo twice)
- [ ] Handle timeouts, out-of-date information, bad inputs, expired sessions and an agent that isn't running
- [ ] The coordinator plans from up-to-date game information, not an old plan
- [ ] **Logs (JSONL/SQLite):** timestamp, which agent started the action, task ID, game action with secrets removed, server's answer, errors, how it recovered, short reason for the decision. Never log secrets
- [ ] **Baseline:** a simple single-agent or fixed-rule version to compare against the multi-agent system

## Limits
- [ ] Log every graded run's start and stop with `python -m scripts.runtime start|stop`. **8 hours** of graded autonomous running in total (development time doesn't count)
- [ ] LLM budget shared by both pilots and all agents: **300 requests**, **250k tokens**, at most **2 requests per minute**. Record every call with `scripts/budget.py`
- [ ] No fighting, no moving credits between our pilots or to anyone else, no fake trades, no playing by hand and calling it autonomous

## Game stats targets (25 marks, both pilots added together)
| Stat | Target | Marks |
|---|---|---|
| Credits earned | at least 2,000 | 8 |
| Ore mined | at least 30 | 4 |
| Trades | at least 1 real trade or station sale | 4 |
| Systems explored | at least 2 | 3 |
| Credits spent | at most 1,500 | 3 |
| Distance traveled | at most 1,500 AU | 3 |

Spending and distance only score if we also have at least 500 credits earned, at least 10 ore and at least 1 real sale.

- [ ] Check progress with `python -m scripts.platform_score ...` using both pilots' public profile numbers

## Grading (100 marks)
| Area | Marks |
|---|---|
| Multi-agent design, separate roles, A2A coordination | 20 |
| Logged-in MCP and A2A implementation | 15 |
| Autonomy, memory, restart and failure recovery | 15 |
| Game stats competition | 25 |
| Logs, LLM budget tracking, efficiency | 10 |
| Baseline comparison | 5 |
| Individual oral defense | 10 |

## What to submit (one ZIP per group)
- [ ] Full source code that runs, plus `requirements.txt` with exact versions
- [ ] README with the exact Windows commands, an example config and how to set the API key safely
- [ ] Architecture diagram showing the agents, A2A tasks, MCP calls and memory
- [ ] Short report on strategy, real results and the baseline comparison
- [ ] Logs with secrets removed, plus an LLM usage summary
- [ ] Links to both pilot profiles and proof of any station sale

## Demo prep
- [ ] The TA opens both pilot profiles live
- [ ] Start the system and show: the coordinator deciding, the A2A handoff, the MCP action and the change in the game
- [ ] Force a failure (kill and restart an agent, or change a limit). Show that memory survives and nothing is repeated
- [ ] Each of us can explain our own modules, the task flow, security, the trading strategy and why the system chose each action
- [ ] Be ready for the TA to ask for a small change to how the system behaves, live
