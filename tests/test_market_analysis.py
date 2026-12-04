from trader.market_analysis import candle_features


def test_candle_features_ignore_incomplete_current_bar():
    now = 2_000
    candles = []
    for index in range(16):
        close = 100.0 + index
        if index == 15:
            close = 108.0
            open_price = 115.0
        else:
            open_price = close - 0.5
        candles.append({
            "opened_at": now - 60 * (16 - index),
            "open": open_price,
            "high": max(open_price, close) + 1,
            "low": min(open_price, close) - 1,
            "close": close,
            "volume_usd": 10.0,
        })
    candles.append({
        "opened_at": now, "open": 108, "high": 120, "low": 50,
        "close": 50, "volume_usd": 1000,
    })

    features = candle_features(candles, now=now)

    assert features is not None
    assert features["bars_available"] == 16
    assert features["last_closed_at"] == now
    assert features["return_1m_pct"] < -5
    assert features["candle_age_seconds"] == 0
