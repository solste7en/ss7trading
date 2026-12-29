"""Tests for Schwab refresh-token health parsing, status, and API."""
import json
import os
import stat
import sys
from datetime import UTC, datetime

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import app
from core.token_health import (
    STATUS_CRITICAL,
    STATUS_EXPIRED,
    STATUS_MALFORMED,
    STATUS_MISSING,
    STATUS_OK,
    STATUS_REVOKED,
    STATUS_UNREADABLE,
    STATUS_WARNING,
    format_remaining,
    get_token_health,
)

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC).timestamp()
TTL_DAYS = 7.0
TTL_SECONDS = TTL_DAYS * 86400
WARNING_HOURS = 48.0
CRITICAL_HOURS = 12.0
SECRET_ACCESS = "secret-access-token-value"
SECRET_REFRESH = "secret-refresh-token-value"


def _write_token(path, *, created=None, extra=None, token=True):
    payload = {}
    if created is not None:
        payload["creation_timestamp"] = created
    if token:
        payload["token"] = {
            "access_token": SECRET_ACCESS,
            "refresh_token": SECRET_REFRESH,
            "expires_at": int(NOW + 1800),
            "token_type": "Bearer",
        }
    if extra:
        payload.update(extra)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _health(path, **kwargs):
    defaults = {
        "now": NOW,
        "ttl_days": TTL_DAYS,
        "warning_hours": WARNING_HOURS,
        "critical_hours": CRITICAL_HOURS,
    }
    defaults.update(kwargs)
    return get_token_health(path, **defaults)


@pytest.fixture
def client():
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


class TestFormatRemaining:
    def test_days_and_hours(self):
        assert format_remaining(90000) == "1 day 1 hour"

    def test_minutes_only(self):
        assert format_remaining(120) == "2 minutes"

    def test_less_than_minute(self):
        assert format_remaining(10) == "less than 1 minute"

    def test_none(self):
        assert format_remaining(None) is None


class TestTokenHealthParsing:
    def test_ok_when_fresh(self, tmp_path):
        path = _write_token(tmp_path / "token.json", created=NOW - 2 * 86400)
        result = _health(path)
        assert result["status"] == STATUS_OK
        assert result["healthy"] is True
        assert result["show_banner"] is False
        assert result["timestamp_source"] == "creation_timestamp"
        assert result["remaining_seconds"] == int(5 * 86400)
        assert result["revoked"] is False

    def test_warning_within_48_hours(self, tmp_path):
        path = _write_token(tmp_path / "token.json", created=NOW - (TTL_SECONDS - 36 * 3600))
        result = _health(path)
        assert result["status"] == STATUS_WARNING
        assert result["healthy"] is False
        assert result["show_banner"] is True
        assert result["remaining_hours"] == 36.0

    def test_warning_at_exact_threshold(self, tmp_path):
        path = _write_token(tmp_path / "token.json", created=NOW - (TTL_SECONDS - 48 * 3600))
        result = _health(path)
        assert result["status"] == STATUS_WARNING

    def test_critical_within_12_hours(self, tmp_path):
        path = _write_token(tmp_path / "token.json", created=NOW - (TTL_SECONDS - 6 * 3600))
        result = _health(path)
        assert result["status"] == STATUS_CRITICAL
        assert result["show_banner"] is True
        assert "python3 -m core.auth" in result["message"]

    def test_expired(self, tmp_path):
        path = _write_token(tmp_path / "token.json", created=NOW - TTL_SECONDS - 60)
        result = _health(path)
        assert result["status"] == STATUS_EXPIRED
        assert result["remaining_seconds"] < 0
        assert result["remaining_human"] is None
        assert result["show_banner"] is True

    def test_expired_at_exact_ttl(self, tmp_path):
        path = _write_token(tmp_path / "token.json", created=NOW - TTL_SECONDS)
        result = _health(path)
        assert result["status"] == STATUS_EXPIRED
        assert result["remaining_seconds"] == 0

    def test_missing_file(self, tmp_path):
        result = _health(tmp_path / "no-such-token.json")
        assert result["status"] == STATUS_MISSING
        assert result["healthy"] is False
        assert result["show_banner"] is True
        assert result["created_at"] is None
        assert "python3 -m core.auth" in result["message"]

    def test_malformed_json(self, tmp_path):
        path = tmp_path / "token.json"
        path.write_text("{not-json", encoding="utf-8")
        result = _health(path)
        assert result["status"] == STATUS_MALFORMED
        assert result["reason"] == "token file is not valid JSON"

    def test_json_array_is_malformed(self, tmp_path):
        path = tmp_path / "token.json"
        path.write_text("[]", encoding="utf-8")
        result = _health(path)
        assert result["status"] == STATUS_MALFORMED

    def test_empty_file_is_malformed(self, tmp_path):
        path = tmp_path / "token.json"
        path.write_text("", encoding="utf-8")
        result = _health(path)
        assert result["status"] == STATUS_MALFORMED

    def test_fallback_to_file_mtime(self, tmp_path):
        path = _write_token(tmp_path / "token.json", created=None)
        os.utime(path, (NOW - 3 * 86400, NOW - 3 * 86400))
        result = _health(path)
        assert result["status"] == STATUS_OK
        assert result["timestamp_source"] == "file_mtime"
        assert result["remaining_seconds"] == int(4 * 86400)
        assert "estimated from the token file modification time" in result["message"]

    def test_invalid_creation_timestamp_falls_back_to_mtime(self, tmp_path):
        path = _write_token(tmp_path / "token.json", created="not-a-timestamp")
        os.utime(path, (NOW - 86400, NOW - 86400))
        result = _health(path)
        assert result["timestamp_source"] == "file_mtime"
        assert result["status"] == STATUS_OK

    def test_string_creation_timestamp(self, tmp_path):
        created = NOW - 86400
        path = _write_token(tmp_path / "token.json", created=str(int(created)))
        result = _health(path)
        assert result["timestamp_source"] == "creation_timestamp"
        assert result["status"] == STATUS_OK

    def test_millisecond_creation_timestamp(self, tmp_path):
        created_ms = int((NOW - 86400) * 1000)
        path = _write_token(tmp_path / "token.json", created=created_ms)
        result = _health(path)
        assert result["timestamp_source"] == "creation_timestamp"
        assert result["status"] == STATUS_OK
        assert result["remaining_seconds"] == int(6 * 86400)

    def test_boolean_creation_timestamp_falls_back(self, tmp_path):
        path = _write_token(tmp_path / "token.json", created=True)
        os.utime(path, (NOW - 86400, NOW - 86400))
        result = _health(path)
        assert result["timestamp_source"] == "file_mtime"

    def test_blank_and_non_numeric_timestamps_fall_back(self, tmp_path):
        path = _write_token(tmp_path / "token.json", created="   ")
        os.utime(path, (NOW - 86400, NOW - 86400))
        assert _health(path)["timestamp_source"] == "file_mtime"

        path = _write_token(tmp_path / "token.json", created={"ts": 1})
        os.utime(path, (NOW - 86400, NOW - 86400))
        assert _health(path)["timestamp_source"] == "file_mtime"

        path = _write_token(tmp_path / "token.json", created=-5)
        os.utime(path, (NOW - 86400, NOW - 86400))
        assert _health(path)["timestamp_source"] == "file_mtime"

        path = _write_token(tmp_path / "token.json", created=float("nan"))
        os.utime(path, (NOW - 86400, NOW - 86400))
        assert _health(path)["timestamp_source"] == "file_mtime"

    def test_revoked_token(self, tmp_path):
        path = tmp_path / "token.json"
        path.write_text(
            json.dumps({"creation_timestamp": int(NOW - 86400), "revoked": True}),
            encoding="utf-8",
        )
        result = _health(path)
        assert result["status"] == STATUS_REVOKED
        assert result["revoked"] is True
        assert result["show_banner"] is True

    def test_invalid_revoked_marker(self, tmp_path):
        path = _write_token(tmp_path / "token.json", created=NOW - 86400, extra={"revoked": "yes"})
        result = _health(path)
        assert result["status"] == STATUS_MALFORMED

    def test_directory_path_is_unreadable(self, tmp_path):
        result = _health(tmp_path)
        assert result["status"] == STATUS_UNREADABLE

    def test_unreadable_permissions(self, tmp_path):
        path = _write_token(tmp_path / "token.json", created=NOW - 86400)
        path.chmod(0)
        try:
            if os.access(path, os.R_OK):
                pytest.skip("process can still read chmod 000 files")
            result = _health(path)
            assert result["status"] == STATUS_UNREADABLE
        finally:
            path.chmod(stat.S_IRUSR | stat.S_IWUSR)

    def test_does_not_leak_token_secrets(self, tmp_path):
        path = _write_token(tmp_path / "token.json", created=NOW - 86400)
        result = _health(path)
        dumped = json.dumps(result)
        assert SECRET_ACCESS not in dumped
        assert SECRET_REFRESH not in dumped
        assert "access_token" not in dumped
        assert "refresh_token" not in dumped

    def test_custom_thresholds(self, tmp_path):
        # 20 hours remaining is OK at default 48h warning, but warning if threshold is 24h
        path = _write_token(tmp_path / "token.json", created=NOW - (TTL_SECONDS - 20 * 3600))
        defaultish = _health(path, warning_hours=12, critical_hours=6)
        assert defaultish["status"] == STATUS_OK
        tighter = _health(path, warning_hours=24, critical_hours=6)
        assert tighter["status"] == STATUS_WARNING

    def test_custom_ttl(self, tmp_path):
        path = _write_token(tmp_path / "token.json", created=NOW - 2 * 86400)
        result = _health(path, ttl_days=2)
        assert result["status"] == STATUS_EXPIRED

    def test_critical_clamped_to_warning(self, tmp_path):
        path = _write_token(tmp_path / "token.json", created=NOW - (TTL_SECONDS - 10 * 3600))
        result = _health(path, warning_hours=8, critical_hours=24)
        assert result["critical_hours"] == 8
        # 10h remaining is above the clamped 8h critical/warning band → ok
        assert result["status"] == STATUS_OK

    def test_creation_timestamp_preferred_over_mtime(self, tmp_path):
        # File rewritten "now" (as access-token refresh would), but login was 6 days ago.
        created = NOW - 6 * 86400
        path = _write_token(tmp_path / "token.json", created=created)
        os.utime(path, (NOW, NOW))
        result = _health(path)
        assert result["timestamp_source"] == "creation_timestamp"
        assert result["status"] == STATUS_WARNING
        assert result["remaining_hours"] == 24.0

    def test_response_includes_iso_timestamps(self, tmp_path):
        created = NOW - 86400
        path = _write_token(tmp_path / "token.json", created=created)
        result = _health(path)
        assert result["created_at"].startswith("2026-12-28")
        assert result["expires_at"].startswith("2027-01-04")
        assert result["reauth_command"] == "python3 -m core.auth"

    def test_uses_config_defaults_when_overrides_omitted(self, tmp_path, monkeypatch):
        path = _write_token(tmp_path / "token.json", created=NOW - 86400)
        monkeypatch.setattr("core.token_health.config.SCHWAB_TOKEN_TTL_DAYS", 7.0)
        monkeypatch.setattr("core.token_health.config.SCHWAB_TOKEN_WARNING_HOURS", 48.0)
        monkeypatch.setattr("core.token_health.config.SCHWAB_TOKEN_CRITICAL_HOURS", 12.0)
        result = get_token_health(path, now=NOW)
        assert result["ttl_days"] == 7.0
        assert result["warning_hours"] == 48.0
        assert result["status"] == STATUS_OK

    def test_invalid_ttl_override_falls_back(self, tmp_path):
        path = _write_token(tmp_path / "token.json", created=NOW - 86400)
        result = _health(path, ttl_days=0)
        assert result["ttl_days"] == 7.0
        assert result["status"] == STATUS_OK


class TestConfigEnvParsing:
    def test_env_float_invalid_and_blank(self, monkeypatch):
        import core.config as cfg

        monkeypatch.setenv("SCHWAB_TOKEN_TTL_DAYS", "nope")
        assert cfg._env_float("SCHWAB_TOKEN_TTL_DAYS", 7.0) == 7.0
        monkeypatch.setenv("SCHWAB_TOKEN_TTL_DAYS", "  ")
        assert cfg._env_float("SCHWAB_TOKEN_TTL_DAYS", 7.0) == 7.0
        monkeypatch.setenv("SCHWAB_TOKEN_TTL_DAYS", "nan")
        assert cfg._env_float("SCHWAB_TOKEN_TTL_DAYS", 7.0) == 7.0
        monkeypatch.delenv("SCHWAB_TOKEN_TTL_DAYS", raising=False)
        assert cfg._env_float("SCHWAB_TOKEN_TTL_DAYS", 7.0) == 7.0
        monkeypatch.setenv("SCHWAB_TOKEN_TTL_DAYS", "9.5")
        assert cfg._env_float("SCHWAB_TOKEN_TTL_DAYS", 7.0) == 9.5

    def test_positive_and_non_negative_helpers(self):
        import core.config as cfg

        assert cfg._positive_or_default(0, 7.0) == 7.0
        assert cfg._positive_or_default(3, 7.0) == 3
        assert cfg._non_negative_or_default(-1, 48.0) == 48.0
        assert cfg._non_negative_or_default(0, 48.0) == 0


class TestTokenStatusApi:
    def test_ok_response(self, client, tmp_path, monkeypatch):
        path = _write_token(
            tmp_path / "token.json",
            created=datetime.now(tz=UTC).timestamp() - 86400,
        )
        monkeypatch.setattr("core.token_health.config.TOKEN_PATH", str(path))
        r = client.get("/api/auth/token-status")
        assert r.status_code == 200
        data = r.get_json()
        assert data["status"] == STATUS_OK
        assert data["healthy"] is True
        assert SECRET_ACCESS not in json.dumps(data)

    def test_warning_response(self, client, tmp_path, monkeypatch):
        path = _write_token(
            tmp_path / "token.json",
            created=datetime.now(tz=UTC).timestamp() - (TTL_SECONDS - 30 * 3600),
        )
        monkeypatch.setattr("core.token_health.config.TOKEN_PATH", str(path))
        r = client.get("/api/auth/token-status")
        assert r.status_code == 200
        data = r.get_json()
        assert data["status"] == STATUS_WARNING
        assert data["show_banner"] is True
        assert data["remaining_human"]

    def test_missing_response_is_200(self, client, tmp_path, monkeypatch):
        monkeypatch.setattr("core.token_health.config.TOKEN_PATH", str(tmp_path / "absent.json"))
        r = client.get("/api/auth/token-status")
        assert r.status_code == 200
        data = r.get_json()
        assert data["status"] == STATUS_MISSING
        assert "error" not in data

    def test_malformed_response_is_200(self, client, tmp_path, monkeypatch):
        path = tmp_path / "token.json"
        path.write_text("{bad", encoding="utf-8")
        monkeypatch.setattr("core.token_health.config.TOKEN_PATH", str(path))
        r = client.get("/api/auth/token-status")
        assert r.status_code == 200
        assert r.get_json()["status"] == STATUS_MALFORMED

    def test_live_endpoint_reads_configured_path(self, client, tmp_path, monkeypatch):
        path = _write_token(
            tmp_path / "live-token.json",
            created=datetime.now(tz=UTC).timestamp() - 86400,
        )
        monkeypatch.setattr("core.token_health.config.TOKEN_PATH", str(path))
        r = client.get("/api/auth/token-status")
        assert r.status_code == 200
        data = r.get_json()
        assert data["token_path"] == str(path)
        assert data["timestamp_source"] == "creation_timestamp"
        assert SECRET_REFRESH not in json.dumps(data)

    def test_endpoint_does_not_call_schwab(self, client, tmp_path, monkeypatch):
        path = _write_token(
            tmp_path / "token.json",
            created=datetime.now(tz=UTC).timestamp() - 86400,
        )
        monkeypatch.setattr("core.token_health.config.TOKEN_PATH", str(path))

        def _boom(*_a, **_k):
            raise AssertionError("token status must not call Schwab")

        monkeypatch.setattr("core.auth.get_client", _boom)
        r = client.get("/api/auth/token-status")
        assert r.status_code == 200
        assert r.get_json()["status"] in {
            STATUS_OK, STATUS_WARNING, STATUS_CRITICAL, STATUS_EXPIRED,
        }

    def test_endpoint_error_returns_500(self, client, monkeypatch):
        def _boom():
            raise RuntimeError("boom")

        monkeypatch.setattr("blueprints.auth.get_token_health", _boom)
        r = client.get("/api/auth/token-status")
        assert r.status_code == 500
        assert r.get_json()["error"] == "boom"

    def test_dashboard_includes_banner_slot(self, client):
        r = client.get("/")
        assert r.status_code == 200
        assert b'id="token-health-banner"' in r.data
        assert b"token-health-banner" in r.data
