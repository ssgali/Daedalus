"""Game skills: validated, state-checked sequences of MCP calls.

The same skill functions are used by the A2A role agents (miner/trader) and by the single-process
baseline, so the baseline comparison isolates the effect of the multi-agent architecture and the LLM.
Every skill returns a result dict with ``status`` in succeeded|partial|noop|failed|precondition_failed.
"""
