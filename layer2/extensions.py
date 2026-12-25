"""Extension hooks for Layer 2 context injection and trigger enrichment.

Custom research modules can attach qualitative notes, cohort profiles, or
post-trigger enrichment lookups without modifying core Layer 2 code.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from utils.models import Layer2ContextItem, TriggerEvent


class ContextSource(ABC):
    """Provides recent contextual items (news, social, or custom research) for Layer 2."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Unique identifier for this context source."""

    @abstractmethod
    def fetch(self, event: TriggerEvent, lookback_hours: int) -> list[Layer2ContextItem]:
        """Return context items relevant to ``event`` within ``lookback_hours``."""


class TriggerEnricher(ABC):
    """Optional hook executed ONLY after a Layer 1 anomaly fires, before Layer 2 LLM.

    Ideal for heavier lookups (e.g., deep order-book snapshots or historical
    context queries) that would be too expensive to run every 60 seconds across
    dozens of coins in Layer 1.
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """Unique identifier for this trigger enricher."""

    @abstractmethod
    def enrich(self, event: TriggerEvent) -> dict[str, Any]:
        """Return structured enrichment payload merged into ``event.extra_context``."""


class Layer2HookRegistry:
    """Registry holding optional Layer 2 context providers and trigger enrichers."""

    def __init__(self) -> None:
        self._context_sources: list[ContextSource] = []
        self._trigger_enrichers: list[TriggerEnricher] = []

    def register_context_source(self, source: ContextSource) -> None:
        self._context_sources.append(source)

    def register_trigger_enricher(self, enricher: TriggerEnricher) -> None:
        self._trigger_enrichers.append(enricher)

    @property
    def context_sources(self) -> tuple[ContextSource, ...]:
        return tuple(self._context_sources)

    @property
    def trigger_enrichers(self) -> tuple[TriggerEnricher, ...]:
        return tuple(self._trigger_enrichers)
