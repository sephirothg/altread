"""Unit tests for pure-Python cross-exchange spot divergence, RiskScorer, cycle stage, and guards."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from config.settings import CrossExchangeConfig, Layer1Thresholds, Layer3Config
from config.watchlist import CoinConfig
from layer1.cross_exchange import (
    CrossExchangeSignalProvider,
    CrossExchangeSpotClient,
    CrossExchangeSpotDivergenceRule,
    SpotVenueQuote,
    evaluate_cross_exchange_quotes,
)
from layer1.cycle_stage import CycleContext, classify_cycle_stage
from layer1.microstructure import ConcentrationFundingRule
from layer1.onchain import DEFAULT_EXCHANGE_ADDRESSES
from layer1.risk_scorer import RiskScorer
from layer3.alert_manager import Layer3AlertManager
from layer3.card_renderer import build_alert_card_html
from utils.models import MarketSnapshot


class _StubSpotClient(CrossExchangeSpotClient):
    def __init__(self, quotes_by_call: list[list[SpotVenueQuote]]) -> None:
        self._quotes = list(quotes_by_call)
        self._idx = 0

    def fetch_spot_quotes(self, coin: CoinConfig) -> list[SpotVenueQuote]:
        if not self._quotes:
            return []
        q = self._quotes[min(self._idx, len(self._quotes) - 1)]
        self._idx += 1
        return q


def _snap(
    price: float,
    *,
    ts: datetime | None = None,
    low_30d: float | None = 1.0,
    funding_rate: float | None = 0.0001,
    extra: dict | None = None,
) -> MarketSnapshot:
    return MarketSnapshot(
        symbol="DEMO",
        binance_symbol="DEMOUSDT",
        timestamp=ts or datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc),
        price=price,
        volume_24h=100_000_000.0 / max(price, 1e-9),
        quote_volume_24h=100_000_000.0,
        open_interest=10_000_000.0,
        open_interest_value=10_000_000.0 * price,
        low_30d=low_30d,
        funding_rate=funding_rate,
        extra_signals=extra or {},
    )


class CrossExchangeTests(unittest.TestCase):
    def test_zombie_low_volume_venue_does_not_trigger_false_alarm(self) -> None:
        # Mirrors post-crash steady state: Gate & PancakeSwap aligned, thin MEXC/KuCoin -10%
        quotes = [
            SpotVenueQuote("Gate", 0.4843, 7_820_000.0),
            SpotVenueQuote("Pancakeswap(BSC)", 0.4836, 3_080_000.0, is_dex=True, liquidity_usd=110_000.0),
            SpotVenueQuote("Bitget", 0.4846, 1_260_000.0),
            SpotVenueQuote("MEXC", 0.4387, 221_000.0),
            SpotVenueQuote("KuCoin", 0.4434, 263_000.0),
        ]
        res = evaluate_cross_exchange_quotes(0.4855, quotes)
        self.assertEqual(res["status"], "normal")
        self.assertLess(res["effective_premium_pct"], 1.0)
        self.assertEqual(res["lead_venue"], "Gate")
        self.assertFalse(res["has_binance_spot"])

    def test_lead_venue_dump_triggers_warning_then_critical_and_p0(self) -> None:
        coin = CoinConfig(symbol="DEMO", binance_symbol="DEMOUSDT")
        cfg = CrossExchangeConfig()
        rule = CrossExchangeSpotDivergenceRule(cfg)
        scorer = RiskScorer()
        thresholds = Layer1Thresholds()

        # Stage 1: +5% divergence -> warning (P1 when paired with 4H structural weakness in high zone)
        quotes_warn = [
            SpotVenueQuote("Gate", 15.0, 40_000_000.0),
            SpotVenueQuote("KuCoin", 15.2, 8_000_000.0),
        ]
        cx_warn = evaluate_cross_exchange_quotes(15.80, quotes_warn)
        self.assertEqual(cx_warn["status"], "warning")
        snap_warn = _snap(
            15.80,
            low_30d=1.0,
            extra={
                "cross_exchange_spot": cx_warn,
                "microstructure": {"regime_4h": "bearish", "two_4h_below_ema20": True},
            },
        )
        hit_warn = rule.evaluate(snap_warn, [], thresholds, coin)
        self.assertIsNotNone(hit_warn)
        self.assertEqual(hit_warn.rule_name, "cross_exchange_spot_divergence")
        risk_warn = scorer.evaluate(snap_warn, [], thresholds)
        self.assertEqual(risk_warn.tier, "P1")  # 2/3 dims (Structure + Cross-exchange) -> P1

        # Stage 2: +24% nuclear detachment -> critical + P0 even without 30d low!
        quotes_crit = [
            SpotVenueQuote("Gate", 12.95, 49_000_000.0),
            SpotVenueQuote("KuCoin", 13.50, 12_000_000.0),
        ]
        cx_crit = evaluate_cross_exchange_quotes(18.73, quotes_crit)
        self.assertEqual(cx_crit["status"], "critical")
        snap_crit = _snap(18.73, low_30d=None, extra={"cross_exchange_spot": cx_crit})
        hit_crit = rule.evaluate(snap_crit, [snap_warn], thresholds, coin)
        self.assertIsNotNone(hit_crit)
        self.assertEqual(hit_crit.rule_name, "cross_exchange_spot_dump")
        risk_crit = scorer.evaluate(snap_crit, [snap_warn], thresholds)
        self.assertEqual(risk_crit.tier, "P0")
        self.assertGreaterEqual(risk_crit.score, 5)

    def test_external_spot_dump_suppresses_negative_funding_squeeze_trap(self) -> None:
        coin = CoinConfig(symbol="DEMO", binance_symbol="DEMOUSDT")
        rule = ConcentrationFundingRule()
        thresholds = Layer1Thresholds()
        cx = evaluate_cross_exchange_quotes(
            14.84,
            [SpotVenueQuote("Gate", 2.94, 37_000_000.0)],
        )
        # -2.0% funding on Binance while Gate spot is $2.94 vs Binance $14.84
        snap = _snap(14.84, funding_rate=-0.02, extra={"cross_exchange_spot": cx})
        hit = rule.evaluate(snap, [], thresholds, coin)
        self.assertIsNone(hit)

        # Watch points must warn about negative-funding trap instead of squeeze fuel
        mgr = Layer3AlertManager(Layer3Config(), dry_run=True)
        points = mgr.build_plain_watch_points(snap)
        joined = " ".join(points)
        self.assertIn("负费率陷阱", joined)
        self.assertNotIn("具备逼空燃料", joined)

    def test_1h_velocity_divergence_detected_by_provider(self) -> None:
        coin = CoinConfig(symbol="DEMO", binance_symbol="DEMOUSDT")
        cfg = CrossExchangeConfig()
        t0 = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(minutes=60)
        client = _StubSpotClient(
            [
                [SpotVenueQuote("Gate", 15.0, 30_000_000.0)],
                [SpotVenueQuote("Gate", 13.5, 35_000_000.0)],  # -10% spot in 1h
            ]
        )
        provider = CrossExchangeSignalProvider(cfg, client=client)
        s0 = _snap(15.2, ts=t0)
        s0.extra_signals["cross_exchange_spot"] = provider.collect(coin, s0, [])
        s1 = _snap(15.3, ts=t1)  # perp flat/up +0.66% while spot -10%
        cx1 = provider.collect(coin, s1, [s0])
        self.assertLessEqual(cx1["spot_chg_1h_pct"], -9.5)
        self.assertGreaterEqual(cx1["spot_perp_1h_divergence_pct"], 10.0)
        self.assertEqual(cx1["status"], "critical")

    def test_cycle_stage_and_card_fuse_cross_exchange_and_onchain_24h(self) -> None:
        cx = evaluate_cross_exchange_quotes(
            18.73,
            [SpotVenueQuote("Gate", 12.95, 49_000_000.0)],
        )
        snap = _snap(
            18.73,
            extra={
                "cross_exchange_spot": cx,
                "onchain_flow": {
                    "chain": "bsc",
                    "status_1h": "出货",
                    "note_1h": "进所",
                    "window_24h": {"realized_usd": 120_000.0, "redistributed_usd": 0.0},
                },
            },
        )
        stage = classify_cycle_stage(snap, CycleContext(low_90d=0.35, high_90d=20.82))
        self.assertEqual(stage.stage_code, "active_distribution_dump")
        self.assertIn("Gate", stage.capital_action_zh)

        html_doc, height = build_alert_card_html("DEMO", snap, tier="P0")
        self.assertIn("跨所现货参照", html_doc)
        self.assertIn("无币安现货", html_doc)
        self.assertGreater(height, 900)

    def test_multi_cex_hot_wallets_cover_major_external_venues(self) -> None:
        labels = set(DEFAULT_EXCHANGE_ADDRESSES.values())
        for prefix in ("Binance_", "Gate_", "Bitget_", "MEXC_", "Bybit_", "OKX_", "KuCoin_"):
            self.assertTrue(
                any(lbl.startswith(prefix) for lbl in labels),
                f"Missing default CEX hot wallet entries for {prefix}",
            )

    def test_shadow_signals_track_spot_vol_ratio_and_60m_sustained_discount_without_triggering_p0(self) -> None:
        coin = CoinConfig(symbol="SKYAI", binance_symbol="SKYAIUSDT")
        cfg = CrossExchangeConfig()
        t0 = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
        # 10 baseline samples at 5m intervals with spot/perp vol ratio = 0.05 and +6% discount,
        # then final sample jumps to spot/perp vol ratio = 0.20 (4x baseline) with 50m sustained >=5% discount
        quotes_seq = [[SpotVenueQuote("Gate", 0.094, 5_000_000.0)] for _ in range(10)]
        quotes_seq.append([SpotVenueQuote("Gate", 0.094, 20_000_000.0)])
        client = _StubSpotClient(quotes_seq)
        provider = CrossExchangeSignalProvider(cfg, client=client)

        last_cx: dict = {}
        for i in range(11):
            snap = _snap(0.10, ts=t0 + timedelta(minutes=i * 5))
            last_cx = provider.collect(coin, snap, [])

        shadow = last_cx.get("shadow_signals") or {}
        self.assertAlmostEqual(shadow["spot_to_perp_vol_ratio"], 0.20, places=3)
        self.assertGreaterEqual(shadow["spot_to_perp_vol_mult"], 2.0)
        self.assertTrue(shadow["spot_vol_surge_2x_shadow"])
        self.assertGreaterEqual(shadow["discount_ge5_minutes_60m"], 45.0)
        self.assertTrue(shadow["sustained_discount_45m_60m_shadow"])

        # Shadow signals alone MUST NOT trigger P0 without independent 3D resonance!
        s_only = _snap(0.10, low_30d=0.04, extra={"cross_exchange_spot": last_cx})
        risk = RiskScorer().evaluate(s_only, [], Layer1Thresholds())
        self.assertNotEqual(risk.tier, "P0")

        # Audit compacting preserves shadow_signals in decisions.jsonl
        compact = Layer3AlertManager._compact_extra_signals({"cross_exchange_spot": last_cx})
        self.assertIn("shadow_signals", compact)
        self.assertTrue(compact["shadow_signals"]["spot_vol_surge_2x_shadow"])


if __name__ == "__main__":
    unittest.main()
