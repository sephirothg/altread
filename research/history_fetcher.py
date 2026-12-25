"""Historical Binance USDT-M Futures data fetcher & local disk cache for research."""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://fapi.binance.com"


@dataclass(slots=True)
class CaseSpec:
    """Single historical coin episode belonging to a study cohort."""

    cohort_id: str
    symbol: str
    binance_symbol: str
    event_window_start: datetime
    event_window_end: datetime
    phase_label: str = ""
    notes: str = ""


@dataclass(slots=True)
class HistoricalSeries:
    """Bundle of publicly observable historical series for one case window."""

    symbol: str
    binance_symbol: str
    interval: str
    start_ms: int
    end_ms: int
    klines: list[dict[str, float]] = field(default_factory=list)
    funding_rates: list[dict[str, float]] = field(default_factory=list)
    open_interest: list[dict[str, float]] = field(default_factory=list)
    global_ls: list[dict[str, float]] = field(default_factory=list)
    top_trader_ls: list[dict[str, float]] = field(default_factory=list)
    taker_ratio: list[dict[str, float]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> HistoricalSeries:
        return cls(
            symbol=str(raw["symbol"]),
            binance_symbol=str(raw["binance_symbol"]),
            interval=str(raw["interval"]),
            start_ms=int(raw["start_ms"]),
            end_ms=int(raw["end_ms"]),
            klines=list(raw.get("klines", [])),
            funding_rates=list(raw.get("funding_rates", [])),
            open_interest=list(raw.get("open_interest", [])),
            global_ls=list(raw.get("global_ls", [])),
            top_trader_ls=list(raw.get("top_trader_ls", [])),
            taker_ratio=list(raw.get("taker_ratio", [])),
            warnings=list(raw.get("warnings", [])),
        )


def parse_utc_iso(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_cohort_cases(cases_path: str | Path) -> dict[str, list[CaseSpec]]:
    """Load cohort_id -> list[CaseSpec] mapping from a JSON file."""
    path = Path(cases_path)
    if not path.is_file():
        raise FileNotFoundError(f"Research cases file not found: {path}")

    payload = json.loads(path.read_text(encoding="utf-8"))
    cohorts: dict[str, list[CaseSpec]] = {}
    for group in payload.get("cohorts", []):
        cohort_id = str(group.get("cohort_id", "")).strip()
        if not cohort_id:
            continue
        cases: list[CaseSpec] = []
        for entry in group.get("cases", []):
            sym = str(entry["symbol"]).strip().upper()
            bsym = str(entry.get("binance_symbol") or f"{sym}USDT").strip().upper()
            cases.append(
                CaseSpec(
                    cohort_id=cohort_id,
                    symbol=sym,
                    binance_symbol=bsym,
                    event_window_start=parse_utc_iso(str(entry["event_window_start"])),
                    event_window_end=parse_utc_iso(str(entry["event_window_end"])),
                    phase_label=str(entry.get("phase_label", "")),
                    notes=str(entry.get("notes", "")),
                )
            )
        cohorts[cohort_id] = cases
    return cohorts


class BinanceHistoryFetcher:
    """Pure-Python historical fetcher for Binance USDT-M perpetual futures."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_BASE_URL,
        cache_dir: str | Path | None = Path("research/output/cache"),
        timeout_seconds: float = 15.0,
        request_delay_ms: int = 120,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self.timeout_seconds = timeout_seconds
        self.request_delay_ms = request_delay_ms

    def _get_json(self, path: str, params: dict[str, Any]) -> Any:
        url = f"{self.base_url}{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "altcoin-monitor-research/0.1"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:240]
            raise RuntimeError(f"HTTP {exc.code} on {path}: {body}") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Request error on {path}: {exc}") from exc

        if self.request_delay_ms > 0:
            time.sleep(self.request_delay_ms / 1000.0)
        return data

    def _fetch_klines(
        self,
        binance_symbol: str,
        interval: str,
        start_ms: int,
        end_ms: int,
    ) -> list[dict[str, float]]:
        rows: list[dict[str, float]] = []
        cursor = start_ms
        while cursor < end_ms:
            batch = self._get_json(
                "/fapi/v1/klines",
                {
                    "symbol": binance_symbol,
                    "interval": interval,
                    "startTime": cursor,
                    "endTime": end_ms,
                    "limit": 1000,
                },
            )
            if not isinstance(batch, list) or not batch:
                break
            for item in batch:
                open_ts = int(item[0])
                if open_ts > end_ms:
                    break
                rows.append(
                    {
                        "timestamp_ms": float(open_ts),
                        "open": float(item[1]),
                        "high": float(item[2]),
                        "low": float(item[3]),
                        "close": float(item[4]),
                        "volume": float(item[5]),
                        "quote_volume": float(item[7]),
                        "trades": float(item[8]),
                        "taker_buy_quote_volume": float(item[10]),
                    }
                )
            last_open = int(batch[-1][0])
            if last_open <= cursor or len(batch) < 1000:
                break
            cursor = last_open + 1
        return rows

    def _fetch_funding(
        self,
        binance_symbol: str,
        start_ms: int,
        end_ms: int,
    ) -> list[dict[str, float]]:
        rows: list[dict[str, float]] = []
        cursor = start_ms
        while cursor < end_ms:
            batch = self._get_json(
                "/fapi/v1/fundingRate",
                {
                    "symbol": binance_symbol,
                    "startTime": cursor,
                    "endTime": end_ms,
                    "limit": 1000,
                },
            )
            if not isinstance(batch, list) or not batch:
                break
            for item in batch:
                ts = int(item["fundingTime"])
                rows.append(
                    {
                        "timestamp_ms": float(ts),
                        "funding_rate": float(item["fundingRate"]),
                    }
                )
            last_ts = int(batch[-1]["fundingTime"])
            if last_ts <= cursor or len(batch) < 1000:
                break
            cursor = last_ts + 1
        return rows

    def _fetch_futures_stat(
        self,
        path: str,
        binance_symbol: str,
        period: str,
        start_ms: int,
        end_ms: int,
        value_key: str,
    ) -> tuple[list[dict[str, float]], str | None]:
        """Fetch /futures/data/* series (note: Binance retains only recent ~30 days)."""
        try:
            batch = self._get_json(
                path,
                {
                    "symbol": binance_symbol,
                    "period": period,
                    "startTime": start_ms,
                    "endTime": end_ms,
                    "limit": 500,
                },
            )
        except RuntimeError as exc:
            return [], f"{path} unavailable (Binance keeps ~30d for futures/data): {exc}"

        if not isinstance(batch, list):
            return [], None

        rows: list[dict[str, float]] = []
        for item in batch:
            if not isinstance(item, dict) or value_key not in item:
                continue
            rows.append(
                {
                    "timestamp_ms": float(item["timestamp"]),
                    "value": float(item[value_key]),
                }
            )
        return rows, None

    def fetch_case(
        self,
        case: CaseSpec,
        *,
        interval: str = "1h",
        force_refresh: bool = False,
    ) -> HistoricalSeries:
        start_ms = int(case.event_window_start.timestamp() * 1000)
        end_ms = int(case.event_window_end.timestamp() * 1000)

        cache_file: Path | None = None
        if self.cache_dir is not None:
            cache_name = f"{case.binance_symbol}_{interval}_{start_ms}_{end_ms}.json"
            cache_file = self.cache_dir / cache_name
            if cache_file.is_file() and not force_refresh:
                return HistoricalSeries.from_dict(
                    json.loads(cache_file.read_text(encoding="utf-8"))
                )

        warnings: list[str] = []
        klines = self._fetch_klines(case.binance_symbol, interval, start_ms, end_ms)
        funding = self._fetch_funding(case.binance_symbol, start_ms, end_ms)

        stat_period = interval if interval in {"5m", "15m", "30m", "1h", "2h", "4h", "1d"} else "1h"
        oi_rows, w1 = self._fetch_futures_stat(
            "/futures/data/openInterestHist",
            case.binance_symbol,
            stat_period,
            start_ms,
            end_ms,
            "sumOpenInterestValue",
        )
        gls_rows, w2 = self._fetch_futures_stat(
            "/futures/data/globalLongShortAccountRatio",
            case.binance_symbol,
            stat_period,
            start_ms,
            end_ms,
            "longShortRatio",
        )
        tls_rows, w3 = self._fetch_futures_stat(
            "/futures/data/topLongShortPositionRatio",
            case.binance_symbol,
            stat_period,
            start_ms,
            end_ms,
            "longShortRatio",
        )
        taker_rows, w4 = self._fetch_futures_stat(
            "/futures/data/takerlongshortRatio",
            case.binance_symbol,
            stat_period,
            start_ms,
            end_ms,
            "buySellRatio",
        )
        for w in (w1, w2, w3, w4):
            if w:
                warnings.append(w)

        series = HistoricalSeries(
            symbol=case.symbol,
            binance_symbol=case.binance_symbol,
            interval=interval,
            start_ms=start_ms,
            end_ms=end_ms,
            klines=klines,
            funding_rates=funding,
            open_interest=oi_rows,
            global_ls=gls_rows,
            top_trader_ls=tls_rows,
            taker_ratio=taker_rows,
            warnings=warnings,
        )

        if cache_file is not None:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(series.to_dict(), indent=2) + "\n", encoding="utf-8")

        return series
