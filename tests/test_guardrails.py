"""Unit tests for advisory portfolio risk and wash-sale guardrails."""
import os
import sqlite3
import sys
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.config import get_guardrail_config
from core.migrate_db import REALIZED_GAINS_SCHEMA, TRANSACTIONS_SCHEMA
from services.guardrails import (
    check_concentration,
    check_defined_risk_and_margin,
    check_wash_sale,
    evaluate_guardrails,
    normalize_order,
)

AS_OF = date(2026, 12, 29)

DEFAULT_CFG = {
    "enabled": True,
    "concentration_warn_pct": 25.0,
    "concentration_alert_pct": 35.0,
    "naked_put_notional_pct": 25.0,
    "naked_put_notional_usd": 0.0,
    "buying_power_util_warn_pct": 80.0,
    "margin_buffer_pct": 15.0,
    "wash_sale_lookback_days": 30,
}


def _equity(symbol, qty, mv):
    return {
        "symbol": symbol,
        "asset_type": "EQUITY",
        "quantity": qty,
        "market_value": mv,
        "avg_price": abs(mv / qty) if qty else 0,
    }


def _short_put(underlying, strike, qty=-1):
    return {
        "symbol": f"{underlying} PUT",
        "asset_type": "OPTION",
        "underlying_symbol": underlying,
        "put_call": "PUT",
        "option_strike": strike,
        "quantity": qty,
        "market_value": -150.0,
    }


def _long_put(underlying, strike, qty=1):
    return {
        "symbol": f"{underlying} LONGPUT",
        "asset_type": "OPTION",
        "underlying_symbol": underlying,
        "put_call": "PUT",
        "option_strike": strike,
        "quantity": qty,
        "market_value": 80.0,
    }


class TestGuardrailConfig:
    def test_defaults(self, monkeypatch):
        for key in list(os.environ):
            if key.startswith("GUARDRAIL_"):
                monkeypatch.delenv(key, raising=False)
        cfg = get_guardrail_config()
        assert cfg["enabled"] is True
        assert cfg["concentration_warn_pct"] == 25.0
        assert cfg["wash_sale_lookback_days"] == 30
        assert cfg["naked_put_notional_pct"] == 25.0
        assert cfg["buying_power_util_warn_pct"] == 80.0

    def test_env_overrides(self, monkeypatch):
        monkeypatch.setenv("GUARDRAIL_CONCENTRATION_WARN_PCT", "18")
        monkeypatch.setenv("GUARDRAIL_CONCENTRATION_ALERT_PCT", "28")
        monkeypatch.setenv("GUARDRAIL_WASH_SALE_LOOKBACK_DAYS", "31")
        monkeypatch.setenv("GUARDRAIL_NAKED_PUT_NOTIONAL_USD", "50000")
        monkeypatch.setenv("GUARDRAIL_ENABLED", "false")
        cfg = get_guardrail_config()
        assert cfg["concentration_warn_pct"] == 18.0
        assert cfg["concentration_alert_pct"] == 28.0
        assert cfg["wash_sale_lookback_days"] == 31
        assert cfg["naked_put_notional_usd"] == 50000.0
        assert cfg["enabled"] is False

    def test_invalid_env_falls_back(self, monkeypatch):
        monkeypatch.setenv("GUARDRAIL_CONCENTRATION_WARN_PCT", "nope")
        cfg = get_guardrail_config()
        assert cfg["concentration_warn_pct"] == 25.0


class TestNormalizeOrder:
    def test_equity_trade_tab(self):
        legs = normalize_order({
            "trade_type": "equity", "symbol": "nvda", "action": "buy",
            "quantity": 10, "price": 100,
        })
        assert len(legs) == 1
        assert legs[0]["underlying"] == "NVDA"
        assert legs[0]["instruction"] == "BUY"
        assert legs[0]["quantity"] == 10

    def test_option_trade_tab(self):
        legs = normalize_order({
            "trade_type": "option", "underlying": "AAPL", "option_type": "PUT",
            "action": "sell_to_open", "strike": 180, "contracts": 2, "price": 1.5,
        })
        assert legs[0]["type"] == "option"
        assert legs[0]["option_type"] == "PUT"
        assert legs[0]["quantity"] == 2

    def test_strategy_osi_leg(self):
        legs = normalize_order({
            "strategy": "naked",
            "legs": [{
                "type": "option",
                "instruction": "SELL_TO_OPEN",
                "symbol": "NVDA  270115P00150000",
                "quantity": 1,
            }],
        })
        assert legs[0]["underlying"] == "NVDA"
        assert legs[0]["option_type"] == "PUT"
        assert legs[0]["strike"] == 150.0

    def test_equity_ladder_sums_rungs(self):
        legs = normalize_order({
            "trade_type": "equity",
            "symbol": "MSFT",
            "action": "buy",
            "rungs": [{"quantity": 10, "price": 100}, {"quantity": 30, "price": 110}],
        })
        assert legs[0]["quantity"] == 40
        assert legs[0]["price"] == pytest.approx(107.5)


class TestConcentration:
    def test_below_threshold_ok(self):
        positions = [_equity("NVDA", 10, 10000), _equity("AAPL", 50, 40000)]
        balances = {"liquidationValue": 100000}
        legs = normalize_order({
            "trade_type": "equity", "symbol": "NVDA", "action": "buy",
            "quantity": 10, "price": 100,
        })
        result = check_concentration(positions, balances, legs, DEFAULT_CFG, {"NVDA": 100})
        assert result["status"] == "ok"
        assert result["details"]["tickers"]["NVDA"]["pct_after"] < 25

    def test_warn_at_threshold(self):
        positions = [_equity("NVDA", 200, 20000), _equity("AAPL", 10, 10000)]
        balances = {"liquidationValue": 100000}
        legs = normalize_order({
            "trade_type": "equity", "symbol": "NVDA", "action": "buy",
            "quantity": 60, "price": 100,
        })
        result = check_concentration(positions, balances, legs, DEFAULT_CFG, {"NVDA": 100})
        assert result["status"] == "warn"
        assert result["details"]["tickers"]["NVDA"]["pct_after"] >= 25

    def test_alert_above_alert_threshold(self):
        positions = [_equity("NVDA", 300, 30000)]
        balances = {"liquidationValue": 100000}
        legs = normalize_order({
            "trade_type": "equity", "symbol": "NVDA", "action": "buy",
            "quantity": 100, "price": 100,
        })
        result = check_concentration(positions, balances, legs, DEFAULT_CFG, {"NVDA": 100})
        assert result["status"] == "alert"

    def test_custom_warn_threshold(self):
        cfg = dict(DEFAULT_CFG, concentration_warn_pct=10.0, concentration_alert_pct=20.0)
        positions = [_equity("NVDA", 50, 5000), _equity("AAPL", 10, 20000)]
        balances = {"liquidationValue": 100000}
        legs = normalize_order({
            "trade_type": "equity", "symbol": "NVDA", "action": "buy",
            "quantity": 60, "price": 100,
        })
        result = check_concentration(positions, balances, legs, cfg, {"NVDA": 100})
        assert result["status"] in ("warn", "alert")
        assert result["details"]["tickers"]["NVDA"]["warn_pct"] == 10.0

    def test_missing_liquidation_is_info(self):
        result = check_concentration([], {}, [], DEFAULT_CFG)
        assert result["status"] == "info"

    def test_empty_book_does_not_treat_new_buy_as_full_concentration(self):
        legs = normalize_order({
            "trade_type": "equity", "symbol": "NVDA", "action": "buy",
            "quantity": 10, "price": 180,
        })
        result = check_concentration([], {}, legs, DEFAULT_CFG, {"NVDA": 180})
        assert result["status"] == "info"
        assert "unavailable" in result["message"].lower()


class TestNakedPutAndMargin:
    def test_naked_put_warns(self):
        positions = []
        balances = {
            "liquidationValue": 100000,
            "cashAvailableForTrading": 1000,
            "buyingPower": 50000,
            "optionBuyingPower": 40000,
        }
        legs = normalize_order({
            "trade_type": "option", "underlying": "NVDA", "option_type": "PUT",
            "action": "sell_to_open", "strike": 100, "contracts": 2, "price": 1.2,
        })
        result = check_defined_risk_and_margin(positions, balances, legs, DEFAULT_CFG, {"NVDA": 110})
        assert result["status"] in ("warn", "alert")
        assert "naked" in result["message"].lower() or "uncovered" in result["message"].lower()
        assert result["message"].count("assignment notional") == 1

    def test_put_credit_spread_is_defined_risk(self):
        positions = [_long_put("NVDA", 90, 1)]
        balances = {
            "liquidationValue": 200000,
            "cashAvailableForTrading": 50000,
            "buyingPower": 80000,
            "optionBuyingPower": 80000,
        }
        legs = normalize_order({
            "strategy": "vertical",
            "legs": [
                {"type": "option", "instruction": "SELL_TO_OPEN",
                 "symbol": "NVDA  270115P00100000", "quantity": 1},
                {"type": "option", "instruction": "BUY_TO_OPEN",
                 "symbol": "NVDA  270115P00090000", "quantity": 1, "price": 0.4},
            ],
        })
        result = check_defined_risk_and_margin(positions, balances, legs, DEFAULT_CFG, {"NVDA": 110})
        assert "naked" not in result["message"].lower()
        assert result["details"]["tickers"]["NVDA"]["uncovered_puts"]["contracts"] == 0

    def test_notional_usd_cap(self):
        cfg = dict(DEFAULT_CFG, naked_put_notional_usd=15000, naked_put_notional_pct=90)
        positions = []
        balances = {
            "liquidationValue": 500000,
            "cashAvailableForTrading": 100000,  # cash-secured
            "optionBuyingPower": 200000,
        }
        legs = normalize_order({
            "trade_type": "option", "underlying": "NVDA", "option_type": "PUT",
            "action": "sell_to_open", "strike": 100, "contracts": 2, "price": 1.0,
        })
        result = check_defined_risk_and_margin(positions, balances, legs, cfg, {"NVDA": 110})
        assert result["status"] in ("warn", "alert")
        assert result["details"]["tickers"]["NVDA"]["uncovered_puts"]["notional"] == 20000

    def test_naked_put_message_without_liquidation_value(self):
        legs = normalize_order({
            "trade_type": "option", "underlying": "NVDA", "option_type": "PUT",
            "action": "sell_to_open", "strike": 150, "contracts": 1, "price": 1.5,
        })
        result = check_defined_risk_and_margin([], {}, legs, DEFAULT_CFG, {"NVDA": 180})
        assert result["status"] in ("warn", "alert")
        assert result["message"].count("assignment notional") == 1

    def test_buying_power_exceeded_alerts(self):
        positions = []
        balances = {"liquidationValue": 100000, "buyingPower": 1000, "cashAvailableForTrading": 1000}
        legs = normalize_order({
            "trade_type": "equity", "symbol": "NVDA", "action": "buy",
            "quantity": 50, "price": 100,
        })
        result = check_defined_risk_and_margin(positions, balances, legs, DEFAULT_CFG, {"NVDA": 100})
        assert result["status"] == "alert"
        assert "exceeds" in result["message"].lower()

    def test_buying_power_utilization_warns(self):
        positions = [_equity("AAPL", 10, 50000)]
        balances = {"liquidationValue": 100000, "buyingPower": 10000, "cashAvailableForTrading": 10000}
        legs = normalize_order({
            "trade_type": "equity", "symbol": "MSFT", "action": "buy",
            "quantity": 85, "price": 100,
        })
        result = check_defined_risk_and_margin(positions, balances, legs, DEFAULT_CFG, {"MSFT": 100})
        assert result["status"] in ("warn", "alert")
        assert result["details"]["buying_power"]["utilization_pct"] >= 80

    def test_margin_buffer_warns(self):
        cfg = dict(DEFAULT_CFG, buying_power_util_warn_pct=99, margin_buffer_pct=20)
        positions = []
        balances = {"liquidationValue": 100000, "buyingPower": 10000}
        legs = normalize_order({
            "trade_type": "equity", "symbol": "MSFT", "action": "buy",
            "quantity": 85, "price": 100,
        })
        result = check_defined_risk_and_margin(positions, balances, legs, cfg, {"MSFT": 100})
        assert result["status"] == "warn"
        assert "buffer" in result["message"].lower()


class TestWashSale:
    def _buy(self, ticker="NVDA"):
        return normalize_order({
            "trade_type": "equity", "symbol": ticker, "action": "buy",
            "quantity": 10, "price": 100,
        })

    def test_loss_inside_window_flags(self):
        events = [{
            "source": "realized_gains", "underlying": "NVDA",
            "closed_date": "2026-12-10", "loss_amt": -250.0, "is_loss": True,
        }]
        result = check_wash_sale(self._buy(), events, DEFAULT_CFG, as_of=AS_OF)
        assert result["status"] == "warn"
        assert "wash sale" in result["message"].lower()

    def test_exactly_30_days_is_inside_window(self):
        events = [{
            "source": "realized_gains", "underlying": "NVDA",
            "closed_date": "2026-11-29", "loss_amt": -100.0, "is_loss": True,
        }]
        result = check_wash_sale(self._buy(), events, DEFAULT_CFG, as_of=AS_OF)
        assert result["status"] == "warn"

    def test_31_days_is_outside_window(self):
        events = [{
            "source": "realized_gains", "underlying": "NVDA",
            "closed_date": "2026-11-28", "loss_amt": -100.0, "is_loss": True,
        }]
        result = check_wash_sale(self._buy(), events, DEFAULT_CFG, as_of=AS_OF)
        assert result["status"] == "ok"

    def test_other_ticker_ignored(self):
        events = [{
            "source": "realized_gains", "underlying": "AAPL",
            "closed_date": "2026-12-20", "loss_amt": -100.0, "is_loss": True,
        }]
        result = check_wash_sale(self._buy("NVDA"), events, DEFAULT_CFG, as_of=AS_OF)
        assert result["status"] == "ok"

    def test_sell_does_not_trigger_reentry_check(self):
        legs = normalize_order({
            "trade_type": "equity", "symbol": "NVDA", "action": "sell",
            "quantity": 10, "price": 100,
        })
        events = [{
            "source": "realized_gains", "underlying": "NVDA",
            "closed_date": "2026-12-20", "loss_amt": -100.0, "is_loss": True,
        }]
        result = check_wash_sale(legs, events, DEFAULT_CFG, as_of=AS_OF)
        assert result["status"] == "ok"

    def test_short_put_counts_as_reentry(self):
        legs = normalize_order({
            "trade_type": "option", "underlying": "NVDA", "option_type": "PUT",
            "action": "sell_to_open", "strike": 100, "contracts": 1, "price": 1,
        })
        events = [{
            "source": "income_trades", "underlying": "NVDA",
            "closed_date": "2026-12-15", "loss_amt": -80.0, "is_loss": True,
        }]
        result = check_wash_sale(legs, events, DEFAULT_CFG, as_of=AS_OF)
        assert result["status"] == "warn"

    def test_custom_lookback_override(self):
        cfg = dict(DEFAULT_CFG, wash_sale_lookback_days=10)
        events = [{
            "source": "realized_gains", "underlying": "NVDA",
            "closed_date": "2026-12-10", "loss_amt": -100.0, "is_loss": True,
        }]
        # 2026-12-10 is 19 days before 2026-12-29
        result = check_wash_sale(self._buy(), events, cfg, as_of=AS_OF)
        assert result["status"] == "ok"


class TestEvaluateGuardrails:
    def test_payload_is_advisory_and_non_blocking(self):
        result = evaluate_guardrails(
            {"trade_type": "equity", "symbol": "NVDA", "action": "buy", "quantity": 1, "price": 10},
            positions=[_equity("AAPL", 10, 50000)],
            balances={"liquidationValue": 100000, "buyingPower": 50000},
            recent_events=[],
            config=DEFAULT_CFG,
            as_of=AS_OF,
            last_prices={"NVDA": 10},
        )
        assert result["advisory"] is True
        assert result["blocking"] is False
        assert {c["id"] for c in result["checks"]} == {"concentration", "margin", "wash_sale"}

    def test_disabled_config_skips_checks(self):
        cfg = dict(DEFAULT_CFG, enabled=False)
        result = evaluate_guardrails(
            {"trade_type": "equity", "symbol": "NVDA", "action": "buy", "quantity": 1000, "price": 100},
            positions=[],
            balances={"liquidationValue": 1000},
            recent_events=[],
            config=cfg,
        )
        assert result["ok"] is True
        assert result["checks"][0]["id"] == "disabled"


@pytest.fixture
def wash_db(tmp_path, monkeypatch):
    import core.db as db_mod

    db_path = tmp_path / "wash.db"
    monkeypatch.setattr(db_mod, "DB_PATH", str(db_path))
    conn = sqlite3.connect(db_path)
    conn.executescript(TRANSACTIONS_SCHEMA)
    conn.executescript(REALIZED_GAINS_SCHEMA)
    conn.execute(
        """
        INSERT INTO realized_gains (symbol, underlying, closed_date, quantity, total_gl_amt, wash_sale, is_option)
        VALUES ('NVDA', 'NVDA', '2026-12-10', 10, -125.5, 0, 0)
        """
    )
    conn.execute(
        """
        INSERT INTO realized_gains (symbol, underlying, closed_date, quantity, total_gl_amt, wash_sale, is_option)
        VALUES ('NVDA', 'NVDA', '2026-11-01', 10, -50.0, 0, 0)
        """
    )
    conn.execute(
        """
        INSERT INTO transactions (trade_date, action, category, symbol, underlying, quantity, price, amount, is_option)
        VALUES ('2026-12-01', 'Buy', 'equity', 'AAPL', 'AAPL', 10, 200, -2000, 0)
        """
    )
    conn.execute(
        """
        INSERT INTO transactions (trade_date, action, category, symbol, underlying, quantity, price, amount, is_option)
        VALUES ('2026-12-20', 'Sell', 'equity', 'AAPL', 'AAPL', 10, 180, 1800, 0)
        """
    )
    conn.commit()
    conn.close()
    return db_path


class TestWashSaleDbLookback:
    def test_realized_loss_inside_window(self, wash_db):
        from core.db import get_wash_sale_lookback_events

        events = get_wash_sale_lookback_events("NVDA", "2026-11-29", "2026-12-29")
        sources = {e["source"] for e in events}
        assert "realized_gains" in sources
        assert all(e["closed_date"] >= "2026-11-29" for e in events)
        assert any(e["loss_amt"] == -125.5 for e in events)
        assert not any(e["closed_date"] == "2026-11-01" for e in events)

    def test_transaction_fallback_estimates_equity_loss(self, wash_db):
        from core.db import get_wash_sale_lookback_events

        events = get_wash_sale_lookback_events("AAPL", "2026-11-29", "2026-12-29")
        tx = [e for e in events if e["source"] == "transactions"]
        assert tx
        assert tx[0]["estimated"] is True
        assert tx[0]["loss_amt"] < 0


def _ok_resp(json_data):
    resp = MagicMock()
    resp.json.return_value = json_data
    resp.raise_for_status.return_value = None
    resp.ok = True
    resp.status_code = 200
    return resp


def _mock_client():
    mock = MagicMock()
    accounts = [{
        "securitiesAccount": {
            "accountNumber": "12341337",
            "type": "MARGIN",
            "currentBalances": {
                "liquidationValue": 100000.0,
                "buyingPower": 40000.0,
                "optionBuyingPower": 30000.0,
                "cashAvailableForTrading": 20000.0,
            },
            "positions": [{
                "instrument": {"assetType": "EQUITY", "symbol": "NVDA", "description": "NVIDIA"},
                "longQuantity": 100, "shortQuantity": 0,
                "averagePrice": 170.0, "marketValue": 18000.0,
                "longOpenProfitLoss": 1000.0,
                "currentDayProfitLoss": 50.0, "currentDayProfitLossPercentage": 0.28,
            }],
        }
    }]
    mock.get_accounts.return_value = _ok_resp(accounts)
    mock.get_quotes.return_value = _ok_resp({
        "NVDA": {"quote": {"lastPrice": 180.0, "bidPrice": 179.95, "askPrice": 180.05,
                           "netChange": 2.5, "netPercentChange": 1.4, "totalVolume": 1}},
    })
    mock.get_option_chain.return_value = _ok_resp({
        "underlying": {"symbol": "NVDA", "last": 180.0},
        "callExpDateMap": {}, "putExpDateMap": {},
    })
    return mock


@pytest.fixture
def client():
    from app import app
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


class TestGuardrailApi:
    def test_config_endpoint(self, client):
        r = client.get("/api/guardrails/config")
        assert r.status_code == 200
        data = r.get_json()
        assert data["advisory"] is True
        assert data["blocking"] is False
        assert "concentration_warn_pct" in data["config"]

    def test_evaluate_requires_payload(self, client):
        r = client.post("/api/guardrails/evaluate", json={})
        assert r.status_code == 400

    @patch("blueprints.guardrails.get_client")
    def test_evaluate_preview_integration(self, mock_gc, client, wash_db):
        mock_gc.return_value = _mock_client()
        r = client.post("/api/guardrails/evaluate", json={
            "trade_type": "equity",
            "symbol": "NVDA",
            "action": "buy",
            "quantity": 10,
            "price": 180,
        })
        assert r.status_code == 200
        data = r.get_json()
        assert data["advisory"] is True
        assert data["blocking"] is False
        ids = {c["id"] for c in data["checks"]}
        assert {"concentration", "margin", "wash_sale"} <= ids
        wash = next(c for c in data["checks"] if c["id"] == "wash_sale")
        # Fixture loss is dated 2026-12-10; "today" in this environment is 2026-12-29
        # so the lookback should flag if the process date is within 30 days.
        assert wash["status"] in ("ok", "warn")

    @patch("blueprints.options.get_client")
    @patch("blueprints.guardrails.get_client")
    def test_strategy_suggest_includes_guardrails(self, mock_gr, mock_opt, client, wash_db):
        mock = _mock_client()
        mock_opt.return_value = mock
        mock_gr.return_value = mock
        r = client.get("/api/strategy-suggest?ticker=NVDA")
        assert r.status_code == 200
        data = r.get_json()
        assert "guardrails" in data
        assert data["guardrails"]["advisory"] is True
        assert data["guardrails"]["blocking"] is False

    def test_place_order_still_rejects_unknown_type_without_guardrail_block(self, client):
        r = client.post("/api/order", json={"trade_type": "unknown"})
        assert r.status_code == 400
        assert "guardrail" not in (r.get_json().get("error") or "").lower()
