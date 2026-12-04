from __future__ import annotations

import math
import time
from typing import Any


def candle_features(candles: list[dict[str, Any]], now: float | None = None) -> dict[str, float | int | bool] | None:
    """Compute causal one-minute features using only bars closed by ``now``."""
    now = time.time() if now is None else float(now)
    rows: list[dict[str, float]] = []
    for candle in candles:
        try:
            opened_at = int(candle["opened_at"])
            open_price = float(candle["open"])
            high = float(candle["high"])
            low = float(candle["low"])
            close = float(candle["close"])
            volume = max(0.0, float(candle.get("volume_usd", 0)))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if (not all(math.isfinite(value) for value in (open_price, high, low, close, volume))
                or min(open_price, high, low, close) <= 0
                or high < max(open_price, close) or low > min(open_price, close)):
            continue
        if opened_at + 60 <= now:
            rows.append({"opened_at": opened_at, "open": open_price, "high": high,
                         "low": low, "close": close, "volume_usd": volume})
    rows.sort(key=lambda row: row["opened_at"])
    if len(rows) < 16:
        return None
    recent_window = rows[-16:]
    if any(
        recent_window[index]["opened_at"] - recent_window[index - 1]["opened_at"] > 120
        for index in range(1, len(recent_window))
    ):
        return None

    latest = rows[-1]
    previous = rows[-2]
    range_size = max(latest["high"] - latest["low"], 1e-15)
    atr_values: list[float] = []
    for index in range(len(rows) - 5, len(rows)):
        candle = rows[index]
        previous_close = rows[index - 1]["close"] if index else candle["open"]
        true_range = max(candle["high"] - candle["low"],
                         abs(candle["high"] - previous_close),
                         abs(candle["low"] - previous_close))
        atr_values.append(true_range / previous_close)

    prior_volume = sum(row["volume_usd"] for row in rows[-10:-5])
    recent_volume = sum(row["volume_usd"] for row in rows[-5:])
    close_location = (latest["close"] - latest["low"]) / range_size
    upper_wick = latest["high"] - max(latest["open"], latest["close"])

    return {
        "bars_available": len(rows),
        "last_closed_at": int(latest["opened_at"] + 60),
        "candle_age_seconds": max(0, int(now - (latest["opened_at"] + 60))),
        "return_1m_pct": (latest["close"] / previous["close"] - 1) * 100,
        "return_5m_pct": (latest["close"] / rows[-6]["close"] - 1) * 100,
        "return_15m_pct": (latest["close"] / rows[-16]["close"] - 1) * 100,
        "atr_5m_pct": sum(atr_values) / len(atr_values) * 100,
        "last_close_location_pct": close_location * 100,
        "last_upper_wick_pct": upper_wick / range_size * 100,
        "volume_5m_ratio": recent_volume / prior_volume if prior_volume > 0 else 0.0,
        "trend_aligned": bool(
            latest["close"] > previous["close"]
            and latest["close"] >= rows[-6]["close"]
            and latest["close"] >= rows[-16]["close"]
        ),
    }
