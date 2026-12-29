"""
Read-only Schwab refresh-token age and expiry health.

schwab-py stores ``creation_timestamp`` in token.json. That value is set at the
original OAuth login and is preserved when the access token is refreshed, so it
is the correct clock for Schwab's ~7-day refresh-token window.

This module never writes the token file and never calls the Schwab API.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core import config

log = logging.getLogger(__name__)

REAUTH_COMMAND = "python3 -m core.auth"

STATUS_OK = "ok"
STATUS_WARNING = "warning"
STATUS_CRITICAL = "critical"
STATUS_EXPIRED = "expired"
STATUS_MISSING = "missing"
STATUS_MALFORMED = "malformed"
STATUS_UNREADABLE = "unreadable"
STATUS_REVOKED = "revoked"

BANNER_STATUSES = frozenset({
    STATUS_WARNING,
    STATUS_CRITICAL,
    STATUS_EXPIRED,
    STATUS_MISSING,
    STATUS_MALFORMED,
    STATUS_UNREADABLE,
    STATUS_REVOKED,
})

# Unix timestamps above this are treated as milliseconds.
_MS_TIMESTAMP_THRESHOLD = 1e11


def _utc_iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=UTC).isoformat()


def _coerce_timestamp(value: Any) -> float | None:
    """Return a unix-seconds timestamp, or None if the value is unusable."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            ts = float(text)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(ts) or ts <= 0:
        return None
    if ts >= _MS_TIMESTAMP_THRESHOLD:
        ts = ts / 1000.0
    return ts


def format_remaining(seconds: float | None) -> str | None:
    """Human-readable remaining time, e.g. '1 day 6 hours'."""
    if seconds is None:
        return None
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts: list[str] = []
    if days:
        parts.append(f"{days} day" if days == 1 else f"{days} days")
    if hours:
        parts.append(f"{hours} hour" if hours == 1 else f"{hours} hours")
    if not parts:
        if minutes:
            parts.append(f"{minutes} minute" if minutes == 1 else f"{minutes} minutes")
        else:
            parts.append("less than 1 minute")
    return " ".join(parts)


def _normalize_thresholds(
    ttl_days: float,
    warning_hours: float,
    critical_hours: float,
) -> tuple[float, float, float]:
    ttl = ttl_days if ttl_days > 0 else config.DEFAULT_TOKEN_TTL_DAYS
    warning = warning_hours if warning_hours >= 0 else config.DEFAULT_TOKEN_WARNING_HOURS
    critical = critical_hours if critical_hours >= 0 else config.DEFAULT_TOKEN_CRITICAL_HOURS
    if critical > warning:
        critical = warning
    return ttl, warning, critical


def _status_for_remaining(
    remaining_seconds: float,
    warning_hours: float,
    critical_hours: float,
) -> str:
    if remaining_seconds <= 0:
        return STATUS_EXPIRED
    if remaining_seconds <= critical_hours * 3600:
        return STATUS_CRITICAL
    if remaining_seconds <= warning_hours * 3600:
        return STATUS_WARNING
    return STATUS_OK


def _message_for(
    status: str,
    *,
    remaining_human: str | None,
    expires_at: str | None,
    timestamp_source: str | None,
    reason: str | None,
) -> str:
    reauth = f"Re-authenticate by running `{REAUTH_COMMAND}` from the project folder."
    estimate = ""
    if timestamp_source == "file_mtime":
        estimate = " Age is estimated from the token file modification time."

    if status == STATUS_OK:
        if remaining_human and expires_at:
            return f"Schwab refresh token is healthy ({remaining_human} remaining, expires {expires_at}).{estimate}"
        return f"Schwab refresh token is healthy.{estimate}"
    if status == STATUS_WARNING:
        return (
            f"Schwab refresh token expires in {remaining_human} ({expires_at}). "
            f"Syncs and API calls will fail after that. {reauth}{estimate}"
        )
    if status == STATUS_CRITICAL:
        return (
            f"Schwab refresh token expires in {remaining_human} ({expires_at}). "
            f"Re-authenticate now so syncs and automation keep working. {reauth}{estimate}"
        )
    if status == STATUS_EXPIRED:
        when = f" on {expires_at}" if expires_at else ""
        return (
            f"Schwab refresh token expired{when}. "
            f"Syncs and API calls will fail until you log in again. {reauth}{estimate}"
        )
    if status == STATUS_REVOKED:
        return (
            "Schwab token was revoked and can no longer refresh. "
            f"Syncs and API calls will fail until you log in again. {reauth}"
        )
    if status == STATUS_MISSING:
        return (
            "No Schwab token file was found. "
            f"Complete the one-time OAuth login: `{REAUTH_COMMAND}`."
        )
    if status == STATUS_UNREADABLE:
        detail = f" ({reason})" if reason else ""
        return (
            f"Schwab token file could not be read{detail}. "
            f"Check file permissions, then re-authenticate with `{REAUTH_COMMAND}`."
        )
    if status == STATUS_MALFORMED:
        detail = f" ({reason})" if reason else ""
        return (
            f"Schwab token file is malformed{detail}. "
            f"Delete it and re-authenticate with `{REAUTH_COMMAND}`."
        )
    return reauth


def _base_payload(
    *,
    status: str,
    token_path: str,
    ttl_days: float,
    warning_hours: float,
    critical_hours: float,
    created_ts: float | None = None,
    expires_ts: float | None = None,
    remaining_seconds: float | None = None,
    age_seconds: float | None = None,
    timestamp_source: str | None = None,
    revoked: bool = False,
    reason: str | None = None,
) -> dict[str, Any]:
    remaining_human = (
        format_remaining(remaining_seconds)
        if remaining_seconds is not None and remaining_seconds > 0
        else None
    )
    expires_at = _utc_iso(expires_ts)
    payload = {
        "status": status,
        "healthy": status == STATUS_OK,
        "show_banner": status in BANNER_STATUSES,
        "token_path": token_path,
        "created_at": _utc_iso(created_ts),
        "expires_at": expires_at,
        "remaining_seconds": None if remaining_seconds is None else int(remaining_seconds),
        "remaining_hours": None if remaining_seconds is None else round(remaining_seconds / 3600.0, 2),
        "remaining_human": remaining_human,
        "age_seconds": None if age_seconds is None else int(age_seconds),
        "ttl_days": ttl_days,
        "ttl_seconds": int(ttl_days * 86400),
        "warning_hours": warning_hours,
        "critical_hours": critical_hours,
        "timestamp_source": timestamp_source,
        "revoked": revoked,
        "reason": reason,
        "reauth_command": REAUTH_COMMAND,
        "message": _message_for(
            status,
            remaining_human=remaining_human,
            expires_at=expires_at,
            timestamp_source=timestamp_source,
            reason=reason,
        ),
    }
    return payload


def _inspect_token_file(path: Path) -> dict[str, Any]:
    """
    Read token metadata without returning secrets.

    Returns keys: outcome ('ok' | missing | malformed | unreadable),
    created_ts, timestamp_source, revoked, reason.
    """
    if not path.exists():
        return {
            "outcome": STATUS_MISSING,
            "created_ts": None,
            "timestamp_source": None,
            "revoked": False,
            "reason": "token file not found",
        }
    if not path.is_file():
        return {
            "outcome": STATUS_UNREADABLE,
            "created_ts": None,
            "timestamp_source": None,
            "revoked": False,
            "reason": "token path is not a file",
        }

    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        log.warning("Unable to read Schwab token file: %s", exc)
        return {
            "outcome": STATUS_UNREADABLE,
            "created_ts": None,
            "timestamp_source": None,
            "revoked": False,
            "reason": "token file unreadable",
        }

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {
            "outcome": STATUS_MALFORMED,
            "created_ts": None,
            "timestamp_source": None,
            "revoked": False,
            "reason": "token file is not valid JSON",
        }

    if not isinstance(data, dict):
        return {
            "outcome": STATUS_MALFORMED,
            "created_ts": None,
            "timestamp_source": None,
            "revoked": False,
            "reason": "token JSON must be an object",
        }

    revoked_raw = data.get("revoked", False)
    if revoked_raw not in (True, False):
        return {
            "outcome": STATUS_MALFORMED,
            "created_ts": None,
            "timestamp_source": None,
            "revoked": False,
            "reason": "token revoked marker is not true or false",
        }
    revoked = bool(revoked_raw)

    created_ts = _coerce_timestamp(data.get("creation_timestamp"))
    timestamp_source = "creation_timestamp" if created_ts is not None else None

    if created_ts is None:
        try:
            created_ts = float(path.stat().st_mtime)
            timestamp_source = "file_mtime"
        except OSError as exc:
            log.warning("Unable to stat Schwab token file: %s", exc)
            return {
                "outcome": STATUS_MALFORMED,
                "created_ts": None,
                "timestamp_source": None,
                "revoked": revoked,
                "reason": "creation_timestamp missing and file mtime unavailable",
            }

    return {
        "outcome": "ok",
        "created_ts": created_ts,
        "timestamp_source": timestamp_source,
        "revoked": revoked,
        "reason": None,
    }


def get_token_health(
    token_path: str | Path | None = None,
    *,
    now: float | None = None,
    ttl_days: float | None = None,
    warning_hours: float | None = None,
    critical_hours: float | None = None,
) -> dict[str, Any]:
    """
    Return structured refresh-token health for the local token file.

    Read-only: inspects token.json metadata and never contacts Schwab.
    """
    path = Path(token_path) if token_path is not None else Path(config.TOKEN_PATH)
    ttl, warning, critical = _normalize_thresholds(
        config.SCHWAB_TOKEN_TTL_DAYS if ttl_days is None else float(ttl_days),
        config.SCHWAB_TOKEN_WARNING_HOURS if warning_hours is None else float(warning_hours),
        config.SCHWAB_TOKEN_CRITICAL_HOURS if critical_hours is None else float(critical_hours),
    )
    now_ts = datetime.now(tz=UTC).timestamp() if now is None else float(now)
    inspected = _inspect_token_file(path)
    path_str = str(path)

    if inspected["outcome"] != "ok":
        return _base_payload(
            status=inspected["outcome"],
            token_path=path_str,
            ttl_days=ttl,
            warning_hours=warning,
            critical_hours=critical,
            revoked=inspected["revoked"],
            reason=inspected["reason"],
        )

    created_ts = float(inspected["created_ts"])
    ttl_seconds = ttl * 86400.0
    expires_ts = created_ts + ttl_seconds
    remaining = expires_ts - now_ts
    age = now_ts - created_ts

    if inspected["revoked"]:
        status = STATUS_REVOKED
    else:
        status = _status_for_remaining(remaining, warning, critical)

    return _base_payload(
        status=status,
        token_path=path_str,
        ttl_days=ttl,
        warning_hours=warning,
        critical_hours=critical,
        created_ts=created_ts,
        expires_ts=expires_ts,
        remaining_seconds=remaining,
        age_seconds=age,
        timestamp_source=inspected["timestamp_source"],
        revoked=inspected["revoked"],
        reason="token revoked" if inspected["revoked"] else None,
    )
