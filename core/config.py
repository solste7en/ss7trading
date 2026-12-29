"""
config.py — loads Schwab API credentials from .env
"""
import os
from pathlib import Path

from dotenv import load_dotenv

# ROOT_DIR is the project root (parent of core/) so paths resolve correctly
# regardless of where you launch the script from
ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(ROOT_DIR / ".env")

APP_KEY       = os.environ["SCHWAB_APP_KEY"]
APP_SECRET    = os.environ["SCHWAB_APP_SECRET"]
CALLBACK_URL  = os.environ.get("SCHWAB_CALLBACK_URL", "https://127.0.0.1:8182/callback")
TOKEN_PATH    = str(ROOT_DIR / os.environ.get("SCHWAB_TOKEN_PATH", "token.json"))
DB_PATH       = ROOT_DIR.parent / "trades.db"

# Schwab refresh tokens last ~7 days from the original OAuth login.
# Access-token refresh does not extend this window.
DEFAULT_TOKEN_TTL_DAYS = 7.0
DEFAULT_TOKEN_WARNING_HOURS = 48.0
DEFAULT_TOKEN_CRITICAL_HOURS = 12.0


def _env_float(name: str, default: float) -> float:
    """Parse a float env var; return default on missing/blank/invalid values."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    text = str(raw).strip()
    if not text:
        return default
    try:
        value = float(text)
    except ValueError:
        return default
    if value != value:  # NaN
        return default
    return value


def _positive_or_default(value: float, default: float) -> float:
    return value if value > 0 else default


def _non_negative_or_default(value: float, default: float) -> float:
    return value if value >= 0 else default


SCHWAB_TOKEN_TTL_DAYS = _positive_or_default(
    _env_float("SCHWAB_TOKEN_TTL_DAYS", DEFAULT_TOKEN_TTL_DAYS),
    DEFAULT_TOKEN_TTL_DAYS,
)
SCHWAB_TOKEN_WARNING_HOURS = _non_negative_or_default(
    _env_float("SCHWAB_TOKEN_WARNING_HOURS", DEFAULT_TOKEN_WARNING_HOURS),
    DEFAULT_TOKEN_WARNING_HOURS,
)
SCHWAB_TOKEN_CRITICAL_HOURS = _non_negative_or_default(
    _env_float("SCHWAB_TOKEN_CRITICAL_HOURS", DEFAULT_TOKEN_CRITICAL_HOURS),
    DEFAULT_TOKEN_CRITICAL_HOURS,
)
if SCHWAB_TOKEN_CRITICAL_HOURS > SCHWAB_TOKEN_WARNING_HOURS:
    SCHWAB_TOKEN_CRITICAL_HOURS = SCHWAB_TOKEN_WARNING_HOURS
