"""Isolated checks for exit scoring, execution and delivery."""
import unittest
from datetime import datetime, timedelta, timezone
from threading import Event
from unittest.mock import Mock

from config.settings import Layer1Config, Layer3Config
from config.watchlist import CoinConfig
from layer1.detector import AnomalyDetector
from layer3.alert_manager import Layer3AlertManager
from layer3.paper_trader import PaperTradingSimulator, PerpPosition
from utils.models import MarketSnapshot
from utils.pipeline import MonitorPipeline


class ExitControls(unittest.TestCase):
    def setUp(self):
        self.coin = CoinConfig("TEST", "TESTUSDT")
        self.now = datetime(2026, 1, 1, 17, tzinfo=timezone.utc)
        self.detector = AnomalyDetector(Layer1Config(), rules=[])
        self.sim = PaperTradingSimulator(state_path=None, trade_log_path=None)
        self.sim.on_snapshot(self.coin, self.snapshot())
        self.pos = self.sim.positions["TEST"]

    def snapshot(
        self,
        price=100,
        status="normal",
        premium=0,
        flow=30000,
        *,
        two_4h_below_ema20=False,
        gls_surge=0.0,
        oi_48h=0.0,
        regime_4h="bullish",
    ):
        self.now += timedelta(minutes=1)
        return MarketSnapshot(
            "TEST", "TESTUSDT", self.now, price, 100000, 10000000, 10000,
            low_30d=30, funding_rate=0.0006, long_short_ratio=1.0,
            extra_signals={
                "microstructure": {
                    "regime_4h": regime_4h,
                    "bar15m_classification": "none",
                    "two_4h_below_ema20": two_4h_below_ema20,
                    "ls_change_48h_pct": gls_surge,
                    "oi_change_48h_pct": oi_48h,
                },
                "onchain_flow": {"realized_24h_live_usd": 300000, "realized_1h_usd": flow},
                "cross_exchange_spot": {"status": status, "effective_premium_pct": premium},
            },
        )

    def test_background_only_and_missing_confirmation(self):
        # Background-only (realized_24h + funding + high zone) stays P2 (no weak-factor P0 padding!);
        # 2/3 dims -> P1; 3/3 dims or critical CX dump + confirmation -> P0!
        for change, expected, expect_ts in [
            ({}, "P2", True),
            ({"two_4h_below_ema20": True, "gls_surge": 30.0, "regime_4h": "bearish"}, "P1", False),
            ({"two_4h_below_ema20": True, "gls_surge": 30.0, "flow": 160000, "regime_4h": "bearish"}, "P0", False),
            ({"premium": 8, "flow": 160000}, "P0", False),
        ]:
            with self.subTest(change=change):
                s = self.snapshot(**change)
                self.detector.evaluate(self.coin, s)
                risk = s.extra_signals["risk_assessment"]
                self.assertEqual(risk["tier"], expected)
                self.assertEqual(risk["trend_supported"], expect_ts)
                if expected == "P0":
                    self.assertTrue(s.extra_signals["launch_assessment"]["vetoed"])

    def test_escalation_during_cooldown_and_quiet_hours(self):
        manager = Layer3AlertManager(
            Layer3Config(cooldown_state_path=None, decision_log_path=None),
            dry_run=True, now_fn=lambda: self.now,
        )
        handler = Mock()
        pipeline = MonitorPipeline(handler, manager)
        initial = self.snapshot(flow=160000, two_4h_below_ema20=True, gls_surge=30.0, regime_4h="bearish")
        first = self.detector.evaluate(self.coin, initial)
        self.assertEqual(first.priority, "P0")
        pipeline.handle_trigger(first)
        self.assertTrue(manager.is_in_cooldown_for_event(first)[0])
        self.sim.on_snapshot(self.coin, initial, first)
        self.assertAlmostEqual(self.pos.qty, 250)
        self.assertFalse(self.sim.on_snapshot(self.coin, initial))
        hard = self.snapshot(premium=15)
        escalation = self.detector.evaluate(self.coin, hard)
        self.assertFalse(manager.is_in_cooldown_for_event(escalation)[0])
        pipeline.handle_trigger(escalation)
        self.assertTrue(manager.is_in_cooldown_for_event(escalation)[0])
        self.assertTrue(manager.is_in_cooldown_for_event(first)[0])
        handler.assert_not_called()
        self.sim.on_snapshot(self.coin, hard)
        self.assertEqual(self.pos.qty, 0)

    def test_trailing_confirmation_and_no_second_sale(self):
        self.pos.peak_price = 250
        s = self.snapshot(price=175)
        s.funding_rate = 0
        s.extra_signals["onchain_flow"]["realized_24h_live_usd"] = 0
        self.detector.evaluate(self.coin, s)
        self.assertFalse(self.sim.on_snapshot(self.coin, s))
        s.extra_signals["microstructure"]["bar15m_classification"] = "solid_breakdown"
        self.detector.evaluate(self.coin, s)
        self.sim.on_snapshot(self.coin, s)
        self.assertAlmostEqual(self.pos.qty, 100)
        self.assertFalse(self.sim.on_snapshot(self.coin, s))

    def test_drawdown_limit_and_persistence(self):
        self.pos.peak_price = 250
        s = self.snapshot(price=160)
        self.detector.evaluate(self.coin, s)
        self.sim.on_snapshot(self.coin, s)
        self.assertAlmostEqual(self.pos.qty, 100)
        restored = PerpPosition.from_dict(self.pos.to_dict())
        self.assertTrue(restored.trail_t1_done and restored.trail_t2_done)

    def test_async_upgrade_queued_while_first_delivery_pending(self):
        manager = Layer3AlertManager(
            Layer3Config(cooldown_state_path=None, decision_log_path=None),
            dry_run=True, now_fn=lambda: self.now,
        )
        first = self.detector.evaluate(
            self.coin,
            self.snapshot(flow=160000, two_4h_below_ema20=True, gls_surge=30.0, regime_4h="bearish"),
        )
        hard = self.detector.evaluate(self.coin, self.snapshot(premium=15))
        pipeline = MonitorPipeline(Mock(), manager, async_dispatch=True)
        gate = Event()
        try:
            pipeline._executor.submit(gate.wait, 3)
            for event in (first, hard, hard):
                pipeline.handle_trigger(event)
        finally:
            gate.set()
            pipeline.close()
        self.assertEqual(len(pipeline.outcomes), 2)
        self.assertTrue(manager.is_in_cooldown_for_event(hard)[0])

    def test_first_trail_defers_then_executes_once(self):
        self.pos.peak_price = 160
        s = self.snapshot(price=120)
        s.funding_rate = 0
        self.detector.evaluate(self.coin, s)
        self.assertFalse(self.sim.on_snapshot(self.coin, s))
        s.extra_signals["microstructure"]["regime_4h"] = "bearish"
        self.detector.evaluate(self.coin, s)
        self.sim.on_snapshot(self.coin, s)
        self.assertAlmostEqual(self.pos.qty, 250)
        self.assertFalse(self.sim.on_snapshot(self.coin, s))

    def test_score_only_escalation_and_restart(self):
        s = self.snapshot(flow=160000, two_4h_below_ema20=True, gls_surge=30.0, regime_4h="bearish")
        self.detector.evaluate(self.coin, s)
        self.sim.on_snapshot(self.coin, s)
        restored = PerpPosition.from_dict(self.pos.to_dict())
        self.sim.positions["TEST"] = restored
        self.assertFalse(self.sim.on_snapshot(self.coin, s))
        s = self.snapshot(
            flow=200000,
            two_4h_below_ema20=True,
            gls_surge=40.0,
            oi_48h=-25.0,
            regime_4h="bearish",
        )
        s.extra_signals["cross_exchange_spot"]["effective_premium_pct"] = 5.0
        self.detector.evaluate(self.coin, s)
        self.assertTrue(s.extra_signals["risk_assessment"]["hard_exit"])
        self.sim.on_snapshot(self.coin, s)
        self.assertEqual(restored.qty, 0)
