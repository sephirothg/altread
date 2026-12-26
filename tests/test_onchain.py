"""Unit tests for pure-Python on-chain flow monitoring (CEX flow, splits, large txs)."""

from __future__ import annotations

import unittest
from collections.abc import Sequence

from config.settings import Layer1Thresholds, Layer3Config, OnChainConfig
from config.watchlist import CoinConfig
from layer1.onchain import OnChainAnomalyRule, OnChainClient, OnChainSignalProvider, OnChainTransfer
from layer3.alert_manager import Layer3AlertManager
from utils.models import Layer2Judgment, MarketSnapshot, TriggerEvent, utc_now
from utils.onchain_hooks import OnChainContextSource


class _FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class _FakeOnChainClient(OnChainClient):
    def __init__(self) -> None:
        self.holders = ["0xwhale1", "0xc882b111a75c0c657fc507c04fbfcd2cc984f071"]
        self.transfers: list[OnChainTransfer] = []

    def discover_top_holders(self, chain: str, contract: str, *, limit: int = 8) -> list[str]:
        return self.holders[:limit]

    def fetch_recent_transfers(
        self,
        chain: str,
        contract: str,
        watched_addresses: Sequence[str],
        *,
        limit_per_address: int = 15,
    ) -> list[OnChainTransfer]:
        return list(self.transfers)


def _idol_coin() -> CoinConfig:
    return CoinConfig(
        symbol="IDOL",
        binance_symbol="IDOLUSDT",
        custom_metadata={
            "onchain": {
                "chain": "bsc",
                "contract": "0x3b4de3c7855c03bb9f50ea252cd2c9fa1125ab07",
                "total_supply": 4_800_000_000,
            }
        },
    )


def _snap(symbol: str = "IDOL", price: float = 0.025) -> MarketSnapshot:
    return MarketSnapshot(
        symbol=symbol,
        binance_symbol=f"{symbol}USDT",
        timestamp=utc_now(),
        price=price,
        volume_24h=100_000_000.0,
        quote_volume_24h=2_500_000.0,
        open_interest=650_000_000.0,
        open_interest_value=650_000_000.0 * price,
    )


class TestOnChainMonitor(unittest.TestCase):
    def test_warmup_dedup_throttle_and_cex_inflow_detection(self) -> None:
        clock = _FakeClock()
        client = _FakeOnChainClient()
        cfg = OnChainConfig(
            enabled=True,
            poll_interval_seconds=300,
            cex_flow_supply_pct=0.20,
            large_transfer_usd_floor=50_000.0,
        )
        provider = OnChainSignalProvider(cfg, client=client, now_fn=clock)
        rule = OnChainAnomalyRule(cfg)
        coin = _idol_coin()

        # Seed with a historical transfer -> warmup must NOT alert
        client.transfers = [
            OnChainTransfer("tx_old", clock.t - 600, "0xwhale1", "0xc882b111a75c0c657fc507c04fbfcd2cc984f071", 20_000_000)
        ]
        self.assertEqual(provider.collect(coin, _snap(), []), {})

        # Within 300s throttle -> skipped
        clock.advance(60)
        client.transfers.append(
            OnChainTransfer("tx_new_cex", clock.t - 10, "0xwhale1", "0xc882b111a75c0c657fc507c04fbfcd2cc984f071", 15_000_000)
        )
        self.assertEqual(provider.collect(coin, _snap(), []), {})

        # After 300s -> detects CEX inflow (15M IDOL = 0.3125% supply, ~$375k)
        clock.advance(250)
        snap = _snap()
        sig = provider.collect(coin, snap, [])
        self.assertIn("cex_inflow_usd", sig)
        self.assertGreater(sig["cex_inflow_usd"], 300_000.0)
        snap.extra_signals["onchain_flow"] = sig

        hit = rule.evaluate(snap, [], Layer1Thresholds(), coin)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.rule_name, "onchain_cex_inflow")

        # Verify Layer 2 context source & Layer 3 Chinese SMS include on-chain details
        ev = TriggerEvent(symbol="IDOL", binance_symbol="IDOLUSDT", snapshot=snap, anomalies=[hit])
        ctx = OnChainContextSource().fetch(ev, lookback_hours=2)
        self.assertEqual(len(ctx), 1)
        self.assertIn("CEX inflow", ctx[0].summary)

        msg = Layer3AlertManager(Layer3Config(), dry_run=True).format_alert_message(
            ev,
            Layer2Judgment(event_id=ev.event_id, symbol="IDOL", passed=True, reason="大户往交易所转币，注意抛压。", sentiment="bearish", confidence=0.85),
        )
        self.assertIn("链上大额充进交易所", msg)
        self.assertIn("▸ 链上资金(BSC)：", msg)

    def test_detects_fan_out_split_to_multiple_addresses(self) -> None:
        clock = _FakeClock()
        client = _FakeOnChainClient()
        cfg = OnChainConfig(
            enabled=True,
            poll_interval_seconds=60,
            large_transfer_supply_pct=0.25,
            split_min_recipients=3,
        )
        provider = OnChainSignalProvider(cfg, client=client, now_fn=clock)
        rule = OnChainAnomalyRule(cfg)
        coin = _idol_coin()

        # Warmup
        self.assertEqual(provider.collect(coin, _snap(), []), {})

        # 1 sender splits 18M IDOL across 3 distinct new addresses
        clock.advance(65)
        client.transfers = [
            OnChainTransfer("sp1", clock.t - 20, "0xproject", "0xnew1", 6_000_000),
            OnChainTransfer("sp2", clock.t - 15, "0xproject", "0xnew2", 6_000_000),
            OnChainTransfer("sp3", clock.t - 10, "0xproject", "0xnew3", 6_000_000),
        ]
        snap = _snap()
        sig = provider.collect(coin, snap, [])
        snap.extra_signals["onchain_flow"] = sig

        hit = rule.evaluate(snap, [], Layer1Thresholds(), coin)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.rule_name, "onchain_split")
        self.assertEqual(hit.metadata["recipients"], 3)


if __name__ == "__main__":
    unittest.main()
