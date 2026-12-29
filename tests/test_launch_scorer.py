"""Unit tests for upgraded 0-100% LaunchScorer, 1x-spot entry planning, PNG pruning, and async dispatch."""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config.settings import Layer1Config, Layer3Config
from config.watchlist import CoinConfig
from layer1.detector import AnomalyDetector
from layer1.launch_scorer import LaunchScorer
from layer2.interface import TriggerHandler
from layer3.alert_manager import Layer3AlertManager
from layer3.card_renderer import build_alert_card_html, prune_old_cards
from layer3.channels import AlertChannel, DeliveryResult
from utils.models import AnomalyHit, Layer2Judgment, MarketSnapshot, TriggerEvent
from utils.pipeline import MonitorPipeline

NOW = datetime(2026, 12, 26, 10, 0, 0, tzinfo=timezone.utc)


def _snap(
    symbol: str = "CATI",
    *,
    price: float = 0.0387,
    quote_volume_24h: float = 10_000_000.0,
    open_interest: float = 200_000_000.0,
    open_interest_value: float = 8_000_000.0,
    long_short_ratio: float | None = 1.15,
    top_trader_ls: float | None = 1.55,
    funding_rate: float | None = 0.00005,
    whale_short_avg: float | None = None,
    whale_short_qty: float | None = None,
    sm_net_1h: float | None = None,
    ms: dict | None = None,
    cx: dict | None = None,
    oc: dict | None = None,
    ts: datetime = NOW,
) -> MarketSnapshot:
    extra: dict = {}
    if ms is not None:
        extra["microstructure"] = ms
    if cx is not None:
        extra["cross_exchange_spot"] = cx
    if oc is not None:
        extra["onchain_flow"] = oc
    return MarketSnapshot(
        symbol=symbol,
        binance_symbol=f"{symbol}USDT",
        timestamp=ts,
        price=price,
        volume_24h=quote_volume_24h / max(price, 1e-9),
        quote_volume_24h=quote_volume_24h,
        open_interest=open_interest,
        open_interest_value=open_interest_value,
        long_short_ratio=long_short_ratio,
        top_trader_long_short_ratio=top_trader_ls,
        funding_rate=funding_rate,
        whale_short_avg_price=whale_short_avg,
        whale_short_qty=whale_short_qty,
        smart_money_net_1h_usd=sm_net_1h,
        extra_signals=extra,
    )


class TestLaunchScorerAndOptimizations(unittest.TestCase):
    def test_sleeping_multi_month_base_is_silent_base_watch_no_alert(self) -> None:
        scorer = LaunchScorer()
        # FOLKS-like static base: extreme OI/Vol 6.86x, tight ribbon, but sleeping volume (0.62x 7d)
        snap = _snap(
            "FOLKS",
            price=2.65,
            long_short_ratio=1.20,
            top_trader_ls=1.60,
            ms={
                "oi_to_24h_vol_ratio": 6.86,
                "peak_oi_to_24h_vol_ratio": 6.86,
                "regime_4h": "bullish",
                "ema_ribbon_gap_pct": 3.2,
                "bar4h_change_pct": 0.8,
                "bar4h_vol_mult_7d": 0.62,
                "vol_24h_vs_7d_ratio": 0.62,
                "washout_low_72h": 2.40,
            },
        )
        res = scorer.evaluate(snap)
        self.assertEqual(res.stage, "BASE_WATCH")
        self.assertFalse(res.should_alert)

        # Detector must NOT emit a push alert for silent BASE_WATCH
        det = AnomalyDetector(Layer1Config(), rules=[])
        coin = CoinConfig(symbol="FOLKS", binance_symbol="FOLKSUSDT")
        self.assertIsNone(det.evaluate(coin, snap))

    def test_pre_liftoff_catches_cati_early_wakeup_with_spot_plan(self) -> None:
        scorer = LaunchScorer()
        # CATI 12-23 04:00 early wakeup: +8.2%, 3.6x 7d vol, ribbon 1.69%, broke 7d high, oi/vol 0.88x
        snap = _snap(
            "CATI",
            price=0.0387,
            long_short_ratio=1.24,
            top_trader_ls=1.55,
            ms={
                "oi_to_24h_vol_ratio": 0.88,
                "peak_oi_to_24h_vol_ratio": 2.82,
                "regime_4h": "bullish",
                "ema20_4h": 0.0362,
                "ema50_4h": 0.0356,
                "ema_ribbon_gap_pct": 1.69,
                "high_7d": 0.0380,
                "broke_7d_high": True,
                "broke_3d_high": True,
                "bar4h_open": 0.0358,
                "bar4h_close": 0.0387,
                "bar4h_change_pct": 8.2,
                "bar4h_vol_mult_7d": 3.6,
                "oi_change_4h_pct": 5.5,
                "oi_change_12h_pct": 9.2,
                "ls_change_4h_pct": -0.3,
                "washout_low_72h": 0.03388,
            },
        )
        res = scorer.evaluate(snap)
        self.assertTrue(res.should_alert)
        self.assertIn(res.stage, {"PRE_LIFTOFF", "IGNITION"})
        self.assertGreaterEqual(res.confidence_pct, 70)
        self.assertIsNotNone(res.entry_plan)
        assert res.entry_plan is not None
        self.assertIsNotNone(res.entry_plan.stop_loss_pct)
        self.assertLess(res.entry_plan.invalidation_price or 999, 0.03388)

    def test_ignition_catches_full_squeeze_breakout_above_85_pct(self) -> None:
        scorer = LaunchScorer()
        snap = _snap(
            "IDOL",
            price=0.0315,
            long_short_ratio=0.87,
            top_trader_ls=1.56,
            whale_short_avg=0.0230,
            whale_short_qty=20_000_000.0,
            ms={
                "oi_to_24h_vol_ratio": 0.50,
                "peak_oi_to_24h_vol_ratio": 2.50,
                "regime_4h": "bullish",
                "ema20_4h": 0.0285,
                "ema50_4h": 0.0279,
                "ema_ribbon_gap_pct": 2.1,
                "high_7d": 0.0305,
                "broke_7d_high": True,
                "bar4h_open": 0.0295,
                "bar4h_close": 0.0315,
                "bar4h_change_pct": 6.8,
                "bar4h_vol_mult_7d": 8.2,
                "oi_change_4h_pct": 14.2,
                "oi_change_12h_pct": 18.0,
                "ls_change_4h_pct": -18.4,
                "washout_low_72h": 0.023333,
            },
        )
        res = scorer.evaluate(snap)
        self.assertEqual(res.stage, "IGNITION")
        self.assertTrue(res.should_alert)
        self.assertGreaterEqual(res.confidence_pct, 85)

    def test_idol_fake_breakout_and_hmstr_retail_crowding_are_blocked(self) -> None:
        scorer = LaunchScorer()
        # Case 1: IDOL 12-15 fake breakout (+20.4%, OI only +2.9%, retail LS 1.92 rising)
        idol_trap = scorer.evaluate(
            _snap(
                "IDOL",
                price=0.031969,
                long_short_ratio=1.92,
                top_trader_ls=1.59,
                ms={
                    "regime_4h": "bullish",
                    "bar4h_open": 0.026546,
                    "bar4h_close": 0.031969,
                    "bar4h_change_pct": 20.4,
                    "bar4h_vol_mult_7d": 4.1,
                    "oi_change_4h_pct": 2.9,
                    "oi_change_12h_pct": -1.5,
                    "ls_change_4h_pct": 3.2,
                },
            )
        )
        self.assertFalse(idol_trap.should_alert)
        self.assertTrue(idol_trap.fake_breakout_trap)

        # Case 2: HMSTR crowded retail chasing (retail LS 2.29 >> top LS 1.57)
        hmstr_trap = scorer.evaluate(
            _snap(
                "HMSTR",
                price=0.0025,
                long_short_ratio=2.29,
                top_trader_ls=1.57,
                ms={
                    "regime_4h": "bullish",
                    "ema_ribbon_gap_pct": 2.27,
                    "bar4h_change_pct": 6.0,
                    "bar4h_vol_mult_7d": 3.84,
                    "oi_change_4h_pct": 4.0,
                },
            )
        )
        self.assertFalse(hmstr_trap.should_alert)
        self.assertTrue(hmstr_trap.fake_breakout_trap)

    def test_safety_veto_blocks_launch_when_external_spot_dumps_or_p0(self) -> None:
        scorer = LaunchScorer()
        base_ms = {
            "regime_4h": "bullish",
            "ema_ribbon_gap_pct": 2.0,
            "broke_7d_high": True,
            "bar4h_open": 1.70,
            "bar4h_close": 2.10,
            "bar4h_change_pct": 23.0,
            "bar4h_vol_mult_7d": 5.0,
            "oi_change_4h_pct": 21.4,
            "ls_change_4h_pct": -15.0,
        }
        veto_cx = scorer.evaluate(
            _snap(
                "EVAA",
                price=2.10,
                ms=base_ms,
                cx={"status": "warn", "effective_premium_pct": 6.5, "lead_venue": "Gate"},
            )
        )
        self.assertTrue(veto_cx.vetoed)
        self.assertFalse(veto_cx.should_alert)

        veto_p0 = scorer.evaluate(
            _snap("EVAA", price=2.10, ms=base_ms),
            risk_assessment={"tier": "P0", "score": 8},
        )
        self.assertTrue(veto_p0.vetoed)
        self.assertFalse(veto_p0.should_alert)

    def test_detector_emits_high_conf_launch_with_dedup_and_renders_card_banner(self) -> None:
        det = AnomalyDetector(Layer1Config(), rules=[])
        coin = CoinConfig(symbol="SKYAI", binance_symbol="SKYAIUSDT")
        s1 = _snap(
            "SKYAI",
            price=0.0653,
            long_short_ratio=0.91,
            top_trader_ls=1.35,
            whale_short_avg=0.061,
            whale_short_qty=10_000_000.0,
            ms={
                "oi_to_24h_vol_ratio": 0.23,
                "peak_oi_to_24h_vol_ratio": 1.75,
                "regime_4h": "bullish",
                "ema_ribbon_gap_pct": 3.5,
                "broke_7d_high": True,
                "bar4h_open": 0.05714,
                "bar4h_close": 0.0653,
                "bar4h_change_pct": 14.3,
                "bar4h_vol_mult_7d": 6.2,
                "oi_change_4h_pct": 14.0,
                "oi_change_12h_pct": 28.0,
                "ls_change_4h_pct": -22.0,
                "washout_low_72h": 0.04812,
            },
            ts=NOW,
        )
        ev1 = det.evaluate(coin, s1)
        self.assertIsNotNone(ev1)
        assert ev1 is not None
        self.assertEqual(ev1.priority, "P1")
        self.assertTrue(any(h.rule_name in {"launch_pre_liftoff", "launch_ignition"} for h in ev1.anomalies))

        # 5 minutes later with same stage/confidence -> deduplicated
        s2 = _snap(
            "SKYAI",
            price=0.0655,
            long_short_ratio=0.91,
            top_trader_ls=1.35,
            whale_short_avg=0.061,
            whale_short_qty=10_000_000.0,
            ms=dict(s1.extra_signals["microstructure"]),
            ts=NOW + timedelta(minutes=5),
        )
        self.assertIsNone(det.evaluate(coin, s2))

        # 25h later WITHOUT pulling back to 4H EMA20 -> still deduplicated (no top chasing!)
        ms_chase = dict(s1.extra_signals["microstructure"])
        ms_chase["ema20_4h"] = 0.058
        ms_chase["bar4h_low"] = 0.066
        s3 = _snap(
            "SKYAI",
            price=0.072,
            long_short_ratio=0.91,
            top_trader_ls=1.35,
            ms=ms_chase,
            ts=NOW + timedelta(hours=25),
        )
        self.assertIsNone(det.evaluate(coin, s3))

        # Pullback touching EMA20 followed by fresh wakeup after 24h -> allowed!
        ms_retest = dict(ms_chase)
        ms_retest["bar4h_change_pct"] = -2.0
        ms_retest["bar4h_vol_mult_7d"] = 1.0
        ms_retest["bar4h_low"] = 0.0575
        det.evaluate(coin, _snap("SKYAI", price=0.0582, ms=ms_retest, ts=NOW + timedelta(hours=26)))
        s4 = _snap(
            "SKYAI",
            price=0.066,
            long_short_ratio=0.91,
            top_trader_ls=1.35,
            whale_short_avg=0.061,
            whale_short_qty=10_000_000.0,
            ms=dict(s1.extra_signals["microstructure"]),
            ts=NOW + timedelta(hours=30),
        )
        self.assertIsNotNone(det.evaluate(coin, s4))

        html_doc, _ = build_alert_card_html("SKYAI", s1, anomalies=ev1.anomalies)
        self.assertIn("无杠杆现货买点区间", html_doc)
        self.assertIn("置信度依据", html_doc)

    def test_prune_old_cards_bounds_file_count_and_age(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            now_ts = time.time()
            for i in range(10):
                p = d / f"card_{i}.png"
                p.write_bytes(b"pngdata")
                os.utime(p, (now_ts - i * 60, now_ts - i * 60))
            removed = prune_old_cards(d, keep_latest=4, max_age_hours=24.0)
            self.assertEqual(removed, 6)
            remaining = sorted(p.name for p in d.glob("*.png"))
            self.assertEqual(remaining, ["card_0.png", "card_1.png", "card_2.png", "card_3.png"])

    def test_async_pipeline_dispatches_non_blocking_and_dedups_inflight(self) -> None:
        started = threading.Event()
        release = threading.Event()

        class _SlowL2(TriggerHandler):
            def __init__(self) -> None:
                self.calls = 0

            def handle_trigger(self, event: TriggerEvent) -> Layer2Judgment:
                self.calls += 1
                started.set()
                release.wait(timeout=2.0)
                return Layer2Judgment(
                    event_id=event.event_id,
                    symbol=event.symbol,
                    passed=True,
                    reason="放量确认偏多",
                    sentiment="bullish",
                    confidence=0.85,
                )

        class _StubChan(AlertChannel):
            def __init__(self) -> None:
                self.sent = 0

            @property
            def name(self) -> str:
                return "stub"

            def send(self, symbol: str, message: str, *, metadata=None) -> DeliveryResult:
                self.sent += 1
                return DeliveryResult(True, "stub", "ok")

        l2 = _SlowL2()
        chan = _StubChan()
        with tempfile.TemporaryDirectory() as tmp:
            l3 = Layer3AlertManager(
                Layer3Config(
                    quiet_hours_enabled=False,
                    decision_log_path=None,
                    cooldown_state_path=Path(tmp) / "cd.json",
                ),
                channel=chan,
                dry_run=False,
            )
            pipe = MonitorPipeline(l2, l3, async_dispatch=True)
            hit = AnomalyHit("launch_ignition", "launch_confidence_pct", 90.0, 0.0, 85.0, "high", "test")
            ev = TriggerEvent("SKYAI", "SKYAIUSDT", _snap(), [hit], priority="P1")
            try:
                t0 = time.monotonic()
                pipe.handle_trigger(ev)
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 0.3)
                self.assertTrue(started.wait(timeout=1.0))
                pipe.handle_trigger(ev)
                release.set()
            finally:
                pipe.close(wait=True)

        self.assertEqual(l2.calls, 1)
        self.assertEqual(chan.sent, 1)

    def test_provider_key_contract_end_to_end(self) -> None:
        """Guard against signal-key mismatches between real providers and scorers."""
        from config.settings import CrossExchangeConfig, OnChainConfig
        from layer1.cross_exchange import CrossExchangeSignalProvider
        from layer1.cycle_stage import CycleStageSignalProvider
        from layer1.microstructure import MicrostructureSignalProvider
        from layer1.onchain import OnChainSignalProvider

        cx_key = CrossExchangeSignalProvider(CrossExchangeConfig()).name
        oc_key = OnChainSignalProvider(OnChainConfig()).name
        ms_key = MicrostructureSignalProvider().name
        cs_key = CycleStageSignalProvider().name
        self.assertEqual((cx_key, oc_key, ms_key, cs_key), ("cross_exchange_spot", "onchain_flow", "microstructure", "cycle_stage"))

        det = AnomalyDetector(Layer1Config(), rules=[])
        snap = _snap(
            "EVAA",
            price=17.5,
            long_short_ratio=1.8,
            funding_rate=0.0008,
        )
        snap.low_30d = 1.1
        snap.extra_signals[cx_key] = {
            "status": "critical",
            "effective_premium_pct": 9.5,
            "worst_major_premium_pct": 9.5,
            "lead_venue": "Gate",
            "lead_price": 15.98,
        }
        snap.extra_signals[oc_key] = {
            "chain": "bsc",
            "realized_1h_usd": 180_000.0,
            "realized_1h_pct": 0.35,
            "cex_inflow_usd": 180_000.0,
            "cex_inflow_pct": 0.35,
            "window_24h": {
                "realized_usd": 220_000.0,
                "realized_tokens": 12_571.0,
                "realized_pct": 0.42,
                "cex_inflow_usd": 180_000.0,
                "dex_sell_usd": 40_000.0,
                "hop2_realized_usd": 25_000.0,
                "redistributed_usd": 30_000.0,
                "external_inflow_usd": 0.0,
                "internal_shuffle_usd": 0.0,
            },
        }
        snap.extra_signals[ms_key] = {
            "regime_4h": "bullish",
            "bar4h_change_pct": 12.0,
            "bar4h_vol_mult_7d": 5.0,
            "oi_change_4h_pct": 20.0,
            "taker_sell_24h_usd": 9_500_000.0,
            "taker_sell_24h_tokens": 540_000.0,
            "taker_net_24h_usd": -1_200_000.0,
            "taker_sell_share_24h_pct": 54.5,
        }

        ev = det.evaluate(CoinConfig(symbol="EVAA", binance_symbol="EVAAUSDT"), snap)
        self.assertIsNotNone(ev)
        assert ev is not None
        self.assertEqual(ev.priority, "P0")
        risk_codes = {f["code"] for f in ev.extra_context["risk_assessment"]["factors"]}
        self.assertIn("cross_exchange_spot_dump", risk_codes)
        self.assertIn("onchain_cex_inflow", risk_codes)
        self.assertTrue(ev.extra_context["launch_assessment"]["vetoed"])
        self.assertFalse(ev.extra_context["launch_assessment"]["should_alert"])

        # End-to-end Layer 3 contract check: 24h outflow & futures taker sell render coherently
        mgr = Layer3AlertManager(Layer3Config(quiet_hours_enabled=False, decision_log_path=None), dry_run=True)
        jud = Layer2Judgment(ev.event_id, "EVAA", True, "链上出货与外所折价共振", "bearish", 0.95)
        cap, _ = mgr.format_plain_caption(ev, jud)
        self.assertLessEqual(len(cap), 1024)
        self.assertIn("链上已变现 22.00万U", cap)
        self.assertIn("合约主卖 950万U(净-120万U)", cap)
        html_doc, _ = build_alert_card_html("EVAA", snap, anomalies=ev.anomalies, tier=ev.priority)
        self.assertIn("24h 链上总出货与资金分列", html_doc)
        self.assertIn("合约 24h 主卖 / 净流", html_doc)

    def test_folks_highlight_precision_trigger_basis_and_sleepy_funding_guard(self) -> None:
        """Exact regression test for FOLKS screenshot: no ghost highlights + explicit trigger value."""
        from layer1.microstructure import ConcentrationFundingRule
        from layer3.card_renderer import _detect_highlights, _detect_trigger_rows

        # Replicate exact FOLKS 21:27 snapshot: +0.0605% FR, -1.95% 24h, taker=0.39, short underwater -14.3%, SM 1h +$255
        snap = _snap(
            "FOLKS",
            price=2.669,
            quote_volume_24h=1_141_800.0,
            open_interest_value=7_019_200.0,
            long_short_ratio=2.11,
            top_trader_ls=1.40,
            funding_rate=0.000605,
            whale_short_avg=2.33546,
            whale_short_qty=179_000.0,
            sm_net_1h=255.0,
            ms={"oi_to_24h_vol_ratio": 6.15, "regime_4h": "bullish", "oi_change_12h_pct": -1.4},
        )
        snap.price_change_pct_24h = -1.95
        snap.low_30d = 2.085
        snap.taker_buy_sell_ratio = 0.39
        snap.interval_volume = 600.0

        # 1) Sleepy -1.95% coin at +0.0605% must NOT spam funding_extreme_high; +0.08% MUST still fire
        rule = ConcentrationFundingRule(cooldown_seconds=4 * 3600.0)
        coin = CoinConfig(symbol="FOLKS", binance_symbol="FOLKSUSDT")
        self.assertIsNone(rule.evaluate(snap, (), Layer1Config().thresholds, coin))
        snap_hot = _snap("FOLKS", price=2.669, funding_rate=0.00081)
        self.assertIsNotNone(rule.evaluate(snap_hot, (), Layer1Config().thresholds, coin))

        # 2) When funding_extreme_high DOES fire, ONLY 'funding' card & 'funding_rate' row highlight!
        hit = AnomalyHit(
            rule_name="funding_extreme_high",
            metric="funding_rate_pct",
            current_value=0.0605,
            baseline_value=0.01,
            threshold=0.06,
            severity="medium",
            description="Extreme positive funding +0.0605%",
            metadata={"funding_rate_pct": 0.0605, "funding_annualized_pct": 66.3},
        )
        risk_p2 = {"tier": "P2", "score": 1, "factors": [{"code": "elevated_positive_funding", "points": 1}]}
        hl = _detect_highlights([hit], snap, risk_p2)
        rows = _detect_trigger_rows([hit], risk_p2)
        self.assertEqual(hl, {"funding"})
        self.assertEqual(rows, {"funding_rate"})

        # 3) Both PNG card and Telegram caption explicitly tell user WHY and WHICH VALUE triggered!
        html_doc, _ = build_alert_card_html("FOLKS", snap, anomalies=[hit], risk=risk_p2)
        self.assertIn("⚡ 触发数值", html_doc)
        self.assertIn("+0.0605%", html_doc)
        self.assertIn("kv-row kv-hit", html_doc)
        self.assertNotIn("抛压/资金流出", html_doc)
        self.assertNotIn("空头贴成本线", html_doc)

        with tempfile.TemporaryDirectory() as tmp:
            mgr = Layer3AlertManager(
                Layer3Config(
                    quiet_hours_enabled=False,
                    decision_log_path=None,
                    cooldown_state_path=Path(tmp) / "cd.json",
                ),
                dry_run=True,
            )
            ev = TriggerEvent("FOLKS", "FOLKSUSDT", snap, [hit], priority="P2", extra_context={"risk_assessment": risk_p2})
            jud = Layer2Judgment(ev.event_id, "FOLKS", True, "正资费偏高注意洗多", "bearish", 0.8)
            caption, _ = mgr.format_plain_caption(ev, jud)
            self.assertIn("1. 触发数值：资金费率 +0.0605%", caption)

        # 4) Verify short_cost_breakout highlights whale_short + short_cost row
        sc_hit = AnomalyHit(
            rule_name="short_cost_breakout",
            metric="price_vs_short_avg",
            current_value=2.669,
            baseline_value=2.33546,
            threshold=2.33546,
            severity="high",
            description="Short cost breakout",
            metadata={"whale_short_avg_price": 2.33546, "whale_short_count": 46},
        )
        self.assertIn("whale_short", _detect_highlights([sc_hit], snap, {}))
        self.assertIn("short_cost", _detect_trigger_rows([sc_hit], {}))

    def test_single_bar_parabolic_trap_veto_and_short_covering_watch(self) -> None:
        scorer = LaunchScorer()
        # 1) Single-bar parabolic top >+20% with stagnant native OI (<+3%) -> hard trap veto
        star_top = scorer.evaluate(
            _snap(
                "STAR",
                price=0.045,
                long_short_ratio=1.20,
                top_trader_ls=1.40,
                ms={
                    "regime_4h": "bullish",
                    "bar4h_open": 0.032,
                    "bar4h_close": 0.045,
                    "bar4h_change_pct": 39.2,
                    "bar4h_vol_mult_7d": 5.5,
                    "oi_change_4h_pct": 1.5,
                    "oi_change_12h_pct": 1.8,
                },
            )
        )
        self.assertTrue(star_top.fake_breakout_trap)
        self.assertFalse(star_top.should_alert)
        self.assertIn("一柱顶", star_top.stage_label_zh)

        # 2) Short-covering breakout (volume+structure awake, native OI contracting < 0%)
        # -> gentle watch status (short_covering_watch=True), NOT pushed as strong chase buy!
        sc_watch = scorer.evaluate(
            _snap(
                "SKYAI",
                price=0.055,
                long_short_ratio=0.85,
                top_trader_ls=1.35,
                ms={
                    "regime_4h": "bullish",
                    "ema_ribbon_gap_pct": 3.0,
                    "broke_7d_high": True,
                    "low_7d": 0.042,
                    "bar4h_open": 0.047,
                    "bar4h_close": 0.055,
                    "bar4h_change_pct": 17.0,
                    "bar4h_vol_mult_7d": 4.2,
                    "oi_change_4h_pct": -6.0,
                    "oi_change_12h_pct": -14.0,
                    "ls_change_4h_pct": -10.0,
                },
            )
        )
        self.assertTrue(sc_watch.short_covering_watch)
        self.assertFalse(sc_watch.should_alert)
        self.assertEqual(sc_watch.stage, "BASE_WATCH")

        # 3) Overextended 1.40x..1.64x above 7d low applies -20% penalty; >= 1.65x forbids push!
        ext_mid = scorer.evaluate(
            _snap(
                "CATI",
                price=0.058,
                long_short_ratio=1.10,
                top_trader_ls=1.40,
                ms={
                    "regime_4h": "bullish",
                    "ema_ribbon_gap_pct": 3.0,
                    "broke_7d_high": True,
                    "low_7d": 0.036,
                    "bar4h_open": 0.053,  # 1.47x off 7d low -> -20% penalty
                    "bar4h_close": 0.058,
                    "bar4h_change_pct": 9.4,
                    "bar4h_vol_mult_7d": 3.0,
                    "oi_change_12h_pct": 10.0,
                },
            )
        )
        self.assertIn("extended_above_7d_low", {f.code for f in ext_mid.factors})

        ext_high = scorer.evaluate(
            _snap(
                "CATI",
                price=0.068,
                long_short_ratio=1.10,
                top_trader_ls=1.40,
                ms={
                    "regime_4h": "bullish",
                    "ema_ribbon_gap_pct": 3.0,
                    "broke_7d_high": True,
                    "low_7d": 0.036,
                    "bar4h_open": 0.062,  # 1.72x >= 1.65x -> overextended_watch, no push
                    "bar4h_close": 0.068,
                    "bar4h_change_pct": 9.6,
                    "bar4h_vol_mult_7d": 3.0,
                    "oi_change_12h_pct": 10.0,
                },
            )
        )
        self.assertTrue(ext_high.overextended_watch)
        self.assertFalse(ext_high.should_alert)

        # 4) Extreme single-bar spike >= +22% (NOT +97.4% regression) NEVER fires IGNITION even with huge OI!
        not_top = scorer.evaluate(
            _snap(
                "NOT",
                price=0.0004433,
                long_short_ratio=0.97,
                top_trader_ls=1.40,
                ms={
                    "regime_4h": "bullish",
                    "broke_7d_high": True,
                    "low_7d": 0.000215,
                    "bar4h_open": 0.0002246,
                    "bar4h_close": 0.0004433,
                    "bar4h_change_pct": 97.4,
                    "bar4h_vol_mult_7d": 330.0,
                    "oi_change_4h_pct": 354.0,
                    "oi_change_12h_pct": 347.0,
                    "ls_change_4h_pct": -55.0,
                },
            )
        )
        self.assertFalse(not_top.should_alert)
        self.assertTrue(not_top.overextended_watch)

        # 5) Low-OI breakout (oi_4h < 5% and oi_12h < 8%) blocked from PRE_LIFTOFF push
        no_oi = scorer.evaluate(
            _snap(
                "ZEST",
                price=0.11,
                long_short_ratio=1.05,
                top_trader_ls=1.45,
                ms={
                    "regime_4h": "bullish",
                    "ema_ribbon_gap_pct": 2.0,
                    "broke_7d_high": True,
                    "low_7d": 0.095,
                    "bar4h_open": 0.102,
                    "bar4h_close": 0.11,
                    "bar4h_change_pct": 7.8,
                    "bar4h_vol_mult_7d": 4.0,
                    "oi_change_4h_pct": 1.2,
                    "oi_change_12h_pct": 2.5,
                    "ls_change_4h_pct": -8.0,
                },
            )
        )
        self.assertFalse(no_oi.should_alert)

        # 6) Structurally high-GLS coin with falling GLS + strong native OI is NOT auto-vetoed
        high_gls_ok = scorer.evaluate(
            _snap(
                "DEMO",
                price=0.036,
                long_short_ratio=2.05,
                top_trader_ls=1.35,
                ms={
                    "regime_4h": "bullish",
                    "ema_ribbon_gap_pct": 2.5,
                    "broke_7d_high": True,
                    "low_7d": 0.029,
                    "bar4h_open": 0.032,
                    "bar4h_close": 0.036,
                    "bar4h_change_pct": 12.5,
                    "bar4h_vol_mult_7d": 5.0,
                    "oi_change_4h_pct": 9.0,
                    "oi_change_12h_pct": 16.0,
                    "ls_change_4h_pct": -8.0,
                },
            )
        )
        self.assertFalse(high_gls_ok.fake_breakout_trap)
        self.assertTrue(high_gls_ok.should_alert)

    def test_v22_low_7d_close_avoids_single_wick_false_penalty_while_blocking_solid_chase(self) -> None:
        scorer = LaunchScorer()
        common_ms = {
            "regime_4h": "bullish",
            "ema_ribbon_gap_pct": 4.0,
            "broke_7d_high": True,
            "bar4h_open": 0.057,
            "bar4h_close": 0.065,
            "bar4h_change_pct": 14.0,
            "bar4h_vol_mult_7d": 5.2,
            "oi_change_4h_pct": 14.0,
            "oi_change_12h_pct": 16.0,
            "ls_change_4h_pct": -8.0,
        }
        # 1) One-off deep washout wick (low_7d=0.036 -> 1.58x) vs solid close low (low_7d_close=0.044 -> 1.30x)
        # -> NO -20% overextension penalty, fires alert cleanly!
        wick_case = scorer.evaluate(
            _snap(
                "SKYAI",
                price=0.065,
                long_short_ratio=1.15,
                top_trader_ls=1.40,
                ms={**common_ms, "low_7d": 0.036, "low_7d_close": 0.044},
            )
        )
        self.assertTrue(wick_case.should_alert)
        self.assertNotIn("extended_above_7d_low", [f.code for f in wick_case.factors])

        # 2) Multi-day solid climb (low_7d_close=0.037 -> 1.54x >= 1.40x) -> still applies -20% penalty!
        solid_chase = scorer.evaluate(
            _snap(
                "CATI",
                price=0.065,
                long_short_ratio=1.15,
                top_trader_ls=1.40,
                ms={**common_ms, "low_7d": 0.036, "low_7d_close": 0.037},
            )
        )
        self.assertIn("extended_above_7d_low", [f.code for f in solid_chase.factors])

        # 3) Missing low_7d_close -> gracefully falls back to low_7d (0.036 -> 1.58x >= 1.40x)
        fallback = scorer.evaluate(
            _snap(
                "CATI",
                price=0.065,
                long_short_ratio=1.15,
                top_trader_ls=1.40,
                ms={**common_ms, "low_7d": 0.036},
            )
        )
        self.assertIn("extended_above_7d_low", [f.code for f in fallback.factors])


if __name__ == "__main__":
    unittest.main()
