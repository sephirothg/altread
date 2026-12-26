"""Per-coin alert cooldown tracker (default 30 minutes) with optional JSON persistence."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from utils.models import utc_now

logger = logging.getLogger(__name__)


class CooldownManager:
    """Tracks per-coin alert cooldown windows so each coin alerts at most once per N minutes."""

    def __init__(
        self,
        cooldown_minutes: int = 30,
        *,
        state_path: str | Path | None = None,
        now_fn: Callable[[], datetime] = utc_now,
    ) -> None:
        self.cooldown_duration = timedelta(minutes=cooldown_minutes)
        self.state_path = Path(state_path) if state_path is not None else None
        self._now_fn = now_fn
        self._last_alert_at: dict[str, datetime] = {}
        self._load_state()

    def _load_state(self) -> None:
        if self.state_path is None or not self.state_path.is_file():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Could not load cooldown state from %s: %s", self.state_path, exc)
            return
        if not isinstance(raw, dict):
            return
        for symbol, iso_ts in raw.items():
            try:
                self._last_alert_at[str(symbol).upper()] = datetime.fromisoformat(str(iso_ts))
            except ValueError:
                continue

    def _save_state(self) -> None:
        if self.state_path is None:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            serialized = {sym: ts.isoformat() for sym, ts in sorted(self._last_alert_at.items())}
            self.state_path.write_text(json.dumps(serialized, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            logger.warning("Could not save cooldown state to %s: %s", self.state_path, exc)

    def remaining_seconds(
        self,
        symbol: str,
        *,
        cooldown_minutes: int | None = None,
    ) -> float:
        """Return remaining cooldown seconds for ``symbol`` (0.0 if ready to alert)."""
        key = symbol.strip().upper()
        last = self._last_alert_at.get(key)
        if last is None:
            return 0.0
        duration = (
            timedelta(minutes=cooldown_minutes)
            if cooldown_minutes is not None
            else self.cooldown_duration
        )
        elapsed = self._now_fn() - last
        remaining = (duration - elapsed).total_seconds()
        return max(0.0, remaining)

    def is_in_cooldown(
        self,
        symbol: str,
        *,
        cooldown_minutes: int | None = None,
    ) -> bool:
        return self.remaining_seconds(symbol, cooldown_minutes=cooldown_minutes) > 0.0

    def record_alert(self, symbol: str, *, timestamp: datetime | None = None) -> None:
        """Start/reset the cooldown window for ``symbol``."""
        key = symbol.strip().upper()
        self._last_alert_at[key] = timestamp or self._now_fn()
        self._save_state()

    def clear(self, symbol: str) -> None:
        key = symbol.strip().upper()
        if key in self._last_alert_at:
            del self._last_alert_at[key]
            self._save_state()
