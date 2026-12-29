"""Unit and end-to-end transition tests for continuous clamped adaptive thresholds.

Verifies smooth scaling across 20x market-cap spreads (micro-cap -> mid-cap) and
all four transition guardrails during a 10x-20x parabolic run:
1. Hard upper caps on exit/on-chain thresholds (never blind top detection) + $50k floor.
2. Median 4H ATR% resistance to single spikes and strict [2.5%, 12.0%] clamping.
3. Multi-wave post-10x cycle milestone generation.
4. Paper-trading single-coin NAV concentration rebalance (>=25% NAV, >=+80% gain).
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from config.settings import Layer1Config, Layer1Thresholds, OnChainConfig
from config.watchlist import CoinConfig
from layer1.adaptive import (
    compute_adaptive_thresholds,
    compute_median_atr_pct,
)
from layer1.cycle_stage import CycleContext, classify_cycle_stage
from layer1.detector import AnomalyDetector
from layer1.launch_scorer import LaunchScorer
from layer1.microstructure import (
    ShortCostBreakoutRule,
    StealthOICompressionRule,
)
from layer1.onchain import DEFAULT_EXCHANGE_ADDRESSES, OnChainAnomalyRule, _is_exchange
from layer1.risk_scorer import RiskScorer
from layer1.rules import OpenInterestSpikeRule, PriceChangeRule, SmartMoneyProxyRule
from layer3.paper_trader import PaperTradingSimulator
from utils.models import MarketSnapshot


def _micro_coin(supply: float = 200_000_000.0) -> CoinConfig:
    return CoinConfig(
        symbol="STAR",
        binance_symbol="STARUSDT",
        custom_metadata={
            "onchain": {
                "chain": "bsc",
                "contract": "0x8fce7206E3043DD360F115AFa956EE31b90B787C",
                "total_supply": supply,
            }
        },
    )


def _snap(
    symbol: str = "STAR",
    *,
    price: float = 0.035,
    oi_usd: float = 1_800_000.0,
    vol_24h: float = 1_500_000.0,
    low_30d: float | None = 0.02,
    high_30d: float | None = None,
    funding_rate: float = 0.0001,
    ls: float | None = 1.0,
    top_ls: float | None = 1.2,
    sm_1h: float | None = 0.0,
    sm_24h: float | None = 0.0,
    liq_long_usd: float = 0.0,
    liq_short_usd: float = 0.0,
    liq_covered: int = 5,
    atr_4h_pct: float | None = None,
    onchain: dict | None = None,
    ts: datetime | None = None,
) -> MarketSnapshot:
    extra: dict = {}
    if atr_4h_pct is not None:
        extra["microstructure"] = {"atr_4h_pct": atr_4h_pct, "regime_4h": "bullish"}
    if onchain is not None:
        extra["onchain_flow"] = onchain
    return MarketSnapshot(
        symbol=symbol,
        binance_symbol=f"{symbol}USDT",
        timestamp=ts or datetime(2026, 12, 27, 4, 0, tzinfo=timezone.utc),
        price=price,
        volume_24h=vol_24h / price if price > 0 else 0.0,
        quote_volume_24h=vol_24h,
        open_interest=oi_usd / price if price > 0 else 0.0,
        open_interest_value=oi_usd,
        interval_volume=60_000.0,
        funding_rate=funding_rate,
        long_short_ratio=ls,
        top_trader_long_short_ratio=top_ls,
        smart_money_net_1h_usd=sm_1h,
        smart_money_net_24h_usd=sm_24h,
        low_30d=low_30d,
        high_30d=high_30d or price * 1.1,
        liq_long_usd=liq_long_usd,
        liq_short_usd=liq_short_usd,
        liq_covered_minutes=liq_covered,
        extra_signals=extra,
    )


class TestAdaptiveScaling(unittest.TestCase):
    def test_microcap_to_midcap_20x_transition_preserves_floor_and_exit_caps(self) -> None:
        """A micro-cap ($7M FDV) pumping 20x to mid-cap ($140M FDV) upgrades smoothly without blinding tops."""
        coin = _micro_coin(supply=200_000_000.0)

        # Stage 1: Micro-cap ($7M FDV, $1.8M OI, calm 4% ATR)
        s_micro = _snap(price=0.035, oi_usd=1_800_000.0, atr_4h_pct=4.0)
        a_micro = compute_adaptive_thresholds(s_micro, coin)
        self.assertAlmostEqual(a_micro.fdv_usd, 7_000_000.0, delta=1.0)
        self.assertEqual(a_micro.onchain_1h_early_usd, 50_000.0)
        self.assertEqual(a_micro.onchain_1h_severe_usd, 75_000.0)
        self.assertEqual(a_micro.onchain_24h_usd, 100_000.0)
        self.assertEqual(a_micro.liq_1pt_usd, 30_000.0)
        self.assertEqual(a_micro.sm_outflow_1h_usd, 40_000.0)
        self.assertEqual(a_micro.min_stealth_oi_usd, 500_000.0)
        self.assertAlmostEqual(a_micro.min_short_notional_usd, 54_000.0, delta=1.0)
        self.assertEqual(a_micro.bar4h_awake_pct, 3.6)

        # Stage 2: Same coin AFTER 20x parabolic surge ($140M FDV, $25M OI, raw 28% ATR!)
        s_mid = _snap(price=0.70, oi_usd=25_000_000.0, atr_4h_pct=28.0)
        a_mid = compute_adaptive_thresholds(s_mid, coin)
        self.assertAlmostEqual(a_mid.fdv_usd, 140_000_000.0, delta=1.0)
        # Hard caps prevent exit thresholds from inflating 20x and blinding top detection!
        self.assertEqual(a_mid.onchain_1h_early_usd, 50_000.0)
        self.assertEqual(a_mid.onchain_1h_severe_usd, 150_000.0)
        self.assertEqual(a_mid.onchain_24h_usd, 150_000.0)
        self.assertEqual(a_mid.liq_1pt_usd, 120_000.0)
        self.assertEqual(a_mid.liq_2pt_usd, 350_000.0)
        self.assertEqual(a_mid.sm_outflow_1h_usd, 200_000.0)
        self.assertEqual(a_mid.min_stealth_oi_usd, 1_500_000.0)
        self.assertEqual(a_mid.min_short_notional_usd, 250_000.0)
        # Parabolic ATR 28% is strictly clamped at 12.0%
        self.assertEqual(a_mid.atr_4h_raw_pct, 28.0)
        self.assertEqual(a_mid.atr_4h_pct, 12.0)
        self.assertEqual(a_mid.bar4h_awake_pct, 9.0)
        self.assertEqual(a_mid.bar15m_move_pct, 5.5)
        self.assertEqual(a_mid.risk_1m_drop_pct, 4.0)

        # Verify RiskScorer still fires severe onchain_cex_inflow on $155k 1h cash-out at $140M FDV
        # when combined with structural breakdown + chip handoff (3/3 dims -> P0, top NOT blinded!)
        s_top_dump = _snap(
            price=0.70,
            oi_usd=25_000_000.0,
            low_30d=0.15,
            atr_4h_pct=28.0,
            onchain={"realized_1h_usd": 155_000.0, "realized_1h_pct": 0.11},
        )
        s_top_dump.extra_signals["microstructure"].update(
            {
                "regime_4h": "bearish",
                "two_4h_below_ema20": True,
                "ls_change_48h_pct": 35.0,
                "tls_change_48h_pct": -5.0,
            }
        )
        risk = RiskScorer().evaluate(s_top_dump, (), Layer1Thresholds(), coin=coin)
        self.assertEqual(risk.tier, "P0")
        self.assertEqual(risk.resonance_dims, 3)
        self.assertIn("onchain_cex_inflow", {f.code for f in risk.factors})

    def test_median_atr_resists_single_parabolic_spike(self) -> None:
        """One +45% flash candle inside 14 calm 4% bars must not distort median ATR%."""
        klines = []
        px = 1.0
        for i in range(16):
            if i == 10:
                klines.append([i * 14400_000, px, px * 1.45, px * 0.98, px * 1.04])
            else:
                klines.append([i * 14400_000, px, px * 1.02, px * 0.98, px * 1.0])
        med_atr = compute_median_atr_pct(klines, period=14)
        self.assertIsNotNone(med_atr)
        assert med_atr is not None
        self.assertLessEqual(med_atr, 4.5)
        self.assertGreaterEqual(med_atr, 3.5)

    def test_microcap_rules_unlock_while_14k_dust_stays_blocked(self) -> None:
        """$7M FDV micro-cap unlocks stealth OI ($800k) & short breakout ($65k) while blocking $14k dust."""
        coin = _micro_coin(supply=200_000_000.0)

        # 1) StealthOICompressionRule fires on $800k OI micro-cap (old fixed $1.5M wall would miss it)
        s_stealth = _snap(price=0.035, oi_usd=800_000.0)
        s_stealth.extra_signals["microstructure"] = {
            "px_change_12h_pct": 1.2,
            "range_12h_pct": 5.5,
            "oi_change_12h_pct": 22.0,
            "oi_usd_12h_now": 800_000.0,
            "regime_4h": "neutral",
        }
        hit_stealth = StealthOICompressionRule().evaluate(s_stealth, (), Layer1Thresholds(), coin)
        self.assertIsNotNone(hit_stealth)

        # 2) ShortCostBreakoutRule fires on $65k short-whale cluster for $1.8M OI micro-cap
        prev = _snap(price=0.034, oi_usd=1_800_000.0)
        curr = _snap(price=0.036, oi_usd=1_800_000.0, funding_rate=-0.0002, sm_1h=15_000.0)
        curr.whale_short_avg_price = 0.035
        curr.whale_short_count = 15
        curr.whale_short_qty = 65_000.0 / 0.036
        hit_short = ShortCostBreakoutRule().evaluate(curr, [prev], Layer1Thresholds(), coin)
        self.assertIsNotNone(hit_short)

        # 3) $14k (0.20% of $7M FDV) CEX deposit must NOT veto LaunchScorer or trigger OnChainAnomalyRule!
        s_launch = _snap(
            price=0.038,
            oi_usd=1_800_000.0,
            ls=0.80,
            top_ls=1.40,
            onchain={
                "chain": "bsc",
                "is_fresh_poll": True,
                "new_tx_count": 1,
                "realized_1h_usd": 14_000.0,
                "realized_1h_pct": 0.20,
                "realized_24h_live_usd": 14_000.0,
                "realized_24h_live_pct": 0.20,
            },
        )
        s_launch.extra_signals["microstructure"] = {
            "regime_4h": "bullish",
            "ema_ribbon_gap_pct": 2.5,
            "bar4h_change_pct": 7.0,
            "bar4h_vol_mult_7d": 4.2,
            "broke_7d_high": True,
            "oi_change_4h_pct": 16.0,
            "ls_change_4h_pct": -8.0,
            "oi_to_24h_vol_ratio": 1.3,
            "atr_4h_pct": 5.0,
        }
        oc_hit = OnChainAnomalyRule(OnChainConfig(enabled=True)).evaluate(
            s_launch, (), Layer1Thresholds(), coin
        )
        self.assertIsNone(oc_hit)
        la = LaunchScorer().evaluate(s_launch, (), coin=coin)
        self.assertFalse(la.vetoed)
        self.assertTrue(la.should_alert)
        self.assertGreaterEqual(la.confidence_pct, 85)

    def test_post_10x_multi_wave_cycle_stage_still_generates_targets(self) -> None:
        """After a micro-cap surges 12x above 90d low and clears 90d high, wave extension targets remain active."""
        coin = _micro_coin()
        snap = _snap(price=0.24, oi_usd=18_000_000.0, low_30d=0.08, high_30d=0.23, sm_24h=300_000.0, ls=1.1)
        snap.whale_long_count = 50
        snap.whale_long_profit_count = 45
        ctx = CycleContext(low_90d=0.02, high_90d=0.22, oi_change_7d_pct=35.0)
        stage = classify_cycle_stage(snap, ctx, coin=coin)
        self.assertEqual(stage.stage_code, "mid_cycle_markup")
        self.assertIsNotNone(stage.next_milestone_price)
        assert stage.next_milestone_price is not None
        self.assertGreater(stage.next_milestone_price, snap.price)
        self.assertIn("拓展位", stage.next_milestone_label_zh)

    def test_paper_trader_rebalances_surging_microcap_above_25_pct_nav(self) -> None:
        """A $50k micro-cap seed mooning 10x to $500k (>25% NAV) auto-trims 25% with 24h cooldown."""
        sim = PaperTradingSimulator(
            initial_per_coin_usd=50_000.0,
            initial_cash_usd=600_000.0,
            max_single_coin_nav_pct=25.0,
            state_path=None,
            trade_log_path=None,
        )
        coin = _micro_coin()
        t0 = datetime(2026, 12, 27, 4, 0, tzinfo=timezone.utc)
        # Tick 1: seed $50k @ $0.035 (NAV = $650k, weight = 7.7%)
        sim.on_snapshot(coin, _snap(price=0.035, ts=t0))
        self.assertAlmostEqual(sim.positions["STAR"].notional_usd, 50_000.0, delta=1.0)

        # Tick 2: STAR pumps 10x to $0.35 -> position = $500k, NAV = $1.1M (weight = 45.5% >= 25%)!
        trades = sim.on_snapshot(coin, _snap(price=0.35, ts=t0 + timedelta(hours=1)))
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0].action, "TRIM")
        self.assertAlmostEqual(trades[0].notional_usd, 125_000.0, delta=10.0)
        self.assertIn("再平衡25%", trades[0].reason_zh)

        # Tick 3 (1h later): inside 24h cooldown -> does NOT trim again immediately
        trades_cd = sim.on_snapshot(coin, _snap(price=0.36, ts=t0 + timedelta(hours=2)))
        self.assertEqual(trades_cd, [])

    def test_detector_attaches_adaptive_thresholds_preserving_provider_keys(self) -> None:
        """AnomalyDetector passes coin into scorers and exposes adaptive_thresholds in extra_context."""
        detector = AnomalyDetector(Layer1Config())
        coin = _micro_coin()
        prev = _snap(price=0.035, oi_usd=1_800_000.0, atr_4h_pct=4.5)
        detector.evaluate(coin, prev)

        curr = _snap(
            price=0.040,
            oi_usd=2_200_000.0,
            atr_4h_pct=4.5,
            ts=datetime(2026, 12, 27, 4, 1, tzinfo=timezone.utc),
        )
        ev = detector.evaluate(coin, curr)
        self.assertIsNotNone(ev)
        assert ev is not None
        self.assertIn("adaptive_thresholds", ev.extra_context)
        at = ev.extra_context["adaptive_thresholds"]
        self.assertAlmostEqual(at["fdv_usd"], 8_000_000.0, delta=1.0)
        self.assertEqual(at["onchain_1h_early_usd"], 50_000.0)
        self.assertEqual(at["onchain_1h_severe_usd"], 75_000.0)

    def test_base_rules_adapt_to_atr_oi_volume_and_ton_cex_wallets_recognized(self) -> None:
        """PriceChangeRule, OpenInterestSpikeRule, SmartMoneyProxyRule scale across 527x vol & TON CEX tags work."""
        # 1) High-ATR coin (SKYAI 11.2% ATR): +4.0% 1m move is routine noise (ignored), +6.5% fires!
        sky_coin = CoinConfig(symbol="SKYAI", binance_symbol="SKYAIUSDT")
        p_rule = PriceChangeRule()
        s_prev = _snap("SKYAI", price=0.100, oi_usd=20_000_000.0, vol_24h=332_000_000.0, atr_4h_pct=11.2)
        s_noise = _snap("SKYAI", price=0.104, oi_usd=20_000_000.0, vol_24h=332_000_000.0, atr_4h_pct=11.2)
        s_real = _snap("SKYAI", price=0.1065, oi_usd=20_000_000.0, vol_24h=332_000_000.0, atr_4h_pct=11.2)
        self.assertIsNone(p_rule.evaluate(s_noise, [s_prev], Layer1Thresholds(), sky_coin))
        self.assertIsNotNone(p_rule.evaluate(s_real, [s_prev], Layer1Thresholds(), sky_coin))

        # 2) SmartMoneyProxyRule dynamic volume floor: $100k 1m vol on $332M/day SKYAI is ignored; $800k fires!
        sm_rule = SmartMoneyProxyRule()
        s_prev.taker_buy_sell_ratio = 1.1
        s_taker_low = _snap("SKYAI", price=0.101, oi_usd=20_000_000.0, vol_24h=332_000_000.0, atr_4h_pct=11.2)
        s_taker_low.taker_buy_sell_ratio = 1.75
        s_taker_low.interval_volume = 100_000.0
        self.assertIsNone(sm_rule.evaluate(s_taker_low, [s_prev], Layer1Thresholds(), sky_coin))
        s_taker_low.interval_volume = 800_000.0
        self.assertIsNotNone(sm_rule.evaluate(s_taker_low, [s_prev], Layer1Thresholds(), sky_coin))

        # 3) OpenInterestSpikeRule: $20M OI catches +4.3% 1m surge; $1.4M micro-cap ignores +5.5% wobble!
        oi_rule = OpenInterestSpikeRule()
        s_oi_mid = _snap("SKYAI", price=0.100, oi_usd=20_860_000.0, vol_24h=332_000_000.0)
        self.assertIsNotNone(oi_rule.evaluate(s_oi_mid, [s_prev], Layer1Thresholds(), sky_coin))
        m_coin = _micro_coin()
        s_m_prev = _snap("STAR", price=0.035, oi_usd=1_400_000.0)
        s_m_wob = _snap("STAR", price=0.035, oi_usd=1_477_000.0)  # +5.5%
        self.assertIsNone(oi_rule.evaluate(s_m_wob, [s_m_prev], Layer1Thresholds(), m_coin))

        # 4) Verified TON CEX custody/hot wallets recognized cleanly
        ton_cex = "0:aff83b4b03bdc45352cee2e228d24155071a9409c2d8bdeb1f6a7f7383dfa2a3"
        self.assertIn(ton_cex, DEFAULT_EXCHANGE_ADDRESSES)
        self.assertTrue(_is_exchange(ton_cex, "", set()))


if __name__ == "__main__":
    unittest.main()
