"""Layer 2 analyzer: triggered only by Layer 1, calls local Ollama for judgment."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from config.settings import Layer2Config
from layer2.extensions import ContextSource, Layer2HookRegistry
from layer2.interface import TriggerHandler
from layer2.ollama_client import LLMClient, OllamaClient, OllamaError
from layer2.sources import build_default_sources
from utils.models import Layer2ContextItem, Layer2Judgment, TriggerEvent

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "You are Layer 2 of a 3-layer altcoin perpetual futures monitor. "
    "You receive a fresh quantitative Layer 1 anomaly trigger, Python-precomputed "
    "smart_money_diagnosis flags, plus recent (last 2 hours) news, social posts, and on-chain context. "
    "Trust the precomputed smart_money_diagnosis flags: if 'trapped_long_whales_not_bullish_support' "
    "is present, do NOT treat high static long count as bullish; give higher weight to fresh 1h/24h "
    "net flows, 'short_squeeze_fuel', and on-chain CEX/split signals. "
    "Both bullish (breakout, accumulation, short squeeze) AND bearish (breakdown, distribution, "
    "long liquidation cascade) high-conviction setups are eligible to pass. "
    "When priority is P1, pay special attention to extra_context.risk_assessment (pivot/distribution "
    "factors) and confirm whether pullback or distribution risk warrants warning the user. "
    "Distinguish carefully between 24h historical price_change_pct_24h and the fresh short-term "
    "layer1_anomalies; reject minor noise or unconfirmed low-severity flickers. "
    "Respond strictly as a JSON object with keys: "
    '"passed" (boolean), "sentiment" ("bullish"|"bearish"|"neutral"|"unknown"), '
    '"confidence" (float 0.0-1.0), '
    '"reason" (one very short plain Simplified Chinese sentence <= 35 Chinese characters, '
    "written for a non-technical reader with NO finance jargon like OI, L/S, taker, or divergence), "
    'and "summary" (short plain Simplified Chinese summary <= 50 characters).'
)


class Layer2Analyzer(TriggerHandler):
    """Consumes Layer 1 TriggerEvents and produces structured Layer2Judgments."""

    def __init__(
        self,
        config: Layer2Config,
        *,
        llm_client: LLMClient | None = None,
        sources: Sequence[ContextSource] | None = None,
        hooks: Layer2HookRegistry | None = None,
    ) -> None:
        self.config = config
        self.llm_client = llm_client or OllamaClient(config)
        self.hooks = hooks or Layer2HookRegistry()
        self._sources: list[ContextSource] = (
            list(sources) if sources is not None else build_default_sources(config)
        )
        for ext_source in self.hooks.context_sources:
            if ext_source not in self._sources:
                self._sources.append(ext_source)

    def add_source(self, source: ContextSource) -> None:
        """Dynamically attach an extra context source (e.g., custom research notes)."""
        self._sources.append(source)

    def _run_enrichers(self, event: TriggerEvent) -> None:
        for enricher in self.hooks.trigger_enrichers:
            try:
                enrichment = enricher.enrich(event)
            except Exception:
                logger.exception(
                    "Layer 2 trigger enricher '%s' failed for %s", enricher.name, event.symbol
                )
                continue
            if enrichment:
                event.extra_context.setdefault("enrichments", {})[enricher.name] = enrichment

    def _collect_context(self, event: TriggerEvent) -> tuple[list[Layer2ContextItem], list[str]]:
        sources_checked = [source.name for source in self._sources]
        if not self._sources:
            return [], sources_checked

        def _fetch_one(source: ContextSource) -> list[Layer2ContextItem]:
            try:
                return source.fetch(event, self.config.lookback_hours)
            except Exception:
                logger.exception(
                    "Layer 2 context source '%s' failed for %s", source.name, event.symbol
                )
                return []

        items: list[Layer2ContextItem] = []
        max_workers = min(8, len(self._sources))
        if max_workers <= 1:
            for source in self._sources:
                items.extend(_fetch_one(source))
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                for fetched in pool.map(_fetch_one, self._sources):
                    items.extend(fetched)
        return items, sources_checked

    def _build_user_prompt(
        self,
        event: TriggerEvent,
        context_items: Sequence[Layer2ContextItem],
    ) -> str:
        payload = {
            "symbol": event.symbol,
            "binance_symbol": event.binance_symbol,
            "priority": event.priority,
            "triggered_at": event.triggered_at.isoformat(),
            "layer1_anomalies": [hit.to_dict() for hit in event.anomalies],
            "metrics_snapshot": event.snapshot.to_dict(),
            "extra_context": event.extra_context,
            "lookback_hours": self.config.lookback_hours,
            "recent_context_items": [item.to_dict() for item in context_items],
        }
        return (
            "Evaluate this Layer 1 anomaly event and return the required JSON judgment:\n"
            + json.dumps(payload, indent=2)
        )

    @staticmethod
    def _parse_confidence(raw: Any) -> float:
        if isinstance(raw, (int, float)):
            val = float(raw)
            if val > 1.0 and val <= 100.0:
                val /= 100.0
            return max(0.0, min(1.0, val))
        if isinstance(raw, str):
            text = raw.strip().lower()
            word_map = {"high": 0.85, "medium": 0.60, "moderate": 0.60, "low": 0.30}
            if text in word_map:
                return word_map[text]
            if text.endswith("%"):
                try:
                    return max(0.0, min(1.0, float(text[:-1].strip()) / 100.0))
                except ValueError:
                    return 0.0
            try:
                val = float(text)
                if val > 1.0 and val <= 100.0:
                    val /= 100.0
                return max(0.0, min(1.0, val))
            except ValueError:
                return 0.0
        return 0.0

    def _parse_judgment(
        self,
        event: TriggerEvent,
        raw_response: str,
        sources_checked: list[str],
    ) -> Layer2Judgment:
        try:
            data: dict[str, Any] = json.loads(raw_response)
        except json.JSONDecodeError as exc:
            return Layer2Judgment(
                event_id=event.event_id,
                symbol=event.symbol,
                passed=False,
                reason=f"Failed to parse Ollama JSON output: {exc}",
                sentiment="unknown",
                confidence=0.0,
                summary="",
                sources_checked=sources_checked,
                model=self.llm_client.model_name,
                raw_response=raw_response,
            )

        raw_passed = bool(data.get("passed", False))
        confidence = self._parse_confidence(data.get("confidence", 0.0))

        sentiment_raw = str(data.get("sentiment", "unknown")).strip().lower()
        sentiment_aliases = {
            "positive": "bullish",
            "long": "bullish",
            "negative": "bearish",
            "short": "bearish",
            "mixed": "neutral",
        }
        sentiment = sentiment_aliases.get(sentiment_raw, sentiment_raw)
        if sentiment not in {"bullish", "bearish", "neutral", "unknown"}:
            sentiment = "unknown"

        reason = str(data.get("reason", "")).strip() or "No reason provided by LLM."
        summary = str(data.get("summary", "")).strip()

        passed = raw_passed and confidence >= self.config.min_confidence
        if raw_passed and not passed:
            reason = (
                f"{reason} (Rejected: confidence {confidence:.2f} "
                f"< min {self.config.min_confidence:.2f})"
            )

        return Layer2Judgment(
            event_id=event.event_id,
            symbol=event.symbol,
            passed=passed,
            reason=reason,
            sentiment=sentiment,
            confidence=confidence,
            summary=summary,
            sources_checked=sources_checked,
            model=self.llm_client.model_name,
            raw_response=raw_response,
        )

    def handle_trigger(self, event: TriggerEvent) -> Layer2Judgment:
        if not self.config.enabled:
            return Layer2Judgment(
                event_id=event.event_id,
                symbol=event.symbol,
                passed=False,
                reason="Layer 2 is disabled in configuration.",
                model=self.llm_client.model_name,
            )

        self._run_enrichers(event)
        context_items, sources_checked = self._collect_context(event)
        user_prompt = self._build_user_prompt(event, context_items)

        try:
            raw_response = self.llm_client.generate_json(SYSTEM_PROMPT, user_prompt)
        except OllamaError as exc:
            logger.warning("Layer 2 Ollama call failed for %s: %s", event.symbol, exc)
            return Layer2Judgment(
                event_id=event.event_id,
                symbol=event.symbol,
                passed=False,
                reason=f"Ollama unavailable: {exc}",
                sentiment="unknown",
                confidence=0.0,
                sources_checked=sources_checked,
                model=self.llm_client.model_name,
            )

        judgment = self._parse_judgment(event, raw_response, sources_checked)
        logger.info(
            "L2 JUDGMENT [%s] %s | passed=%s | sentiment=%s | conf=%.2f | reason=%s",
            event.event_id,
            event.symbol,
            judgment.passed,
            judgment.sentiment,
            judgment.confidence,
            judgment.reason,
        )
        return judgment
