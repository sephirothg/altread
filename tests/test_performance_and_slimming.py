"""Unit tests for Tier B performance refactors (B1-B5) and Tier C slimming controls."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config.settings import (
    BinanceConfig,
    CrossExchangeConfig,
    Layer1Thresholds,
    Layer2Config,
    Layer3Config,
    OnChainConfig,
)
from config.watchlist import CoinConfig
from layer1.binance_client import BinanceFuturesClient
from layer1.cross_exchange import LiveCrossExchangeSpotClient
from layer1.cycle_stage import CycleContext, LiveCycleDataClient
from layer1.detector import AnomalyDetector
from layer1.onchain import (
    HolderDiscoveryResult,
    LiveOnChainClient,
    OnChainClient,
    OnChainSignalProvider,
    OnChainTransfer,
)
from layer2.analyzer import Layer2Analyzer
from layer2.interface import TriggerHandler
from layer2.ollama_client import DryRunOllamaClient
from layer3.alert_manager import Layer3AlertManager
from layer3.channels import AlertChannel, DeliveryResult
from layer3.cooldown import CooldownManager
from scripts.review_decisions import load_decision_records
from utils.models import AnomalyHit, Layer2Judgment, MarketSnapshot, TriggerEvent, utc_now
from utils.pipeline import MonitorPipeline


class _FakeClock:
    def __init__(self, start: float = 1_750_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class _StubOnChainClient(OnChainClient):
    def __init__(self) -> None:
        self.watched = ["0xwhale_core_1"]
        self.cex = {"0xcex_hot_1"}
        self.dex = {"0xdex_pool_1"}
        self.transfers: list[OnChainTransfer] = []

    def discover_top_holders(self, chain: str, contract: str, *, limit: int = 8) -> list[str]:
        return list(self.watched)

    def discover_address_labels(self, chain: str, contract: str, *, limit: int = 10) -> HolderDiscoveryResult:
        return HolderDiscoveryResult(
            watched_holders=list(self.watched),
            cex_addresses=set(self.cex),
            dex_pool_addresses=set(self.dex),
        )

    def fetch_recent_transfers(self, chain, contract, watched_addresses, *, limit_per_address: int = 30):
        return list(self.transfers)


class _RecordingChannel(AlertChannel):
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, dict[str, Any]]] = []

    @property
    def name(self) -> str:
        return "recording"

    def send(self, symbol: str, message: str, *, metadata=None) -> DeliveryResult:
        self.sent.append((symbol, message, dict(metadata or {})))
        return DeliveryResult(delivered=True, channel=self.name, detail="ok")


def _sample_snap(symbol: str = "SKYAI", price: float = 0.05) -> MarketSnapshot:
    return MarketSnapshot(
        symbol=symbol,
        binance_symbol=f"{symbol}USDT",
        timestamp=datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc),
        price=price,
        price_change_pct_24h=12.5,
        volume_24h=50_000_000.0,
        quote_volume_24h=2_500_000.0,
        interval_volume=180_000.0,
        open_interest=30_000_000.0,
        open_interest_value=1_500_000.0,
        long_short_ratio=1.2,
        top_trader_long_short_ratio=1.5,
        taker_buy_sell_ratio=1.1,
        funding_rate=0.0001,
    )


class TestTierBPerformance(unittest.TestCase):
    def test_b1_dust_filter_preserves_watched_ant_moving_and_drops_unwatched_retail_dust(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "onchain_ledger.json"
            clock = _FakeClock()
            client = _StubOnChainClient()
            cfg = OnChainConfig(enabled=True, poll_interval_seconds=60, large_transfer_usd_floor=50_000.0)
            coin = CoinConfig(
                symbol="SKYAI",
                binance_symbol="SKYAIUSDT",
                custom_metadata={"onchain": {"chain": "bsc", "contract": "0xtoken", "total_supply": 1_000_000_000}},
            )
            provider = OnChainSignalProvider(
                cfg,
                client=client,
                now_fn=clock,
                state_path=ledger_path,
                unwatched_dust_usd_floor=5_000.0,
                save_interval_seconds=300.0,
            )

            # Warmup with 200 tiny unwatched retail transfers ($200 each) + 1 watched tiny drip ($200)
            client.transfers = [
                OnChainTransfer(f"dust_{i}", clock.t - 30, f"0xretail_a_{i}", f"0xretail_b_{i}", 4_000.0)
                for i in range(200)
            ] + [
                OnChainTransfer("watched_drip_warmup", clock.t - 20, "0xwhale_core_1", "0xcex_hot_1", 4_000.0),
            ]
            sig0 = provider.collect(coin, _sample_snap(price=0.05), [])
            # Unwatched $200 transfers MUST be dropped; watched $200 drip MUST be retained!
            self.assertEqual(len(provider._ledger["SKYAI"]), 1)
            self.assertAlmostEqual(sig0["window_24h"]["realized_usd"], 200.0)

            # Next live poll: add 50 more unwatched dust txs + 1 watched $300 ant-moving drip + 1 unwatched $60k whale
            clock.advance(65)
            client.transfers.extend(
                [OnChainTransfer(f"dust2_{i}", clock.t - 10, f"0xrc_{i}", f"0xrd_{i}", 1_000.0) for i in range(50)]
                + [
                    OnChainTransfer("watched_drip_live", clock.t - 8, "0xwhale_core_1", "0xcex_hot_1", 6_000.0),  # $300
                    OnChainTransfer("whale_cex_live", clock.t - 5, "0xunwatched_whale", "0xcex_hot_1", 1_200_000.0),  # $60k
                ]
            )
            sig1 = provider.collect(coin, _sample_snap(price=0.05), [])
            self.assertEqual(len(provider._ledger["SKYAI"]), 3)
            self.assertAlmostEqual(sig1["realized_1h_usd"], 60_300.0)
            self.assertAlmostEqual(sig1["window_24h"]["realized_usd"], 60_500.0)
            # Material >= $50k live tx flushed immediately even inside 300s interval
            self.assertTrue(ledger_path.is_file())
            saved = json.loads(ledger_path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved["symbols"]["SKYAI"]), 3)

    def test_b1_alchemy_incremental_block_cursor_advances_after_first_sweep(self) -> None:
        seen_from_blocks: list[str] = []

        class _MockAlchemyClient(LiveOnChainClient):
            def _post_json(self, url: str, payload: dict[str, Any]) -> Any:
                param = payload["params"][0]
                seen_from_blocks.append(param["fromBlock"])
                return {
                    "result": {
                        "transfers": [
                            {
                                "uniqueId": "tx1:log:0",
                                "blockNum": "0x1000",  # block 4096
                                "from": "0xwhale1",
                                "to": "0xcex1",
                                "value": 1000.0,
                                "metadata": {"blockTimestamp": "2026-12-29T10:00:00Z"},
                            }
                        ]
                    }
                }

        client = _MockAlchemyClient(alchemy_api_key="test_key")
        client.fetch_recent_transfers("bsc", "0xContract", ["0xwhale1"])
        self.assertTrue(all(b == "0x0" for b in seen_from_blocks))

        seen_from_blocks.clear()
        client.fetch_recent_transfers("bsc", "0xContract", ["0xwhale1"])
        # 4096 - 20 = 4076 = 0xfec
        self.assertTrue(all(b == hex(4096 - 20) for b in seen_from_blocks))

    def test_b2_decisions_jsonl_rotation_and_compact_schema_compatible_with_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "decisions.jsonl"
            channel = _RecordingChannel()
            mgr = Layer3AlertManager(
                Layer3Config(
                    cooldown_minutes=30,
                    decision_log_path=log_path,
                    quiet_hours_enabled=False,
                ),
                cooldown_manager=CooldownManager(30),
                channel=channel,
                dry_run=False,
            )
            mgr.decision_log_max_bytes = 2500  # small limit to verify rotation
            mgr.decision_log_backup_count = 2

            for idx in range(5):
                snap = _sample_snap(f"COIN{idx}", price=1.0 + idx)
                snap.extra_signals["onchain_flow"] = {
                    "chain": "bsc",
                    "status_1h": "出货(已变现)",
                    "realized_1h_usd": 80_000.0,
                    "large_transfers": [{"tx_id": f"tx{j}"} for j in range(10)],
                    "window_24h": {"realized_usd": 120_000.0, "redistributed_usd": 10_000.0},
                }
                ev = TriggerEvent(
                    symbol=f"COIN{idx}",
                    binance_symbol=f"COIN{idx}USDT",
                    snapshot=snap,
                    anomalies=[
                        AnomalyHit("volume_spike", "vol", 4.0, 1.0, 3.0, "high", "vol spike")
                    ],
                    priority="P1",
                )
                j = Layer2Judgment(
                    event_id=ev.event_id,
                    symbol=ev.symbol,
                    passed=True,
                    reason="放量异动确认",
                    sentiment="bullish",
                    confidence=0.85,
                    raw_response='{"passed":true,"reason":"放量异动确认"}',
                )
                mgr.process(ev, j)

            # Rotation produced backup file(s)
            self.assertTrue(log_path.is_file())
            self.assertTrue(log_path.with_name("decisions.jsonl.1").is_file())

            # Latest log lines have compact top-level audit fields and parse cleanly in review_decisions
            raw_line = log_path.read_text(encoding="utf-8").strip().splitlines()[-1]
            rec = json.loads(raw_line)
            for key in ("timestamp", "symbol", "priority", "action", "reason", "decision", "trigger", "judgment"):
                self.assertIn(key, rec)
            self.assertNotIn("extra_signals", rec["trigger"].get("extra_context", {}))
            self.assertNotIn("large_transfers", rec["trigger"]["snapshot"]["extra_signals"]["onchain_flow"])

            loaded, skips = load_decision_records(log_path, days=3650)
            self.assertGreaterEqual(len(loaded), 1)
            self.assertEqual(skips, 0)

    def test_b2_ollama_prompt_is_deduplicated_and_compact(self) -> None:
        detector = AnomalyDetector(config=Layer2Config())  # type: ignore[arg-type]
        _ = detector  # verify import cleanliness; build direct event below
        snap = _sample_snap("IDOL", price=0.03)
        snap.extra_signals["onchain_flow"] = {
            "chain": "bsc",
            "status_1h": "出货(已变现)",
            "realized_1h_usd": 80_000.0,
            "large_transfers": [{"tx_id": f"tx_{i}", "from": "0x" + "a" * 40} for i in range(10)],
            "window_24h": {"realized_usd": 200_000.0},
        }
        ev = TriggerEvent(
            symbol="IDOL",
            binance_symbol="IDOLUSDT",
            snapshot=snap,
            anomalies=[AnomalyHit("onchain_cex_inflow", "usd", 80_000.0, 50_000.0, 0.2, "high", "inflow")],
            priority="P1",
            extra_context={"risk_assessment": {"score": 4, "tier": "P1"}},
        )
        analyzer = Layer2Analyzer(Layer2Config(live_sources_enabled=False), llm_client=DryRunOllamaClient())
        prompt = analyzer._build_user_prompt(ev, [])
        self.assertNotIn('"large_transfers"', prompt)
        self.assertLess(len(prompt), 2500)

    def test_b3_shared_cycle_client_eliminates_duplicate_1d_kline_fetch(self) -> None:
        calls: list[str] = []

        class _MockCycleClient(LiveCycleDataClient):
            def _get_json(self, path: str, params: dict[str, Any]) -> Any:
                calls.append(f"{path}:{params.get('interval')}:{params.get('limit')}")
                if "klines" in path:
                    return [[0, "1.0", "1.2", "0.8", "1.05"] for _ in range(90)]
                return [{"sumOpenInterestValue": "1000"}, {"sumOpenInterestValue": "1200"}]

        shared = _MockCycleClient()
        bc = BinanceFuturesClient(BinanceConfig(), daily_context_provider=shared)
        low30, high30, wick = bc._safe_daily_context("LABUSDT")
        self.assertAlmostEqual(low30 or 0.0, 0.8)
        self.assertAlmostEqual(high30 or 0.0, 1.2)
        self.assertIsNotNone(wick)
        # Calling cycle client again hits cache -> still only 1 kline fetch total!
        ctx = shared.fetch_cycle_context("LABUSDT")
        assert ctx is not None
        self.assertAlmostEqual(ctx.low_90d, 0.8)
        kline_calls = [c for c in calls if "klines" in c]
        self.assertEqual(len(kline_calls), 1)

    def test_b4_dexscreener_batch_prefetch_batches_multiple_contracts_into_one_call(self) -> None:
        urls_called: list[str] = []

        class _MockSpotClient(LiveCrossExchangeSpotClient):
            def _get_json(self, url: str) -> Any:
                urls_called.append(url)
                return {
                    "pairs": [
                        {
                            "chainId": "bsc",
                            "dexId": "pancakeswap",
                            "baseToken": {"address": "0xaaa"},
                            "priceUsd": "0.10",
                            "volume": {"h24": 500_000},
                            "liquidity": {"usd": 200_000},
                        },
                        {
                            "chainId": "bsc",
                            "dexId": "pancakeswap",
                            "baseToken": {"address": "0xbbb"},
                            "priceUsd": "0.20",
                            "volume": {"h24": 800_000},
                            "liquidity": {"usd": 300_000},
                        },
                    ]
                }

        client = _MockSpotClient(include_dex=True)
        coins = [
            CoinConfig("A", "AUSDT", custom_metadata={"onchain": {"chain": "bsc", "contract": "0xAAA"}}),
            CoinConfig("B", "BUSDT", custom_metadata={"onchain": {"chain": "bsc", "contract": "0xBBB"}}),
        ]
        client.prefetch_dex_quotes(coins)
        self.assertEqual(len(urls_called), 1)
        self.assertIn("0xAAA,0xBBB", urls_called[0])
        # Subsequent individual lookups hit cache with zero extra HTTP requests
        q_a = client._fetch_dex_quote("bsc", "0xAAA")
        q_b = client._fetch_dex_quote("bsc", "0xBBB")
        assert q_a is not None and q_b is not None
        self.assertAlmostEqual(q_a.price, 0.10)
        self.assertAlmostEqual(q_b.price, 0.20)
        self.assertEqual(len(urls_called), 1)

    def test_b5_p0_fast_lane_not_blocked_by_slow_p2_task(self) -> None:
        release_p2 = threading.Event()
        p2_started = threading.Event()
        order: list[str] = []

        class _SlowL2(TriggerHandler):
            def handle_trigger(self, event: TriggerEvent) -> Layer2Judgment:
                p2_started.set()
                release_p2.wait(timeout=3.0)
                order.append(f"L2:{event.priority}:{event.symbol}")
                return Layer2Judgment(event.event_id, event.symbol, True, "ok", "bullish", 0.85)

        channel = _RecordingChannel()
        mgr = Layer3AlertManager(
            Layer3Config(quiet_hours_enabled=False, decision_log_path=None, p0_bypass_layer2=True),
            cooldown_manager=CooldownManager(30),
            channel=channel,
            dry_run=False,
        )
        pipe = MonitorPipeline(_SlowL2(), mgr, async_dispatch=True)
        try:
            ev_p2 = TriggerEvent(
                symbol="LAB",
                binance_symbol="LABUSDT",
                snapshot=_sample_snap("LAB"),
                anomalies=[AnomalyHit("volume_spike", "vol", 4.0, 1.0, 3.0, "medium", "vol")],
                priority="P2",
            )
            ev_p0 = TriggerEvent(
                symbol="SKYAI",
                binance_symbol="SKYAIUSDT",
                snapshot=_sample_snap("SKYAI"),
                anomalies=[AnomalyHit("risk_critical", "score", 7.0, 0.0, 5.0, "high", "p0")],
                priority="P0",
                extra_context={"risk_assessment": {"score": 7, "tier": "P0", "summary_zh": "高危出货"}},
            )
            pipe.handle_trigger(ev_p2)
            self.assertTrue(p2_started.wait(timeout=2.0))

            # While P2 is stuck in Layer 2, P0 MUST complete immediately via dedicated P0 lane!
            pipe.handle_trigger(ev_p0)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not any(s == "SKYAI" for s, _, _ in channel.sent):
                time.sleep(0.02)
            self.assertTrue(any(s == "SKYAI" for s, _, _ in channel.sent))
            # P2 is still blocked while P0 already delivered!
            self.assertFalse(any(s == "LAB" for s, _, _ in channel.sent))
        finally:
            release_p2.set()
            pipe.close(wait=True)


class TestTierCSlimmingControls(unittest.TestCase):
    def test_c1_cards_mode_priority_all_and_off(self) -> None:
        ev_p0 = TriggerEvent(
            symbol="SKYAI",
            binance_symbol="SKYAIUSDT",
            snapshot=_sample_snap("SKYAI"),
            anomalies=[AnomalyHit("risk_critical", "score", 7.0, 0.0, 5.0, "high", "p0")],
            priority="P0",
            extra_context={"risk_assessment": {"score": 7, "tier": "P0", "summary_zh": "高危"}},
        )
        ev_launch = TriggerEvent(
            symbol="CATI",
            binance_symbol="CATIUSDT",
            snapshot=_sample_snap("CATI"),
            anomalies=[AnomalyHit("launch_ignition", "conf", 90.0, 0.0, 85.0, "high", "ignition")],
            priority="P1",
            extra_context={"launch_assessment": {"stage": "IGNITION", "confidence_pct": 90}},
        )
        ev_p1_routine = TriggerEvent(
            symbol="IDOL",
            binance_symbol="IDOLUSDT",
            snapshot=_sample_snap("IDOL"),
            anomalies=[AnomalyHit("risk_pivot_warning", "score", 4.0, 0.0, 3.0, "medium", "p1")],
            priority="P1",
            extra_context={"risk_assessment": {"score": 4, "tier": "P1", "summary_zh": "拐点预警"}},
        )
        ev_p2 = TriggerEvent(
            symbol="LAB",
            binance_symbol="LABUSDT",
            snapshot=_sample_snap("LAB"),
            anomalies=[AnomalyHit("stealth_oi_compression", "oi12h", 18.0, 0.0, 15.0, "medium", "coil")],
            priority="P2",
        )

        # Priority mode (default): ONLY P0 and launch render cards; routine P1/P2 are text_only
        mgr_prio = Layer3AlertManager(
            Layer3Config(cards_mode="priority", quiet_hours_enabled=False, decision_log_path=None),
            cooldown_manager=CooldownManager(30),
            channel=_RecordingChannel(),
            dry_run=False,
        )
        self.assertTrue(mgr_prio.should_render_card(ev_p0))
        self.assertTrue(mgr_prio.should_render_card(ev_launch))
        self.assertFalse(mgr_prio.should_render_card(ev_p1_routine))
        self.assertFalse(mgr_prio.should_render_card(ev_p2))

        j_p1 = Layer2Judgment(ev_p1_routine.event_id, "IDOL", True, "高位正资费偏热，注意防回撤。", "bearish", 0.85)
        mgr_prio.process(ev_p1_routine, j_p1)
        sent_sym, sent_text, sent_meta = mgr_prio.channel.sent[-1]  # type: ignore[attr-defined]
        self.assertEqual(sent_sym, "IDOL")
        self.assertEqual(sent_meta.get("delivery_mode"), "text_only")
        self.assertNotIn("card_image_path", sent_meta)
        self.assertIn("📦 24h总出货：", sent_text)
        self.assertIn("⚠️【警惕/收紧止损】IDOL", sent_text)
        self.assertIn("🛡️ 防守线：", sent_text)
        self.assertEqual(len(sent_text.splitlines()), 6)

        # All mode: every tier renders cards
        mgr_all = Layer3AlertManager(
            Layer3Config(cards_mode="all", quiet_hours_enabled=False, decision_log_path=None),
            dry_run=True,
        )
        self.assertTrue(mgr_all.should_render_card(ev_p1_routine))
        self.assertTrue(mgr_all.should_render_card(ev_p2))

        # Off mode: zero cards
        mgr_off = Layer3AlertManager(
            Layer3Config(cards_mode="off", quiet_hours_enabled=False, decision_log_path=None),
            dry_run=True,
        )
        self.assertFalse(mgr_off.should_render_card(ev_p0))
        self.assertFalse(mgr_off.should_render_card(ev_launch))

    def test_c2_paper_trading_toggle_controls_simulator_wiring(self) -> None:
        from config.settings import AppConfig, OnChainConfig
        from main import build_runtime

        with tempfile.TemporaryDirectory() as tmp:
            wl = Path(tmp) / "coins.json"
            wl.write_text('{"coins": [{"symbol": "LAB", "binance_symbol": "LABUSDT"}]}', encoding="utf-8")
            cfg_off = AppConfig(
                dry_run=True,
                watchlist_path=wl,
                onchain=OnChainConfig(enabled=False, ledger_state_path=None),
                cross_exchange=CrossExchangeConfig(enabled=False),
                layer3=Layer3Config(
                    paper_trading_enabled=False,
                    decision_log_path=None,
                    cooldown_state_path=Path(tmp) / "cd.json",
                ),
            )
            poller, pipe = build_runtime(cfg_off, use_mock=False, async_dispatch=False)
            try:
                self.assertIsNone(getattr(poller, "paper_trader", None))
                self.assertIsNone(poller.on_snapshot)
            finally:
                # Stop background liquidation stream if started
                liq = getattr(poller.market_client, "_liquidation_stream", None)
                if liq is not None:
                    liq.stop()
                pipe.close(wait=True)

    def test_c3_p2_noise_filter_suppresses_isolated_1m_pulse_but_keeps_real_signals(self) -> None:
        l2_calls = 0

        class _CountL2(TriggerHandler):
            def handle_trigger(self, event: TriggerEvent) -> Layer2Judgment:
                nonlocal l2_calls
                l2_calls += 1
                return Layer2Judgment(event.event_id, event.symbol, True, "确认有效", "bullish", 0.85)

        channel = _RecordingChannel()
        mgr = Layer3AlertManager(
            Layer3Config(
                quiet_hours_enabled=False,
                decision_log_path=None,
                p2_noise_filter_enabled=True,
                p2_min_risk_score=2,
                p2_min_launch_confidence=50,
            ),
            cooldown_manager=CooldownManager(30),
            channel=channel,
            dry_run=False,
        )
        pipe = MonitorPipeline(_CountL2(), mgr, async_dispatch=False)

        # 1) Isolated P2 1m medium pulse with risk=0, launch=0, onchain=0 -> SUPPRESSED before L2!
        ev_noise = TriggerEvent(
            symbol="ZEST",
            binance_symbol="ZESTUSDT",
            snapshot=_sample_snap("ZEST"),
            anomalies=[AnomalyHit("volume_spike", "vol", 3.1, 1.0, 3.0, "medium", "minor 1m vol")],
            priority="P2",
            extra_context={
                "risk_assessment": {"score": 0, "tier": "P2"},
                "launch_assessment": {"stage": "NONE", "confidence_pct": 0},
            },
        )
        out_noise = pipe.handle_trigger(ev_noise)
        assert out_noise is not None
        self.assertEqual(out_noise.decision.status, "suppressed_p2_noise")
        self.assertEqual(l2_calls, 0)

        # 2) Same 1m rule backed by risk >= 2 -> PASSES to L2!
        ev_risk_backed = TriggerEvent(
            symbol="IDOL",
            binance_symbol="IDOLUSDT",
            snapshot=_sample_snap("IDOL"),
            anomalies=[AnomalyHit("volume_spike", "vol", 3.5, 1.0, 3.0, "medium", "vol")],
            priority="P2",
            extra_context={
                "risk_assessment": {"score": 2, "tier": "P2"},
                "launch_assessment": {"stage": "NONE", "confidence_pct": 0},
            },
        )
        out_rb = pipe.handle_trigger(ev_risk_backed)
        assert out_rb is not None
        self.assertEqual(out_rb.decision.status, "sent")
        self.assertEqual(l2_calls, 1)

        # 3) Same 1m rule backed by launch >= 50% -> PASSES to L2!
        ev_launch_backed = TriggerEvent(
            symbol="CATI",
            binance_symbol="CATIUSDT",
            snapshot=_sample_snap("CATI"),
            anomalies=[AnomalyHit("price_change", "px", 3.5, 1.0, 3.0, "medium", "px")],
            priority="P2",
            extra_context={
                "risk_assessment": {"score": 0, "tier": "P2"},
                "launch_assessment": {"stage": "BASE_WATCH", "confidence_pct": 55},
            },
        )
        out_lb = pipe.handle_trigger(ev_launch_backed)
        assert out_lb is not None
        self.assertEqual(out_lb.decision.status, "sent")
        self.assertEqual(l2_calls, 2)

        # 4) Structural rule (stealth_oi_compression) at P2 -> ALWAYS PASSES to L2!
        ev_struct = TriggerEvent(
            symbol="STAR",
            binance_symbol="STARUSDT",
            snapshot=_sample_snap("STAR"),
            anomalies=[AnomalyHit("stealth_oi_compression", "oi12h", 18.0, 0.0, 15.0, "medium", "coil")],
            priority="P2",
            extra_context={
                "risk_assessment": {"score": 0, "tier": "P2"},
                "launch_assessment": {"stage": "BASE_WATCH", "confidence_pct": 30},
            },
        )
        out_st = pipe.handle_trigger(ev_struct)
        assert out_st is not None
        self.assertEqual(out_st.decision.status, "sent")
        self.assertEqual(l2_calls, 3)

    def test_c5_composite_alert_channel_removed(self) -> None:
        import layer3
        import layer3.telegram as tg_mod

        self.assertFalse(hasattr(layer3, "CompositeAlertChannel"))
        self.assertFalse(hasattr(tg_mod, "CompositeAlertChannel"))


if __name__ == "__main__":
    unittest.main()
