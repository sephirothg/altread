"""Context source factory and offline placeholder sources for Layer 2."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from layer2.extensions import ContextSource
from layer2.social_sources import BinanceSquareSource
from utils.models import Layer2ContextItem, TriggerEvent, utc_now

if TYPE_CHECKING:
    from config.settings import Layer2Config

logger = logging.getLogger(__name__)


class NewsPlaceholderSource(ContextSource):
    """Offline placeholder for 2h crypto news (used in --mock / unit tests)."""

    @property
    def name(self) -> str:
        return "news_placeholder"

    def fetch(self, event: TriggerEvent, lookback_hours: int) -> list[Layer2ContextItem]:
        return [
            Layer2ContextItem(
                source="news",
                title=f"[Mock] Recent {lookback_hours}h news feed for {event.symbol}",
                summary=f"Simulated news placeholder for {event.symbol}.",
                published_at=utc_now(),
                metadata={"placeholder": True, "lookback_hours": lookback_hours},
            )
        ]


class SocialPlaceholderSource(ContextSource):
    """Offline placeholder for 2h X, Binance Square, and Reddit posts."""

    @property
    def name(self) -> str:
        return "social_placeholder"

    def fetch(self, event: TriggerEvent, lookback_hours: int) -> list[Layer2ContextItem]:
        return [
            Layer2ContextItem(
                source="x_binance_square_reddit",
                title=f"[Mock] Last {lookback_hours}h social chatter for {event.symbol}",
                summary=f"Simulated X / Binance Square / Reddit placeholder for {event.symbol}.",
                published_at=utc_now(),
                metadata={
                    "placeholder": True,
                    "platforms": ["x", "binance_square", "reddit"],
                    "lookback_hours": lookback_hours,
                },
            )
        ]


def build_placeholder_sources() -> list[ContextSource]:
    """Return offline placeholder sources for mock/dry-run testing."""
    return [
        NewsPlaceholderSource(),
        SocialPlaceholderSource(),
    ]


def build_live_sources(config: Layer2Config) -> list[ContextSource]:
    """Build live 2-hour context sources from ``Layer2Config``.

    Keeps Binance official announcements enabled to catch listings, leverage
    tier changes, or delistings with minimal latency.
    """
    return [
        BinanceSquareSource(
            square_search_url=config.binance_square_search_url,
            timeout_seconds=config.source_timeout_seconds,
        ),
    ]


def build_default_sources(config: Layer2Config | None = None) -> list[ContextSource]:
    """Return live sources when configured, otherwise placeholder sources."""
    if config is not None and config.live_sources_enabled:
        return build_live_sources(config)
    return build_placeholder_sources()
