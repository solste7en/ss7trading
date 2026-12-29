"""Advisory guardrail evaluation for order preview and strategy review."""

import logging

import schwab
from flask import Blueprint, jsonify, request

from core.auth import get_client
from core.config import get_guardrail_config
from services.accounts import clean_accounts_balance
from services.guardrails import (
    attach_guardrails_to_suggestions,
    evaluate_guardrails,
    merge_balances,
)
from services.positions import clean_positions
from services.quotes import clean_quotes

log = logging.getLogger(__name__)
bp = Blueprint("guardrails", __name__)


def _load_live_snapshot(tickers=None):
    """Fetch positions, balances, and optional last prices. Never raises to callers."""
    snapshot = {
        "positions": [],
        "balances": {},
        "last_prices": {},
        "errors": [],
    }
    try:
        client = get_client()
    except Exception as e:
        snapshot["errors"].append(str(e))
        return snapshot

    try:
        resp = client.get_accounts(fields=[schwab.client.Client.Account.Fields.POSITIONS])
        resp.raise_for_status()
        snapshot["positions"] = clean_positions(resp.json() or [])
    except Exception as e:
        log.exception("Guardrail positions fetch failed")
        snapshot["errors"].append(f"positions: {e}")

    try:
        resp = client.get_accounts()
        resp.raise_for_status()
        raw = resp.json() or []
        cleaned = clean_accounts_balance(raw if isinstance(raw, list) else [raw])
        snapshot["balances"] = merge_balances(cleaned)
    except Exception as e:
        log.exception("Guardrail balances fetch failed")
        snapshot["errors"].append(f"balances: {e}")

    symbols = [s for s in (tickers or []) if s]
    if symbols:
        try:
            resp = client.get_quotes(symbols)
            resp.raise_for_status()
            for quote in clean_quotes(resp.json() or {}):
                if quote.get("symbol") and quote.get("last") is not None:
                    snapshot["last_prices"][quote["symbol"]] = quote["last"]
        except Exception as e:
            log.exception("Guardrail quotes fetch failed")
            snapshot["errors"].append(f"quotes: {e}")

    return snapshot


def evaluate_payload(order, snapshot=None):
    """Evaluate *order* against a live or provided snapshot."""
    from services.guardrails import normalize_order

    legs = normalize_order(order)
    tickers = []
    for leg in legs:
        under = (leg.get("underlying") or leg.get("symbol") or "").strip().upper()
        if under and under not in tickers:
            tickers.append(under)

    snapshot = snapshot or _load_live_snapshot(tickers)
    result = evaluate_guardrails(
        order,
        positions=snapshot.get("positions") or [],
        balances=snapshot.get("balances") or {},
        last_prices=snapshot.get("last_prices") or {},
    )
    if snapshot.get("errors"):
        result["data_errors"] = snapshot["errors"]
        result["checks"].append({
            "id": "data",
            "status": "info",
            "title": "Live data",
            "message": "Some live account data could not be loaded; remaining checks used what was available.",
            "details": {"errors": snapshot["errors"]},
        })
        if result["severity"] == "ok":
            result["severity"] = "info"
    return result


@bp.route("/api/guardrails/config")
def api_guardrail_config():
    """Return the current advisory guardrail thresholds."""
    return jsonify({"advisory": True, "blocking": False, "config": get_guardrail_config()})


@bp.route("/api/guardrails/evaluate", methods=["POST"])
def api_guardrail_evaluate():
    """Score a proposed order. Advisory only — never places or blocks an order."""
    try:
        data = request.json or {}
        if not data:
            return jsonify({"error": "order payload is required"}), 400
        result = evaluate_payload(data)
        return jsonify(result)
    except Exception as e:
        log.exception("Guardrail evaluate error")
        # Preview must remain usable even if scoring fails.
        return jsonify({
            "advisory": True,
            "blocking": False,
            "ok": True,
            "severity": "info",
            "checks": [{
                "id": "data",
                "status": "info",
                "title": "Guardrails",
                "message": f"Guardrail scoring was unavailable: {e}",
                "details": {},
            }],
            "warnings": [],
            "config": get_guardrail_config(),
        })


def attach_live_suggestion_guardrails(ticker, positions, quote, suggestions):
    """Best-effort annotation used by /api/strategy-suggest."""
    try:
        snapshot = _load_live_snapshot([ticker])
        # Prefer the positions already loaded by the suggestion route.
        live_positions = positions if positions is not None else snapshot.get("positions")
        last = (quote or {}).get("last")
        ticker_payload, annotated = attach_guardrails_to_suggestions(
            suggestions,
            ticker,
            live_positions or [],
            snapshot.get("balances") or {},
            last_price=last,
        )
        if snapshot.get("errors"):
            ticker_payload["data_errors"] = snapshot["errors"]
        return ticker_payload, annotated
    except Exception:
        log.exception("Strategy suggestion guardrails failed")
        return {
            "advisory": True,
            "blocking": False,
            "ok": True,
            "severity": "info",
            "checks": [],
            "warnings": [],
            "config": get_guardrail_config(),
        }, suggestions
