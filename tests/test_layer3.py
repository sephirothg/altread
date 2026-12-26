"""Unit tests for Layer 3 dual-layer gate, 30-minute cooldown, and audit logs."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config.settings import Layer3Config
from layer3.alert_manager import Layer3AlertManager
from layer3.cooldown import CooldownManager
from layer3.channels import AlertChannel, DeliveryResult
from utils.models import AnomalyHit, Layer2Judgment, MarketSnapshot, TriggerEvent, utc_now


class _FakeClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, *, minutes: float) -> None:
        self.now = self.now + timedelta(minutes=minutes)


class _RecordingChannel(AlertChannel):
    def __init__(self, *, succeed: bool = True) -> None:
        self.succeed = succeed
        self.sent: list[tuple[str, str]] = []

    @property
    def name(self) -> str:
        return "recording_channel"

    def send(self, symbol: str, message: str, *, metadata=None) -> DeliveryResult:
        self.sent.append((symbol, message))
        return DeliveryResult(
            delivered=self.succeed,
            channel=self.name,
            detail="ok" if self.succeed else "simulated failure",
        )


def _event(symbol: str = "LAB", *, with_anomaly: bool = True) -> TriggerEvent:
    snap = MarketSnapshot(
        symbol=symbol,
        binance_symbol=f"{symbol}USDT",
        timestamp=utc_now(),
        price=1.0,
        volume_24h=1_000_000.0,
        quote_volume_24h=1_000_000.0,
        open_interest=2_000_000.0,
    )
    anomalies = (
        [
            AnomalyHit(
                rule_name="price_change",
                metric="price_change_pct",
                current_value=6.5,
                baseline_value=0.94,
                threshold=3.0,
                severity="high",
                description="Price moved up +6.50%",
            )
        ]
        if with_anomaly
        else []
    )
    return TriggerEvent(
        symbol=symbol,
        binance_symbol=f"{symbol}USDT",
        snapshot=snap,
        anomalies=anomalies,
    )


def _judgment(event: TriggerEvent, *, passed: bool) -> Layer2Judgment:
    return Layer2Judgment(
        event_id=event.event_id,
        symbol=event.symbol,
        passed=passed,
        reason="Confirmed catalyst" if passed else "Just noise",
        sentiment="bullish" if passed else "neutral",
        confidence=0.85 if passed else 0.30,
    )


class TestLayer3(unittest.TestCase):
    def test_requires_both_layer1_and_layer2_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "decisions.jsonl"
            channel = _RecordingChannel()
            manager = Layer3AlertManager(
                Layer3Config(
                    cooldown_minutes=30,
                    decision_log_path=log_path,
                    quiet_hours_enabled=False,
                ),
                cooldown_manager=CooldownManager(30),
                channel=channel,
                dry_run=False,
            )

            # Layer 1 empty -> blocked
            ev_no_l1 = _event("LAB", with_anomaly=False)
            d1 = manager.process(ev_no_l1, _judgment(ev_no_l1, passed=True))
            self.assertFalse(d1.alert_sent)
            self.assertEqual(d1.status, "blocked_layer1")

            # Layer 2 fail -> blocked
            ev_l2_fail = _event("LAB", with_anomaly=True)
            d2 = manager.process(ev_l2_fail, _judgment(ev_l2_fail, passed=False))
            self.assertFalse(d2.alert_sent)
            self.assertEqual(d2.status, "blocked_layer2")

            # Both pass -> sent
            ev_pass = _event("LAB", with_anomaly=True)
            d3 = manager.process(ev_pass, _judgment(ev_pass, passed=True))
            self.assertTrue(d3.alert_sent)
            self.assertEqual(d3.status, "sent")
            self.assertEqual(len(channel.sent), 1)

            # All 3 decisions were logged to JSONL audit file
            lines = log_path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 3)
            statuses = [json.loads(line)["decision"]["status"] for line in lines]
            self.assertEqual(statuses, ["blocked_layer1", "blocked_layer2", "sent"])

    def test_30_minute_per_coin_cooldown_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "cooldown.json"
            log_path = Path(tmp) / "decisions.jsonl"
            clock = _FakeClock(datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc))
            channel = _RecordingChannel()

            cooldown = CooldownManager(30, state_path=state_path, now_fn=clock)
            manager = Layer3AlertManager(
                Layer3Config(
                    cooldown_minutes=30,
                    decision_log_path=log_path,
                    quiet_hours_enabled=False,
                ),
                cooldown_manager=cooldown,
                channel=channel,
                dry_run=False,
                now_fn=clock,
            )

            # 1st alert for LAB -> sent
            e1 = _event("LAB")
            self.assertTrue(manager.process(e1, _judgment(e1, passed=True)).alert_sent)

            # 10 minutes later: LAB suppressed, ZEST allowed (per-coin cooldown)
            clock.advance(minutes=10)
            e2 = _event("LAB")
            d2 = manager.process(e2, _judgment(e2, passed=True))
            self.assertFalse(d2.alert_sent)
            self.assertEqual(d2.status, "suppressed_cooldown")
            self.assertTrue(d2.cooldown_active)
            self.assertAlmostEqual(d2.cooldown_remaining_seconds, 20 * 60, delta=1.0)

            e_zest = _event("ZEST")
            self.assertTrue(manager.process(e_zest, _judgment(e_zest, passed=True)).alert_sent)

            # Reload cooldown from disk -> LAB must still be in cooldown
            reloaded = CooldownManager(30, state_path=state_path, now_fn=clock)
            self.assertTrue(reloaded.is_in_cooldown("LAB"))

            # Advance another 21 minutes (total 31m since LAB alert) -> LAB allowed again
            clock.advance(minutes=21)
            self.assertFalse(reloaded.is_in_cooldown("LAB"))
            e3 = _event("LAB")
            self.assertTrue(manager.process(e3, _judgment(e3, passed=True)).alert_sent)

    def test_structured_chinese_alert_contains_all_required_sections(self) -> None:
        from layer1.liquidation_stream import LiquidationStream

        stream = LiquidationStream(window_minutes=5)
        stream.record_event("CATIUSDT", "SELL", 12_500.0, now_sec=1_000_000.0)
        stream.record_event("CATIUSDT", "BUY", 86_000.0, now_sec=1_000_060.0)
        summary = stream.get_summary("CATIUSDT", now_sec=1_000_060.0)
        self.assertEqual(summary.covered_minutes, 2)
        self.assertAlmostEqual(summary.long_liq_usd or 0.0, 12_500.0)
        self.assertAlmostEqual(summary.short_liq_usd or 0.0, 86_000.0)

        manager = Layer3AlertManager(Layer3Config(cooldown_minutes=30), dry_run=True)
        ev = _event("CATI")
        ev.snapshot.price = 0.05169
        ev.snapshot.price_change_pct_24h = 26.6
        ev.snapshot.ref_minute_price = 0.05165
        ev.snapshot.ref_minute_ts_ms = 1798202700000
        ev.snapshot.top_position_ts_ms = 1798202700000
        ev.snapshot.open_interest = 136_421_833.0
        ev.snapshot.open_interest_value = 136_421_833.0 * 0.05169
        ev.snapshot.whale_long_qty = 27_648_743.0
        ev.snapshot.whale_short_qty = 6_171_423.0
        ev.snapshot.whale_long_count = 85
        ev.snapshot.whale_short_count = 27
        ev.snapshot.whale_long_profit_count = 85
        ev.snapshot.whale_short_profit_count = 4
        ev.snapshot.whale_long_avg_price = 0.047104
        ev.snapshot.whale_short_avg_price = 0.03566
        ev.snapshot.smart_money_ls_ratio = 3.382
        ev.snapshot.smart_money_net_1h_usd = 90_000.0
        ev.snapshot.smart_money_net_24h_usd = 796_000.0
        ev.snapshot.whale_long_oi_share_pct = 17.6
        ev.snapshot.smart_money_update_ts_ms = 1798202700000
        ev.snapshot.whale_sample_mode = "binance_smart_money"
        ev.snapshot.top_trader_long_short_ratio = 1.158
        ev.snapshot.long_short_ratio = 0.84
        ev.snapshot.taker_buy_sell_ratio = 1.53
        ev.snapshot.funding_rate = 0.00005
        ev.snapshot.liq_window_minutes = 5
        ev.snapshot.liq_covered_minutes = 2
        ev.snapshot.liq_long_usd = 12_500.0
        ev.snapshot.liq_short_usd = 86_000.0
        ev.extra_context["metrics_delta"] = {
            "prev_whale_long_qty": 26_500_000.0,
            "prev_whale_short_qty": 6_300_000.0,
            "prev_smart_money_ls": 3.12,
            "prev_top_trader_ls": 1.11,
            "oi_window_change_pct": 6.4,
            "oi_window_minutes": 15,
        }

        j = Layer2Judgment(
            event_id=ev.event_id,
            symbol="CATI",
            passed=True,
            reason="买盘突然放量，短线有继续冲高可能。",
            sentiment="bullish",
            confidence=0.85,
        )
        msg = manager.format_alert_message(ev, j)
        for expected in (
            "【CATI 异动·偏涨】",
            "最新价：",
            "抓取：",
            "▸ 巨鲸多侧：",
            "▸ 巨鲸空侧：",
            "▸ 两侧人数/均价：多 85人(85/85盈)/0.047104",
            "空 27人(4/27盈)/0.03566",
            "▸ 巨鲸多空比：3.120 → 3.382",
            "▸ 聪明钱净流：1h +9.00万U｜24h +79.60万U（多头占OI 17.6%）",
            "▸ 同窗爆仓(5m)：",
            "有效 2/5分钟",
            "▸ 资金费率：+0.0050%",
            "▸ 最新参照：参考1m价",
            "较15m前 +6.40%",
            "Qty按枚数假设(币安聪明钱巨鲸样本)",
            "聪明钱=",
            "爆仓为WS部分覆盖",
        ):
            self.assertIn(expected, msg)


if __name__ == "__main__":
    unittest.main()
