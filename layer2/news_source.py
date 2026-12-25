"""Live 2-hour crypto news fetcher (RSS feeds + optional CryptoPanic API)."""

from __future__ import annotations

import logging
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from layer2.extensions import ContextSource
from layer2.http_utils import (
    SourceFetchError,
    clean_html_text,
    fetch_json,
    fetch_text,
    is_within_lookback,
    parse_timestamp,
    symbol_matches_text,
)
from utils.models import Layer2ContextItem, TriggerEvent, utc_now

logger = logging.getLogger(__name__)

DEFAULT_NEWS_RSS_URLS: tuple[str, ...] = (
    "https://cointelegraph.com/rss",
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://decrypt.co/feed",
)


def parse_rss_items(xml_text: str, *, feed_url: str) -> list[dict[str, object]]:
    """Parse RSS 2.0 or Atom feed XML into a normalized list of item dicts."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise SourceFetchError(f"Malformed XML from {feed_url}: {exc}") from exc

    parsed: list[dict[str, object]] = []

    # RSS 2.0 <channel><item>
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        desc = (item.findtext("description") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub_raw = (
            item.findtext("pubDate")
            or item.findtext("{http://purl.org/dc/elements/1.1/}date")
            or ""
        ).strip()
        parsed.append(
            {
                "title": clean_html_text(title, max_len=200),
                "summary": clean_html_text(desc, max_len=360),
                "url": link or None,
                "published_at": parse_timestamp(pub_raw),
                "feed_url": feed_url,
            }
        )

    if parsed:
        return parsed

    # Atom <entry>
    atom_ns = "{http://www.w3.org/2005/Atom}"
    for entry in root.findall(f".//{atom_ns}entry"):
        title = (entry.findtext(f"{atom_ns}title") or "").strip()
        summary = (
            entry.findtext(f"{atom_ns}summary")
            or entry.findtext(f"{atom_ns}content")
            or ""
        ).strip()
        link_el = entry.find(f"{atom_ns}link")
        link = (link_el.attrib.get("href", "") if link_el is not None else "").strip()
        pub_raw = (
            entry.findtext(f"{atom_ns}updated")
            or entry.findtext(f"{atom_ns}published")
            or ""
        ).strip()
        parsed.append(
            {
                "title": clean_html_text(title, max_len=200),
                "summary": clean_html_text(summary, max_len=360),
                "url": link or None,
                "published_at": parse_timestamp(pub_raw),
                "feed_url": feed_url,
            }
        )

    return parsed


class CryptoNewsSource(ContextSource):
    """Fetches last-2h crypto news matching the triggered coin from RSS + CryptoPanic."""

    def __init__(
        self,
        *,
        rss_urls: Sequence[str] = DEFAULT_NEWS_RSS_URLS,
        cryptopanic_token: str = "",
        timeout_seconds: float = 10.0,
        max_items: int = 8,
        now_fn: Callable[[], datetime] = utc_now,
        text_fetcher: Callable[[str, float], str] | None = None,
        json_fetcher: Callable[[str, float], object] | None = None,
    ) -> None:
        self.rss_urls = tuple(url.strip() for url in rss_urls if url.strip())
        self.cryptopanic_token = cryptopanic_token.strip()
        self.timeout_seconds = timeout_seconds
        self.max_items = max_items
        self._now_fn = now_fn
        self._text_fetcher = text_fetcher or (lambda url, t: fetch_text(url, timeout=t))
        self._json_fetcher = json_fetcher or (lambda url, t: fetch_json(url, timeout=t))

    @property
    def name(self) -> str:
        return "crypto_news"

    def _aliases_for(self, event: TriggerEvent) -> list[str]:
        custom_meta = event.extra_context.get("custom_metadata") or {}
        aliases = custom_meta.get("aliases") or []
        return [str(a) for a in aliases]

    def _fetch_cryptopanic(
        self,
        event: TriggerEvent,
        lookback_hours: int,
        now: datetime,
    ) -> list[Layer2ContextItem]:
        if not self.cryptopanic_token:
            return []
        params = urllib.parse.urlencode(
            {
                "auth_token": self.cryptopanic_token,
                "currencies": event.symbol.upper(),
                "kind": "news",
                "public": "true",
            }
        )
        url = f"https://cryptopanic.com/api/v1/posts/?{params}"
        try:
            payload = self._json_fetcher(url, self.timeout_seconds)
        except SourceFetchError as exc:
            logger.debug("CryptoPanic fetch skipped for %s: %s", event.symbol, exc)
            return []

        if not isinstance(payload, dict):
            return []

        items: list[Layer2ContextItem] = []
        for post in payload.get("results", []):
            if not isinstance(post, dict):
                continue
            published = parse_timestamp(post.get("published_at") or post.get("created_at"))
            if not is_within_lookback(published, lookback_hours, now=now):
                continue
            title = clean_html_text(str(post.get("title", "")), max_len=200)
            source_info = post.get("source") if isinstance(post.get("source"), dict) else {}
            source_title = str(source_info.get("title", "CryptoPanic"))
            items.append(
                Layer2ContextItem(
                    source="news:cryptopanic",
                    title=title,
                    summary=f"{source_title}: {title}",
                    published_at=published,
                    url=str(post.get("url") or "") or None,
                    metadata={"domain": post.get("domain")},
                )
            )
        return items

    def _fetch_single_rss(
        self,
        feed_url: str,
        event: TriggerEvent,
        lookback_hours: int,
        now: datetime,
        aliases: list[str],
    ) -> list[Layer2ContextItem]:
        try:
            xml_text = self._text_fetcher(feed_url, self.timeout_seconds)
            entries = parse_rss_items(xml_text, feed_url=feed_url)
        except SourceFetchError as exc:
            logger.debug("RSS feed %s unavailable: %s", feed_url, exc)
            return []

        matched: list[Layer2ContextItem] = []
        for entry in entries:
            published = entry.get("published_at")
            if not isinstance(published, datetime) or not is_within_lookback(
                published, lookback_hours, now=now
            ):
                continue
            title = str(entry.get("title", ""))
            summary = str(entry.get("summary", ""))
            combined = f"{title} {summary}"
            if not symbol_matches_text(
                event.symbol,
                combined,
                binance_symbol=event.binance_symbol,
                aliases=aliases,
            ):
                continue
            matched.append(
                Layer2ContextItem(
                    source="news:rss",
                    title=title,
                    summary=summary or title,
                    published_at=published,
                    url=str(entry.get("url")) if entry.get("url") else None,
                    metadata={"feed_url": feed_url},
                )
            )
        return matched

    def _fetch_rss(
        self,
        event: TriggerEvent,
        lookback_hours: int,
        now: datetime,
    ) -> list[Layer2ContextItem]:
        if not self.rss_urls:
            return []
        aliases = self._aliases_for(event)
        if len(self.rss_urls) == 1:
            return self._fetch_single_rss(self.rss_urls[0], event, lookback_hours, now, aliases)

        matched: list[Layer2ContextItem] = []
        with ThreadPoolExecutor(max_workers=min(6, len(self.rss_urls))) as pool:
            futures = [
                pool.submit(self._fetch_single_rss, url, event, lookback_hours, now, aliases)
                for url in self.rss_urls
            ]
            for fut in futures:
                matched.extend(fut.result())
        return matched

    def fetch(self, event: TriggerEvent, lookback_hours: int) -> list[Layer2ContextItem]:
        now = self._now_fn()
        items = self._fetch_cryptopanic(event, lookback_hours, now)
        items.extend(self._fetch_rss(event, lookback_hours, now))

        # Deduplicate by title/url and sort newest-first.
        seen: set[str] = set()
        unique: list[Layer2ContextItem] = []
        for item in sorted(
            items,
            key=lambda x: x.published_at.timestamp() if x.published_at else 0.0,
            reverse=True,
        ):
            key = (item.url or item.title).strip().lower()
            if not key or key in seen:
                continue
            seen.add(key)
            unique.append(item)
            if len(unique) >= self.max_items:
                break

        logger.debug(
            "CryptoNewsSource found %d item(s) for %s in last %dh",
            len(unique),
            event.symbol,
            lookback_hours,
        )
        return unique
