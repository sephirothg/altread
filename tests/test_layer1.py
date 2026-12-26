"""Unit tests for Layer 1 pure-Python polling and anomaly detection."""

from __future__ import annotations

import unittest
from pathlib import Path

from config.settings import Layer1Config, Layer1Thresholds
from config.watchlist import CoinConfig
from layer1.binance_client import MockMarketDataClient
from layer1.detector import AnomalyDetector
from layer1.poller import Layer1Poller
from utils.models import MarketSnapshot, TriggerEvent, utc_now


def _snap(
    symbol: str = "LAB",
    *,
    price: float = 1.0,
    interval_volume: float = 100_000.0,
    oi: float = 1_000_000.0,
    ls_ratio: float = 1.0,
    top_ls_ratio: float = 1.05,
    taker_ratio: float = 1.0,
) -> MarketSnapshot:
    return MarketSnapshot(
        symbol=symbol,
        binance_symbol=f"{symbol}USDT",
        timestamp=utc_now(),
        price=price,
        volume_24h=10_000_000.0,
        quote_volume_24h=10_000_000.0,
        interval_volume=interval_volume,
        open_interest=oi,
        open_interest_value=oi * price,
        long_short_ratio=ls_ratio,
        top_trader_long_short_ratio=top_ls_ratio,
        taker_buy_sell_ratio=taker_ratio,
    )


class TestLayer1(unittest.TestCase):
    def test_baseline_snapshot_produces_no_relative_anomalies(self) -> None:
        detector = AnomalyDetector(Layer1Config())
        coin = CoinConfig(symbol="LAB", binance_symbol="LABUSDT")
        event = detector.evaluate(coin, _snap())
        self.assertIsNone(event)

    def test_detects_price_volume_oi_ls_and_smart_money_anomalies(self) -> None:
        detector = AnomalyDetector(
            Layer1Config(
                thresholds=Layer1Thresholds(
                    price_change_pct=3.0,
                    volume_spike_multiplier=2.5,
                    min_interval_volume_usd=15_000.0,
                    oi_change_pct=5.0,
                    ls_ratio_change_pct=15.0,
                    smart_money_divergence_pct=15.0,
                )
            )
        )
        coin = CoinConfig(symbol="LAB", binance_symbol="LABUSDT")
        self.assertIsNone(detector.evaluate(coin, _snap()))

        event = detector.evaluate(
            coin,
            _snap(
                price=1.06,  # +6%
                interval_volume=350_000.0,  # 3.5x and >= $15k floor
                oi=1_120_000.0,  # +12%
                ls_ratio=1.25,  # +25%
                top_ls_ratio=1.80,  # divergence jumped from +5% -> +44% (+39pp)
            ),
        )
        self.assertIsNotNone(event)
        assert event is not None
        hit_rules = {hit.rule_name for hit in event.anomalies}
        self.assertEqual(
            hit_rules,
            {
                "price_change",
                "volume_spike",
                "open_interest_spike",
                "long_short_ratio",
                "smart_money_proxy",
            },
        )

    def test_static_crowded_ls_and_static_divergence_do_not_spam(self) -> None:
        detector = AnomalyDetector(Layer1Config())
        coin = CoinConfig(symbol="LAB", binance_symbol="LABUSDT")
        # Baseline: already crowded long (3.53) and -63.5% divergence
        self.assertIsNone(
            detector.evaluate(coin, _snap("LAB", ls_ratio=3.53, top_ls_ratio=1.29, interval_volume=2000.0))
        )
        # Next poll: still flat at 3.54 / 1.29 -> should NOT trigger
        self.assertIsNone(
            detector.evaluate(coin, _snap("LAB", ls_ratio=3.54, top_ls_ratio=1.29, interval_volume=2100.0))
        )

    def test_taker_spike_ignores_zero_or_none_volume_and_flat_sideways_noise(self) -> None:
        detector = AnomalyDetector(Layer1Config())
        coin = CoinConfig(symbol="LAB", binance_symbol="LABUSDT")
        base = _snap("LAB", price=0.0218, taker_ratio=0.81, interval_volume=40_000.0)
        self.assertIsNone(detector.evaluate(coin, base))

        # interval_volume=None or $0 with taker jumping to 2.50 -> MUST NOT trigger!
        zero_vol = _snap("LAB", price=0.0218, taker_ratio=2.50, interval_volume=0.0)
        zero_vol.interval_volume = None
        self.assertIsNone(detector.evaluate(coin, zero_vol))

        # $55k volume with flat 0.05% price move -> still below 2x floor ($100k) and <0.4% move -> ignored!
        prev_flat = _snap("LAB", price=0.0218, taker_ratio=1.00, interval_volume=40_000.0)
        self.assertIsNone(detector.evaluate(coin, prev_flat))
        flat_small = _snap("LAB", price=0.02181, taker_ratio=2.50, interval_volume=55_000.0)
        self.assertIsNone(detector.evaluate(coin, flat_small))

        # Real move (+0.8%) + $60k volume + fresh taker crossing -> triggers!
        prev_ok = _snap("LAB", price=0.02181, taker_ratio=1.10, interval_volume=40_000.0)
        self.assertIsNone(detector.evaluate(coin, prev_ok))
        real_move = _snap("LAB", price=0.02200, taker_ratio=2.10, interval_volume=60_000.0)
        ev = detector.evaluate(coin, real_move)
        self.assertIsNotNone(ev)
        assert ev is not None
        self.assertEqual(ev.anomalies[0].rule_name, "smart_money_proxy")

    def test_volume_spike_ignores_tiny_usd_candles(self) -> None:
        detector = AnomalyDetector(
            Layer1Config(
                thresholds=Layer1Thresholds(
                    volume_spike_multiplier=3.0,
                    min_interval_volume_usd=50_000.0,
                    min_volume_oi_pct=0.5,
                    min_volume_24h_avg_multiplier=2.5,
                )
            )
        )
        coin = CoinConfig(symbol="IDOL", binance_symbol="IDOLUSDT")
        # OI = $17M -> 0.5% dynamic floor = $85,000
        self.assertIsNone(detector.evaluate(coin, _snap("IDOL", price=1.0, oi=17_000_000.0, interval_volume=10_000.0)))
        # $60k is > $50k base and 6x baseline, but below 0.5% OI floor ($85k) -> ignored!
        self.assertIsNone(detector.evaluate(coin, _snap("IDOL", price=1.0, oi=17_000_000.0, interval_volume=60_000.0)))
        # $120k clears $85k floor AND >3x baseline -> triggers!
        ev = detector.evaluate(coin, _snap("IDOL", price=1.0, oi=17_000_000.0, interval_volume=120_000.0))
        self.assertIsNotNone(ev)
        assert ev is not None
        self.assertEqual(ev.anomalies[0].rule_name, "volume_spike")

    def test_per_coin_threshold_override_respected(self) -> None:
        detector = AnomalyDetector(
            Layer1Config(thresholds=Layer1Thresholds(price_change_pct=5.0))
        )
        sensitive_coin = CoinConfig(
            symbol="ZEST",
            binance_symbol="ZESTUSDT",
            threshold_overrides={"price_change_pct": 1.5},
        )
        self.assertIsNone(detector.evaluate(sensitive_coin, _snap("ZEST", price=1.0)))
        event = detector.evaluate(sensitive_coin, _snap("ZEST", price=1.02))
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.anomalies[0].rule_name, "price_change")

    def test_poller_emits_trigger_callback_on_mock_spike(self) -> None:
        captured: list[TriggerEvent] = []
        coins = [
            CoinConfig(symbol="LAB", binance_symbol="LABUSDT"),
            CoinConfig(symbol="FOLKS", binance_symbol="FOLKSUSDT"),
        ]
        poller = Layer1Poller(
            config=Layer1Config(poll_interval_seconds=0),
            market_client=MockMarketDataClient(spike_symbol="LAB", spike_on_cycle=2),
            watchlist_loader=lambda: coins,
            on_trigger=captured.append,
            dry_run=True,
        )
        self.assertEqual(poller.poll_once(), [])
        triggers = poller.poll_once()
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0].symbol, "LAB")
        self.assertEqual(len(captured), 1)

    def test_layer1_contains_zero_llm_references(self) -> None:
        layer1_dir = Path("layer1")
        for py_file in layer1_dir.glob("*.py"):
            source = py_file.read_text(encoding="utf-8")
            self.assertNotIn("import ollama", source.lower())
            self.assertNotIn("from layer2", source)


if __name__ == "__main__":
    unittest.main()
