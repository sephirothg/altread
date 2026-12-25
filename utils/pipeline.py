"""Pipeline orchestrator wiring Layer 1 -> Layer 2 -> Layer 3 cleanly."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from layer2.interface import TriggerHandler
from layer3.alert_manager import Layer3AlertManager
from utils.models import AlertDecision, Layer2Judgment, TriggerEvent

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class PipelineOutcome:
    """Complete trace of a single Layer 1 trigger through Layer 2 and Layer 3."""

    event: TriggerEvent
    judgment: Layer2Judgment | None
    decision: AlertDecision


class MonitorPipeline:
    """Connects Layer 1 TriggerEvents into Layer 2 and Layer 3.

    Keeping this wiring outside Layer 1 guarantees Layer 1 stays pure Python
    with zero knowledge of Ollama or alert transports. Also short-circuits
    Layer 2 when a coin is already inside its Layer 3 cooldown window.
    """

    def __init__(
        self,
        layer2_handler: TriggerHandler,
        layer3_manager: Layer3AlertManager,
    ) -> None:
        self.layer2_handler = layer2_handler
        self.layer3_manager = layer3_manager
        self.outcomes: list[PipelineOutcome] = []

    def handle_trigger(self, event: TriggerEvent) -> PipelineOutcome:
        logger.info("Pipeline received Layer 1 trigger [%s] for %s", event.event_id, event.symbol)
        if self.layer3_manager.cooldown.is_in_cooldown(event.symbol):
            decision = self.layer3_manager.skip_in_cooldown(event)
            outcome = PipelineOutcome(event=event, judgment=None, decision=decision)
            self.outcomes.append(outcome)
            return outcome

        judgment = self.layer2_handler.handle_trigger(event)
        decision = self.layer3_manager.process(event, judgment)
        outcome = PipelineOutcome(event=event, judgment=judgment, decision=decision)
        self.outcomes.append(outcome)
        return outcome
