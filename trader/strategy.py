from __future__ import annotations

import math
import time
from typing import Any


MIN_ENTRY_MOMENTUM_15M_PCT = -10.0
PAPER_DEX_FEE_RATE = 0.003
PAPER_MAX_IMPACT_RATE = 0.05
CONSERVATIVE_MAX_ADVERSE_1M_PCT = -5.0
MAX_CANDLE_FEATURE_AGE_SECONDS = 150
CONSERVATIVE_MAX_5M_MOMENTUM_PCT = 25.0
CONSERVATIVE_MAX_15M_MOMENTUM_PCT = 50.0
STRATEGY_PRESETS: dict[str, dict[str, Any]] = {
    "conservative_momentum": {
        "take_profit_pct": 12.0,
        "stop_loss_pct": 8.0,
        "max_hold_minutes": 30,
        "min_liquidity_usd": 5000.0,
        "min_volume_5m_usd": 1000.0,
        "min_buys_5m": 5,
        "min_buy_sell_ratio": 0.75,
        "min_momentum_15m_pct": 0.0,
        "max_momentum_5m_pct": CONSERVATIVE_MAX_5M_MOMENTUM_PCT,
        "max_momentum_15m_pct": CONSERVATIVE_MAX_15M_MOMENTUM_PCT,
        "require_15m_history": True,
        "max_positions": 3,
        "max_live_positions": 3,
    },
}


def _number(value: Any, fallback: float = 0.0) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else fallback
    except (TypeError, ValueError):
        return fallback


def score_candidate(token: dict[str, Any], config: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    now = now or time.time()
    liquidity = _number(token.get("liquidity_usd"))
    volume = _number(token.get("volume_5m_usd"))
    buys = _number(token.get("buys_5m"))
    sells = _number(token.get("sells_5m"))
    momentum = _number(token.get("change_5m_pct"))
    price = _number(token.get("price_usd"))
    created = _number(token.get("pair_created_at"))
    age = max(0, now - created) if created else 10**9
    reasons: list[str] = []
    if liquidity < float(config["min_liquidity_usd"]):
        reasons.append("liquidity below minimum")
    if volume < float(config["min_volume_5m_usd"]):
        reasons.append("5m volume below minimum")
    if price <= 0:
        reasons.append("price unavailable")
    if age < 10:
        reasons.append("pool is under 10 seconds old")
    if age > 72 * 3600:
        reasons.append("pool is older than 72 hours")
    minimum_buys = int(config.get("min_buys_5m", 3))
    minimum_buy_sell_ratio = float(config.get("min_buy_sell_ratio", 0.45))
    if buys < minimum_buys or buys <= sells * minimum_buy_sell_ratio:
        reasons.append("buy flow is too weak")
    if momentum < -12:
        reasons.append("5m move is falling too quickly")
    if momentum > _number(config.get("max_momentum_5m_pct"),
                          CONSERVATIVE_MAX_5M_MOMENTUM_PCT):
        reasons.append("5m move exceeds the Conservative Momentum chase limit")
    fifteen_minute_momentum = token.get("change_15m_pct")
    if fifteen_minute_momentum is None:
        if config.get("require_15m_history", False):
            reasons.append("waiting for 15m trend confirmation")
    else:
        momentum_15m = _number(fifteen_minute_momentum)
        if momentum_15m < float(config.get("min_momentum_15m_pct", -10.0)):
            reasons.append("15m trend is below the Conservative Momentum requirement")
        if momentum_15m > _number(config.get("max_momentum_15m_pct"),
                                  CONSERVATIVE_MAX_15M_MOMENTUM_PCT):
            reasons.append("15m move exceeds the Conservative Momentum chase limit")
    candle_adjustment = 0
    candle_confirmed = False
    features = token.get("candle_features")
    if not isinstance(features, dict) or _number(features.get("bars_available")) < 16:
        reasons.append("waiting for 15m candle confirmation")
    else:
        candle_age = _number(features.get("candle_age_seconds"), float("inf"))
        last_minute_return = _number(features.get("return_1m_pct"), 0.0)
        short_return = _number(features.get("return_5m_pct"), 0.0)
        trend_confirmed = bool(features.get("trend_aligned"))
        if candle_age > MAX_CANDLE_FEATURE_AGE_SECONDS:
            reasons.append("15m candle confirmation is stale")
        elif last_minute_return <= CONSERVATIVE_MAX_ADVERSE_1M_PCT:
            reasons.append("latest closed 1m candle shows a sharp selloff")
        elif not trend_confirmed or last_minute_return <= 0 or short_return <= 0:
            reasons.append("waiting for aligned 1m/5m/15m candle confirmation")
        else:
            candle_confirmed = True
            candle_adjustment = 6
            if _number(features.get("volume_5m_ratio")) >= 1.25:
                candle_adjustment += 3
    if token.get("freeze_authority"):
        reasons.append("freeze authority is active")

    # The score is intentionally permissive: age, flow and momentum all contribute,
    # while basic liquidity and an active freeze authority remain hard screens.
    age_score = max(0.0, 24.0 - max(0.0, age - 10) / 1800 * 2.0)
    flow_score = min(25.0, max(0.0, buys / max(1.0, sells + 1.0) * 7.0))
    momentum_score = min(25.0, max(0.0, 14.0 + momentum * 1.1))
    depth_score = min(16.0, math.log10(max(1.0, liquidity)) * 3.0)
    volume_score = min(10.0, math.log10(max(1.0, volume)) * 1.4)
    penalty = 8 if token.get("mint_authority") else 0
    score = round(max(0.0, min(100.0, age_score + flow_score + momentum_score + depth_score
                               + volume_score - penalty + candle_adjustment)))
    eligible = not reasons and score >= 30
    return {"score": score, "eligible": eligible, "reasons": reasons or ([] if eligible else ["score below entry threshold"]),
            "age_seconds": int(age), "authority_warning": bool(token.get("mint_authority")),
            "candle_confirmation": candle_confirmed, "candle_score_adjustment": candle_adjustment}


def paper_impact_rate(notional_usd: float, liquidity_usd: float) -> float:
    """Approximate a single equal-reserve constant-product pool's price impact."""
    notional = max(0.0, _number(notional_usd))
    liquidity = _number(liquidity_usd)
    if liquidity <= 0:
        return PAPER_MAX_IMPACT_RATE
    return min(PAPER_MAX_IMPACT_RATE, (2.0 * notional) / liquidity)


def paper_fill_factor(notional_usd: float, liquidity_usd: float) -> float:
    """Estimated fraction of mid-price value received after fee and impact."""
    impact = paper_impact_rate(notional_usd, liquidity_usd)
    return (1.0 - PAPER_DEX_FEE_RATE) * (1.0 - impact)


def paper_entry_basis(mark_price_usd: float, notional_usd: float, liquidity_usd: float) -> float:
    mark = _number(mark_price_usd)
    factor = paper_fill_factor(notional_usd, liquidity_usd)
    if mark <= 0 or factor <= 0:
        return mark
    return mark / factor


def paper_liquidation_value(position: dict[str, Any], current_price_usd: float) -> float:
    """Estimate paper proceeds after the modeled exit fee and pool impact."""
    invested = _number(position.get("invested_usd"))
    entry = _number(position.get("entry_price_usd"))
    mark = _number(current_price_usd)
    if invested <= 0 or entry <= 0 or mark <= 0:
        return 0.0
    gross_value = invested * mark / entry
    return gross_value * paper_fill_factor(gross_value, _number(position.get("liquidity_usd")))


def exit_reason(position: dict[str, Any], config: dict[str, Any], current_price: float, now: float | None = None) -> str | None:
    now = now or time.time()
    entry = float(position.get("entry_price_usd") or 0)
    if entry <= 0 or current_price <= 0:
        return None
    if position.get("mode") == "paper":
        invested = _number(position.get("invested_usd"))
        net_value = paper_liquidation_value(position, current_price)
        change = (net_value / invested - 1) * 100 if invested > 0 else 0.0
    else:
        change = (current_price / entry - 1) * 100
    held_minutes = (now - float(position.get("opened_at", now))) / 60
    if change >= float(config["take_profit_pct"]):
        return "take profit"
    if change <= -float(config["stop_loss_pct"]):
        return "stop loss"
    if held_minutes >= float(config["max_hold_minutes"]):
        return "time exit"
    return None
