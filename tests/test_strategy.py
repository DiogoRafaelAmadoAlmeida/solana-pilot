import time

from trader.store import DEFAULTS
from trader.engine import _effective_entry_price_usd
from trader.strategy import (
    exit_reason,
    paper_entry_basis,
    paper_liquidation_value,
    score_candidate,
)


def candidate(**updates):
    token = {
        "price_usd": 0.001,
        "liquidity_usd": 12_000,
        "volume_5m_usd": 3_000,
        "buys_5m": 20,
        "sells_5m": 10,
        "change_5m_pct": 5,
        "pair_created_at": time.time() - 90,
        "mint_authority": False,
        "freeze_authority": False,
    }
    token.update(updates)
    return token


def test_permissive_recent_pair_scores_as_entry():
    result = score_candidate(candidate(), DEFAULTS)
    assert result["eligible"] is True
    assert result["score"] >= 30


def test_low_liquidity_and_freeze_authority_are_hard_screens():
    low = score_candidate(candidate(liquidity_usd=499), DEFAULTS)
    frozen = score_candidate(candidate(freeze_authority=True), DEFAULTS)
    assert not low["eligible"]
    assert not frozen["eligible"]
    assert "freeze authority is active" in frozen["reasons"]


def test_mature_downtrend_is_filtered_but_missing_history_does_not_block_new_pairs():
    new_pair = score_candidate(candidate(change_5m_pct=35), DEFAULTS)
    at_limit = score_candidate(candidate(change_15m_pct=-10), DEFAULTS)
    falling = score_candidate(candidate(change_15m_pct=-10.01), DEFAULTS)
    assert new_pair["eligible"] is True
    assert at_limit["eligible"] is True
    assert falling["eligible"] is False
    assert "15m trend is below the selected preset" in falling["reasons"]


def test_conservative_mode_skips_a_fresh_sharp_one_minute_selloff():
    config = {
        **DEFAULTS,
        "strategy_preset": "conservative_momentum",
        "min_liquidity_usd": 5_000,
        "min_volume_5m_usd": 1_000,
        "min_buys_5m": 5,
        "min_buy_sell_ratio": 0.75,
        "min_momentum_15m_pct": 0,
        "require_15m_history": True,
    }
    token = candidate(
        liquidity_usd=12_000,
        volume_5m_usd=3_000,
        buys_5m=20,
        sells_5m=10,
        change_15m_pct=2,
        candle_features={"bars_available": 16, "candle_age_seconds": 30, "return_1m_pct": -5.1},
    )

    result = score_candidate(token, config)

    assert result["eligible"] is False
    assert "latest closed 1m candle shows a sharp selloff" in result["reasons"]


def test_conservative_mode_waits_for_fresh_candles_and_fast_mode_is_unchanged():
    config = {
        **DEFAULTS,
        "strategy_preset": "conservative_momentum",
        "min_liquidity_usd": 5_000,
        "min_volume_5m_usd": 1_000,
        "min_buys_5m": 5,
        "min_buy_sell_ratio": 0.75,
        "min_momentum_15m_pct": 0,
        "require_15m_history": True,
    }
    missing = score_candidate(candidate(change_15m_pct=2), config)
    assert missing["eligible"] is False
    assert "waiting for 15m candle confirmation" in missing["reasons"]
    stale = candidate(
        change_15m_pct=2,
        candle_features={"bars_available": 16, "candle_age_seconds": 151, "return_1m_pct": -20},
    )
    stale_result = score_candidate(stale, config)
    assert stale_result["eligible"] is False
    assert "15m candle confirmation is stale" in stale_result["reasons"]
    assert score_candidate(candidate(change_15m_pct=2), DEFAULTS)["eligible"] is True


def test_conservative_rank_prefers_aligned_trend_with_rising_volume():
    config = {
        **DEFAULTS,
        "strategy_preset": "conservative_momentum",
        "min_liquidity_usd": 5_000,
        "min_volume_5m_usd": 1_000,
        "min_buys_5m": 5,
        "min_buy_sell_ratio": 0.75,
        "min_momentum_15m_pct": 0,
        "require_15m_history": True,
    }
    aligned = candidate(
        change_15m_pct=2,
        candle_features={
            "bars_available": 16, "candle_age_seconds": 30,
            "return_1m_pct": 1, "return_5m_pct": 2, "return_15m_pct": 3,
            "volume_5m_ratio": 1.5, "trend_aligned": True,
        },
    )
    unconfirmed = candidate(
        change_15m_pct=2,
        candle_features={
            "bars_available": 16, "candle_age_seconds": 30,
            "return_1m_pct": 1, "return_5m_pct": -0.5, "return_15m_pct": 3,
            "volume_5m_ratio": 0.8, "trend_aligned": False,
        },
    )

    strong_signal = score_candidate(aligned, config)
    weak_signal = score_candidate(unconfirmed, config)

    assert strong_signal["eligible"] is True
    assert weak_signal["eligible"] is True
    assert strong_signal["candle_confirmation"] is True
    assert strong_signal["score"] > weak_signal["score"]


def test_exit_rules_use_take_profit_stop_loss_and_time():
    position = {"entry_price_usd": 1.0, "opened_at": 1_000}
    assert exit_reason(position, DEFAULTS, 1.09, now=1_010) == "take profit"
    assert exit_reason(position, DEFAULTS, 0.87, now=1_010) == "stop loss"
    assert exit_reason(position, DEFAULTS, 1.01, now=1_000 + 8 * 60) == "time exit"


def test_paper_mark_and_exit_include_buy_and_sell_cost_estimates():
    basis = paper_entry_basis(1.0, 3.0, 1_500.0)
    position = {
        "mode": "paper",
        "entry_price_usd": basis,
        "invested_usd": 3.0,
        "liquidity_usd": 1_500.0,
        "opened_at": 1_000,
    }

    unchanged_mark_value = paper_liquidation_value(position, 1.0)
    assert basis > 1.0
    assert unchanged_mark_value < 3.0
    assert exit_reason(position, DEFAULTS, basis * 1.08, now=1_010) is None
    assert exit_reason(position, DEFAULTS, basis * 1.10, now=1_010) == "take profit"


def test_live_fill_cost_basis_uses_confirmed_atomic_output_and_decimals():
    assert _effective_entry_price_usd(3.0, 1_000_000, 6) == 3.0
    assert _effective_entry_price_usd(3.0, 0, 6) is None
    assert _effective_entry_price_usd(3.0, 1_000_000, None) is None
