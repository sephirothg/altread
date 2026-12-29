"""Unit tests for universal cycle stage classifier and dynamic milestone trigger."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from config.settings import Layer1Thresholds, Layer2Config, Layer3Config
from config.watchlist import CoinConfig
from layer1.cycle_stage import (
    CycleContext,
    CycleMilestoneRule,
    classify_cycle_stage,
)
from layer1.microstructure import ConcentrationFundingRule
from layer2.analyzer import Layer2Analyzer
from layer2.ollama_client import LLMClient
from layer3.alert_manager import Layer3AlertManager
from utils.models import AnomalyHit, Layer2Judgment, MarketSnapshot, TriggerEvent


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _snap(
    symbol: str,
    *,
    price: float,
    oi_usd: float = 10_000_000.0,
    vol_24h: float = 10_000_000.0,
    funding: float = 0.0001,
    retail_ls: float = 1.1,
    top_ls: float = 1.6,
    sm_1h: float = 20_000.0,
    sm_24h: float = 150_000.0,
    l_cnt: int = 90,
    l_win: int = 85,
    l_avg: float | None = None,
    l_oi_share: float = 25.0,
    regime_4h: str = "bullish",
) -> MarketSnapshot:
    return MarketSnapshot(
        symbol=symbol,
        binance_symbol=f"{symbol}USDT",
        timestamp=datetime(2026, 12, 26, 4, 0, tzinfo=timezone.utc),
        price=price,
        volume_24h=vol_24h / price,
        quote_volume_24h=vol_24h,
        open_interest=oi_usd / price,
        open_interest_value=oi_usd,
        funding_rate=funding,
        long_short_ratio=retail_ls,
        top_trader_long_short_ratio=top_ls,
        smart_money_net_1h_usd=sm_1h,
        smart_money_net_24h_usd=sm_24h,
        whale_long_count=l_cnt,
        whale_long_profit_count=l_win,
        whale_long_avg_price=l_avg or price * 0.85,
        whale_long_oi_share_pct=l_oi_share,
        extra_signals={"microstructure": {"regime_4h": regime_4h, "oi_to_24h_vol_ratio": round(oi_usd / vol_24h, 2)}},
    )


class TestCycleStageAndMilestones(unittest.TestCase):
    def test_classifies_distinct_cycle_stages_universally(self) -> None:
        # 1) Mid-cycle controlled markup (IDOL-like)
        s_mid = _snap("IDOL", price=0.029, oi_usd=20_000_000.0, vol_24h=16_000_000.0, l_cnt=98, l_win=97, l_avg=0.023, l_oi_share=32.0)
        cs_mid = classify_cycle_stage(s_mid, CycleContext(low_90d=0.00683, high_90d=0.048, oi_change_7d_pct=28.0))
        self.assertEqual(cs_mid.stage_code, "mid_cycle_markup")
        self.assertAlmostEqual(cs_mid.defense_price or 0.0, 0.023, places=4)
        self.assertAlmostEqual(cs_mid.next_milestone_price or 0.0, 0.03415, places=4)  # 5x = 0.03415 before 0.048

        # 2) Early breakout wave 1 (CATI-like)
        s_w1 = _snap("CATI", price=0.056, oi_usd=10_600_000.0, vol_24h=450_000_000.0, retail_ls=0.89, sm_24h=1_000_000.0, l_cnt=91, l_win=49, l_avg=0.0526)
        cs_w1 = classify_cycle_stage(s_w1, CycleContext(low_90d=0.02415, high_90d=0.070, oi_change_7d_pct=328.0))
        self.assertEqual(cs_w1.stage_code, "early_breakout_wave1")

        # 3) Active distribution dump (P0)
        cs_p0 = classify_cycle_stage(s_mid, CycleContext(low_90d=0.00683, high_90d=0.048), risk={"tier": "P0", "score": 8})
        self.assertEqual(cs_p0.stage_code, "active_distribution_dump")

        # 4) Post-peak bearish bleed (AKE-like)
        s_bleed = _snap("AKE", price=0.0004, l_avg=0.0013, l_win=15, sm_24h=-45_000.0, regime_4h="bearish")
        cs_bleed = classify_cycle_stage(s_bleed, CycleContext(low_90d=0.00036, high_90d=0.0405))
        self.assertEqual(cs_bleed.stage_code, "post_peak_bleed")

    def test_universal_milestone_rule_triggers_on_3x_5x_and_90d_high_with_cooldown(self) -> None:
        clock = _FakeClock()
        coin = CoinConfig(symbol="CATI", binance_symbol="CATIUSDT")
        rule = CycleMilestoneRule(cooldown_seconds=24 * 3600.0, clock=clock)

        prev = _snap("CATI", price=0.071)
        curr = _snap("CATI", price=0.074)
        curr.extra_signals["cycle_stage"] = classify_cycle_stage(
            curr, CycleContext(low_90d=0.024, high_90d=0.10)
        ).to_dict()

        # Crosses 3.0x (0.072) -> fires milestone_cycle_multiple!
        hit = rule.evaluate(curr, [prev], Layer1Thresholds(), coin)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.rule_name, "milestone_cycle_multiple")
        self.assertEqual(hit.metadata["milestone_mult"], 3.0)

        # Same 3x milestone within 24h -> suppressed
        self.assertIsNone(rule.evaluate(curr, [prev], Layer1Thresholds(), coin))

        # Caption includes stage, capital action, and next playbook
        mgr = Layer3AlertManager(Layer3Config(quiet_hours_enabled=False), dry_run=True)
        ev = TriggerEvent(symbol="CATI", binance_symbol="CATIUSDT", snapshot=curr, anomalies=[hit])
        caption, _ = mgr.format_plain_caption(
            ev,
            Layer2Judgment(event_id=ev.event_id, symbol="CATI", passed=True, reason="触及3倍第一大浪目标区。", sentiment="bullish", confidence=0.8),
        )
        self.assertIn("🎯【阶段目标】CATI", caption)
        self.assertIn("触达3x 第一大浪目标区", caption)
        self.assertIn("📦 24h总出货：", caption)
        self.assertEqual(len(caption.splitlines()), 6)

    def test_quantified_capital_flow_and_no_overstated_breakout_on_not_folks_4(self) -> None:
        # 1) NOT-like: negative funding -0.074%, but long whales trapped (-16%) & shorts 2.15x larger -> negative_funding_watch
        s_not = _snap(
            "NOT",
            price=0.0002924,
            funding=-0.000738,
            retail_ls=0.856,
            top_ls=1.409,
            sm_1h=21_441.0,
            sm_24h=26_852.0,
            l_cnt=82,
            l_win=36,
            l_avg=0.00034956,
            l_oi_share=8.47,
        )
        s_not.whale_long_qty = 1_224_337_726.0
        s_not.whale_short_qty = 2_629_929_022.0
        s_not.whale_short_count = 43
        s_not.whale_short_avg_price = 0.00029752
        cs_not = classify_cycle_stage(s_not, CycleContext(low_90d=0.0001931, high_90d=0.0005273))
        self.assertEqual(cs_not.stage_code, "negative_funding_watch")
        self.assertIn("币安合约聪明钱", cs_not.capital_action_zh)
        self.assertIn("多单82人约35.8万U", cs_not.capital_action_zh)
        self.assertIn("空单43人约76.9万U", cs_not.capital_action_zh)

        # Sleepy negative funding without spark must NOT spam funding_squeeze_fuel
        coin_not = CoinConfig(symbol="NOT", binance_symbol="NOTUSDT")
        self.assertIsNone(ConcentrationFundingRule().evaluate(s_not, [], Layer1Thresholds(), coin_not))

        # 2) FOLKS-like: +0.105% extreme positive funding + crowded retail + tiny +$4k SM -> elevated_distribution_watch
        s_folks = _snap("FOLKS", price=2.734, funding=0.00105, retail_ls=2.15, sm_1h=-1508.0, sm_24h=4026.0)
        cs_folks = classify_cycle_stage(s_folks, CycleContext(low_90d=1.80, high_90d=2.96))
        self.assertEqual(cs_folks.stage_code, "elevated_distribution_watch")

        # 3) 4-like: 7d OI +35% but 24h SM outflow -$165k -> must NOT be early_breakout_wave1
        s_four = _snap("4", price=0.00945, funding=0.00012, sm_1h=-22_600.0, sm_24h=-164_800.0)
        cs_four = classify_cycle_stage(s_four, CycleContext(low_90d=0.005, high_90d=0.02, oi_change_7d_pct=35.0))
        self.assertNotEqual(cs_four.stage_code, "early_breakout_wave1")

    def test_persistent_funding_cooldown_and_l2_sentiment_consistency_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "ms_cd.json"
            coin = CoinConfig(symbol="FOLKS", binance_symbol="FOLKSUSDT")
            snap = _snap("FOLKS", price=2.74, funding=0.0012, sm_1h=-500.0, sm_24h=-24_000.0)
            snap.taker_buy_sell_ratio = 0.63
            r1 = ConcentrationFundingRule(cooldown_seconds=4 * 3600.0, state_path=state)
            hit = r1.evaluate(snap, [], Layer1Thresholds(), coin)
            self.assertIsNotNone(hit)
            # Re-instantiate rule (simulating process restart) -> still suppressed!
            r2 = ConcentrationFundingRule(cooldown_seconds=4 * 3600.0, state_path=state)
            self.assertIsNone(r2.evaluate(snap, [], Layer1Thresholds(), coin))

            # Layer 2 sentiment guard flips contradictory bullish->bearish on funding_extreme_high / bearish text
            class _ContradictoryLLM(LLMClient):
                @property
                def model_name(self) -> str:
                    return "stub"

                def generate_json(self, system_prompt: str, user_prompt: str) -> str:
                    return json.dumps(
                        {
                            "worth_alerting": True,
                            "passed": True,
                            "sentiment": "bullish",
                            "confidence": 0.85,
                            "reason": "高正资费显示资金流出，主力在借机出货，警惕砸盘。",
                            "summary": "别追高。",
                        },
                        ensure_ascii=False,
                    )

            analyzer = Layer2Analyzer(Layer2Config(), llm_client=_ContradictoryLLM(), sources=[])
            assert hit is not None
            ev = TriggerEvent(symbol="FOLKS", binance_symbol="FOLKSUSDT", snapshot=snap, anomalies=[hit])
            judgment = analyzer.handle_trigger(ev)
            self.assertEqual(judgment.sentiment, "bearish")
            self.assertTrue(judgment.passed)

            # Fix #2: Neutral sideways P2 alert is suppressed; Fix #4: bullish with '少量散户出货但整体趋势向上' stays bullish!
            class _MixedLLM(LLMClient):
                def __init__(self, payload: dict) -> None:
                    self._p = payload
                @property
                def model_name(self) -> str:
                    return "stub"
                def generate_json(self, system_prompt: str, user_prompt: str) -> str:
                    return json.dumps(self._p, ensure_ascii=False)

            ev_p2 = TriggerEvent(
                symbol="4",
                binance_symbol="4USDT",
                snapshot=snap,
                anomalies=[AnomalyHit(rule_name="smart_money_proxy", metric="taker", current_value=1.8, baseline_value=1.0, threshold=1.6, severity="medium", description="taker")],
                priority="P2",
            )
            j_neu = Layer2Analyzer(
                Layer2Config(),
                llm_client=_MixedLLM({"worth_alerting": True, "passed": True, "sentiment": "neutral", "confidence": 0.65, "reason": "横盘观望，暂不追高也不恐慌。", "summary": "观望"}),
                sources=[],
            ).handle_trigger(ev_p2)
            self.assertFalse(j_neu.passed)

            j_bull = Layer2Analyzer(
                Layer2Config(),
                llm_client=_MixedLLM({"worth_alerting": True, "passed": True, "sentiment": "bullish", "confidence": 0.82, "reason": "大资金持续买入且浮盈丰厚，虽有少量散户出货但整体趋势向上。", "summary": "趋势健康"}),
                sources=[],
            ).handle_trigger(ev_p2)
            self.assertTrue(j_bull.passed)
            self.assertEqual(j_bull.sentiment, "bullish")

    def test_p1_unchanged_onchain_window_does_not_repeat_every_15m(self) -> None:
        from config.settings import Layer1Config
        from layer1.detector import AnomalyDetector
        from datetime import timedelta

        detector = AnomalyDetector(Layer1Config(), rules=[])
        coin = CoinConfig(symbol="IDOL", binance_symbol="IDOLUSDT")
        t0 = datetime(2026, 12, 26, 7, 0, tzinfo=timezone.utc)
        ms_p1 = {"regime_4h": "bearish", "two_4h_below_ema20": True, "ls_change_48h_pct": 28.0}
        s0 = _snap("IDOL", price=0.031, funding=0.00075)
        s0.low_30d = 0.015
        s0.timestamp = t0
        s0.extra_signals["microstructure"] = dict(ms_p1)
        s0.extra_signals["onchain_flow"] = {"realized_1h_usd": 55_000.0, "realized_1h_pct": 0.04}
        # First observation: 2/3 dims (2x4H EMA20 break + GLS +28%) -> P1 fires!
        ev1 = detector.evaluate(coin, s0)
        self.assertIsNotNone(ev1)
        assert ev1 is not None
        self.assertEqual(ev1.priority, "P1")

        # 15 minutes later, exact same 2/3-dim state -> suppressed inside 2h event merge!
        s1 = _snap("IDOL", price=0.031, funding=0.00075)
        s1.low_30d = 0.015
        s1.timestamp = t0 + timedelta(minutes=15)
        s1.extra_signals["microstructure"] = dict(ms_p1)
        s1.extra_signals["onchain_flow"] = {"realized_1h_usd": 55_000.0, "realized_1h_pct": 0.04}
        self.assertIsNone(detector.evaluate(coin, s1))

        # 20 minutes later, fresh $155k 1h onchain inflow joins as 3rd dimension -> upgrades immediately to P0!
        s2 = _snap("IDOL", price=0.031, funding=0.00075)
        s2.low_30d = 0.015
        s2.timestamp = t0 + timedelta(minutes=20)
        s2.extra_signals["microstructure"] = dict(ms_p1)
        s2.extra_signals["onchain_flow"] = {"realized_1h_usd": 155_000.0, "realized_1h_pct": 0.12}
        ev3 = detector.evaluate(coin, s2)
        self.assertIsNotNone(ev3)
        assert ev3 is not None
        self.assertEqual(ev3.priority, "P0")


if __name__ == "__main__":
    unittest.main()
