"""End-to-end pipeline test verifying Layer 1 -> Layer 2 -> Layer 3 and extension hooks."""

from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from config.settings import AppConfig, Layer1Config, Layer1Thresholds, Layer2Config, Layer3Config
from config.watchlist import CoinConfig, save_watchlist
from layer1.extensions import AnomalyRule, Layer1HookRegistry, SignalProvider
from layer2.extensions import ContextSource, Layer2HookRegistry, TriggerEnricher
from main import build_runtime
from utils.extension_hooks import ExtensionHookBundle
from utils.models import AnomalyHit, Layer2ContextItem, MarketSnapshot, TriggerEvent


class _StubOrderflowSignalProvider(SignalProvider):
    @property
    def name(self) -> str:
        return "orderflow_stub"

    def collect(
        self,
        coin: CoinConfig,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
    ) -> dict[str, Any]:
        return {"book_imbalance": 0.92 if coin.symbol == "LAB" else 0.10}


class _StubOrderflowRule(AnomalyRule):
    @property
    def name(self) -> str:
        return "book_imbalance_stub"

    def evaluate(
        self,
        snapshot: MarketSnapshot,
        history: Sequence[MarketSnapshot],
        thresholds: Layer1Thresholds,
        coin: CoinConfig,
    ) -> AnomalyHit | None:
        sig = snapshot.extra_signals.get("orderflow_stub", {})
        imbalance = float(sig.get("book_imbalance", 0.0))
        if imbalance >= 0.85:
            return AnomalyHit(
                rule_name=self.name,
                metric="book_imbalance",
                current_value=imbalance,
                baseline_value=0.5,
                threshold=0.85,
                severity="high",
                description=f"Orderflow stub book imbalance {imbalance:.2f}",
            )
        return None


class _StubDepthEnricher(TriggerEnricher):
    @property
    def name(self) -> str:
        return "depth_enricher_stub"

    def enrich(self, event: TriggerEvent) -> dict[str, Any]:
        return {"top10_bid_usd": 750_000}


class _StubCohortContextSource(ContextSource):
    @property
    def name(self) -> str:
        return "cohort_context_stub"

    def fetch(self, event: TriggerEvent, lookback_hours: int) -> list[Layer2ContextItem]:
        return [
            Layer2ContextItem(
                source="custom_research",
                title=f"Cohort context stub for {event.symbol}",
                summary="Historical cohort typically builds OI prior to volatility expansion.",
            )
        ]


class TestPipelineAndExtensionHooks(unittest.TestCase):
    def test_end_to_end_pipeline_with_extension_hook_bundle_and_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            watchlist_path = Path(tmp) / "coins.json"
            decision_log = Path(tmp) / "decisions.jsonl"
            save_watchlist(
                watchlist_path,
                [
                    CoinConfig(
                        symbol="LAB",
                        binance_symbol="LABUSDT",
                        custom_metadata={
                            "cohort_labels": ["COHORT_A"],
                            "aliases": ["LabToken"],
                            "research_notes": "Watch OI + book imbalance.",
                        },
                    ),
                    CoinConfig(symbol="FOLKS", binance_symbol="FOLKSUSDT"),
                ],
            )

            cfg = AppConfig(
                dry_run=True,
                watchlist_path=watchlist_path,
                layer1=Layer1Config(poll_interval_seconds=0),
                layer2=Layer2Config(enabled=True),
                layer3=Layer3Config(
                    enabled=True,
                    cooldown_minutes=30,
                    decision_log_path=decision_log,
                    quiet_hours_enabled=False,
                ),
            )

            l1_hooks = Layer1HookRegistry()
            l2_hooks = Layer2HookRegistry()
            bundle = ExtensionHookBundle(
                name="test_extension_bundle",
                layer1_signal_providers=[_StubOrderflowSignalProvider()],
                layer1_rules=[_StubOrderflowRule()],
                layer2_trigger_enrichers=[_StubDepthEnricher()],
                layer2_context_sources=[_StubCohortContextSource()],
            )
            bundle.register_into(l1_hooks, l2_hooks)

            poller, pipeline = build_runtime(
                cfg,
                use_mock=True,
                simulate_spike=None,
                layer1_hooks=l1_hooks,
                layer2_hooks=l2_hooks,
            )

            # Cycle 1: Custom rule triggers for LAB, flows through L2 -> L3 (dry_run)
            triggers_c1 = poller.poll_once()
            self.assertEqual(len(triggers_c1), 1)
            self.assertEqual(triggers_c1[0].symbol, "LAB")
            self.assertEqual(len(pipeline.outcomes), 1)

            out1 = pipeline.outcomes[0]
            self.assertIn("orderflow_stub", out1.event.snapshot.extra_signals)
            self.assertIn("depth_enricher_stub", out1.event.extra_context.get("enrichments", {}))
            assert out1.judgment is not None
            self.assertIn("coin_custom_metadata", out1.judgment.sources_checked)
            self.assertIn("cohort_context_stub", out1.judgment.sources_checked)
            self.assertTrue(out1.judgment.passed)
            self.assertEqual(out1.decision.status, "dry_run")

            # Cycle 2: Same coin triggers again -> suppressed by 30-min cooldown (Layer 2 skipped!)
            poller.poll_once()
            self.assertEqual(len(pipeline.outcomes), 2)
            self.assertEqual(pipeline.outcomes[1].decision.status, "suppressed_cooldown")
            self.assertIsNone(pipeline.outcomes[1].judgment)

            # Confirm audit log captured both cycles
            records = [
                json.loads(line)
                for line in decision_log.read_text(encoding="utf-8").strip().splitlines()
            ]
            self.assertEqual(len(records), 2)


if __name__ == "__main__":
    unittest.main()
