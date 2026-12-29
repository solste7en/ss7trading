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

# ── Portfolio risk / wash-sale guardrails (advisory only) ─────────────────────
# Override any of these in .env without code changes. Values are read on each
# call so tests and a running process can pick up env changes.

_GUARDRAIL_DEFAULTS = {
    "enabled": True,
    "concentration_warn_pct": 25.0,
    "concentration_alert_pct": 35.0,
    "naked_put_notional_pct": 25.0,
    "naked_put_notional_usd": 0.0,  # 0 disables the absolute-dollar cap
    "buying_power_util_warn_pct": 80.0,
    "margin_buffer_pct": 15.0,
    "wash_sale_lookback_days": 30,
}


def _env_bool(name, default):
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return bool(default)
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def _env_float(name, default):
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return float(default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(default)


def _env_int(name, default):
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return int(default)
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return int(default)


def get_guardrail_config():
    """Return the current advisory guardrail thresholds.

    Defaults are conservative starting points for a concentrated options book.
    Tune via environment variables listed in ``.env.example``.
    """
    warn_pct = _env_float(
        "GUARDRAIL_CONCENTRATION_WARN_PCT",
        _GUARDRAIL_DEFAULTS["concentration_warn_pct"],
    )
    alert_pct = _env_float(
        "GUARDRAIL_CONCENTRATION_ALERT_PCT",
        _GUARDRAIL_DEFAULTS["concentration_alert_pct"],
    )
    if alert_pct < warn_pct:
        alert_pct = warn_pct

    lookback = _env_int(
        "GUARDRAIL_WASH_SALE_LOOKBACK_DAYS",
        _GUARDRAIL_DEFAULTS["wash_sale_lookback_days"],
    )
    if lookback < 1:
        lookback = 1

    return {
        "enabled": _env_bool("GUARDRAIL_ENABLED", _GUARDRAIL_DEFAULTS["enabled"]),
        "concentration_warn_pct": warn_pct,
        "concentration_alert_pct": alert_pct,
        "naked_put_notional_pct": _env_float(
            "GUARDRAIL_NAKED_PUT_NOTIONAL_PCT",
            _GUARDRAIL_DEFAULTS["naked_put_notional_pct"],
        ),
        "naked_put_notional_usd": _env_float(
            "GUARDRAIL_NAKED_PUT_NOTIONAL_USD",
            _GUARDRAIL_DEFAULTS["naked_put_notional_usd"],
        ),
        "buying_power_util_warn_pct": _env_float(
            "GUARDRAIL_BUYING_POWER_UTIL_WARN_PCT",
            _GUARDRAIL_DEFAULTS["buying_power_util_warn_pct"],
        ),
        "margin_buffer_pct": _env_float(
            "GUARDRAIL_MARGIN_BUFFER_PCT",
            _GUARDRAIL_DEFAULTS["margin_buffer_pct"],
        ),
        "wash_sale_lookback_days": lookback,
    }
