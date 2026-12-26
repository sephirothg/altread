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

    Enforces:
    - Quiet hours (00:00-09:00 UTC+8): only P0 alerts proceed; P1/P2 skip Layer 2.
    - Tier-scoped cooldowns: P0/P1 penetrate P2 cooldown, and cooled-down events
      skip Layer 2 cleanly.
    - P0 fast-path: critical multi-factor risk resonance bypasses Layer 2 latency
      when ``p0_bypass_layer2=True``.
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
        logger.info(
            "Pipeline received Layer 1 trigger [%s] %s (tier=%s)",
            event.event_id,
            event.symbol,
            event.priority,
        )

        # 1) Quiet hours check (00:00-09:00 Beijing Time: only P0 wakes up)
        if self.layer3_manager.is_blocked_by_quiet_hours(event.priority):
            decision = self.layer3_manager.skip_quiet_hours(event)
            outcome = PipelineOutcome(event=event, judgment=None, decision=decision)
            self.outcomes.append(outcome)
            return outcome

        # 2) Tier-specific cooldown check (P0/P1 penetrate P2 cooldown!)
        in_cd, _, _ = self.layer3_manager.is_in_cooldown_for_event(event)
        if in_cd:
            decision = self.layer3_manager.skip_in_cooldown(event)
            outcome = PipelineOutcome(event=event, judgment=None, decision=decision)
            self.outcomes.append(outcome)
            return outcome

        # 3) P0 critical risk fast-path (zero LLM delay on hard multi-factor resonance)
        if event.priority.upper() == "P0" and self.layer3_manager.config.p0_bypass_layer2:
            risk = event.extra_context.get("risk_assessment") or {}
            summary = str(risk.get("summary_zh") or "多维高危信号共振，注意回撤砸盘风险。")
            judgment = Layer2Judgment(
                event_id=event.event_id,
                symbol=event.symbol,
                passed=True,
                reason=f"高危共振直推：{summary}",
                sentiment="bearish",
                confidence=0.95,
                summary=summary,
                sources_checked=["python_risk_scorer_p0_fastpath"],
                model="p0-rule-fastpath",
            )
            decision = self.layer3_manager.process(event, judgment)
            outcome = PipelineOutcome(event=event, judgment=judgment, decision=decision)
            self.outcomes.append(outcome)
            return outcome

        # 4) Standard Layer 2 local Ollama verification -> Layer 3
        judgment = self.layer2_handler.handle_trigger(event)
        decision = self.layer3_manager.process(event, judgment)
        outcome = PipelineOutcome(event=event, judgment=judgment, decision=decision)
        self.outcomes.append(outcome)
        return outcome
