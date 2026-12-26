"""Live 2-hour Binance Announcements & optional Binance Square fetcher for Layer 2."""

from __future__ import annotations

import logging
import urllib.parse
from collections.abc import Callable
from datetime import datetime
from typing import Any

from layer2.extensions import ContextSource
from layer2.http_utils import (
    SourceFetchError,
    clean_html_text,
    fetch_json,
    is_within_lookback,
    parse_timestamp,
    symbol_matches_text,
)
from utils.models import Layer2ContextItem, TriggerEvent, utc_now

logger = logging.getLogger(__name__)


class BinanceSquareSource(ContextSource):
    """Fetches last-2h Binance announcements and optional Binance Square search results."""

    ANNOUNCEMENTS_URL = (
        "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query"
        "?type=1&pageNo=1&pageSize=20"
    )

    def __init__(
        self,
        *,
        square_search_url: str = "",
        timeout_seconds: float = 10.0,
        max_items: int = 6,
        now_fn: Callable[[], datetime] = utc_now,
        json_fetcher: Callable[[str, dict[str, str], float], Any] | None = None,
    ) -> None:
        self.square_search_url = square_search_url.strip()
        self.timeout_seconds = timeout_seconds
        self.max_items = max_items
        self._now_fn = now_fn
        self._json_fetcher = json_fetcher or (
            lambda url, headers, t: fetch_json(url, headers=headers, timeout=t)
        )

    @property
    def name(self) -> str:
        return "binance_square"

    def _fetch_announcements(
        self,
        event: TriggerEvent,
        lookback_hours: int,
        now: datetime,
        aliases: list[str],
    ) -> list[Layer2ContextItem]:
        try:
            payload = self._json_fetcher(
                self.ANNOUNCEMENTS_URL,
                {"Accept": "application/json"},
                self.timeout_seconds,
            )
        except SourceFetchError as exc:
            logger.debug("Binance announcements unavailable: %s", exc)
            return []

        if not isinstance(payload, dict):
            return []

        catalogs = payload.get("data", {}).get("catalogs", [])
        if not isinstance(catalogs, list):
            return []

        items: list[Layer2ContextItem] = []
        for catalog in catalogs:
            articles = catalog.get("articles", []) if isinstance(catalog, dict) else []
            for article in articles:
                if not isinstance(article, dict):
                    continue
                published = parse_timestamp(article.get("releaseDate"))
                if not is_within_lookback(published, lookback_hours, now=now):
                    continue
                title = clean_html_text(str(article.get("title", "")), max_len=200)
                if not symbol_matches_text(
                    event.symbol,
                    title,
                    binance_symbol=event.binance_symbol,
                    aliases=aliases,
                ):
                    continue
                code = str(article.get("code", "")).strip()
                url = (
                    f"https://www.binance.com/en/support/announcement/{code}"
                    if code
                    else None
                )
                items.append(
                    Layer2ContextItem(
                        source="binance_announcement",
                        title=title,
                        summary=f"Binance official announcement: {title}",
                        published_at=published,
                        url=url,
                        metadata={"catalog": catalog.get("catalogName")},
                    )
                )
        return items

    def _fetch_square_endpoint(
        self,
        event: TriggerEvent,
        lookback_hours: int,
        now: datetime,
        aliases: list[str],
    ) -> list[Layer2ContextItem]:
        if not self.square_search_url:
            return []
        url = self.square_search_url.format(
            symbol=urllib.parse.quote(event.symbol),
            binance_symbol=urllib.parse.quote(event.binance_symbol),
        )
        try:
            payload = self._json_fetcher(url, {"Accept": "application/json"}, self.timeout_seconds)
        except SourceFetchError as exc:
            logger.debug("Binance Square custom endpoint unavailable for %s: %s", event.symbol, exc)
            return []

        posts = payload.get("data", []) if isinstance(payload, dict) else payload
        if not isinstance(posts, list):
            return []

        items: list[Layer2ContextItem] = []
        for post in posts:
            if not isinstance(post, dict):
                continue
            published = parse_timestamp(
                post.get("published_at") or post.get("createTime") or post.get("date")
            )
            if not is_within_lookback(published, lookback_hours, now=now):
                continue
            title = clean_html_text(str(post.get("title", "")), max_len=200)
            body = clean_html_text(
                str(post.get("body") or post.get("content") or post.get("summary") or ""),
                max_len=320,
            )
            if not symbol_matches_text(
                event.symbol,
                f"{title} {body}",
                binance_symbol=event.binance_symbol,
                aliases=aliases,
            ):
                continue
            items.append(
                Layer2ContextItem(
                    source="binance_square",
                    title=title or f"Binance Square post on {event.symbol}",
                    summary=body or title,
                    published_at=published,
                    url=str(post.get("url") or "") or None,
                )
            )
        return items

    def fetch(self, event: TriggerEvent, lookback_hours: int) -> list[Layer2ContextItem]:
        now = self._now_fn()
        aliases = [str(a) for a in (event.extra_context.get("custom_metadata") or {}).get("aliases", [])]
        items = self._fetch_announcements(event, lookback_hours, now, aliases)
        items.extend(self._fetch_square_endpoint(event, lookback_hours, now, aliases))
        return items[: self.max_items]
