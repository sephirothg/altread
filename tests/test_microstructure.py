"""Unit tests for #2 Shakeout vs Breakdown, #1 Stealth OI Compression, and #3 Concentration/Funding."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from config.settings import Layer1Thresholds, Layer3Config
from config.watchlist import CoinConfig
from layer1.microstructure import (
    Bar15mMetrics,
    ConcentrationFundingRule,
    LiveMicrostructureClient,
    MicrostructureDataClient,
    MicrostructureSignalProvider,
    Regime4hMetrics,
    ShakeoutVsBreakdownRule,
    ShortCostBreakoutRule,
    Stealth12hMetrics,
    StealthOICompressionRule,
    compute_24h_taker_sell_from_klines,
)
from layer1.risk_scorer import RiskScorer
from layer3.alert_manager import Layer3AlertManager
from utils.models import Layer2Judgment, MarketSnapshot, TriggerEvent


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class _StubMicrostructureClient(MicrostructureDataClient):
    def __init__(
        self,
        *,
        regime: Regime4hMetrics | None = None,
        bar15m: Bar15mMetrics | None = None,
        stealth: Stealth12hMetrics | None = None,
    ) -> None:
        self.regime = regime
        self.bar15m = bar15m
        self.stealth = stealth

    def fetch_4h_regime(self, binance_symbol: str) -> Regime4hMetrics | None:
        return self.regime

    def fetch_latest_15m_bar(self, binance_symbol: str) -> Bar15mMetrics | None:
        return self.bar15m

    def fetch_12h_stealth_metrics(self, binance_symbol: str) -> Stealth12hMetrics | None:
        return self.stealth


def _snap(
    symbol: str = "CATI",
    *,
    price: float = 0.055,
    oi_usd: float = 10_000_000.0,
    vol_24h: float = 4_000_000.0,
    interval_vol: float = 80_000.0,
    funding_rate: float = 0.0001,
    taker: float = 1.15,
    sm_net_1h: float = 20_000.0,
    sm_net_24h: float = 200_000.0,
    low_30d: float = 0.025,
) -> MarketSnapshot:
    return MarketSnapshot(
        symbol=symbol,
        binance_symbol=f"{symbol}USDT",
        timestamp=datetime(2026, 12, 26, 6, 0, tzinfo=timezone.utc),
        price=price,
        volume_24h=vol_24h / price,
        quote_volume_24h=vol_24h,
        open_interest=oi_usd / price,
        open_interest_value=oi_usd,
        interval_volume=interval_vol,
        funding_rate=funding_rate,
        taker_buy_sell_ratio=taker,
        smart_money_net_1h_usd=sm_net_1h,
        smart_money_net_24h_usd=sm_net_24h,
        low_30d=low_30d,
    )


class TestMicrostructureSignals(unittest.TestCase):
    def test_priority2_shakeout_requires_bullish_regime_and_blocks_downtrend(self) -> None:
        coin = CoinConfig(symbol="CATI", binance_symbol="CATIUSDT")
        wick_bar = Bar15mMetrics(
            open_time_ms=1798250000000,
            open_price=0.055,
            high_price=0.0555,
            low_price=0.0525,
            close_price=0.0548,
            quote_volume=500_000.0,
            drop_from_open_pct=-4.545,
            body_pct=-0.364,
            lower_wick_pct=4.197,
            recovery_ratio=0.92,
        )

        # 1) Bearish downtrend (STAR/AKE style) -> MUST NOT fire bullish shakeout!
        bear_client = _StubMicrostructureClient(
            regime=Regime4hMetrics(regime="bearish", close_price=0.0548, ema20=0.06, ema50=0.065),
            bar15m=wick_bar,
        )
        provider_bear = MicrostructureSignalProvider(bear_client)
        snap_bear = _snap("STAR")
        snap_bear.extra_signals["microstructure"] = provider_bear.collect(coin, snap_bear, ())
        rule = ShakeoutVsBreakdownRule()
        self.assertIsNone(rule.evaluate(snap_bear, (), Layer1Thresholds(), CoinConfig(symbol="STAR", binance_symbol="STARUSDT")))

        # 2) Bullish 4H regime -> fires shakeout_recovery ONCE per 15m bar
        bull_client = _StubMicrostructureClient(
            regime=Regime4hMetrics(regime="bullish", close_price=0.0548, ema20=0.05, ema50=0.045),
            bar15m=wick_bar,
        )
        provider_bull = MicrostructureSignalProvider(bull_client)
        snap_bull = _snap("CATI")
        snap_bull.extra_signals["microstructure"] = provider_bull.collect(coin, snap_bull, ())
        hit = rule.evaluate(snap_bull, (), Layer1Thresholds(), coin)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.rule_name, "shakeout_recovery")
        # Same closed 15m bar must not fire a second time
        self.assertIsNone(rule.evaluate(snap_bull, (), Layer1Thresholds(), coin))

        # Verify distinct Telegram/alert header for shakeout recovery
        mgr = Layer3AlertManager(Layer3Config(quiet_hours_enabled=False), dry_run=True)
        ev = TriggerEvent(symbol="CATI", binance_symbol="CATIUSDT", snapshot=snap_bull, anomalies=[hit])
        msg = mgr.format_alert_message(
            ev,
            Layer2Judgment(event_id=ev.event_id, symbol="CATI", passed=True, reason="深针洗盘后快速收回", sentiment="bullish", confidence=0.8),
        )
        self.assertIn("【⚡ CATI 疑似插针洗盘·V反收回】", msg)
        self.assertIn("▸ 结构/控盘：4H多头｜控盘度(OI/24h成交) 2.50x·🔥高控盘", msg)

    def test_priority2_solid_breakdown_fires_and_boosts_risk_scorer(self) -> None:
        coin = CoinConfig(symbol="AKE", binance_symbol="AKEUSDT")
        dump_bar = Bar15mMetrics(
            open_time_ms=1798250900000,
            open_price=0.055,
            high_price=0.0552,
            low_price=0.0525,
            close_price=0.0527,
            quote_volume=600_000.0,
            drop_from_open_pct=-4.545,
            body_pct=-4.182,
            lower_wick_pct=0.38,
            recovery_ratio=0.08,
        )
        client = _StubMicrostructureClient(
            regime=Regime4hMetrics(regime="bearish", close_price=0.0527, ema20=0.06, ema50=0.065),
            bar15m=dump_bar,
        )
        provider = MicrostructureSignalProvider(client)
        snap = _snap("AKE", funding_rate=0.0012, taker=0.50)
        snap.extra_signals["microstructure"] = provider.collect(coin, snap, ())

        rule = ShakeoutVsBreakdownRule()
        hit = rule.evaluate(snap, (), Layer1Thresholds(), coin)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.rule_name, "solid_breakdown")

        # RiskScorer records solid_15m_breakdown as auxiliary context (NOT P0 padding)
        # and strictly excludes isolated positive funding from P0/P1 scoring!
        risk = RiskScorer().evaluate(snap, (), Layer1Thresholds())
        codes = {f.code for f in risk.factors}
        self.assertNotIn("extreme_positive_funding", codes)
        self.assertIn("solid_15m_breakdown", codes)
        self.assertEqual(risk.tier, "P2")

    def test_priority1_stealth_oi_compression_with_cooldown(self) -> None:
        clock = _FakeClock()
        coin = CoinConfig(symbol="IDOL", binance_symbol="IDOLUSDT")
        client = _StubMicrostructureClient(
            regime=Regime4hMetrics(regime="neutral", close_price=0.028, ema20=0.028, ema50=0.027),
            stealth=Stealth12hMetrics(
                px_change_12h_pct=1.4,
                range_12h_pct=5.2,
                oi_change_12h_pct=21.5,
                oi_usd_now=18_000_000.0,
            ),
        )
        provider = MicrostructureSignalProvider(client)
        snap = _snap("IDOL", price=0.028, oi_usd=18_000_000.0, vol_24h=10_000_000.0)
        snap.extra_signals["microstructure"] = provider.collect(coin, snap, ())

        rule = StealthOICompressionRule(cooldown_seconds=6 * 3600.0, clock=clock)
        hit = rule.evaluate(snap, (), Layer1Thresholds(), coin)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.rule_name, "stealth_oi_compression")

        # Inside 6h cooldown -> suppressed
        clock.advance(3600.0)
        self.assertIsNone(rule.evaluate(snap, (), Layer1Thresholds(), coin))

        # After 6h cooldown -> eligible again
        clock.advance(6 * 3600.0)
        self.assertIsNotNone(rule.evaluate(snap, (), Layer1Thresholds(), coin))

        # Verify distinct alert header
        mgr = Layer3AlertManager(Layer3Config(quiet_hours_enabled=False), dry_run=True)
        ev = TriggerEvent(symbol="IDOL", binance_symbol="IDOLUSDT", snapshot=snap, anomalies=[hit])
        msg = mgr.format_alert_message(
            ev,
            Layer2Judgment(event_id=ev.event_id, symbol="IDOL", passed=True, reason="横盘蓄力OI大增", sentiment="neutral", confidence=0.8),
        )
        self.assertIn("【🔋 IDOL 静默蓄力·大变盘前夕】", msg)

    def test_priority3_concentration_ignition_and_funding_extremes(self) -> None:
        clock = _FakeClock()
        coin = CoinConfig(symbol="FOLKS", binance_symbol="FOLKSUSDT")
        client = _StubMicrostructureClient()
        provider = MicrostructureSignalProvider(client)
        rule = ConcentrationFundingRule(cooldown_seconds=4 * 3600.0, clock=clock)

        # Extreme positive funding (+0.08%)
        s_pos = _snap("FOLKS", oi_usd=7_000_000.0, vol_24h=1_000_000.0, funding_rate=0.0008)
        s_pos.extra_signals["microstructure"] = provider.collect(coin, s_pos, ())
        h_pos = rule.evaluate(s_pos, (), Layer1Thresholds(), coin)
        self.assertIsNotNone(h_pos)
        assert h_pos is not None
        self.assertEqual(h_pos.rule_name, "funding_extreme_high")

        # Concentration ignition: peak was 7.0x, now 24h vol surged so ratio drops to 2.0x (<= 65% of 7.0x)
        s_ign = _snap("FOLKS", oi_usd=7_000_000.0, vol_24h=3_500_000.0, interval_vol=120_000.0, funding_rate=0.0002)
        s_ign.extra_signals["microstructure"] = provider.collect(coin, s_ign, ())
        h_ign = rule.evaluate(s_ign, (), Layer1Thresholds(), coin)
        self.assertIsNotNone(h_ign)
        assert h_ign is not None
        self.assertEqual(h_ign.rule_name, "concentration_ignition")

        # Extreme negative funding (-0.05%) with positive Smart Money net flow -> short squeeze fuel
        coin_not = CoinConfig(symbol="NOT", binance_symbol="NOTUSDT")
        s_neg = _snap("NOT", funding_rate=-0.0005, sm_net_24h=50_000.0)
        s_neg.extra_signals["microstructure"] = provider.collect(coin_not, s_neg, ())
        h_neg = rule.evaluate(s_neg, (), Layer1Thresholds(), coin_not)
        self.assertIsNotNone(h_neg)
        assert h_neg is not None
        self.assertEqual(h_neg.rule_name, "funding_squeeze_fuel")

    def test_short_cost_breakout_rule_and_launch_header(self) -> None:
        clock = _FakeClock()
        coin = CoinConfig(symbol="NOT", binance_symbol="NOTUSDT")
        rule = ShortCostBreakoutRule(cooldown_seconds=4 * 3600.0, clock=clock)

        prev = _snap("NOT", price=0.000295, funding_rate=-0.0005)
        prev.whale_short_avg_price = 0.000297
        prev.whale_short_count = 47
        prev.whale_short_qty = 2_570_000_000.0

        # Still below short avg cost -> no trigger
        self.assertIsNone(rule.evaluate(prev, [prev], Layer1Thresholds(), coin))

        # Fresh upward breakout above 0.000297 -> triggers short_cost_breakout!
        curr = _snap("NOT", price=0.000302, funding_rate=-0.0005, sm_net_1h=30_000.0)
        curr.whale_short_avg_price = 0.000297
        curr.whale_short_count = 47
        curr.whale_short_qty = 2_570_000_000.0

        hit = rule.evaluate(curr, [prev], Layer1Thresholds(), coin)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.rule_name, "short_cost_breakout")

        # Inside 4h cooldown -> suppressed
        self.assertIsNone(rule.evaluate(curr, [prev], Layer1Thresholds(), coin))

        mgr = Layer3AlertManager(Layer3Config(quiet_hours_enabled=False), dry_run=True)
        ev = TriggerEvent(symbol="NOT", binance_symbol="NOTUSDT", snapshot=curr, anomalies=[hit])
        caption, tags = mgr.format_plain_caption(
            ev,
            Layer2Judgment(event_id=ev.event_id, symbol="NOT", passed=True, reason="放量打穿空头成本线，逼空启动。", sentiment="bullish", confidence=0.85),
        )
        self.assertIn("🚀【突破观察】NOT", caption)
        self.assertIn("👀 关注：", caption)
        self.assertTrue(any("打穿空头巨鲸均价" in t for t in tags))

    def test_24h_taker_sell_aggregation_from_1h_klines_and_provider_injection(self) -> None:
        # Build 25 hourly klines (24 closed + 1 in-progress): each closed bar has
        # total_base=1000, total_quote=100_000, taker_buy_base=400, taker_buy_quote=40_000
        # => taker_sell_quote=60_000/h * 24 = 1_440_000, buy_quote=960_000, net=-480_000, share=60.0%
        klines = [
            [i * 3600000, "100", "105", "95", "100", "1000", 0, "100000", 100, "400", "40000", "0"]
            for i in range(25)
        ]
        sell_usd, sell_tok, net_usd, share_pct = compute_24h_taker_sell_from_klines(klines)
        self.assertAlmostEqual(sell_usd or 0.0, 1_440_000.0)
        self.assertAlmostEqual(sell_tok or 0.0, 14_400.0)
        self.assertAlmostEqual(net_usd or 0.0, -480_000.0)
        self.assertAlmostEqual(share_pct or 0.0, 60.0)

        # Insufficient bars (< 25) returns all None cleanly
        self.assertEqual(compute_24h_taker_sell_from_klines(klines[:14]), (None, None, None, None))

        # Verify LiveMicrostructureClient requests limit=25 and populates Stealth12hMetrics
        seen_params: list[tuple[str, dict]] = []

        class _MockLiveClient(LiveMicrostructureClient):
            def _get_json(self, path, params):
                seen_params.append((path, dict(params)))
                if path == "/fapi/v1/klines":
                    return klines
                if path == "/futures/data/openInterestHist":
                    return [
                        {
                            "sumOpenInterest": str(100_000 + i * 1_000),
                            "sumOpenInterestValue": str(10_000_000 + i * 100_000),
                        }
                        for i in range(50)
                    ]
                if path == "/futures/data/globalLongShortAccountRatio":
                    return [{"longShortRatio": str(0.90 + i * 0.01)} for i in range(50)]
                if path == "/futures/data/topLongShortPositionRatio":
                    return [{"longShortRatio": str(1.50 - i * 0.002)} for i in range(50)]
                return []

        live = _MockLiveClient()
        stealth = live.fetch_12h_stealth_metrics("IDOLUSDT")
        self.assertIsNotNone(stealth)
        assert stealth is not None
        self.assertIn(("/fapi/v1/klines", {"symbol": "IDOLUSDT", "interval": "1h", "limit": 25}), seen_params)
        self.assertEqual(stealth.oi_change_unit, "native_coin")
        self.assertIsNotNone(stealth.oi_change_48h_pct)
        self.assertIsNotNone(stealth.ls_change_48h_pct)
        self.assertIsNotNone(stealth.tls_change_48h_pct)
        self.assertAlmostEqual(stealth.taker_sell_24h_usd or 0.0, 1_440_000.0)
        self.assertAlmostEqual(stealth.taker_net_24h_usd or 0.0, -480_000.0)

        # Provider injects all 4 keys into extra_signals["microstructure"]
        provider = MicrostructureSignalProvider(_StubMicrostructureClient(stealth=stealth))
        snap = _snap("IDOL")
        ms = provider.collect(CoinConfig(symbol="IDOL", binance_symbol="IDOLUSDT"), snap, ())
        self.assertAlmostEqual(ms["taker_sell_24h_usd"], 1_440_000.0)
        self.assertAlmostEqual(ms["taker_sell_24h_tokens"], 14_400.0)
        self.assertAlmostEqual(ms["taker_net_24h_usd"], -480_000.0)
        self.assertAlmostEqual(ms["taker_sell_share_24h_pct"], 60.0)
        self.assertEqual(ms["oi_change_unit"], "native_coin")
        self.assertAlmostEqual(stealth.tls_now or 0.0, 1.50 - 49 * 0.002, places=3)
        # No timestamps in this mock series -> aligned & native lookback fields fail closed to None,
        # while legacy 984a6cd positional fields remain intact for default profile compatibility.
        self.assertIsNone(stealth.tls_prev_24h_aligned)
        self.assertIsNone(stealth.tls_change_12h_aligned_pct)
        self.assertIsNone(stealth.oi_change_24h_native_pct)
        self.assertIsNone(stealth.oi_change_48h_native_pct)
        self.assertIsNone(stealth.oi_change_72h_native_pct)
        self.assertIsNotNone(stealth.px_change_24h_pct)
        self.assertAlmostEqual(ms["tls_now"], stealth.tls_now)
        self.assertIsNone(ms["tls_prev_24h_aligned"])
        self.assertIsNone(ms["tls_change_12h_aligned_pct"])
        self.assertEqual(ms["px_change_24h_pct"], stealth.px_change_24h_pct)
        self.assertEqual(len(seen_params), 4)

    def test_timestamp_aligned_lookups_handle_gaps_without_breaking_24h_48h(self) -> None:
        """Timestamp alignment must match real elapsed hours and isolate 12h gaps from 24h/48h."""
        t0 = 1_767_225_600_000  # arbitrary epoch ms
        hr = 3_600_000

        # 25 closed+live 1h klines with real timestamps; bar at t0+0 has open=100, last closed bar close=115 (+15%)
        klines_1h = [
            [t0 + i * hr, "100" if i == 0 else "110", "116", "99", "115" if i == 23 else "110",
             "1000", 0, "100000", 100, "500", "50000", "0"]
            for i in range(25)
        ]
        # 75h OI series with real timestamps (native OI drops from 1000 at t-72h to 750 at t_now => -25%,
        # and from 850 at t-24h to 750 at t_now => -11.76%)
        oi_hist = [
            {
                "timestamp": t0 + i * hr,
                "sumOpenInterest": str(1000.0 if i <= 2 else (850.0 if i <= 52 else 750.0)),
                "sumOpenInterestValue": str(100_000.0 if i <= 2 else (85_000.0 if i <= 52 else 75_000.0)),
            }
            for i in range(75)
        ]
        # TLS series with a large 11-hour GAP around t_now - 12h (missing bars i=32..42),
        # while t_now - 24h (i=25, val=1.20) and t_now - 48h (i=1, val=1.00) are intact and t_now (i=49, val=1.50)!
        tls_hist = []
        for i in range(50):
            if 32 <= i <= 42:
                continue  # 11-hour gap right across the 12h lookback target (i=37)
            val = 1.00 if i <= 5 else (1.20 if i <= 30 else 1.50)
            tls_hist.append({"timestamp": t0 + i * hr, "longShortRatio": str(val)})

        class _GapMockClient(LiveMicrostructureClient):
            def _get_json(self, path, params):
                if path == "/fapi/v1/klines":
                    return klines_1h
                if path == "/futures/data/openInterestHist":
                    return oi_hist
                if path == "/futures/data/globalLongShortAccountRatio":
                    return [{"timestamp": t0 + i * hr, "longShortRatio": "1.10"} for i in range(50)]
                if path == "/futures/data/topLongShortPositionRatio":
                    return tls_hist
                return []

        client = _GapMockClient()
        stealth = client.fetch_12h_stealth_metrics("DEMO_GAPUSDT")
        self.assertIsNotNone(stealth)
        assert stealth is not None
        # 12h gap returns None cleanly WITHOUT aborting aligned 24h or 48h!
        self.assertAlmostEqual(stealth.tls_now or 0.0, 1.50, places=3)
        self.assertIsNone(stealth.tls_change_12h_aligned_pct)
        self.assertAlmostEqual(stealth.tls_prev_24h_aligned or 0.0, 1.20, places=3)
        self.assertAlmostEqual(stealth.tls_change_24h_aligned_pct or 0.0, 25.0, places=2)
        self.assertAlmostEqual(stealth.tls_change_48h_aligned_pct or 0.0, 50.0, places=2)
        # Timestamp-aligned strictly native 24h/48h/72h OI & 24h price change
        self.assertAlmostEqual(stealth.oi_change_72h_native_pct or 0.0, -25.0, places=2)
        self.assertAlmostEqual(stealth.oi_change_48h_native_pct or 0.0, -11.76, places=1)
        self.assertAlmostEqual(stealth.oi_change_24h_native_pct or 0.0, -11.76, places=1)
        self.assertAlmostEqual(stealth.px_change_24h_pct or 0.0, 15.0, places=2)

    def test_native_oi_lookbacks_fail_closed_when_only_usd_notional_present(self) -> None:
        """Strictly native OI 24h/72h fields must stay None if sumOpenInterest is absent (never mix USD notional)."""
        t0 = 1_767_225_600_000
        hr = 3_600_000
        klines_1h = [
            [t0 + i * hr, "100", "105", "95", "100", "1000", 0, "100000", 100, "500", "50000", "0"]
            for i in range(25)
        ]
        # Only USD notional present; sumOpenInterest missing!
        oi_hist_usd_only = [
            {"timestamp": t0 + i * hr, "sumOpenInterestValue": str(100_000.0 if i < 30 else 60_000.0)}
            for i in range(75)
        ]

        class _UsdOnlyClient(LiveMicrostructureClient):
            def _get_json(self, path, params):
                if path == "/fapi/v1/klines":
                    return klines_1h
                if path == "/futures/data/openInterestHist":
                    return oi_hist_usd_only
                if path == "/futures/data/globalLongShortAccountRatio":
                    return [{"timestamp": t0 + i * hr, "longShortRatio": "1.10"} for i in range(50)]
                if path == "/futures/data/topLongShortPositionRatio":
                    return [{"timestamp": t0 + i * hr, "longShortRatio": "1.20"} for i in range(50)]
                return []

        stealth = _UsdOnlyClient().fetch_12h_stealth_metrics("DEMO_USDUSDT")
        self.assertIsNotNone(stealth)
        assert stealth is not None
        self.assertEqual(stealth.oi_change_unit, "usd_notional_fallback")
        self.assertIsNone(stealth.oi_change_24h_native_pct)
        self.assertIsNone(stealth.oi_change_48h_native_pct)
        self.assertIsNone(stealth.oi_change_72h_native_pct)

    def test_native_coin_oi_ignores_price_inflation_and_detects_2x4h_ema_break(self) -> None:
        """Native coin OI must NOT inflate with price; 2 consecutive closed 4H < EMA20/50 detected."""
        # Price rallies +50% (USD notional OI up +35%), while native coin OI actually DROPS -10%!
        klines_1h = [
            [i * 3600000, "100", "105", "95", "100", "1000", 0, "100000", 100, "500", "50000", "0"]
            for i in range(25)
        ]
        oi_hist = []
        for i in range(50):
            native = 1_000_000.0 * (1.0 - 0.10 * (i / 49.0))
            notional = native * (1.0 + 0.50 * (i / 49.0))
            oi_hist.append({"sumOpenInterest": f"{native:.2f}", "sumOpenInterestValue": f"{notional:.2f}"})

        # Build 65 4H candles: 62 bullish around 100, then 2 closed breakdown bars at 70, plus 1 live bar
        klines_4h = []
        for i in range(65):
            c = 100.0 if i < 62 else 70.0
            klines_4h.append([i * 14400000, str(c), str(c * 1.02), str(c * 0.98), str(c), "1000", 0, "100000"])

        class _NativeMockClient(LiveMicrostructureClient):
            def _get_json(self, path, params):
                if path == "/fapi/v1/klines" and params.get("interval") == "4h":
                    return klines_4h
                if path == "/fapi/v1/klines":
                    return klines_1h
                if path == "/futures/data/openInterestHist":
                    return oi_hist
                if path == "/futures/data/globalLongShortAccountRatio":
                    return [{"longShortRatio": str(0.80 if i < 20 else 1.25)} for i in range(50)]
                if path == "/futures/data/topLongShortPositionRatio":
                    return [{"longShortRatio": "1.40"} for _ in range(50)]
                return []

        client = _NativeMockClient()
        stealth = client.fetch_12h_stealth_metrics("SKYAIUSDT")
        self.assertIsNotNone(stealth)
        assert stealth is not None
        self.assertEqual(stealth.oi_change_unit, "native_coin")
        self.assertLess(stealth.oi_change_12h_pct, 0.0)
        self.assertLess(stealth.oi_change_48h_pct or 0.0, -8.0)
        self.assertGreater(stealth.ls_change_48h_pct or 0.0, 50.0)

        regime = client.fetch_4h_regime("SKYAIUSDT")
        self.assertIsNotNone(regime)
        assert regime is not None
        self.assertTrue(regime.two_4h_below_ema20)
        self.assertTrue(regime.two_4h_below_ema50)
        self.assertGreaterEqual(regime.closed_below_ema20_streak, 2)


if __name__ == "__main__":
    unittest.main()
