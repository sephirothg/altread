"""Shared data models passed across Layer 1, Layer 2, and Layer 3."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4


def utc_now() -> datetime:
    """Return current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def _serialize_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, list):
        return [_serialize_value(item) for item in value]
    if isinstance(value, dict):
        return {k: _serialize_value(v) for k, v in value.items()}
    return value


@dataclass(slots=True)
class MarketSnapshot:
    """Point-in-time Layer 1 market metrics snapshot for a single coin."""

    symbol: str
    binance_symbol: str
    timestamp: datetime
    price: float
    volume_24h: float
    quote_volume_24h: float
    open_interest: float
    price_change_pct_24h: float | None = None
    interval_volume: float | None = None
    open_interest_value: float | None = None
    long_short_ratio: float | None = None
    top_trader_long_short_ratio: float | None = None
    taker_buy_sell_ratio: float | None = None
    funding_rate: float | None = None
    extra_signals: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass(slots=True)
class AnomalyHit:
    """Single anomaly detected by a Layer 1 rule."""

    rule_name: str
    metric: str
    current_value: float | None
    baseline_value: float | None
    threshold: float
    severity: str
    description: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass(slots=True)
class TriggerEvent:
    """Structured event emitted by Layer 1 when a coin crosses anomaly rules."""

    symbol: str
    binance_symbol: str
    snapshot: MarketSnapshot
    anomalies: list[AnomalyHit]
    triggered_at: datetime = field(default_factory=utc_now)
    event_id: str = field(default_factory=lambda: uuid4().hex[:12])
    extra_context: dict[str, Any] = field(default_factory=dict)

    @property
    def reasons(self) -> list[str]:
        return [hit.description for hit in self.anomalies]

    @property
    def has_anomalies(self) -> bool:
        return len(self.anomalies) > 0

    def to_dict(self) -> dict[str, Any]:
        data = _serialize_value(asdict(self))
        data["reasons"] = self.reasons
        return data


@dataclass(slots=True)
class Layer2ContextItem:
    """Single piece of news, social, or custom research context for Layer 2."""

    source: str
    title: str
    summary: str
    published_at: datetime | None = None
    url: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass(slots=True)
class Layer2Judgment:
    """Structured pass/fail judgment returned by Layer 2 (local Ollama)."""

    event_id: str
    symbol: str
    passed: bool
    reason: str
    sentiment: str = "unknown"
    confidence: float = 0.0
    summary: str = ""
    sources_checked: list[str] = field(default_factory=list)
    model: str = ""
    evaluated_at: datetime = field(default_factory=utc_now)
    raw_response: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass(slots=True)
class AlertDecision:
    """Final Layer 3 decision recorded for every Layer 1 trigger."""

    event_id: str
    symbol: str
    layer1_passed: bool
    layer2_passed: bool
    cooldown_active: bool
    cooldown_remaining_seconds: float
    alert_sent: bool
    status: str
    reason: str
    decided_at: datetime = field(default_factory=utc_now)
    message_preview: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))
