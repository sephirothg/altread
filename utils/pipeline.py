"""Pipeline orchestrator wiring Layer 1 -> Layer 2 -> Layer 3 cleanly."""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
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
    - Optional ``async_dispatch=True``: offloads Layer 2 Ollama inference + PNG
      card rendering + Telegram delivery to a dedicated background worker so
      Layer 1 polling never stalls on LLM or browser capture latency.
    """

    def __init__(
        self,
        layer2_handler: TriggerHandler,
        layer3_manager: Layer3AlertManager,
        *,
        async_dispatch: bool = False,
    ) -> None:
        self.layer2_handler = layer2_handler
        self.layer3_manager = layer3_manager
        self.async_dispatch = async_dispatch
        self.outcomes: list[PipelineOutcome] = []
        self._lock = threading.Lock()
        self._in_flight: set[tuple[str, str]] = set()
        self._executor: ThreadPoolExecutor | None = (
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="l2l3-dispatch")
            if async_dispatch
            else None
        )
        # Dedicated P0 fast-lane prevents slow P1/P2 Ollama inference or PNG renders
        # from head-of-line blocking urgent P0 escape alerts.
        self._p0_executor: ThreadPoolExecutor | None = (
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="l2l3-p0-fast")
            if async_dispatch
            else None
        )

    def _record_outcome(self, outcome: PipelineOutcome) -> None:
        with self._lock:
            self.outcomes.append(outcome)
            if len(self.outcomes) > 200:
                del self.outcomes[:-200]

    def _execute_downstream(self, event: TriggerEvent, inflight_key: tuple[str, str] | None = None) -> PipelineOutcome:
        try:
            # P0 critical risk fast-path (zero LLM delay on hard multi-factor resonance)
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
            else:
                judgment = self.layer2_handler.handle_trigger(event)

            decision = self.layer3_manager.process(event, judgment)
            outcome = PipelineOutcome(event=event, judgment=judgment, decision=decision)
            self._record_outcome(outcome)
            return outcome
        except Exception:
            logger.exception(
                "Async downstream dispatch failed for event %s (%s)",
                event.event_id,
                event.symbol,
            )
            fallback = AlertDecision(
                event_id=event.event_id,
                symbol=event.symbol,
                layer1_passed=event.has_anomalies,
                layer2_passed=False,
                cooldown_active=False,
                cooldown_remaining_seconds=0.0,
                alert_sent=False,
                status="dispatch_error",
                reason="Unhandled exception in Layer 2/3 dispatch worker.",
                priority=(event.priority or "P2").upper(),
            )
            outcome = PipelineOutcome(event=event, judgment=None, decision=fallback)
            self._record_outcome(outcome)
            return outcome
        finally:
            if inflight_key is not None:
                with self._lock:
                    self._in_flight.discard(inflight_key)

    def handle_trigger(self, event: TriggerEvent) -> PipelineOutcome | None:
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
            self._record_outcome(outcome)
            return outcome

        # 2) Tier-specific cooldown check (P0/P1 penetrate P2 cooldown!)
        in_cd, _, _ = self.layer3_manager.is_in_cooldown_for_event(event)
        if in_cd:
            decision = self.layer3_manager.skip_in_cooldown(event)
            outcome = PipelineOutcome(event=event, judgment=None, decision=decision)
            self._record_outcome(outcome)
            return outcome

        # 2B) Isolated P2 1m noise suppression (saves local Ollama GPU without blocking P0/P1/launch/onchain)
        suppressed_p2, p2_reason = self.layer3_manager.is_suppressed_p2_noise(event)
        if suppressed_p2:
            decision = self.layer3_manager.skip_p2_noise(event, p2_reason)
            outcome = PipelineOutcome(event=event, judgment=None, decision=decision)
            self._record_outcome(outcome)
            return outcome

        # 3) Async non-blocking handoff (live daemon mode) vs synchronous (tests/--once)
        if self._executor is not None:
            key = (event.symbol.upper(), self.layer3_manager.event_bucket(event)[0])
            with self._lock:
                if key in self._in_flight:
                    logger.info(
                        "Skipping duplicate in-flight trigger [%s] %s (%s)",
                        event.event_id,
                        event.symbol,
                        event.priority,
                    )
                    return None
                self._in_flight.add(key)
            target_pool = (
                self._p0_executor
                if (event.priority.upper() == "P0" and self._p0_executor is not None)
                else self._executor
            )
            target_pool.submit(self._execute_downstream, event, key)
            return None

        return self._execute_downstream(event)

    def close(self, *, wait: bool = True) -> None:
        """Gracefully drain and shut down async dispatch workers if enabled."""
        if self._p0_executor is not None:
            self._p0_executor.shutdown(wait=wait)
            self._p0_executor = None
        if self._executor is not None:
            self._executor.shutdown(wait=wait)
            self._executor = None
