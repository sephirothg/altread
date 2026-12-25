"""Layer 3 alert manager: dual-layer gate, 30-min cooldown, audit logging."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from config.settings import Layer3Config
from layer3.cooldown import CooldownManager
from layer3.imessage import AlertChannel, IMessagePlaceholderChannel
from utils.models import AlertDecision, Layer2Judgment, TriggerEvent

logger = logging.getLogger(__name__)


class Layer3AlertManager:
    """Evaluates final alert eligibility and dispatches high-value alerts.

    Strict invariant:
    An alert can ONLY be sent when BOTH:
      1. Layer 1 produced a valid anomaly ``TriggerEvent`` (``event.has_anomalies``)
      2. Layer 2 produced a positive ``Layer2Judgment`` (``judgment.passed``)
      3. The coin is NOT inside its per-coin cooldown window (default 30 min)
    """

    def __init__(
        self,
        config: Layer3Config,
        *,
        cooldown_manager: CooldownManager | None = None,
        channel: AlertChannel | None = None,
        dry_run: bool = False,
        record_cooldown_in_dry_run: bool = True,
    ) -> None:
        self.config = config
        self.dry_run = dry_run
        self.record_cooldown_in_dry_run = record_cooldown_in_dry_run
        self.cooldown = cooldown_manager or CooldownManager(
            cooldown_minutes=config.cooldown_minutes,
            state_path=None if dry_run else config.cooldown_state_path,
        )
        self.channel = channel or IMessagePlaceholderChannel(config)
        self.decision_log_path: Path | None = config.decision_log_path

    def format_alert_message(self, event: TriggerEvent, judgment: Layer2Judgment) -> str:
        """Build a concise, high-signal alert message for iMessage."""
        snap = event.snapshot
        anomaly_lines = "; ".join(event.reasons)
        ls_str = f"{snap.long_short_ratio:.2f}" if snap.long_short_ratio is not None else "n/a"
        oi_str = f"{snap.open_interest:,.2f}"
        return (
            f"[ALTCOIN ALERT] {event.symbol} ({event.binance_symbol})\n"
            f"Price: {snap.price:.6g} | OI: {oi_str} | L/S: {ls_str}\n"
            f"L1 Signals: {anomaly_lines}\n"
            f"L2 ({judgment.sentiment}, conf={judgment.confidence:.2f}): {judgment.reason}"
        )

    def _log_decision(
        self,
        event: TriggerEvent,
        judgment: Layer2Judgment | None,
        decision: AlertDecision,
    ) -> None:
        logger.info(
            "L3 DECISION [%s] %s | status=%s | l1=%s | l2=%s | cooldown=%s (%.0fs) | sent=%s | %s",
            decision.event_id,
            decision.symbol,
            decision.status,
            decision.layer1_passed,
            decision.layer2_passed,
            decision.cooldown_active,
            decision.cooldown_remaining_seconds,
            decision.alert_sent,
            decision.reason,
        )

        if self.decision_log_path is None:
            return
        record = {
            "decision": decision.to_dict(),
            "trigger": event.to_dict(),
            "judgment": judgment.to_dict() if judgment is not None else None,
        }
        try:
            self.decision_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.decision_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
        except OSError as exc:
            logger.warning("Failed to append Layer 3 audit log %s: %s", self.decision_log_path, exc)

    def skip_in_cooldown(self, event: TriggerEvent) -> AlertDecision:
        """Record a cooldown suppression decision without running Layer 2."""
        remaining = self.cooldown.remaining_seconds(event.symbol)
        decision = AlertDecision(
            event_id=event.event_id,
            symbol=event.symbol,
            layer1_passed=event.has_anomalies,
            layer2_passed=False,
            cooldown_active=remaining > 0.0,
            cooldown_remaining_seconds=remaining,
            alert_sent=False,
            status="suppressed_cooldown",
            reason=(
                f"Coin {event.symbol} is in {self.config.cooldown_minutes}m cooldown "
                f"({remaining / 60.0:.1f}m remaining); skipped Layer 2."
            ),
        )
        self._log_decision(event, None, decision)
        return decision

    def process(
        self,
        event: TriggerEvent,
        judgment: Layer2Judgment | None,
    ) -> AlertDecision:
        """Apply Layer 1 + Layer 2 gate and per-coin cooldown, then dispatch or suppress."""
        layer1_passed = event.has_anomalies
        layer2_passed = bool(judgment is not None and judgment.passed)
        remaining = self.cooldown.remaining_seconds(event.symbol)
        cooldown_active = remaining > 0.0

        if not self.config.enabled:
            decision = AlertDecision(
                event_id=event.event_id,
                symbol=event.symbol,
                layer1_passed=layer1_passed,
                layer2_passed=layer2_passed,
                cooldown_active=cooldown_active,
                cooldown_remaining_seconds=remaining,
                alert_sent=False,
                status="disabled",
                reason="Layer 3 alerting is disabled in configuration.",
            )
            self._log_decision(event, judgment, decision)
            return decision

        if not layer1_passed:
            decision = AlertDecision(
                event_id=event.event_id,
                symbol=event.symbol,
                layer1_passed=False,
                layer2_passed=layer2_passed,
                cooldown_active=cooldown_active,
                cooldown_remaining_seconds=remaining,
                alert_sent=False,
                status="blocked_layer1",
                reason="Trigger event contained no Layer 1 anomalies.",
            )
            self._log_decision(event, judgment, decision)
            return decision

        if not layer2_passed or judgment is None:
            reason = (
                f"Layer 2 rejected trigger: {judgment.reason}"
                if judgment is not None
                else "Layer 2 judgment missing."
            )
            decision = AlertDecision(
                event_id=event.event_id,
                symbol=event.symbol,
                layer1_passed=True,
                layer2_passed=False,
                cooldown_active=cooldown_active,
                cooldown_remaining_seconds=remaining,
                alert_sent=False,
                status="blocked_layer2",
                reason=reason,
            )
            self._log_decision(event, judgment, decision)
            return decision

        if cooldown_active:
            decision = AlertDecision(
                event_id=event.event_id,
                symbol=event.symbol,
                layer1_passed=True,
                layer2_passed=True,
                cooldown_active=True,
                cooldown_remaining_seconds=remaining,
                alert_sent=False,
                status="suppressed_cooldown",
                reason=(
                    f"Coin {event.symbol} is in {self.config.cooldown_minutes}m cooldown "
                    f"({remaining / 60.0:.1f}m remaining)."
                ),
            )
            self._log_decision(event, judgment, decision)
            return decision

        message = self.format_alert_message(event, judgment)

        if self.dry_run:
            if self.record_cooldown_in_dry_run:
                self.cooldown.record_alert(event.symbol)
            decision = AlertDecision(
                event_id=event.event_id,
                symbol=event.symbol,
                layer1_passed=True,
                layer2_passed=True,
                cooldown_active=False,
                cooldown_remaining_seconds=0.0,
                alert_sent=False,
                status="dry_run",
                reason="Both Layer 1 and Layer 2 passed (dry-run: delivery skipped).",
                message_preview=message,
            )
            self._log_decision(event, judgment, decision)
            return decision

        result = self.channel.send(
            event.symbol,
            message,
            metadata={"event_id": event.event_id, "sentiment": judgment.sentiment},
        )
        if result.delivered:
            self.cooldown.record_alert(event.symbol)
            decision = AlertDecision(
                event_id=event.event_id,
                symbol=event.symbol,
                layer1_passed=True,
                layer2_passed=True,
                cooldown_active=False,
                cooldown_remaining_seconds=0.0,
                alert_sent=True,
                status="sent",
                reason=f"Delivered via {result.channel}: {result.detail}",
                message_preview=message,
            )
        else:
            decision = AlertDecision(
                event_id=event.event_id,
                symbol=event.symbol,
                layer1_passed=True,
                layer2_passed=True,
                cooldown_active=False,
                cooldown_remaining_seconds=0.0,
                alert_sent=False,
                status="delivery_failed",
                reason=f"Delivery failed via {result.channel}: {result.detail}",
                message_preview=message,
            )

        self._log_decision(event, judgment, decision)
        return decision
