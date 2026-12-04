from tools.backtest_live_history import entry_features


def test_entry_features_use_only_closed_candles_and_measure_volume_and_bar_shape():
    entry_at = 2_000
    candles = []
    for index in range(20):
        close = 1 + index / 100
        candles.append([
            entry_at - 60 * (20 - index),
            close - 0.002,
            close + 0.005,
            close - 0.005,
            close,
            10 if index < 15 else 20,
        ])
    # Current, unfinished bar must not be used for entry features.
    candles.append([entry_at, 9, 10, 1, 1, 1000])

    features = entry_features({"entry_at": entry_at}, candles)

    assert features is not None
    assert features["return_1m"] > 0
    assert features["return_5m"] > 0
    assert features["return_15m"] > 0
    assert features["volume_5m_ratio"] == 2
    assert 0 <= features["last_close_location"] <= 1
