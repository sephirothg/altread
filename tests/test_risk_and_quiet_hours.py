"""Unit tests for multi-factor RiskScorer, P0/P1/P2 priority tiers, cooldown penetration, and Beijing quiet hours."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from config.settings import Layer1Config, Layer1Thresholds, Layer3Config
from config.watchlist import CoinConfig
from layer1.detector import AnomalyDetector
from layer1.risk_scorer import RiskScorer
from layer2.interface import TriggerHandler
from layer3.alert_manager import Layer3AlertManager
from layer3.cooldown import CooldownManager
from layer3.channels import AlertChannel, DeliveryResult
from utils.models import AnomalyHit, Layer2Judgment, MarketSnapshot, TriggerEvent
from utils.pipeline import MonitorPipeline


class _FakeClock:
    def __init__(self, start_utc: datetime) -> None:
        self.now = start_utc

    def __call__(self) -> datetime:
        return self.now

    def advance(self, *, minutes: float) -> None:
        self.now = self.now + timedelta(minutes=minutes)


class _RecordingChannel(AlertChannel):
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, dict | None]] = []

    @property
    def name(self) -> str:
        return "recording_channel"

    def send(self, symbol: str, message: str, *, metadata=None) -> DeliveryResult:
        self.sent.append((symbol, message, metadata))
        return DeliveryResult(delivered=True, channel=self.name, detail="ok")


class _CountingLayer2Handler(TriggerHandler):
    def __init__(self, *, passed: bool = True, sentiment: str = "bearish") -> None:
        self.passed = passed
        self.sentiment = sentiment
        self.calls: int = 0

    def handle_trigger(self, event: TriggerEvent) -> Layer2Judgment:
        self.calls += 1
        return Layer2Judgment(
            event_id=event.event_id,
            symbol=event.symbol,
            passed=self.passed,
            reason="本地模型确认异动信号有效。",
            sentiment=self.sentiment,
            confidence=0.85,
            model="test-l2",
        )


def _snap(
    symbol: str = "CATI",
    *,
    price: float = 0.10,
    oi: float = 10_000_000.0,
    low_30d: float | None = 0.08,
    high_30d: float | None = None,
    upper_wick_pct: float | None = 1.0,
    taker_ratio: float | None = 1.0,
    global_ls: float | None = 1.0,
    sm_net_1h: float | None = 0.0,
    whale_long_qty: float | None = 2_000_000.0,
    whale_long_avg: float | None = 0.09,
    whale_long_oi_share: float | None = 22.0,
    liq_long_usd: float | None = 0.0,
    liq_short_usd: float | None = 0.0,
    liq_covered: int | None = 5,
    onchain: dict | None = None,
    ts: datetime | None = None,
) -> MarketSnapshot:
    extra = {"onchain_flow": onchain} if onchain else {}
    return MarketSnapshot(
        symbol=symbol,
        binance_symbol=f"{symbol}USDT",
        timestamp=ts or datetime(2026, 12, 25, 6, 0, tzinfo=timezone.utc),
        price=price,
        volume_24h=5_000_000.0,
        quote_volume_24h=5_000_000.0,
        open_interest=oi,
        open_interest_value=oi * price,
        interval_volume=100_000.0,
        low_30d=low_30d,
        high_30d=high_30d if high_30d is not None else price * 1.1,
        daily_upper_wick_pct=upper_wick_pct,
        taker_buy_sell_ratio=taker_ratio,
        long_short_ratio=global_ls,
        smart_money_net_1h_usd=sm_net_1h,
        whale_long_qty=whale_long_qty,
        whale_long_avg_price=whale_long_avg,
        whale_long_oi_share_pct=whale_long_oi_share,
        liq_long_usd=liq_long_usd,
        liq_short_usd=liq_short_usd,
        liq_covered_minutes=liq_covered,
        extra_signals=extra,
    )


def _event_with_tier(symbol: str, tier: str, *, score: int = 0, summary_zh: str = "") -> TriggerEvent:
    snap = _snap(symbol=symbol)
    hit = AnomalyHit(
        rule_name="risk_critical" if tier == "P0" else ("risk_pivot_warning" if tier == "P1" else "price_change"),
        metric="risk_score" if tier in {"P0", "P1"} else "price_change_pct",
        current_value=float(score or 5.0),
        baseline_value=0.0,
        threshold=3.0,
        severity="high" if tier in {"P0", "P1"} else "medium",
        description="test trigger",
        metadata={"score": score, "tier": tier},
    )
    extra = {}
    if tier in {"P0", "P1"}:
        extra["risk_assessment"] = {
            "score": score,
            "tier": tier,
            "summary_zh": summary_zh or "链上大额充进交易所(+3)；处于30日低点3.2x超高位(+2)",
            "factors": [],
        }
    return TriggerEvent(
        symbol=symbol,
        binance_symbol=f"{symbol}USDT",
        snapshot=snap,
        anomalies=[hit],
        extra_context=extra,
        priority=tier,
    )


class TestRiskScorer(unittest.TestCase):
    def test_risk_tiers_p2_p1_and_p0(self) -> None:
        scorer = RiskScorer()
        thresholds = Layer1Thresholds()
        prev = _snap(price=0.32, oi=10_000_000.0, low_30d=0.10, whale_long_avg=0.31)

        # Normal quiet snapshot -> P2
        normal = _snap(price=0.09, oi=10_000_000.0, low_30d=0.08)
        r_norm = scorer.evaluate(normal, [normal], thresholds)
        self.assertEqual(r_norm.tier, "P2")
        self.assertEqual(r_norm.resonance_dims, 0)

        # Single weak-factor combos (high zone + positive funding + onchain_split + lagged SM + static GLS) -> P2!
        wolf_cry = _snap(
            price=0.32,
            low_30d=0.10,
            global_ls=3.20,
            sm_net_1h=-250_000.0,
            onchain={"realized_24h_live_usd": 220_000.0, "max_split_recipients": 6, "max_split_pct": 0.4},
        )
        wolf_cry.funding_rate = 0.0012
        r_wolf = scorer.evaluate(wolf_cry, [prev], thresholds)
        self.assertEqual(r_wolf.tier, "P2")
        self.assertEqual(r_wolf.resonance_dims, 0)

        # 2/3 independent dimensions in high zone with >= -10% pullback -> P1
        pivot = _snap(price=0.30, low_30d=0.10)
        pivot.high_30d = 0.36  # -16.7% pullback from high
        pivot.extra_signals["microstructure"] = {
            "regime_4h": "bearish",
            "two_4h_below_ema20": True,
            "high_72h": 0.36,
            "bar4h_change_pct": -3.5,
            "ls_change_48h_pct": 38.0,
            "tls_change_48h_pct": -4.0,
        }
        r_pivot = scorer.evaluate(pivot, [prev], thresholds)
        self.assertEqual(r_pivot.tier, "P1")
        self.assertEqual(r_pivot.resonance_dims, 2)

        # Sideways shallow pullback (< 10% off 72h high) stays P2 (kills sideways P1 false alarms!)
        sideways = _snap(price=0.34, low_30d=0.10)
        sideways.high_30d = 0.36
        sideways.extra_signals["microstructure"] = {
            "regime_4h": "bearish",
            "two_4h_below_ema20": True,
            "high_72h": 0.36,  # only -5.6% off 72h high
            "bar4h_change_pct": -1.0,
            "ls_change_48h_pct": 38.0,
        }
        self.assertEqual(scorer.evaluate(sideways, [prev], thresholds).tier, "P2")

        # Anti-V-rebound guard: current 4H bar surging >= +5% suppresses lagged P0/P1!
        rebound = _snap(price=0.28, low_30d=0.10)
        rebound.extra_signals["microstructure"] = {
            "regime_4h": "bearish",
            "two_4h_below_ema20": True,
            "high_72h": 0.40,
            "bar4h_change_pct": 18.0,
            "ls_change_48h_pct": 85.0,
            "oi_change_48h_pct": -22.5,
        }
        self.assertEqual(scorer.evaluate(rebound, [prev], thresholds).tier, "P2")

        # 72h high-zone memory + flash-crash fast-track: single -20% bar knocks price to 1.3x (<1.8x)
        # while 72h high was 2.5x, with 24h native OI -18% -> immediately triggers P0!
        flash = _snap(price=0.13, low_30d=0.10)
        flash.extra_signals["microstructure"] = {
            "regime_4h": "bearish",
            "ema20_4h": 0.18,
            "high_72h": 0.25,  # 2.5x >= 1.8x preserved in 72h memory!
            "bar4h_change_pct": -22.0,
            "oi_change_24h_pct": -18.0,
        }
        r_flash = scorer.evaluate(flash, [prev], thresholds)
        self.assertEqual(r_flash.tier, "P0")
        self.assertIn("struct_flash_crash_break", {f.code for f in r_flash.factors})

        # Dim2 12h stagger + heavy-unwind TLS relaxation (CATI 12-25 regression) -> P0!
        cati_crash = _snap(price=0.045, low_30d=0.020)
        cati_crash.extra_signals["microstructure"] = {
            "regime_4h": "bearish",
            "two_4h_below_ema20": True,
            "high_72h": 0.064,
            "bar4h_change_pct": -3.2,
            "oi_change_48h_pct": -24.0,
            "max_ls_surge_12h_pct": 28.0,
            "tls_change_48h_pct": 26.0,  # would previously fail TLS gate without heavy-unwind relaxation
        }
        self.assertEqual(scorer.evaluate(cati_crash, [prev], thresholds).tier, "P0")

        # 3/3 independent dimensions -> P0 (Structure + Chip handoff + 48h native OI unwind)
        crash = _snap(price=0.28, low_30d=0.10)
        crash.extra_signals["microstructure"] = {
            "regime_4h": "bearish",
            "two_4h_below_ema20": True,
            "ls_change_48h_pct": 85.0,
            "tls_change_48h_pct": -10.0,
            "oi_change_48h_pct": -22.5,
        }
        r_crash = scorer.evaluate(crash, [prev], thresholds)
        self.assertEqual(r_crash.tier, "P0")
        self.assertEqual(r_crash.resonance_dims, 3)
        self.assertGreaterEqual(r_crash.score, 6)

        # Stage-2 short waterfall (2x4H < EMA50 + GLS surge + reverse native OI surge >= +15%) -> P0!
        waterfall = _snap(price=0.20, low_30d=0.10)
        waterfall.extra_signals["microstructure"] = {
            "regime_4h": "bearish",
            "two_4h_below_ema20": True,
            "two_4h_below_ema50": True,
            "ls_change_48h_pct": 140.0,
            "oi_change_48h_pct": 28.0,
        }
        r_wf = scorer.evaluate(waterfall, [prev], thresholds)
        self.assertEqual(r_wf.tier, "P0")
        self.assertIn("oi_native_short_waterfall", {f.code for f in r_wf.factors})

    def test_squeeze_markup_dampens_premature_p0_until_breakdown_or_spot_dump(self) -> None:
        scorer = RiskScorer()
        thresholds = Layer1Thresholds()
        s_mid = _snap(
            price=10.0,
            low_30d=1.0,
            global_ls=0.35,
            onchain={"realized_1h_pct": 0.02, "realized_1h_usd": 10_000.0, "realized_24h_live_usd": 200_000.0},
        )
        s_mid.funding_rate = 0.0015
        s_mid.extra_signals["microstructure"] = {"regime_4h": "bullish", "bar15m_classification": "none"}
        s_mid.extra_signals["cross_exchange_spot"] = {
            "status": "normal",
            "effective_premium_pct": 0.7,
            "worst_major_premium_pct": 0.9,
            "lead_venue": "Gate",
        }
        r_mid = scorer.evaluate(s_mid, [], thresholds)
        self.assertEqual(r_mid.tier, "P2")
        self.assertTrue(r_mid.trend_supported)

        # Critical >=8% external spot dump + 2x4H breakdown escalates directly to P0
        s_dump = _snap(price=17.0, low_30d=1.0, global_ls=0.35)
        s_dump.extra_signals["microstructure"] = {"regime_4h": "bearish", "two_4h_below_ema20": True}
        s_dump.extra_signals["cross_exchange_spot"] = {
            "status": "critical",
            "effective_premium_pct": 8.5,
            "worst_major_premium_pct": 8.5,
            "lead_venue": "Gate",
        }
        r_dump = scorer.evaluate(s_dump, [], thresholds)
        self.assertEqual(r_dump.tier, "P0")
        self.assertFalse(r_dump.dampened_from_p0)

    def test_detector_emits_p0_trigger_with_risk_assessment(self) -> None:
        detector = AnomalyDetector(Layer1Config())
        coin = CoinConfig(symbol="IDOL", binance_symbol="IDOLUSDT")
        prev = _snap(symbol="IDOL", price=0.32, oi=10_000_000.0, low_30d=0.10, whale_long_avg=0.31)
        detector.evaluate(coin, prev)

        crash = _snap(
            symbol="IDOL",
            price=0.28,
            oi=9_400_000.0,
            low_30d=0.10,
            whale_long_avg=0.31,
            whale_long_oi_share=22.0,
            onchain={"cex_inflow_pct": 0.50, "cex_inflow_usd": 160_000.0},
        )
        crash.extra_signals["microstructure"] = {
            "regime_4h": "bearish",
            "two_4h_below_ema20": True,
            "ls_change_48h_pct": 45.0,
            "oi_change_48h_pct": -18.0,
        }
        event = detector.evaluate(coin, crash)
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.priority, "P0")
        self.assertIn("risk_assessment", event.extra_context)
        self.assertEqual(event.extra_context["risk_assessment"]["tier"], "P0")
        self.assertEqual(event.extra_context["risk_assessment"]["resonance_dims"], 3)
        self.assertTrue(any(h.rule_name == "risk_critical" for h in event.anomalies))

        # Verify P0 -> P1 oscillation does NOT clear P0 dedup state or re-fire P1 inside 4h!
        osc_p1 = _snap(
            symbol="IDOL",
            price=0.275,
            oi=9_400_000.0,
            low_30d=0.10,
            ts=crash.timestamp + timedelta(minutes=5),
        )
        osc_p1.extra_signals["microstructure"] = {
            "regime_4h": "bearish",
            "two_4h_below_ema20": True,
            "ls_change_48h_pct": 45.0,
        }
        self.assertIsNone(detector.evaluate(coin, osc_p1))

        # Returning to P0 10m later at similar price (-3%) stays merged inside 4h window!
        back_p0 = _snap(
            symbol="IDOL",
            price=0.27,
            oi=9_300_000.0,
            low_30d=0.10,
            ts=crash.timestamp + timedelta(minutes=15),
            onchain={"cex_inflow_pct": 0.50, "cex_inflow_usd": 160_000.0},
        )
        back_p0.extra_signals["microstructure"] = dict(crash.extra_signals["microstructure"])
        self.assertIsNone(detector.evaluate(coin, back_p0))

        # Fresh -25% price step breakdown breaks through the 4h merge window!
        step_p0 = _snap(
            symbol="IDOL",
            price=0.21,
            oi=9_200_000.0,
            low_30d=0.10,
            ts=crash.timestamp + timedelta(minutes=30),
            onchain={"cex_inflow_pct": 0.50, "cex_inflow_usd": 160_000.0},
        )
        step_p0.extra_signals["microstructure"] = dict(crash.extra_signals["microstructure"])
        ev_step = detector.evaluate(coin, step_p0)
        self.assertIsNotNone(ev_step)
        assert ev_step is not None
        self.assertEqual(ev_step.priority, "P0")

    def test_v22_oi48h_only_cooled_24h_downgrades_p0_to_p1_unless_waterfall_or_onchain(self) -> None:
        scorer = RiskScorer()
        cfg = Layer1Config()
        base_ms = {
            "regime_4h": "bearish",
            "ema20_4h": 0.11,
            "ema50_4h": 0.10,
            "high_72h": 0.14,
            "bar4h_change_pct": -4.0,
            "two_4h_below_ema20": True,
            "two_4h_below_ema50": True,
            "ls_change_48h_pct": 45.0,
            "tls_change_48h_pct": 2.0,
            "oi_change_48h_pct": -22.0,
            "oi_change_24h_pct": -3.5,  # 24h unwind already cooled (> -8%)
        }
        # 1) Stale 48h unwind with cooled 24h OI -> downgraded from P0 to P1
        snap_cooled = _snap(symbol="SKYAI", price=0.085, low_30d=0.04, high_30d=0.14)
        snap_cooled.extra_signals["microstructure"] = dict(base_ms)
        res_cooled = scorer.evaluate(snap_cooled, [], cfg)
        self.assertEqual(res_cooled.tier, "P1")
        self.assertTrue(res_cooled.dampened_from_p0)

        # 2) Still actively unwinding over 24h (oi_24h <= -8%) -> remains P0
        snap_active = _snap(symbol="SKYAI", price=0.085, low_30d=0.04, high_30d=0.14)
        snap_active.extra_signals["microstructure"] = {**base_ms, "oi_change_24h_pct": -10.5}
        self.assertEqual(scorer.evaluate(snap_active, [], cfg).tier, "P0")

        # 3) Cooled 24h OI BUT severe 1h on-chain inflow present -> remains P0
        snap_oc = _snap(
            symbol="SKYAI",
            price=0.085,
            low_30d=0.04,
            high_30d=0.14,
            onchain={"realized_1h_pct": 0.45, "realized_1h_usd": 180_000.0},
        )
        snap_oc.extra_signals["microstructure"] = dict(base_ms)
        self.assertEqual(scorer.evaluate(snap_oc, [], cfg).tier, "P0")

        # 4) 48h OI negative BUT 24h OI reversed >= +15% below EMA50 (short waterfall) -> remains P0
        snap_wf = _snap(symbol="SKYAI", price=0.085, low_30d=0.04, high_30d=0.14)
        snap_wf.extra_signals["microstructure"] = {**base_ms, "oi_change_24h_pct": 20.0}
        res_wf = scorer.evaluate(snap_wf, [], cfg)
        self.assertEqual(res_wf.tier, "P0")
        self.assertIn("oi_native_short_waterfall", [f.code for f in res_wf.factors])

    def test_v22_memory_only_high_zone_p0_requires_24h_new_low_or_24h_capital_accel(self) -> None:
        scorer = RiskScorer()
        cfg = Layer1Config()
        # Memory-only high zone: high_72h/low_30d = 2.16x >= 1.8x, but current price/low_30d = 1.75x < 1.8x
        base_ms = {
            "regime_4h": "bearish",
            "ema20_4h": 0.0095,
            "ema50_4h": 0.0092,
            "high_72h": 0.0108,
            "low_24h": 0.00850,
            "prior_24h_low_close": 0.00865,
            "bar4h_change_pct": -3.0,
            "two_4h_below_ema20": True,
            "ls_change_48h_pct": 60.0,
            "tls_change_48h_pct": 5.0,
            "oi_change_48h_pct": -24.0,
            "oi_change_24h_pct": -9.0,  # <= -8% (passes Fix 1) but > -12% (not 24h accel)
        }
        # 1) Consolidating above 24h low without 24h capital acceleration -> stays P1
        snap_flat = _snap(symbol="FOUR", price=0.00876, low_30d=0.005, high_30d=0.0108)
        snap_flat.extra_signals["microstructure"] = dict(base_ms)
        res_flat = scorer.evaluate(snap_flat, [], cfg)
        self.assertEqual(res_flat.tier, "P1")
        self.assertTrue(res_flat.dampened_from_p0)

        # 2) Breaking to fresh 24h new low (<= low_24h * 1.01) -> upgrades to P0
        snap_low = _snap(symbol="FOUR", price=0.00852, low_30d=0.005, high_30d=0.0108)
        snap_low.extra_signals["microstructure"] = dict(base_ms)
        self.assertEqual(scorer.evaluate(snap_low, [], cfg).tier, "P0")

        # 3) Price above 24h low BUT acute 24h OI unwind (<= -12%) -> upgrades to P0
        snap_accel = _snap(symbol="FOUR", price=0.00876, low_30d=0.005, high_30d=0.0108)
        snap_accel.extra_signals["microstructure"] = {**base_ms, "oi_change_24h_pct": -14.5}
        self.assertEqual(scorer.evaluate(snap_accel, [], cfg).tier, "P0")


class TestQuietHoursAndTierCooldowns(unittest.TestCase):
    def test_beijing_quiet_hours_00_to_09_only_p0_pushes(self) -> None:
        # 19:00 UTC = 03:00 Beijing Time (inside 00:00-09:00 quiet window)
        clock = _FakeClock(datetime(2026, 12, 24, 19, 0, tzinfo=timezone.utc))
        channel = _RecordingChannel()
        l2 = _CountingLayer2Handler()
        cfg = Layer3Config(
            cooldown_minutes=30,
            p1_cooldown_minutes=15,
            p0_cooldown_minutes=10,
            p0_bypass_layer2=True,
            quiet_hours_enabled=True,
            quiet_hours_start_bj=0,
            quiet_hours_end_bj=9,
            decision_log_path=None,
        )
        manager = Layer3AlertManager(
            cfg,
            cooldown_manager=CooldownManager(30, now_fn=clock),
            channel=channel,
            dry_run=False,
            now_fn=clock,
        )
        pipeline = MonitorPipeline(l2, manager)

        # Boundary checks
        self.assertTrue(manager.is_quiet_hours(datetime(2026, 12, 24, 16, 0, tzinfo=timezone.utc)))   # 00:00 BJ
        self.assertTrue(manager.is_quiet_hours(datetime(2026, 12, 25, 0, 59, tzinfo=timezone.utc)))   # 08:59 BJ
        self.assertFalse(manager.is_quiet_hours(datetime(2026, 12, 25, 1, 0, tzinfo=timezone.utc)))   # 09:00 BJ
        self.assertFalse(manager.is_quiet_hours(datetime(2026, 12, 24, 15, 59, tzinfo=timezone.utc))) # 23:59 BJ

        # At 03:00 BJ: P2 suppressed, L2 NOT called
        out_p2 = pipeline.handle_trigger(_event_with_tier("CATI", "P2"))
        self.assertEqual(out_p2.decision.status, "suppressed_quiet_hours")
        self.assertFalse(out_p2.decision.alert_sent)
        self.assertEqual(l2.calls, 0)

        # At 03:00 BJ: P1 suppressed, L2 NOT called
        out_p1 = pipeline.handle_trigger(_event_with_tier("CATI", "P1", score=3))
        self.assertEqual(out_p1.decision.status, "suppressed_quiet_hours")
        self.assertFalse(out_p1.decision.alert_sent)
        self.assertEqual(l2.calls, 0)

        # At 03:00 BJ: P0 BREAKS THROUGH quiet hours AND bypasses L2 fast-path!
        out_p0 = pipeline.handle_trigger(_event_with_tier("CATI", "P0", score=6))
        self.assertEqual(out_p0.decision.status, "sent")
        self.assertTrue(out_p0.decision.alert_sent)
        self.assertEqual(out_p0.decision.priority, "P0")
        self.assertEqual(l2.calls, 0)  # P0 fast-path bypassed L2
        self.assertEqual(len(channel.sent), 1)
        self.assertIn("🚨【清仓/避险】CATI", channel.sent[0][1])
        self.assertIn("3/3 维共振", channel.sent[0][1])

        # Advance 6 hours to 09:00 BJ (01:00 UTC) -> P2 resumes normal push
        clock.advance(minutes=360)
        out_day = pipeline.handle_trigger(_event_with_tier("CATI", "P2"))
        self.assertEqual(out_day.decision.status, "sent")
        self.assertEqual(l2.calls, 1)

    def test_p1_and_p0_penetrate_p2_cooldown_with_separate_windows(self) -> None:
        # 06:00 UTC = 14:00 Beijing Time (daytime, outside quiet window)
        clock = _FakeClock(datetime(2026, 12, 25, 6, 0, tzinfo=timezone.utc))
        channel = _RecordingChannel()
        l2 = _CountingLayer2Handler()
        cfg = Layer3Config(
            cooldown_minutes=30,
            p1_cooldown_minutes=15,
            p0_cooldown_minutes=10,
            p0_bypass_layer2=True,
            quiet_hours_enabled=True,
            decision_log_path=None,
        )
        manager = Layer3AlertManager(
            cfg,
            cooldown_manager=CooldownManager(30, now_fn=clock),
            channel=channel,
            dry_run=False,
            now_fn=clock,
        )
        pipeline = MonitorPipeline(l2, manager)

        # 14:00 -> P2 sends (enters 30m P2 cooldown)
        self.assertTrue(pipeline.handle_trigger(_event_with_tier("LAB", "P2")).decision.alert_sent)
        self.assertEqual(l2.calls, 1)

        # 14:05 -> P2 suppressed by 30m P2 cooldown
        clock.advance(minutes=5)
        out_p2_dup = pipeline.handle_trigger(_event_with_tier("LAB", "P2"))
        self.assertEqual(out_p2_dup.decision.status, "suppressed_cooldown")
        self.assertEqual(l2.calls, 1)

        # 14:05 -> P1 PENETRATES P2 cooldown! (runs L2, enters 15m P1 cooldown)
        out_p1 = pipeline.handle_trigger(_event_with_tier("LAB", "P1", score=4))
        self.assertTrue(out_p1.decision.alert_sent)
        self.assertEqual(l2.calls, 2)
        self.assertIn("⚠️【警惕/收紧止损】LAB", channel.sent[-1][1])

        # 14:10 -> second P1 suppressed by 15m P1 cooldown
        clock.advance(minutes=5)
        self.assertEqual(
            pipeline.handle_trigger(_event_with_tier("LAB", "P1", score=4)).decision.status,
            "suppressed_cooldown",
        )

        # 14:10 -> P0 PENETRATES BOTH P2 and P1 cooldowns! (bypasses L2, enters 10m P0 cooldown)
        out_p0 = pipeline.handle_trigger(_event_with_tier("LAB", "P0", score=7))
        self.assertTrue(out_p0.decision.alert_sent)
        self.assertEqual(l2.calls, 2)  # fast-path did not increment L2 calls
        self.assertIn("🚨【清仓/避险】LAB", channel.sent[-1][1])

        # 14:15 -> second P0 suppressed by 10m P0 cooldown
        clock.advance(minutes=5)
        self.assertEqual(
            pipeline.handle_trigger(_event_with_tier("LAB", "P0", score=7)).decision.status,
            "suppressed_cooldown",
        )

        # 14:21 (11m after P0, 21m after P2) -> P0 can fire again, while P2 is still cooled down!
        clock.advance(minutes=6)
        self.assertTrue(pipeline.handle_trigger(_event_with_tier("LAB", "P0", score=7)).decision.alert_sent)
        self.assertEqual(
            pipeline.handle_trigger(_event_with_tier("LAB", "P2")).decision.status,
            "suppressed_cooldown",
        )

    def test_event_merge_4h_p0_suppresses_lower_tiers_and_allows_minus_20pct_step(self) -> None:
        """Default 4h P0 merge blocks P1/P2 follow-up spam and breaks through on fresh -20% price drop."""
        clock = _FakeClock(datetime(2026, 12, 28, 6, 0, tzinfo=timezone.utc))
        channel = _RecordingChannel()
        l2 = _CountingLayer2Handler()
        cfg = Layer3Config(
            cooldown_minutes=30,
            p1_cooldown_minutes=120,
            p0_cooldown_minutes=240,
            p0_price_step_breakthrough_pct=20.0,
            p0_bypass_layer2=True,
            quiet_hours_enabled=False,
            decision_log_path=None,
        )
        manager = Layer3AlertManager(
            cfg,
            cooldown_manager=CooldownManager(30, now_fn=clock),
            channel=channel,
            dry_run=False,
            now_fn=clock,
        )
        pipeline = MonitorPipeline(l2, manager)

        ev_p0 = _event_with_tier("SKYAI", "P0", score=6)
        ev_p0.snapshot.price = 0.080
        self.assertTrue(pipeline.handle_trigger(ev_p0).decision.alert_sent)

        # 5m later: P1 and P2 on the same coin are suppressed by the recent P0!
        clock.advance(minutes=5)
        self.assertEqual(
            pipeline.handle_trigger(_event_with_tier("SKYAI", "P1", score=4)).decision.status,
            "suppressed_cooldown",
        )
        self.assertEqual(
            pipeline.handle_trigger(_event_with_tier("SKYAI", "P2")).decision.status,
            "suppressed_cooldown",
        )

        # 30m later: another P0 at -10% ($0.072) stays merged inside 4h window
        clock.advance(minutes=25)
        ev_p0_mild = _event_with_tier("SKYAI", "P0", score=6)
        ev_p0_mild.snapshot.price = 0.072
        self.assertEqual(pipeline.handle_trigger(ev_p0_mild).decision.status, "suppressed_cooldown")

        # 45m later: fresh -25% step breakdown ($0.060) breaks through the 4h merge window!
        clock.advance(minutes=15)
        ev_p0_step = _event_with_tier("SKYAI", "P0", score=6)
        ev_p0_step.snapshot.price = 0.060
        self.assertTrue(pipeline.handle_trigger(ev_p0_step).decision.alert_sent)


if __name__ == "__main__":
    unittest.main()
