"""Daedalus: an autonomous multi-agent system that plays SpaceMolt.

Processes (each started separately, talking over A2A):
  daedalus.agents.coordinator  - strategic planner; observes the game (read-only MCP) and delegates tasks
  daedalus.agents.miner        - resource-acquisition agent (A2A server); mines ore through MCP
  daedalus.agents.trader       - trading/logistics agent (A2A server); docks, sells, completes/accepts missions
"""
