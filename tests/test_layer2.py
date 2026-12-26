"""Unit tests for Layer 2 trigger interface and local Ollama skeleton."""

from __future__ import annotations

import json
import unittest

from config.settings import Layer2Config
from layer2.analyzer import Layer2Analyzer
from layer2.ollama_client import DryRunOllamaClient, LLMClient, OllamaError
from utils.models import AnomalyHit, MarketSnapshot, TriggerEvent, utc_now


def _sample_event(symbol: str = "LAB") -> TriggerEvent:
    snap = MarketSnapshot(
        symbol=symbol,
        binance_symbol=f"{symbol}USDT",
        timestamp=utc_now(),
        price=1.25,
        volume_24h=5_000_000.0,
        quote_volume_24h=6_250_000.0,
        interval_volume=420_000.0,
        open_interest=3_500_000.0,
        long_short_ratio=1.32,
    )
    hit = AnomalyHit(
        rule_name="oi_spike",
        metric="oi_change_pct",
        current_value=14.2,
        baseline_value=3_060_000.0,
        threshold=5.0,
        severity="high",
        description="Open Interest surge +14.2%",
    )
    return TriggerEvent(
        symbol=symbol,
        binance_symbol=f"{symbol}USDT",
        snapshot=snap,
        anomalies=[hit],
    )


class _FailingLLM(LLMClient):
    @property
    def model_name(self) -> str:
        return "failing-ollama"

    def generate_json(self, system_prompt: str, user_prompt: str) -> str:
        raise OllamaError("connection refused")


class _BadJsonLLM(LLMClient):
    @property
    def model_name(self) -> str:
        return "bad-json"

    def generate_json(self, system_prompt: str, user_prompt: str) -> str:
        return "not valid json"


class _StaticLLM(LLMClient):
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    @property
    def model_name(self) -> str:
        return "static-llm"

    def generate_json(self, system_prompt: str, user_prompt: str) -> str:
        return json.dumps(self._payload)


class TestLayer2(unittest.TestCase):
    def test_analyzer_passes_with_positive_high_confidence_judgment(self) -> None:
        analyzer = Layer2Analyzer(
            Layer2Config(min_confidence=0.6, live_sources_enabled=False),
            llm_client=DryRunOllamaClient(default_pass=True, default_confidence=0.82),
        )
        judgment = analyzer.handle_trigger(_sample_event())
        self.assertTrue(judgment.passed)
        self.assertEqual(judgment.sentiment, "bullish")
        self.assertGreaterEqual(judgment.confidence, 0.6)
        self.assertIn("news_placeholder", judgment.sources_checked)
        self.assertIn("social_placeholder", judgment.sources_checked)

    def test_analyzer_rejects_when_confidence_below_threshold(self) -> None:
        analyzer = Layer2Analyzer(
            Layer2Config(min_confidence=0.75, live_sources_enabled=False),
            llm_client=_StaticLLM(
                {
                    "passed": True,
                    "sentiment": "bullish",
                    "confidence": 0.45,
                    "reason": "Weak rumor on social media.",
                }
            ),
        )
        judgment = analyzer.handle_trigger(_sample_event())
        self.assertFalse(judgment.passed)
        self.assertIn("Rejected: confidence", judgment.reason)

    def test_analyzer_handles_ollama_unreachable_gracefully(self) -> None:
        analyzer = Layer2Analyzer(
            Layer2Config(live_sources_enabled=False),
            llm_client=_FailingLLM(),
        )
        judgment = analyzer.handle_trigger(_sample_event())
        self.assertFalse(judgment.passed)
        self.assertIn("Ollama unavailable", judgment.reason)

    def test_analyzer_handles_invalid_json_gracefully(self) -> None:
        analyzer = Layer2Analyzer(
            Layer2Config(live_sources_enabled=False),
            llm_client=_BadJsonLLM(),
        )
        judgment = analyzer.handle_trigger(_sample_event())
        self.assertFalse(judgment.passed)
        self.assertIn("Failed to parse", judgment.reason)

    def test_analyzer_normalizes_llm_sentiment_and_word_confidence(self) -> None:
        analyzer = Layer2Analyzer(
            Layer2Config(min_confidence=0.6, live_sources_enabled=False),
            llm_client=_StaticLLM(
                {
                    "passed": True,
                    "sentiment": "Positive",
                    "confidence": "High",
                    "reason": "Strong OI surge with catalyst.",
                }
            ),
        )
        judgment = analyzer.handle_trigger(_sample_event())
        self.assertTrue(judgment.passed)
        self.assertEqual(judgment.sentiment, "bullish")
        self.assertAlmostEqual(judgment.confidence, 0.85)
        # English reason must be replaced by Chinese fallback guard
        self.assertRegex(judgment.reason, r"[\u4e00-\u9fff]")

    def test_analyzer_rescues_high_confidence_bearish_warning_and_lean_sources(self) -> None:
        from layer2.sources import build_live_sources

        # Lean live sources: Binance announcements ON, English RSS & Reddit OFF by default
        sources = build_live_sources(Layer2Config(live_sources_enabled=True))
        names = [s.name for s in sources]
        self.assertIn("binance_square", names)
        self.assertNotIn("crypto_news", names)
        self.assertNotIn("reddit_social", names)

        # Bearish warning mistakenly marked passed=False by 9B LLM is rescued
        analyzer = Layer2Analyzer(
            Layer2Config(min_confidence=0.6, live_sources_enabled=False),
            llm_client=_StaticLLM(
                {
                    "worth_alerting": False,
                    "passed": False,
                    "sentiment": "bearish",
                    "confidence": 0.85,
                    "reason": "正资费太高且聪明钱持续流出，小心多头被强平砸盘。",
                }
            ),
        )
        judgment = analyzer.handle_trigger(_sample_event())
        self.assertTrue(judgment.passed)
        self.assertEqual(judgment.sentiment, "bearish")


if __name__ == "__main__":
    unittest.main()
