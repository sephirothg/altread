"""Clean Layer 1 -> Layer 2 trigger interface."""

from __future__ import annotations

from abc import ABC, abstractmethod

from utils.models import Layer2Judgment, TriggerEvent


class TriggerHandler(ABC):
    """Contract for Layer 2 consumers triggered by Layer 1 anomalies."""

    @abstractmethod
    def handle_trigger(self, event: TriggerEvent) -> Layer2Judgment:
        """Analyze a Layer 1 trigger event and return a structured pass/fail judgment."""
