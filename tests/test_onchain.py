"""Unit tests for pure-Python on-chain flow monitoring (CEX flow, splits, large txs)."""

from __future__ import annotations

import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path

from config.settings import Layer1Thresholds, Layer3Config, OnChainConfig
from config.watchlist import CoinConfig
from layer1.holder_clusters import (
    HolderNode,
    build_holder_clusters,
    render_cluster_html,
    render_cluster_markdown,
)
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
        self.last_queried_addresses: list[str] = []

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
        self.last_queried_addresses = list(watched_addresses)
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

        # Seed with a historical transfer -> warmup immediately exposes window_24h display context
        # (eliminating the 5m startup blind spot) while strictly NOT firing stale alerts or risk!
        client.transfers = [
            OnChainTransfer("tx_old", clock.t - 600, "0xwhale1", "0xc882b111a75c0c657fc507c04fbfcd2cc984f071", 20_000_000)
        ]
        warm_snap = _snap()
        warm_sig = provider.collect(coin, warm_snap, [])
        self.assertFalse(warm_sig["is_fresh_poll"])
        self.assertTrue(warm_sig["is_warmup"])
        self.assertEqual(warm_sig["new_tx_count"], 0)
        self.assertEqual(warm_sig["realized_1h_usd"], 0.0)
        self.assertEqual(warm_sig["realized_24h_live_usd"], 0.0)
        self.assertAlmostEqual(warm_sig["window_24h"]["realized_usd"], 500_000.0)
        warm_snap.extra_signals["onchain_flow"] = warm_sig
        self.assertIsNone(rule.evaluate(warm_snap, [], Layer1Thresholds(), coin))
        self.assertFalse(any(f.code.startswith("onchain_") for f in RiskScorer().evaluate(warm_snap, [], Layer1Thresholds()).factors))

        # Within 300s throttle -> returns cached non-fresh display summary without firing alerts
        clock.advance(60)
        client.transfers.append(
            OnChainTransfer("tx_new_cex", clock.t - 10, "0xwhale1", "0xc882b111a75c0c657fc507c04fbfcd2cc984f071", 15_000_000)
        )
        throttled_sig = provider.collect(coin, _snap(), [])
        self.assertFalse(throttled_sig["is_fresh_poll"])
        self.assertEqual(throttled_sig["new_tx_count"], 0)
        self.assertAlmostEqual(throttled_sig["window_24h"]["realized_usd"], 500_000.0)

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
        self.assertFalse(provider.collect(coin, _snap(), [])["is_fresh_poll"])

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
        self.assertFalse(provider.collect(coin, _snap(), [])["is_fresh_poll"])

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
        self.assertFalse(provider.collect(coin, _snap(), [])["is_fresh_poll"])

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

        self.assertFalse(provider.collect(coin, _snap(price=0.025), [])["is_fresh_poll"])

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

    def test_unwatched_retail_dex_churn_ignored_while_whale_cex_deposit_still_caught(self) -> None:
        """Regression test for high-DEX-volume pairs (e.g. SKYAI): retail PancakeSwap swaps must not inflate realized outflow."""
        clock = _FakeClock()
        client = _FakeOnChainClient()
        cfg = OnChainConfig(enabled=True, poll_interval_seconds=60, large_transfer_usd_floor=50_000.0)
        provider = OnChainSignalProvider(cfg, client=client, now_fn=clock)
        rule = OnChainAnomalyRule(cfg)
        coin = _idol_coin()

        # Warmup
        self.assertFalse(provider.collect(coin, _snap(price=0.025), [])["is_fresh_poll"])

        # 1) 20 unwatched retail swaps to PancakeSwap LP ($10k each = $200k) + one $80k MEV DEX swap
        #    + 10 small unwatched retail CEX deposits ($10k each = $100k) + small retail wallet transfers
        clock.advance(65)
        client.transfers = [
            OnChainTransfer(f"dex_retail_{i}", clock.t - 30 + i, f"0xretail_{i}", "0xdexpool_pancake", 400_000)
            for i in range(20)
        ] + [
            OnChainTransfer("dex_mev_big", clock.t - 5, "0xmev_arb_bot", "0xdexpool_pancake", 3_200_000),
        ] + [
            OnChainTransfer(
                f"cex_retail_{i}",
                clock.t - 20 + i,
                f"0xretail_cex_{i}",
                "0xc882b111a75c0c657fc507c04fbfcd2cc984f071",
                400_000,
            )
            for i in range(10)
        ] + [
            OnChainTransfer("retail_p2p", clock.t - 8, "0xretail_a", "0xretail_b", 600_000),
        ]
        s1 = _snap(price=0.025)
        sig1 = provider.collect(coin, s1, [])
        self.assertEqual(sig1["realized_1h_usd"], 0.0)
        self.assertEqual(sig1["realized_24h_live_usd"], 0.0)
        self.assertEqual(sig1["redistributed_1h_usd"], 0.0)
        s1.extra_signals["onchain_flow"] = sig1
        self.assertIsNone(rule.evaluate(s1, [], Layer1Thresholds(), coin))

        # 2) Unwatched #15 whale makes a single $120k CEX deposit -> MUST STILL be caught!
        clock.advance(65)
        client.transfers.append(
            OnChainTransfer(
                "whale15_cex",
                clock.t - 5,
                "0xunwatched_whale_15",
                "0xc882b111a75c0c657fc507c04fbfcd2cc984f071",
                4_800_000,
            )
        )
        s2 = _snap(price=0.025)
        sig2 = provider.collect(coin, s2, [])
        self.assertAlmostEqual(sig2["realized_1h_usd"], 120_000.0)
        s2.extra_signals["onchain_flow"] = sig2
        hit = rule.evaluate(s2, [], Layer1Thresholds(), coin)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.rule_name, "onchain_cex_inflow")

    def test_hop2_child_wallet_enrolled_catches_subsequent_cex_dex_sell_and_expires(self) -> None:
        """2-hop tracking: whale -> new child A ($100k) auto-watches A for 72h and catches A -> DEX/CEX sell."""
        clock = _FakeClock()
        client = _FakeOnChainClient()
        cfg = OnChainConfig(enabled=True, poll_interval_seconds=60, large_transfer_usd_floor=50_000.0)
        provider = OnChainSignalProvider(cfg, client=client, now_fn=clock)
        rule = OnChainAnomalyRule(cfg)
        coin = _idol_coin()

        # Warmup
        self.assertFalse(provider.collect(coin, _snap(price=0.025), [])["is_fresh_poll"])

        # Step 1: Watched whale1 rotates $100k to fresh wallet 0xchild_a -> auto-enrolled in 2-hop watch!
        clock.advance(65)
        client.transfers = [OnChainTransfer("hop1_rot", clock.t - 10, "0xwhale1", "0xchild_a", 4_000_000)]
        s1 = _snap(price=0.025)
        sig1 = provider.collect(coin, s1, [])
        self.assertEqual(sig1["hop2_watched_count"], 1)
        self.assertEqual(sig1["realized_1h_usd"], 0.0)
        self.assertAlmostEqual(sig1["redistributed_1h_usd"], 100_000.0)

        # Step 2: Child sends $25k BACK to whale1 -> internal shuffle (no dump), and 0xchild_a is queried by RPC!
        clock.advance(65)
        client.transfers.append(OnChainTransfer("hop2_ret", clock.t - 10, "0xchild_a", "0xwhale1", 1_000_000))
        s2 = _snap(price=0.025)
        sig2 = provider.collect(coin, s2, [])
        self.assertIn("0xchild_a", [a.lower() for a in client.last_queried_addresses])
        self.assertEqual(sig2["realized_1h_usd"], 0.0)
        self.assertAlmostEqual(sig2["internal_shuffle_1h_usd"], 25_000.0)

        # Step 3: Child dumps $75k into PancakeSwap DEX LP -> MUST be caught as realized outflow!
        clock.advance(65)
        client.transfers.append(
            OnChainTransfer("hop2_dex_dump", clock.t - 5, "0xchild_a", "0xdexpool_pancake", 3_000_000)
        )
        s3 = _snap(price=0.025)
        sig3 = provider.collect(coin, s3, [])
        self.assertAlmostEqual(sig3["realized_1h_usd"], 75_000.0)
        self.assertAlmostEqual(sig3["hop2_realized_1h_usd"], 75_000.0)
        s3.extra_signals["onchain_flow"] = sig3
        hit = rule.evaluate(s3, [], Layer1Thresholds(), coin)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.rule_name, "onchain_cex_inflow")

        # Step 4: Advance past 72h TTL -> child wallet expires cleanly
        clock.advance(73 * 3600)
        s4 = _snap(price=0.025)
        sig4 = provider.collect(coin, s4, [])
        self.assertEqual(sig4["hop2_watched_count"], 0)

    def test_holder_cluster_links_direct_and_common_funder_excluding_cex_dex(self) -> None:
        """Holder cluster graph links direct peer transfers & private funders without merging CEX/DEX users."""
        holders = [
            HolderNode("0xa", 12.0, 1_200_000.0, "holder"),
            HolderNode("0xb", 8.0, 800_000.0, "holder"),
            HolderNode("0xc", 6.0, 600_000.0, "holder"),
            HolderNode("0xd", 5.0, 500_000.0, "holder"),
            HolderNode("0xe", 4.0, 400_000.0, "holder"),
            HolderNode("0xf", 3.0, 300_000.0, "holder"),
            HolderNode("0xc882b111a75c0c657fc507c04fbfcd2cc984f071", 15.0, 1_500_000.0, "cex", tag="CEX_Hot_1"),
            HolderNode("0xdexpool", 5.0, 500_000.0, "dex_lp", tag="PancakeV2"),
        ]
        transfers = [
            # Direct link A -> B (high confidence cluster: 20%)
            OnChainTransfer("t1", 1000.0, "0xa", "0xb", 5_000_000),
            # Common private funder -> C and D (medium confidence cluster: 11%)
            OnChainTransfer("t2", 1010.0, "0xprivate_dist", "0xc", 3_000_000),
            OnChainTransfer("t3", 1020.0, "0xprivate_dist", "0xd", 2_500_000),
            # Both E and F withdrew from CEX hot wallet -> MUST NOT be merged!
            OnChainTransfer("t4", 1030.0, "0xc882b111a75c0c657fc507c04fbfcd2cc984f071", "0xe", 2_000_000),
            OnChainTransfer("t5", 1040.0, "0xc882b111a75c0c657fc507c04fbfcd2cc984f071", "0xf", 1_500_000),
        ]
        rep = build_holder_clusters(
            symbol="TEST",
            chain="bsc",
            contract="0xcontract",
            price_usd=0.01,
            total_supply=1_000_000_000,
            all_holders=holders,
            transfers=transfers,
            dex_set={"0xdexpool"},
        )
        self.assertEqual(len(rep.clusters), 2)
        self.assertAlmostEqual(rep.clusters[0].combined_supply_pct, 20.0)
        self.assertEqual(rep.clusters[0].confidence, "high")
        self.assertAlmostEqual(rep.clusters[1].combined_supply_pct, 11.0)
        self.assertEqual(rep.clusters[1].confidence, "medium")
        self.assertEqual(len(rep.unclustered_holders), 2)
        self.assertAlmostEqual(rep.clustered_supply_pct, 31.0)
        self.assertIn("集群 #1", render_cluster_markdown(rep))
        self.assertIn("<svg", render_cluster_html(rep))

    def test_ledger_atomic_persistence_survives_restart_and_prunes_stale(self) -> None:
        """Persisted 24h ledger preserves window_24h across restarts without re-firing stale alerts."""
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "onchain_ledger.json"
            clock = _FakeClock()
            client = _FakeOnChainClient()
            cfg = OnChainConfig(
                enabled=True,
                poll_interval_seconds=60,
                large_transfer_usd_floor=50_000.0,
            )
            coin = _idol_coin()
            rule = OnChainAnomalyRule(cfg)

            p1 = OnChainSignalProvider(cfg, client=client, now_fn=clock, state_path=ledger_path)
            p1.collect(coin, _snap(price=0.025), [])

            # Live deposit of 10M IDOL ($250k) -> persisted to disk
            clock.advance(65)
            client.transfers = [
                OnChainTransfer(
                    "tx_persisted_1",
                    clock.t - 10,
                    "0xwhale1",
                    "0xc882b111a75c0c657fc507c04fbfcd2cc984f071",
                    10_000_000,
                )
            ]
            sig1 = p1.collect(coin, _snap(price=0.025), [])
            self.assertAlmostEqual(sig1["window_24h"]["realized_usd"], 250_000.0)
            self.assertTrue(ledger_path.is_file())

            # Simulate restart 2 hours later where RPC returns empty (e.g. high-tx token pushed old tx past limit)
            clock.advance(2 * 3600)
            client_restarted = _FakeOnChainClient()
            client_restarted.transfers = []
            p2 = OnChainSignalProvider(cfg, client=client_restarted, now_fn=clock, state_path=ledger_path)
            s_re = _snap(price=0.025)
            sig_re = p2.collect(coin, s_re, [])
            self.assertFalse(sig_re["is_fresh_poll"])
            self.assertEqual(sig_re["realized_1h_usd"], 0.0)
            self.assertEqual(sig_re["realized_24h_live_usd"], 0.0)
            self.assertAlmostEqual(sig_re["window_24h"]["realized_usd"], 250_000.0)
            s_re.extra_signals["onchain_flow"] = sig_re
            self.assertIsNone(rule.evaluate(s_re, [], Layer1Thresholds(), coin))

            # Advance past 24h -> persisted entry prunes cleanly to 0
            clock.advance(23 * 3600)
            sig_exp = p2.collect(coin, _snap(price=0.025), [])
            self.assertEqual(sig_exp["window_24h"]["realized_usd"], 0.0)


if __name__ == "__main__":
    unittest.main()
