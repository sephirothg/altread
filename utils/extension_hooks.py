"""Extension bundle & hook contracts for custom microstructure & signal modules.

Contains hook interfaces, registration helpers, and lightweight per-coin
metadata helpers so custom quantitative signals can plug into Layer 1 and
Layer 2 without modifying core pipeline logic.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from layer1.extensions import AnomalyRule, Layer1HookRegistry, SignalProvider
from layer2.extensions import ContextSource, Layer2HookRegistry, TriggerEnricher
from utils.models import Layer2ContextItem, TriggerEvent


@dataclass(slots=True)
class CustomSignalMetadata:
    """Typed view over optional ``custom_metadata`` stored per coin in ``config/coins.json``."""

    cohort_labels: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    research_notes: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> CustomSignalMetadata:
        if not raw:
            return cls()
        known_keys = {"cohort_labels", "aliases", "research_notes"}
        return cls(
            cohort_labels=[str(x) for x in raw.get("cohort_labels", [])],
            aliases=[str(x) for x in raw.get("aliases", [])],
            research_notes=str(raw.get("research_notes", "")),
            extra={k: v for k, v in raw.items() if k not in known_keys},
        )

    @property
    def is_populated(self) -> bool:
        return bool(self.cohort_labels or self.aliases or self.research_notes or self.extra)


class CoinMetadataContextHook(ContextSource):
    """Lightweight built-in hook that forwards configured coin metadata to Layer 2.

    Returns an empty list when a coin has no ``custom_metadata`` configured, so
    it adds zero noise until custom metadata is populated in ``config/coins.json``.
    """

    @property
    def name(self) -> str:
        return "coin_custom_metadata"

    def fetch(self, event: TriggerEvent, lookback_hours: int) -> list[Layer2ContextItem]:
        meta = CustomSignalMetadata.from_dict(event.extra_context.get("custom_metadata"))
        if not meta.is_populated:
            return []

        parts: list[str] = []
        if meta.cohort_labels:
            parts.append(f"Cohort labels: {', '.join(meta.cohort_labels)}")
        if meta.aliases:
            parts.append(f"Aliases: {', '.join(meta.aliases)}")
        if meta.research_notes:
            parts.append(f"Notes: {meta.research_notes}")

        return [
            Layer2ContextItem(
                source="custom_research",
                title=f"Configured metadata profile for {event.symbol}",
                summary=" | ".join(parts) or "Additional custom metadata present.",
                metadata={
                    "cohort_labels": meta.cohort_labels,
                    "aliases": meta.aliases,
                    "extra": meta.extra,
                },
            )
        ]


@dataclass(slots=True)
class ExtensionHookBundle:
    """Groups all extension hooks provided by a custom signal module.

    Allows plugging an entire research/signal module into Layer 1 and Layer 2
    in one call without modifying core polling, detection, or LLM code.
    """

    name: str
    layer1_signal_providers: list[SignalProvider] = field(default_factory=list)
    layer1_rules: list[AnomalyRule] = field(default_factory=list)
    layer2_trigger_enrichers: list[TriggerEnricher] = field(default_factory=list)
    layer2_context_sources: list[ContextSource] = field(default_factory=list)

    def register_into(
        self,
        layer1_hooks: Layer1HookRegistry,
        layer2_hooks: Layer2HookRegistry,
    ) -> None:
        """Attach all hooks in this bundle to the Layer 1 and Layer 2 registries."""
        for provider in self.layer1_signal_providers:
            layer1_hooks.register_signal_provider(provider)
        for rule in self.layer1_rules:
            layer1_hooks.register_rule(rule)
        for enricher in self.layer2_trigger_enrichers:
            layer2_hooks.register_trigger_enricher(enricher)
        for source in self.layer2_context_sources:
            layer2_hooks.register_context_source(source)
