"""Central configuration. Non-secret values only.

Secrets never live here:
  * pilot passwords  -> OS keyring (service ``spacemolt-course-test``), read at login time
  * GROQ_API_KEY     -> environment variable (or the git-ignored ``.env`` as a local convenience)
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOGS = ROOT / 'logs'
KEYRING_SERVICE = 'spacemolt-course-test'


def _load_dotenv() -> None:
    """Populate os.environ from ./.env without overriding real environment variables.

    .env is git-ignored. Values are never printed or logged.
    """
    path = ROOT / '.env'
    if not path.exists():
        return
    for line in path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv()


@dataclass
class Settings:
    mcp_url: str = os.environ.get('SPACEMOLT_MCP_URL', 'https://game.spacemolt.com/mcp/v2')
    pilots: list[str] = field(default_factory=lambda: [
        os.environ.get('PILOT_1_USERNAME', 'AI-26-Daedalus-A'),
        os.environ.get('PILOT_2_USERNAME', 'AI-26-Daedalus-B'),
    ])
    llm_model: str = os.environ.get('GROQ_MODEL', 'openai/gpt-oss-20b')
    miner_url: str = os.environ.get('DAEDALUS_MINER_URL', 'http://127.0.0.1:9101')
    trader_url: str = os.environ.get('DAEDALUS_TRADER_URL', 'http://127.0.0.1:9102')
    db_path: Path = LOGS / 'daedalus.sqlite3'

    # --- Safety limits (enforced deterministically, independent of the LLM) ---
    home_station: str = 'grand_exchange_station'
    home_belt: str = 'commerce_fields'
    min_fuel_to_travel: int = 15            # never leave a station/belt below this
    refuel_below_fraction: float = 0.35     # refuel when docked and below this
    max_spend_per_refuel: int = 400         # credits
    group_spend_cap: int = 1200             # stop all spending above this lifetime estimate (target <=1500)
    group_distance_cap_au: float = 1200.0   # refuse jumps above this lifetime distance (target <=1500)
    # One jump adds ~400-500 AU to Distance Traveled (measured from the public data feed), so relocation is
    # opt-in: two jumps would consume most of the 1500 AU efficiency budget.
    allow_jumps: bool = False
    max_mine_cycles_per_task: int = 12      # one A2A task = at most this many mining ticks
    mine_stall_limit: int = 4               # consecutive zero-yield cycles before reporting 'stalled'
    observation_max_age_s: float = 90.0     # coordinator never plans from older observations

    # --- LLM budget soft limits (hard caps live in scripts/budget.py) ---
    llm_soft_request_cap: int = 270         # leave a margin under the 300 hard cap
    llm_max_completion_tokens: int = 700

    # --- Timeouts ---
    mcp_query_timeout_s: float = 45.0
    mcp_action_timeout_s: float = 240.0
    a2a_task_timeout_s: float = 900.0


SETTINGS = Settings()


def load_overrides(path: str | None) -> Settings:
    """Apply a JSON config file (see templates/daedalus.config.example.json)."""
    s = SETTINGS
    if path:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        for key, value in data.items():
            if hasattr(s, key):
                setattr(s, key, Path(value) if key == 'db_path' else value)
    return s
