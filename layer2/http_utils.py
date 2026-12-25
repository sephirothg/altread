"""HTTP, text-cleaning, timestamp, and symbol-matching helpers for Layer 2 fetchers."""

from __future__ import annotations

import email.utils
import html
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from utils.models import utc_now

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")


class SourceFetchError(RuntimeError):
    """Raised when an external news or social source request fails."""


def fetch_text(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> str:
    req_headers = {"User-Agent": "altcoin-monitor/0.2 (+https://github.com/local/altcoin-monitor)"}
    if headers:
        req_headers.update(headers)

    request = urllib.request.Request(url, headers=req_headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            charset = resp.headers.get_content_charset() or "utf-8"
            return resp.read().decode(charset, errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:200]
        raise SourceFetchError(f"HTTP {exc.code} fetching {url}: {body}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SourceFetchError(f"Network error fetching {url}: {exc}") from exc


def fetch_json(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> Any:
    raw = fetch_text(url, headers=headers, timeout=timeout)
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SourceFetchError(f"Invalid JSON from {url}: {exc}") from exc


def clean_html_text(raw: str | None, *, max_len: int = 360) -> str:
    """Strip HTML tags, unescape entities, collapse whitespace, and truncate."""
    if not raw:
        return ""
    text = html.unescape(_HTML_TAG_RE.sub(" ", raw))
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if len(text) > max_len:
        return text[: max_len - 3].rstrip() + "..."
    return text


def parse_timestamp(value: Any) -> datetime | None:
    """Parse RFC 2822, ISO-8601, or Unix epoch (seconds/ms) into UTC datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:  # milliseconds
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None

    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return parse_timestamp(int(text))

    # Try ISO-8601 first
    iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso_candidate)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass

    # Fallback: RFC 2822 (RSS pubDate)
    try:
        dt = email.utils.parsedate_to_datetime(text)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def is_within_lookback(
    published_at: datetime | None,
    lookback_hours: int,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True iff ``published_at`` is non-null and within ``lookback_hours`` of ``now``."""
    if published_at is None:
        return False
    ref = now or utc_now()
    dt = (
        published_at.astimezone(timezone.utc)
        if published_at.tzinfo
        else published_at.replace(tzinfo=timezone.utc)
    )
    cutoff = ref - timedelta(hours=max(1, lookback_hours))
    return cutoff <= dt <= ref + timedelta(minutes=5)


def symbol_matches_text(
    symbol: str,
    text: str,
    *,
    binance_symbol: str = "",
    aliases: Sequence[str] = (),
) -> bool:
    """Match a coin symbol in news/social text while avoiding noise for short/numeric tickers.

    For very short or purely numeric tickers (such as ``4``), requires explicit
    crypto-context markers like ``$4``, ``#4``, ``4USDT``, or ``4/USDT`` (or an
    explicit alias) so ordinary numbers in prose do not false-match.
    """
    if not text:
        return False
    sym = symbol.strip().upper()
    if not sym:
        return False

    escaped = re.escape(sym)
    upper_text = text.upper()

    # Check explicit crypto-qualified patterns first (works for all tickers including "4")
    qualified_patterns = [
        rf"(?<![A-Z0-9])\${escaped}(?![A-Z0-9])",
        rf"(?<![A-Z0-9])#{escaped}(?![A-Z0-9])",
        rf"(?<![A-Z0-9]){escaped}/?USDT(?![A-Z0-9])",
    ]
    if binance_symbol:
        qualified_patterns.append(rf"(?<![A-Z0-9]){re.escape(binance_symbol.upper())}(?![A-Z0-9])")

    for pattern in qualified_patterns:
        if re.search(pattern, upper_text):
            return True

    # Short or numeric symbols need explicit crypto markers or aliases to avoid false positives.
    if sym.isdigit() or len(sym) <= 2:
        crypto_phrase = rf"(?<![A-Z0-9]){escaped}\s+(TOKEN|COIN|PERP|FUTURES|MEME)(?![A-Z0-9])"
        if re.search(crypto_phrase, upper_text):
            return True
    else:
        if re.search(rf"(?<![A-Z0-9]){escaped}(?![A-Z0-9])", upper_text):
            return True

    for alias in aliases:
        clean_alias = alias.strip()
        if len(clean_alias) >= 3 and re.search(
            rf"(?<![A-Z0-9]){re.escape(clean_alias.upper())}(?![A-Z0-9])", upper_text
        ):
            return True

    return False


def build_search_query(symbol: str, binance_symbol: str = "") -> str:
    """Build a focused search query for social APIs."""
    sym = symbol.strip().upper()
    if sym.isdigit() or len(sym) <= 2:
        pair = binance_symbol.upper() or f"{sym}USDT"
        return f'"${sym}" OR "{pair}"'
    pair = binance_symbol.upper() or f"{sym}USDT"
    return f'"{sym}" OR "${sym}" OR "{pair}"'
