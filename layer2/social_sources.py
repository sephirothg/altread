"""Live 2-hour social context fetchers: Reddit, Binance Announcements/Square, and X."""

from __future__ import annotations

import logging
import urllib.parse
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Any

from layer2.extensions import ContextSource
from layer2.http_utils import (
    SourceFetchError,
    build_search_query,
    clean_html_text,
    fetch_json,
    fetch_text,
    is_within_lookback,
    parse_timestamp,
    symbol_matches_text,
)
from layer2.news_source import parse_rss_items
from utils.models import Layer2ContextItem, TriggerEvent, utc_now

logger = logging.getLogger(__name__)

DEFAULT_REDDIT_SUBREDDITS: tuple[str, ...] = (
    "CryptoCurrency",
    "CryptoMarkets",
    "altcoin",
    "binance",
)


class RedditSocialSource(ContextSource):
    """Fetches last-2h Reddit discussions matching the triggered coin via public JSON search."""

    def __init__(
        self,
        *,
        subreddits: Sequence[str] = DEFAULT_REDDIT_SUBREDDITS,
        user_agent: str = "windows:altcoin-monitor:v0.2 (by /u/local_monitor)",
        timeout_seconds: float = 10.0,
        max_items: int = 6,
        now_fn: Callable[[], datetime] = utc_now,
        json_fetcher: Callable[[str, dict[str, str], float], Any] | None = None,
    ) -> None:
        self.subreddits = tuple(s.strip() for s in subreddits if s.strip())
        self.user_agent = user_agent
        self.timeout_seconds = timeout_seconds
        self.max_items = max_items
        self._now_fn = now_fn
        self._json_fetcher = json_fetcher or (
            lambda url, headers, t: fetch_json(url, headers=headers, timeout=t)
        )

    @property
    def name(self) -> str:
        return "reddit_social"

    def fetch(self, event: TriggerEvent, lookback_hours: int) -> list[Layer2ContextItem]:
        now = self._now_fn()
        multi_sub = "+".join(self.subreddits) or "CryptoCurrency"
        query = build_search_query(event.symbol, event.binance_symbol)
        params = urllib.parse.urlencode(
            {
                "q": query,
                "restrict_sr": "1",
                "sort": "new",
                "t": "day",
                "limit": "25",
            }
        )
        url = f"https://www.reddit.com/r/{multi_sub}/search.json?{params}"
        try:
            payload = self._json_fetcher(url, {"User-Agent": self.user_agent}, self.timeout_seconds)
        except SourceFetchError as exc:
            logger.debug("Reddit search unavailable for %s: %s", event.symbol, exc)
            return []

        children = (
            payload.get("data", {}).get("children", []) if isinstance(payload, dict) else []
        )
        aliases = [str(a) for a in (event.extra_context.get("custom_metadata") or {}).get("aliases", [])]

        items: list[Layer2ContextItem] = []
        for child in children:
            data = child.get("data", {}) if isinstance(child, dict) else {}
            if not isinstance(data, dict):
                continue
            published = parse_timestamp(data.get("created_utc"))
            if not is_within_lookback(published, lookback_hours, now=now):
                continue

            title = clean_html_text(str(data.get("title", "")), max_len=200)
            body = clean_html_text(str(data.get("selftext", "")), max_len=320)
            if not symbol_matches_text(
                event.symbol,
                f"{title} {body}",
                binance_symbol=event.binance_symbol,
                aliases=aliases,
            ):
                continue

            permalink = str(data.get("permalink", ""))
            full_url = f"https://www.reddit.com{permalink}" if permalink else None
            sub = str(data.get("subreddit", ""))
            score = data.get("score", 0)
            comments = data.get("num_comments", 0)
            items.append(
                Layer2ContextItem(
                    source="reddit",
                    title=f"[r/{sub}] {title}",
                    summary=body or f"{title} (score={score}, comments={comments})",
                    published_at=published,
                    url=full_url,
                    metadata={"subreddit": sub, "score": score, "num_comments": comments},
                )
            )
            if len(items) >= self.max_items:
                break

        logger.debug(
            "RedditSocialSource found %d item(s) for %s in last %dh",
            len(items),
            event.symbol,
            lookback_hours,
        )
        return items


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


class XSocialSource(ContextSource):
    """Fetches last-2h X/Twitter posts via X API v2 Bearer Token or optional RSS bridges."""

    def __init__(
        self,
        *,
        bearer_token: str = "",
        rss_bridge_urls: Sequence[str] = (),
        timeout_seconds: float = 10.0,
        max_items: int = 8,
        now_fn: Callable[[], datetime] = utc_now,
        json_fetcher: Callable[[str, dict[str, str], float], Any] | None = None,
        text_fetcher: Callable[[str, float], str] | None = None,
    ) -> None:
        self.bearer_token = bearer_token.strip()
        self.rss_bridge_urls = tuple(u.strip() for u in rss_bridge_urls if u.strip())
        self.timeout_seconds = timeout_seconds
        self.max_items = max_items
        self._now_fn = now_fn
        self._json_fetcher = json_fetcher or (
            lambda url, headers, t: fetch_json(url, headers=headers, timeout=t)
        )
        self._text_fetcher = text_fetcher or (lambda url, t: fetch_text(url, timeout=t))

    @property
    def name(self) -> str:
        return "x_social"

    def _fetch_api_v2(
        self,
        event: TriggerEvent,
        lookback_hours: int,
        now: datetime,
    ) -> list[Layer2ContextItem]:
        if not self.bearer_token:
            return []
        start_time = (now - timedelta(hours=max(1, lookback_hours))).strftime("%Y-%m-%dT%H:%M:%SZ")
        query = f"({build_search_query(event.symbol, event.binance_symbol)}) -is:retweet"
        params = urllib.parse.urlencode(
            {
                "query": query,
                "start_time": start_time,
                "max_results": str(min(25, max(10, self.max_items))),
                "tweet.fields": "created_at,public_metrics,lang",
            }
        )
        url = f"https://api.x.com/2/tweets/search/recent?{params}"
        try:
            payload = self._json_fetcher(
                url,
                {"Authorization": f"Bearer {self.bearer_token}"},
                self.timeout_seconds,
            )
        except SourceFetchError as exc:
            logger.debug("X API v2 search failed for %s: %s", event.symbol, exc)
            return []

        tweets = payload.get("data", []) if isinstance(payload, dict) else []
        if not isinstance(tweets, list):
            return []

        items: list[Layer2ContextItem] = []
        for tweet in tweets:
            if not isinstance(tweet, dict):
                continue
            published = parse_timestamp(tweet.get("created_at"))
            if not is_within_lookback(published, lookback_hours, now=now):
                continue
            text = clean_html_text(str(tweet.get("text", "")), max_len=320)
            tweet_id = str(tweet.get("id", ""))
            items.append(
                Layer2ContextItem(
                    source="x",
                    title=f"X post on {event.symbol}",
                    summary=text,
                    published_at=published,
                    url=f"https://x.com/i/web/status/{tweet_id}" if tweet_id else None,
                    metadata={"metrics": tweet.get("public_metrics", {})},
                )
            )
            if len(items) >= self.max_items:
                break
        return items

    def _fetch_rss_bridges(
        self,
        event: TriggerEvent,
        lookback_hours: int,
        now: datetime,
    ) -> list[Layer2ContextItem]:
        if not self.rss_bridge_urls:
            return []
        query = urllib.parse.quote(build_search_query(event.symbol, event.binance_symbol))
        aliases = [str(a) for a in (event.extra_context.get("custom_metadata") or {}).get("aliases", [])]
        items: list[Layer2ContextItem] = []
        for template in self.rss_bridge_urls:
            url = template.format(
                query=query,
                symbol=urllib.parse.quote(event.symbol),
                binance_symbol=urllib.parse.quote(event.binance_symbol),
            )
            try:
                xml_text = self._text_fetcher(url, self.timeout_seconds)
                entries = parse_rss_items(xml_text, feed_url=url)
            except SourceFetchError as exc:
                logger.debug("X RSS bridge %s unavailable: %s", url, exc)
                continue

            for entry in entries:
                published = entry.get("published_at")
                if not isinstance(published, datetime) or not is_within_lookback(
                    published, lookback_hours, now=now
                ):
                    continue
                title = str(entry.get("title", ""))
                summary = str(entry.get("summary", ""))
                if not symbol_matches_text(
                    event.symbol,
                    f"{title} {summary}",
                    binance_symbol=event.binance_symbol,
                    aliases=aliases,
                ):
                    continue
                items.append(
                    Layer2ContextItem(
                        source="x:rss",
                        title=title or f"X post on {event.symbol}",
                        summary=summary or title,
                        published_at=published,
                        url=str(entry.get("url")) if entry.get("url") else None,
                    )
                )
                if len(items) >= self.max_items:
                    return items
        return items

    def fetch(self, event: TriggerEvent, lookback_hours: int) -> list[Layer2ContextItem]:
        if not self.bearer_token and not self.rss_bridge_urls:
            logger.debug(
                "XSocialSource skipped for %s (neither X_BEARER_TOKEN nor X_RSS_BRIDGE_URLS configured)",
                event.symbol,
            )
            return []
        now = self._now_fn()
        items = self._fetch_api_v2(event, lookback_hours, now)
        if len(items) < self.max_items:
            items.extend(self._fetch_rss_bridges(event, lookback_hours, now))
        return items[: self.max_items]
