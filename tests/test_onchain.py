"""Unit tests for pure-Python on-chain flow monitoring (CEX flow, splits, large txs)."""

from __future__ import annotations

import unittest
from collections.abc import Sequence

from config.settings import Layer1Thresholds, Layer3Config, OnChainConfig
from config.watchlist import CoinConfig
from layer1.onchain import (
    HolderDiscoveryResult,
    OnChainAnomalyRule,
    OnChainClient,
    OnChainSignalProvider,
    OnChainTransfer,
)
from layer1.risk_scorer import RiskScorer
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
        self.holders = ["0xwhale1", "0xwhale2", "0xc882b111a75c0c657fc507c04fbfcd2cc984f071"]
        self.dex_pools: set[str] = {"0xdexpool_pancake"}
        self.cex_addrs: set[str] = set()
        self.transfers: list[OnChainTransfer] = []

    def discover_top_holders(self, chain: str, contract: str, *, limit: int = 8) -> list[str]:
        return self.holders[:limit]

    def discover_address_labels(self, chain: str, contract: str, *, limit: int = 10) -> HolderDiscoveryResult:
        return HolderDiscoveryResult(
            watched_holders=self.holders[:limit],
            cex_addresses=set(self.cex_addrs),
            dex_pool_addresses=set(self.dex_pools),
        )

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

    def test_internal_shuffle_isolated_and_dex_pool_sell_detected(self) -> None:
        clock = _FakeClock()
        client = _FakeOnChainClient()
        cfg = OnChainConfig(enabled=True, poll_interval_seconds=60, large_transfer_usd_floor=50_000.0)
        provider = OnChainSignalProvider(cfg, client=client, now_fn=clock)
        rule = OnChainAnomalyRule(cfg)
        coin = _idol_coin()

        # Warmup
        self.assertEqual(provider.collect(coin, _snap(), []), {})

        # 1) Internal shuffle: watched whale1 -> watched whale2 ($250k) -> MUST NOT trigger dump alert!
        clock.advance(65)
        client.transfers = [OnChainTransfer("int1", clock.t - 10, "0xwhale1", "0xwhale2", 10_000_000)]
        s1 = _snap(price=0.025)
        sig1 = provider.collect(coin, s1, [])
        self.assertEqual(sig1["realized_1h_usd"], 0.0)
        self.assertEqual(sig1["redistributed_1h_usd"], 0.0)
        self.assertAlmostEqual(sig1["internal_shuffle_1h_usd"], 250_000.0)
        s1.extra_signals["onchain_flow"] = sig1
        self.assertIsNone(rule.evaluate(s1, [], Layer1Thresholds(), coin))

        # 2) DEX LP pool sell: watched whale1 -> PancakeSwap LP pool ($75k) -> MUST fire realized alert!
        clock.advance(65)
        client.transfers.append(OnChainTransfer("dex1", clock.t - 10, "0xwhale1", "0xdexpool_pancake", 3_000_000))
        s2 = _snap(price=0.025)
        sig2 = provider.collect(coin, s2, [])
        self.assertAlmostEqual(sig2["dex_sell_1h_usd"], 75_000.0)
        self.assertAlmostEqual(sig2["realized_1h_usd"], 75_000.0)
        s2.extra_signals["onchain_flow"] = sig2
        hit = rule.evaluate(s2, [], Layer1Thresholds(), coin)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.rule_name, "onchain_cex_inflow")

    def test_ant_moving_24h_cumulative_catches_small_drips_and_no_blind_minutes(self) -> None:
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

        # Warmup
        self.assertEqual(provider.collect(coin, _snap(), []), {})

        # Simulate 8 small CEX deposits of $20,000 each (each below $50k single-tx floor!), spaced 65m apart
        fired_hits = []
        for idx in range(8):
            clock.advance(65 * 60)
            # 800,000 tokens * $0.025 = $20,000 (0.017% supply - tiny per tx!)
            client.transfers.append(
                OnChainTransfer(
                    f"drip_{idx}",
                    clock.t - 30,
                    "0xwhale1",
                    "0xc882b111a75c0c657fc507c04fbfcd2cc984f071",
                    800_000,
                )
            )
            s = _snap(price=0.025)
            sig = provider.collect(coin, s, [])
            s.extra_signals["onchain_flow"] = sig
            h = rule.evaluate(s, [], Layer1Thresholds(), coin)
            if h is not None:
                fired_hits.append(h)

        # Cumulative 24h reached $160k (>= $150k ant-moving floor) -> MUST fire!
        self.assertEqual(len(fired_hits), 1)
        self.assertEqual(fired_hits[0].rule_name, "onchain_cex_inflow")
        self.assertEqual(fired_hits[0].metadata["event_type"], "realized_24h_cumulative")

        # Verify NO blind minutes between 5m polls: minute +1 still surfaces cached 24h realized to RiskScorer!
        clock.advance(60)
        s_mid = _snap(price=0.025)
        sig_mid = provider.collect(coin, s_mid, [])
        self.assertFalse(sig_mid["is_fresh_poll"])
        self.assertAlmostEqual(sig_mid["realized_24h_live_usd"], 160_000.0)
        s_mid.extra_signals["onchain_flow"] = sig_mid
        # Rule does not spam on non-fresh poll, yet RiskScorer STILL sees the $160k 24h realized dump!
        self.assertIsNone(rule.evaluate(s_mid, [], Layer1Thresholds(), coin))
        risk = RiskScorer().evaluate(s_mid, [], Layer1Thresholds())
        self.assertTrue(any(f.code == "onchain_realized_24h" for f in risk.factors))

    def test_redistribute_not_sold_separates_from_realized_and_tracks_avg_price(self) -> None:
        clock = _FakeClock()
        client = _FakeOnChainClient()
        cfg = OnChainConfig(enabled=True, poll_interval_seconds=60, large_transfer_usd_floor=50_000.0)
        provider = OnChainSignalProvider(cfg, client=client, now_fn=clock)
        rule = OnChainAnomalyRule(cfg)
        coin = _idol_coin()

        self.assertEqual(provider.collect(coin, _snap(price=0.025), []), {})

        # Whale rotates $100k to 2 external non-CEX wallets (NOT sold!)
        clock.advance(65)
        client.transfers = [
            OnChainTransfer("rot1", clock.t - 20, "0xwhale1", "0xext_new_a", 2_000_000),
            OnChainTransfer("rot2", clock.t - 10, "0xwhale1", "0xext_new_b", 2_000_000),
        ]
        s = _snap(price=0.025)
        sig = provider.collect(coin, s, [])
        self.assertEqual(sig["realized_1h_usd"], 0.0)
        self.assertAlmostEqual(sig["redistributed_1h_usd"], 100_000.0)
        self.assertEqual(sig["status_1h"], "换地址")
        self.assertAlmostEqual(sig["window_24h"]["dist_avg_price"], 0.025, places=5)
        s.extra_signals["onchain_flow"] = sig

        hit = rule.evaluate(s, [], Layer1Thresholds(), coin)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.rule_name, "onchain_redistribute")


if __name__ == "__main__":
    unittest.main()
