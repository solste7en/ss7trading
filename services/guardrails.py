"""Advisory portfolio risk and wash-sale guardrails.

These checks never block or rewrite live orders. Callers attach the returned
payload to strategy suggestions and order-preview screens so the user can
decide whether to proceed.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta

from core.config import get_guardrail_config
from services.orders import parse_osi


def _f(value, default=0.0):
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _i(value, default=0):
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _upper(value):
    return (value or "").strip().upper()


def _today(as_of=None):
    if as_of is None:
        return date.today()
    if isinstance(as_of, date):
        return as_of
    return date.fromisoformat(str(as_of)[:10])


def _check(check_id, status, title, message, details=None):
    return {
        "id": check_id,
        "status": status,
        "title": title,
        "message": message,
        "details": details or {},
    }


def _severity(checks):
    ranks = {"ok": 0, "info": 1, "warn": 2, "alert": 3}
    worst = "ok"
    for c in checks:
        if ranks.get(c.get("status"), 0) > ranks.get(worst, 0):
            worst = c["status"]
    return worst


def _payload(checks, config, extra=None):
    warnings = [c for c in checks if c.get("status") in ("warn", "alert")]
    out = {
        "advisory": True,
        "blocking": False,
        "ok": not warnings,
        "severity": _severity(checks),
        "checks": checks,
        "warnings": warnings,
        "config": config,
    }
    if extra:
        out.update(extra)
    return out


def merge_balances(accounts_payload):
    """Pick aggregated balances, falling back to a sum of per-account blocks."""
    if not accounts_payload:
        return {}
    agg = accounts_payload.get("aggregated_balance") or {}
    if agg:
        return dict(agg)
    merged = {}
    for acct in accounts_payload.get("accounts") or []:
        for key, value in (acct.get("current_balances") or {}).items():
            if isinstance(value, (int, float)):
                merged[key] = merged.get(key, 0) + value
    return merged


def _position_underlying(pos):
    asset = pos.get("asset_type")
    if asset == "OPTION":
        under = pos.get("underlying_symbol")
        if under:
            return _upper(under)
        symbol = pos.get("symbol") or ""
        return _upper(symbol.split()[0] if symbol else "")
    return _upper(pos.get("symbol"))


def _option_type(pos):
    raw = _upper(pos.get("put_call") or pos.get("option_type"))
    if raw in ("PUT", "P", "CALL", "C"):
        return "PUT" if raw in ("PUT", "P") else "CALL"
    parsed = parse_osi(pos.get("symbol") or "")
    if parsed:
        return parsed["option_type"]
    return None


def _option_strike(pos):
    if pos.get("option_strike") is not None:
        return _f(pos.get("option_strike"))
    parsed = parse_osi(pos.get("symbol") or "")
    if parsed:
        return parsed["strike"]
    return None


def portfolio_liquidation_value(positions, balances):
    """Prefer account liquidation value; fall back to gross equity notional."""
    liq = _f((balances or {}).get("liquidationValue"), 0.0)
    if liq > 0:
        return liq
    equity = _f((balances or {}).get("equity"), 0.0)
    if equity > 0:
        return equity
    total = 0.0
    for pos in positions or []:
        if pos.get("asset_type") in ("EQUITY", "ETF"):
            total += abs(_f(pos.get("market_value")))
    return total


def ticker_exposure(positions, ticker, last_price=None):
    """Gross underlying exposure: equity MV plus short-put assignment notional."""
    ticker = _upper(ticker)
    total = 0.0
    for pos in positions or []:
        if _position_underlying(pos) != ticker:
            continue
        asset = pos.get("asset_type")
        qty = _f(pos.get("quantity"))
        if asset in ("EQUITY", "ETF"):
            mv = pos.get("market_value")
            if mv is not None:
                total += abs(_f(mv))
            elif last_price:
                total += abs(qty) * _f(last_price)
            continue
        if asset != "OPTION":
            continue
        opt_type = _option_type(pos)
        strike = _option_strike(pos)
        if qty < 0 and opt_type == "PUT" and strike:
            total += abs(qty) * 100.0 * strike
        else:
            total += abs(_f(pos.get("market_value")))
    return total


def _normalize_instruction(raw):
    text = (raw or "").strip()
    key = text.lower().replace(" ", "_")
    mapping = {
        "buy": "BUY",
        "sell": "SELL",
        "sell_short": "SELL_SHORT",
        "buy_to_cover": "BUY_TO_COVER",
        "buy_to_open": "BUY_TO_OPEN",
        "sell_to_open": "SELL_TO_OPEN",
        "buy_to_close": "BUY_TO_CLOSE",
        "sell_to_close": "SELL_TO_CLOSE",
    }
    return mapping.get(key, text.upper().replace(" ", "_"))


def _leg_from_osi(symbol, instruction, quantity, price=None):
    parsed = parse_osi(symbol or "")
    if not parsed:
        return None
    return {
        "type": "option",
        "instruction": _normalize_instruction(instruction),
        "symbol": symbol,
        "underlying": parsed["underlying"].replace("/", ""),
        "option_type": parsed["option_type"],
        "strike": parsed["strike"],
        "expiry": parsed["expiration_date"],
        "quantity": abs(_i(quantity, 0)),
        "price": _f(price, None) if price not in (None, "") else None,
    }


def normalize_order(payload):
    """Flatten trade / option / strategy / ladder payloads into a list of legs."""
    payload = payload or {}
    legs = []

    if payload.get("orders"):
        for order in payload.get("orders") or []:
            legs.extend(normalize_order(order))
        return legs

    if payload.get("legs"):
        for raw in payload.get("legs") or []:
            qty = abs(_i(raw.get("quantity"), 0))
            inst = _normalize_instruction(raw.get("instruction") or raw.get("action"))
            if (raw.get("type") or "").lower() == "equity" or (
                not raw.get("option_type") and not parse_osi(raw.get("symbol") or "")
                and (raw.get("type") or "equity") == "equity"
            ):
                symbol = _upper(raw.get("symbol") or payload.get("symbol") or payload.get("ticker"))
                legs.append({
                    "type": "equity",
                    "instruction": inst,
                    "symbol": symbol,
                    "underlying": symbol,
                    "quantity": qty,
                    "price": _f(raw.get("price") if raw.get("price") is not None else payload.get("price"), None),
                })
                continue
            parsed_leg = _leg_from_osi(raw.get("symbol"), inst, qty, raw.get("price") or payload.get("price"))
            if parsed_leg:
                if raw.get("option_type"):
                    parsed_leg["option_type"] = _upper(raw.get("option_type"))
                if raw.get("strike") is not None:
                    parsed_leg["strike"] = _f(raw.get("strike"))
                if raw.get("underlying"):
                    parsed_leg["underlying"] = _upper(raw.get("underlying"))
                legs.append(parsed_leg)
                continue
            underlying = _upper(
                raw.get("underlying") or payload.get("underlying") or payload.get("ticker") or payload.get("symbol")
            )
            legs.append({
                "type": "option",
                "instruction": inst,
                "symbol": raw.get("symbol") or "",
                "underlying": underlying,
                "option_type": _upper(raw.get("option_type") or payload.get("option_type")),
                "strike": _f(raw.get("strike") if raw.get("strike") is not None else payload.get("strike"), None),
                "expiry": raw.get("expiry") or payload.get("expiry"),
                "quantity": qty,
                "price": _f(raw.get("price") if raw.get("price") is not None else payload.get("price"), None),
            })
        return legs

    trade_type = (payload.get("trade_type") or "").lower()
    rungs = payload.get("rungs") or []

    if trade_type == "option" or payload.get("option_type"):
        qty = abs(_i(payload.get("contracts") or payload.get("quantity"), 0))
        if rungs:
            qty = sum(abs(_i(r.get("quantity") or r.get("qty"), 0)) for r in rungs)
        underlying = _upper(payload.get("underlying") or payload.get("symbol") or payload.get("ticker"))
        price = payload.get("price")
        if rungs and price in (None, ""):
            price = rungs[0].get("price")
        legs.append({
            "type": "option",
            "instruction": _normalize_instruction(payload.get("action")),
            "symbol": payload.get("symbol") or "",
            "underlying": underlying,
            "option_type": _upper(payload.get("option_type")),
            "strike": _f(payload.get("strike"), None),
            "expiry": payload.get("expiry"),
            "quantity": qty,
            "price": _f(price, None) if price not in (None, "") else None,
        })
        return legs

    # Equity single order or ladder
    symbol = _upper(payload.get("symbol") or payload.get("ticker") or payload.get("underlying"))
    action = _normalize_instruction(payload.get("action"))
    if rungs:
        qty = sum(abs(_f(r.get("quantity") or r.get("qty"))) for r in rungs)
        # Share-weighted average price for notional estimates
        notional = 0.0
        for rung in rungs:
            rq = abs(_f(rung.get("quantity") or rung.get("qty")))
            rp = _f(rung.get("price"))
            notional += rq * rp
        price = (notional / qty) if qty else None
    else:
        qty = abs(_f(payload.get("quantity")))
        price = payload.get("price")
        if price in (None, "") and payload.get("stop_price") not in (None, ""):
            price = payload.get("stop_price")
        price = _f(price, None) if price not in (None, "") else None
    if symbol:
        legs.append({
            "type": "equity",
            "instruction": action,
            "symbol": symbol,
            "underlying": symbol,
            "quantity": qty,
            "price": price,
        })
    return legs


def _underlyings_for_legs(legs):
    seen = []
    for leg in legs:
        under = _upper(leg.get("underlying") or leg.get("symbol"))
        if under and under not in seen:
            seen.append(under)
    return seen


def _is_reentry_leg(leg):
    inst = _normalize_instruction(leg.get("instruction"))
    if leg.get("type") == "equity":
        return inst in ("BUY", "BUY_TO_COVER")
    if inst == "BUY_TO_OPEN":
        return True
    return inst == "SELL_TO_OPEN" and _upper(leg.get("option_type")) == "PUT"


def apply_legs_to_positions(positions, legs, last_prices=None):
    """Return a shallow-copied position list with the proposed legs applied."""
    last_prices = last_prices or {}
    projected = [deepcopy(p) for p in (positions or [])]

    def _find_equity(symbol):
        for pos in projected:
            if pos.get("asset_type") in ("EQUITY", "ETF") and _upper(pos.get("symbol")) == symbol:
                return pos
        return None

    def _find_option(symbol, underlying, option_type, strike):
        for pos in projected:
            if pos.get("asset_type") != "OPTION":
                continue
            if symbol and pos.get("symbol") == symbol:
                return pos
            if (
                _position_underlying(pos) == underlying
                and _option_type(pos) == option_type
                and _option_strike(pos) == strike
            ):
                return pos
        return None

    for leg in legs:
        qty = abs(_f(leg.get("quantity")))
        if qty <= 0:
            continue
        inst = _normalize_instruction(leg.get("instruction"))
        under = _upper(leg.get("underlying") or leg.get("symbol"))
        last = _f(last_prices.get(under) or leg.get("price"))

        if leg.get("type") == "equity":
            signed = qty
            if inst in ("SELL", "SELL_SHORT"):
                signed = -qty
            pos = _find_equity(under)
            px = _f(leg.get("price"), last)
            if pos is None:
                projected.append({
                    "symbol": under,
                    "asset_type": "EQUITY",
                    "quantity": signed,
                    "market_value": signed * px if px else 0.0,
                    "avg_price": px,
                })
            else:
                new_qty = _f(pos.get("quantity")) + signed
                pos["quantity"] = new_qty
                if px:
                    pos["market_value"] = new_qty * px
            continue

        contracts = qty
        signed = contracts
        if inst in ("SELL_TO_OPEN", "SELL_TO_CLOSE"):
            signed = -contracts
        if inst in ("BUY_TO_CLOSE",):
            signed = contracts
        if inst == "SELL_TO_CLOSE":
            signed = contracts  # closing a short reduces the short (adds qty toward zero)
            # Represent close as reducing absolute short: find and shrink
            pos = _find_option(leg.get("symbol"), under, _upper(leg.get("option_type")), _f(leg.get("strike"), None))
            if pos is not None:
                cur = _f(pos.get("quantity"))
                if cur < 0:
                    pos["quantity"] = min(0.0, cur + contracts)
                else:
                    pos["quantity"] = max(0.0, cur - contracts)
            continue
        if inst == "BUY_TO_CLOSE":
            pos = _find_option(leg.get("symbol"), under, _upper(leg.get("option_type")), _f(leg.get("strike"), None))
            if pos is not None:
                cur = _f(pos.get("quantity"))
                if cur < 0:
                    pos["quantity"] = min(0.0, cur + contracts)
            continue

        pos = _find_option(leg.get("symbol"), under, _upper(leg.get("option_type")), _f(leg.get("strike"), None))
        strike = _f(leg.get("strike"), None)
        prem = _f(leg.get("price"))
        mv = signed * 100.0 * prem if prem else 0.0
        if pos is None:
            projected.append({
                "symbol": leg.get("symbol") or f"{under} OPT",
                "asset_type": "OPTION",
                "underlying_symbol": under,
                "put_call": _upper(leg.get("option_type")),
                "option_type": _upper(leg.get("option_type")),
                "option_strike": strike,
                "quantity": signed if inst != "SELL_TO_OPEN" else -contracts,
                "market_value": mv,
            })
        else:
            delta = -contracts if inst == "SELL_TO_OPEN" else contracts
            pos["quantity"] = _f(pos.get("quantity")) + delta

    return projected


def _equity_shares(positions, ticker):
    total = 0.0
    for pos in positions or []:
        if pos.get("asset_type") in ("EQUITY", "ETF") and _upper(pos.get("symbol")) == ticker:
            total += _f(pos.get("quantity"))
    return total


def _long_put_contracts(positions, ticker):
    total = 0.0
    for pos in positions or []:
        if pos.get("asset_type") != "OPTION":
            continue
        if _position_underlying(pos) != ticker:
            continue
        if _option_type(pos) == "PUT" and _f(pos.get("quantity")) > 0:
            total += _f(pos.get("quantity"))
    return total


def _short_put_contracts(positions, ticker):
    total = 0.0
    for pos in positions or []:
        if pos.get("asset_type") != "OPTION":
            continue
        if _position_underlying(pos) != ticker:
            continue
        if _option_type(pos) == "PUT" and _f(pos.get("quantity")) < 0:
            total += abs(_f(pos.get("quantity")))
    return total


def _short_call_contracts(positions, ticker):
    total = 0.0
    for pos in positions or []:
        if pos.get("asset_type") != "OPTION":
            continue
        if _position_underlying(pos) != ticker:
            continue
        if _option_type(pos) == "CALL" and _f(pos.get("quantity")) < 0:
            total += abs(_f(pos.get("quantity")))
    return total


def _long_call_contracts(positions, ticker):
    total = 0.0
    for pos in positions or []:
        if pos.get("asset_type") != "OPTION":
            continue
        if _position_underlying(pos) != ticker:
            continue
        if _option_type(pos) == "CALL" and _f(pos.get("quantity")) > 0:
            total += _f(pos.get("quantity"))
    return total


def uncovered_short_puts(positions, ticker):
    """Short puts not covered by long puts or short stock."""
    ticker = _upper(ticker)
    short_puts = _short_put_contracts(positions, ticker)
    long_puts = _long_put_contracts(positions, ticker)
    short_shares = max(0.0, -_equity_shares(positions, ticker))
    covered_by_stock = short_shares // 100
    uncovered = max(0.0, short_puts - long_puts - covered_by_stock)
    # Notional uses the highest short-put strike as a conservative assignment value
    strikes = []
    for pos in positions or []:
        if pos.get("asset_type") != "OPTION":
            continue
        if _position_underlying(pos) != ticker:
            continue
        if _option_type(pos) == "PUT" and _f(pos.get("quantity")) < 0:
            strike = _option_strike(pos)
            if strike:
                strikes.append(strike)
    strike = max(strikes) if strikes else 0.0
    return {
        "contracts": uncovered,
        "strike": strike,
        "notional": uncovered * 100.0 * strike,
        "short_puts": short_puts,
        "long_puts": long_puts,
        "short_shares": short_shares,
    }


def uncovered_short_calls(positions, ticker):
    ticker = _upper(ticker)
    short_calls = _short_call_contracts(positions, ticker)
    long_calls = _long_call_contracts(positions, ticker)
    long_shares = max(0.0, _equity_shares(positions, ticker))
    covered_by_stock = long_shares // 100
    uncovered = max(0.0, short_calls - long_calls - covered_by_stock)
    return {"contracts": uncovered, "short_calls": short_calls}


def estimate_buying_power_need(legs, last_prices=None, positions=None):
    """Conservative buying-power consumption estimate for the proposed legs."""
    last_prices = last_prices or {}
    need = 0.0
    for leg in legs:
        qty = abs(_f(leg.get("quantity")))
        inst = _normalize_instruction(leg.get("instruction"))
        under = _upper(leg.get("underlying") or leg.get("symbol"))
        last = _f(last_prices.get(under) or leg.get("price"))
        px = _f(leg.get("price"), last)

        if leg.get("type") == "equity":
            if inst in ("BUY", "BUY_TO_COVER", "SELL_SHORT"):
                need += qty * (px or last or 0.0)
            continue

        contracts = qty
        strike = _f(leg.get("strike"))
        prem = _f(leg.get("price"))
        if inst == "BUY_TO_OPEN":
            need += contracts * 100.0 * prem
        elif inst == "SELL_TO_OPEN" and _upper(leg.get("option_type")) == "PUT":
            need += contracts * 100.0 * strike
        elif inst == "SELL_TO_OPEN" and _upper(leg.get("option_type")) == "CALL":
            shares = _equity_shares(positions or [], under)
            covered = max(0.0, shares) // 100
            naked = max(0.0, contracts - covered)
            need += naked * 100.0 * (last or strike or 0.0) * 0.20
        elif inst in ("BUY_TO_CLOSE",):
            need += contracts * 100.0 * prem
    return need


def available_buying_power(balances, for_options=False):
    balances = balances or {}
    keys = (
        ("optionBuyingPower", "buyingPower", "availableFunds", "cashAvailableForTrading")
        if for_options
        else ("buyingPower", "cashAvailableForTrading", "availableFunds", "optionBuyingPower")
    )
    for key in keys:
        val = balances.get(key)
        if isinstance(val, (int, float)):
            return float(val), key
    return None, None


def check_concentration(positions, balances, legs, config, last_prices=None):
    last_prices = last_prices or {}
    projected = apply_legs_to_positions(positions, legs, last_prices)
    # Denominator is the *current* book. Using the projected book would treat a
    # first purchase as 100% of a portfolio that does not exist yet.
    liq = portfolio_liquidation_value(positions, balances)
    warn_pct = _f(config.get("concentration_warn_pct"), 25.0)
    alert_pct = _f(config.get("concentration_alert_pct"), 35.0)
    tickers = _underlyings_for_legs(legs) or []
    details = {"liquidation_value": round(liq, 2), "tickers": {}}
    worst = "ok"
    messages = []

    if liq <= 0:
        return _check(
            "concentration",
            "info",
            "Concentration",
            "Portfolio liquidation value is unavailable, so the concentration cap was not scored.",
            details,
        )

    for ticker in tickers:
        before = ticker_exposure(positions, ticker, last_prices.get(ticker))
        after = ticker_exposure(projected, ticker, last_prices.get(ticker))
        pct = (after / liq) * 100.0
        details["tickers"][ticker] = {
            "exposure_before": round(before, 2),
            "exposure_after": round(after, 2),
            "pct_after": round(pct, 2),
            "warn_pct": warn_pct,
            "alert_pct": alert_pct,
        }
        if pct >= alert_pct:
            worst = "alert"
            messages.append(
                f"{ticker} would be {pct:.1f}% of portfolio value "
                f"(alert threshold {alert_pct:.0f}%)."
            )
        elif pct >= warn_pct:
            if worst != "alert":
                worst = "warn"
            messages.append(
                f"{ticker} would be {pct:.1f}% of portfolio value "
                f"(warning threshold {warn_pct:.0f}%)."
            )

    if worst == "ok":
        watched = ", ".join(tickers) if tickers else "this order"
        return _check(
            "concentration",
            "ok",
            "Concentration",
            f"Projected exposure for {watched} stays under the {warn_pct:.0f}% single-ticker cap.",
            details,
        )
    return _check(
        "concentration",
        worst,
        "Concentration",
        " ".join(messages),
        details,
    )


def check_defined_risk_and_margin(positions, balances, legs, config, last_prices=None):
    last_prices = last_prices or {}
    projected = apply_legs_to_positions(positions, legs, last_prices)
    liq = portfolio_liquidation_value(projected, balances)
    notional_pct = _f(config.get("naked_put_notional_pct"), 25.0)
    notional_usd = _f(config.get("naked_put_notional_usd"), 0.0)
    util_warn = _f(config.get("buying_power_util_warn_pct"), 80.0)
    buffer_pct = _f(config.get("margin_buffer_pct"), 15.0)

    tickers = _underlyings_for_legs(legs)
    details = {"tickers": {}, "buying_power": {}}
    worst = "ok"
    messages = []

    cash = _f((balances or {}).get("cashAvailableForTrading") or (balances or {}).get("cashBalance"))

    for ticker in tickers:
        puts = uncovered_short_puts(projected, ticker)
        calls = uncovered_short_calls(projected, ticker)
        details["tickers"][ticker] = {"uncovered_puts": puts, "uncovered_calls": calls}
        notional = puts["notional"]
        cash_secured = cash >= notional > 0
        pct = (notional / liq) * 100.0 if liq > 0 else 0.0
        exceeds_pct = liq > 0 and pct >= notional_pct and puts["contracts"] > 0
        exceeds_usd = notional_usd > 0 and notional >= notional_usd
        naked = puts["contracts"] > 0 and not cash_secured
        # Naked / undefined-risk puts always warn; cash-secured puts warn only
        # when assignment notional exceeds a configured cap.
        if naked or exceeds_pct or exceeds_usd:
            status = "alert" if (naked and (exceeds_pct or exceeds_usd)) else "warn"
            if status == "alert":
                worst = "alert"
            elif worst != "alert":
                worst = "warn"
            label = "naked/uncovered" if naked else "cash-secured"
            cap_bits = []
            if liq > 0:
                cap_bits.append(f"{pct:.1f}% of portfolio vs {notional_pct:.0f}% cap")
            if notional_usd > 0:
                cap_bits.append(f"${notional:,.0f} vs ${notional_usd:,.0f} cap")
            cap_txt = f"; {'; '.join(cap_bits)}" if cap_bits else ""
            messages.append(
                f"{ticker} has {puts['contracts']:.0f} {label} short put contract(s) "
                f"(~${notional:,.0f} assignment notional{cap_txt})."
            )
        if calls["contracts"] > 0:
            if worst != "alert":
                worst = "warn"
            messages.append(
                f"{ticker} has {calls['contracts']:.0f} uncovered short call contract(s) "
                f"with undefined upside risk."
            )

    for_options = any(leg.get("type") == "option" for leg in legs)
    bp, bp_key = available_buying_power(balances, for_options=for_options)
    need = estimate_buying_power_need(legs, last_prices, positions)
    details["buying_power"] = {
        "available": bp,
        "source": bp_key,
        "estimated_need": round(need, 2),
        "util_warn_pct": util_warn,
        "margin_buffer_pct": buffer_pct,
    }
    if bp is None:
        if worst == "ok":
            return _check(
                "margin",
                "info" if not messages else worst,
                "Defined risk & margin",
                (" ".join(messages) + " Buying power is unavailable, so the margin buffer was not scored.").strip(),
                details,
            )
    else:
        remaining = bp - need
        util = (need / bp) * 100.0 if bp > 0 else (100.0 if need > 0 else 0.0)
        details["buying_power"]["remaining"] = round(remaining, 2)
        details["buying_power"]["utilization_pct"] = round(util, 2)
        if need > bp + 1e-6:
            worst = "alert"
            messages.append(
                f"Estimated buying-power use ${need:,.0f} exceeds available "
                f"{bp_key} of ${bp:,.0f}."
            )
        else:
            if util >= util_warn:
                if worst != "alert":
                    worst = "warn"
                messages.append(
                    f"This order would use {util:.0f}% of available {bp_key} "
                    f"(warning at {util_warn:.0f}%)."
                )
            if bp > 0 and remaining < bp * (buffer_pct / 100.0):
                if worst != "alert":
                    worst = "warn"
                messages.append(
                    f"Remaining {bp_key} after this order would be ${remaining:,.0f}, "
                    f"below the {buffer_pct:.0f}% margin buffer."
                )

    if worst == "ok" and not messages:
        return _check(
            "margin",
            "ok",
            "Defined risk & margin",
            "No uncovered short-option or buying-power threshold was exceeded.",
            details,
        )
    return _check(
        "margin",
        worst if worst != "ok" else "warn",
        "Defined risk & margin",
        " ".join(messages) if messages else "Review defined-risk and buying-power usage.",
        details,
    )


def check_wash_sale(legs, recent_events, config, as_of=None):
    lookback = int(config.get("wash_sale_lookback_days") or 30)
    as_of_d = _today(as_of)
    since = as_of_d - timedelta(days=lookback)
    reentry = [leg for leg in legs if _is_reentry_leg(leg)]
    tickers = _underlyings_for_legs(reentry)
    details = {
        "lookback_days": lookback,
        "window_start": since.isoformat(),
        "window_end": as_of_d.isoformat(),
        "matches": [],
    }

    if not reentry:
        return _check(
            "wash_sale",
            "ok",
            "Wash sale",
            "This order does not re-enter a position, so the wash-sale lookback does not apply.",
            details,
        )

    events = recent_events or []
    matches = []
    for event in events:
        closed = event.get("closed_date")
        if not closed:
            continue
        try:
            closed_d = date.fromisoformat(str(closed)[:10])
        except ValueError:
            continue
        if closed_d < since or closed_d > as_of_d:
            continue
        under = _upper(event.get("underlying") or event.get("symbol"))
        if under not in tickers:
            continue
        if event.get("is_loss") is False:
            continue
        matches.append(event)

    details["matches"] = [
        {
            "source": m.get("source"),
            "underlying": m.get("underlying"),
            "closed_date": m.get("closed_date"),
            "loss_amt": m.get("loss_amt"),
            "estimated": bool(m.get("estimated")),
        }
        for m in matches
    ]

    if not matches:
        watched = ", ".join(tickers)
        return _check(
            "wash_sale",
            "ok",
            "Wash sale",
            f"No loss close on {watched} was found in the prior {lookback} calendar days.",
            details,
        )

    bits = []
    for m in matches[:5]:
        loss = m.get("loss_amt")
        loss_txt = f"${abs(_f(loss)):,.0f} loss" if loss is not None else "loss"
        src = m.get("source") or "history"
        extra = " (estimated from transactions)" if m.get("estimated") else ""
        bits.append(f"{m.get('underlying')} {loss_txt} closed {m.get('closed_date')} via {src}{extra}")
    more = f" (+{len(matches) - 5} more)" if len(matches) > 5 else ""
    return _check(
        "wash_sale",
        "warn",
        "Wash sale",
        (
            f"Potential wash sale: re-entering within {lookback} days of a loss close. "
            + "; ".join(bits)
            + more
            + ". Advisory only — confirm with your tax records."
        ),
        details,
    )


def evaluate_guardrails(
    order,
    positions=None,
    balances=None,
    recent_events=None,
    config=None,
    as_of=None,
    last_prices=None,
):
    """Evaluate all advisory guardrails for a proposed order or suggestion."""
    config = dict(config or get_guardrail_config())
    if not config.get("enabled", True):
        return _payload(
            [_check("disabled", "ok", "Guardrails", "Guardrails are disabled in configuration.", {})],
            config,
        )

    legs = normalize_order(order)
    last_prices = dict(last_prices or {})
    positions = positions or []
    balances = balances or {}

    if recent_events is None:
        recent_events = load_recent_events_for_legs(legs, config, as_of=as_of)

    checks = [
        check_concentration(positions, balances, legs, config, last_prices),
        check_defined_risk_and_margin(positions, balances, legs, config, last_prices),
        check_wash_sale(legs, recent_events, config, as_of=as_of),
    ]
    return _payload(checks, config, extra={"legs": legs, "underlyings": _underlyings_for_legs(legs)})


def load_recent_events_for_legs(legs, config=None, as_of=None):
    """Load wash-sale lookback events for every underlying on *legs*."""
    from core.db import get_wash_sale_lookback_events

    config = config or get_guardrail_config()
    lookback = int(config.get("wash_sale_lookback_days") or 30)
    as_of_d = _today(as_of)
    since = (as_of_d - timedelta(days=lookback)).isoformat()
    until = as_of_d.isoformat()
    events = []
    for ticker in _underlyings_for_legs(legs):
        events.extend(get_wash_sale_lookback_events(ticker, since, until))
    return events


def suggestion_to_order(suggestion, ticker):
    """Convert a strategy-suggestion dict into an order payload for evaluation."""
    suggestion = suggestion or {}
    legs = []
    for raw in suggestion.get("legs") or []:
        leg = dict(raw)
        if not leg.get("underlying"):
            leg["underlying"] = ticker
        legs.append(leg)
    if not legs and suggestion.get("is_close"):
        return {"ticker": ticker, "legs": []}
    return {
        "strategy": suggestion.get("strategy"),
        "legs": legs,
        "price": suggestion.get("price"),
        "ticker": ticker,
    }


def attach_guardrails_to_suggestions(
    suggestions,
    ticker,
    positions,
    balances,
    config=None,
    as_of=None,
    last_price=None,
):
    """Return (ticker_level_payload, suggestions_with_guardrails)."""
    config = dict(config or get_guardrail_config())
    last_prices = {_upper(ticker): last_price} if last_price is not None else {}
    ticker_order = {"trade_type": "equity", "symbol": ticker, "action": "buy", "quantity": 0}
    ticker_events = load_recent_events_for_legs(
        [{"underlying": ticker, "type": "equity", "instruction": "BUY", "quantity": 1}],
        config,
        as_of=as_of,
    )
    ticker_payload = evaluate_guardrails(
        ticker_order,
        positions=positions,
        balances=balances,
        recent_events=ticker_events,
        config=config,
        as_of=as_of,
        last_prices=last_prices,
    )
    # Ticker-level wash-sale uses a synthetic re-entry so the review banner
    # can warn even before a specific suggestion is chosen.
    wash = check_wash_sale(
        [{"type": "equity", "instruction": "BUY", "underlying": ticker, "quantity": 1}],
        ticker_events,
        config,
        as_of=as_of,
    )
    ticker_payload["checks"] = [
        c if c["id"] != "wash_sale" else wash for c in ticker_payload["checks"]
    ]
    ticker_payload["warnings"] = [c for c in ticker_payload["checks"] if c["status"] in ("warn", "alert")]
    ticker_payload["ok"] = not ticker_payload["warnings"]
    ticker_payload["severity"] = _severity(ticker_payload["checks"])

    annotated = []
    for suggestion in suggestions or []:
        item = dict(suggestion)
        order = suggestion_to_order(suggestion, ticker)
        item["guardrails"] = evaluate_guardrails(
            order,
            positions=positions,
            balances=balances,
            recent_events=ticker_events,
            config=config,
            as_of=as_of,
            last_prices=last_prices,
        )
        annotated.append(item)
    return ticker_payload, annotated
