"""Pure-Python stdlib Telegram Bot transport & multi-channel alert router."""

from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from config.settings import Layer3Config
from layer3.channels import AlertChannel, DeliveryResult
from utils.models import utc_now

logger = logging.getLogger(__name__)

_TELEGRAM_MAX_LEN = 4000


class TelegramSubscriberStore:
    """Thread-safe persisted store of subscribed Telegram chat/group IDs."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._chats: dict[str, dict[str, str]] = {}
        self._load()

    def _load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for cid, meta in raw.items():
                    if isinstance(meta, dict):
                        self._chats[str(cid)] = {str(k): str(v) for k, v in meta.items()}
                    else:
                        self._chats[str(cid)] = {"label": str(meta)}
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to load Telegram subscribers from %s: %s", self.path, exc)

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps(self._chats, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning("Failed to persist Telegram subscribers to %s: %s", self.path, exc)

    def subscribe(self, chat_id: str | int, *, label: str = "", chat_type: str = "") -> bool:
        """Add chat_id to subscribers. Returns True if newly added."""
        key = str(chat_id).strip()
        if not key:
            return False
        with self._lock:
            is_new = key not in self._chats
            self._chats[key] = {
                "label": label,
                "type": chat_type,
                "subscribed_at": utc_now().isoformat(),
            }
            self._save()
            return is_new

    def unsubscribe(self, chat_id: str | int) -> bool:
        """Remove chat_id from subscribers. Returns True if it was present."""
        key = str(chat_id).strip()
        with self._lock:
            existed = key in self._chats
            if existed:
                del self._chats[key]
                self._save()
            return existed

    def is_subscribed(self, chat_id: str | int, static_ids: Sequence[str] = ()) -> bool:
        key = str(chat_id).strip()
        if key in {str(x).strip() for x in static_ids}:
            return True
        with self._lock:
            return key in self._chats

    def list_chat_ids(self, static_ids: Sequence[str] = ()) -> list[str]:
        """Return deduplicated union of static .env chat IDs and subscribed chats."""
        ordered: list[str] = []
        seen: set[str] = set()
        for cid in static_ids:
            key = str(cid).strip()
            if key and key not in seen:
                seen.add(key)
                ordered.append(key)
        with self._lock:
            for key in self._chats:
                if key and key not in seen:
                    seen.add(key)
                    ordered.append(key)
        return ordered


class TelegramAlertChannel(AlertChannel):
    """Deliver alerts and interactive replies via the Telegram Bot API (stdlib only)."""

    def __init__(
        self,
        config: Layer3Config,
        *,
        subscriber_store: TelegramSubscriberStore | None = None,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.config = config
        self.subscribers = subscriber_store or TelegramSubscriberStore(
            config.telegram_subscribers_path
        )
        self._opener = opener or urllib.request.urlopen

    @property
    def name(self) -> str:
        return "telegram_bot"

    def _api_url(self, method: str) -> str:
        token = self.config.telegram_bot_token.strip()
        return f"https://api.telegram.org/bot{token}/{method}"

    def api_call(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Execute a Telegram Bot API JSON POST request."""
        token = self.config.telegram_bot_token.strip()
        if not token:
            raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured.")
        body = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            self._api_url(method),
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        effective_timeout = timeout if timeout is not None else self.config.telegram_timeout_seconds
        with self._opener(req, timeout=effective_timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise RuntimeError(f"Unexpected Telegram API response: {raw[:200]}")
            return data

    @staticmethod
    def _split_chunks(text: str, limit: int = _TELEGRAM_MAX_LEN) -> list[str]:
        if len(text) <= limit:
            return [text]
        chunks: list[str] = []
        current: list[str] = []
        cur_len = 0
        for line in text.splitlines(keepends=True):
            if cur_len + len(line) > limit and current:
                chunks.append("".join(current).rstrip())
                current = [line]
                cur_len = len(line)
            else:
                current.append(line)
                cur_len += len(line)
        if current:
            chunks.append("".join(current).rstrip())
        return chunks

    def send_to_chat(self, chat_id: str | int, text: str) -> tuple[bool, str]:
        """Send a plain-text message to one Telegram chat or group."""
        cid = str(chat_id).strip()
        if not cid:
            return False, "Empty chat_id"
        if not self.config.telegram_bot_token.strip():
            return False, "TELEGRAM_BOT_TOKEN is not configured."

        chunks = self._split_chunks(text)
        for chunk in chunks:
            try:
                data = self.api_call(
                    "sendMessage",
                    {
                        "chat_id": cid,
                        "text": chunk,
                        "disable_web_page_preview": True,
                    },
                )
                if not data.get("ok"):
                    return False, f"Telegram error ({cid}): {data.get('description', 'unknown')}"
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")[:200]
                return False, f"HTTP {exc.code} ({cid}): {err_body}"
            except (urllib.error.URLError, TimeoutError, OSError, RuntimeError, ValueError) as exc:
                return False, f"Network error ({cid}): {exc}"
        return True, f"sent -> {cid}"

    def send_photo_to_chat(
        self,
        chat_id: str | int,
        image_path: Path,
        *,
        caption: str = "",
    ) -> tuple[bool, str]:
        """Upload a local PNG/JPEG to one Telegram chat using stdlib multipart/form-data."""
        cid = str(chat_id).strip()
        if not cid:
            return False, "Empty chat_id"
        token = self.config.telegram_bot_token.strip()
        if not token:
            return False, "TELEGRAM_BOT_TOKEN is not configured."
        if not image_path.is_file():
            return False, f"Image file not found: {image_path}"

        boundary = "----AltcoinMonitorTelegramBoundary9f8a7b6c"
        parts: list[bytes] = []

        def _add_field(name: str, value: str) -> None:
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n".encode("utf-8")
            )

        _add_field("chat_id", cid)
        if caption:
            # Telegram photo caption limit is 1024 characters
            cap = caption[:1020] + "..." if len(caption) > 1024 else caption
            _add_field("caption", cap)

        img_bytes = image_path.read_bytes()
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="photo"; filename="{image_path.name}"\r\n'
            f"Content-Type: image/png\r\n\r\n".encode("utf-8")
            + img_bytes
            + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)

        req = urllib.request.Request(
            self._api_url("sendPhoto"),
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        try:
            with self._opener(req, timeout=max(20.0, self.config.telegram_timeout_seconds)) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw)
                if data.get("ok"):
                    return True, f"photo sent -> {cid}"
                return False, f"Telegram sendPhoto error ({cid}): {data.get('description', 'unknown')}"
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:200]
            return False, f"HTTP {exc.code} sendPhoto ({cid}): {err_body}"
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            return False, f"Network error sendPhoto ({cid}): {exc}"

    def set_my_commands(self, commands: Sequence[tuple[str, str]]) -> bool:
        """Register the bot's `/` command autocomplete menu in Telegram."""
        try:
            payload = {
                "commands": [{"command": cmd, "description": desc} for cmd, desc in commands]
            }
            data = self.api_call("setMyCommands", payload)
            return bool(data.get("ok"))
        except Exception as exc:
            logger.debug("Failed to register Telegram bot commands: %s", exc)
            return False

    def get_updates(
        self,
        *,
        offset: int | None = None,
        timeout_seconds: int = 25,
    ) -> list[dict[str, Any]]:
        """Long-poll Telegram for incoming messages/commands."""
        payload: dict[str, Any] = {
            "timeout": timeout_seconds,
            "allowed_updates": ["message"],
        }
        if offset is not None:
            payload["offset"] = offset
        data = self.api_call("getUpdates", payload, timeout=timeout_seconds + 10)
        if not data.get("ok"):
            raise RuntimeError(f"getUpdates failed: {data.get('description', 'unknown')}")
        result = data.get("result")
        return result if isinstance(result, list) else []

    def send(
        self,
        symbol: str,
        message: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> DeliveryResult:
        if not self.config.telegram_enabled:
            return DeliveryResult(
                delivered=True,
                channel="telegram_disabled",
                detail="TELEGRAM_ENABLED=false.",
            )
        if not self.config.telegram_bot_token.strip():
            return DeliveryResult(
                delivered=False,
                channel=self.name,
                detail="TELEGRAM_BOT_TOKEN is not configured.",
            )

        chat_ids = self.subscribers.list_chat_ids(self.config.telegram_chat_ids)
        if not chat_ids:
            return DeliveryResult(
                delivered=False,
                channel=self.name,
                detail=(
                    "No Telegram chat IDs subscribed yet "
                    "(send /start to the bot or set TELEGRAM_CHAT_IDS in .env)."
                ),
            )

        meta = metadata or {}
        card_path_raw = meta.get("card_image_path")
        card_path = Path(str(card_path_raw)) if card_path_raw else None
        card_caption = str(meta.get("card_caption") or "").strip()

        ok_list: list[str] = []
        err_list: list[str] = []
        for cid in chat_ids:
            if card_path is not None and card_path.is_file():
                ok, detail = self.send_photo_to_chat(
                    cid,
                    card_path,
                    caption=card_caption or message[:1000],
                )
                if not ok:
                    logger.warning(
                        "Telegram photo send failed for %s (%s); falling back to text",
                        symbol,
                        detail,
                    )
                    ok, detail = self.send_to_chat(cid, message)
            else:
                ok, detail = self.send_to_chat(cid, message)
            if ok:
                ok_list.append(detail)
            else:
                err_list.append(detail)

        if ok_list and not err_list:
            logger.info("L3 Telegram SENT for %s: %s", symbol, "; ".join(ok_list))
            return DeliveryResult(
                delivered=True,
                channel=self.name,
                detail="Telegram delivered: " + "; ".join(ok_list),
            )
        if ok_list:
            logger.warning(
                "L3 Telegram PARTIAL for %s | OK: %s | ERR: %s",
                symbol,
                "; ".join(ok_list),
                "; ".join(err_list),
            )
            return DeliveryResult(
                delivered=True,
                channel=self.name,
                detail="Partial Telegram delivery | OK: "
                + "; ".join(ok_list)
                + " | ERR: "
                + "; ".join(err_list),
            )
        logger.error("L3 Telegram FAILED for %s: %s", symbol, "; ".join(err_list))
        return DeliveryResult(
            delivered=False,
            channel=self.name,
            detail="Telegram failed: " + "; ".join(err_list),
        )


class CompositeAlertChannel(AlertChannel):
    """Broadcasts an alert across multiple configured channels (e.g. Telegram + iMessage)."""

    def __init__(self, channels: Sequence[AlertChannel]) -> None:
        self.channels = list(channels)

    @property
    def name(self) -> str:
        return "+".join(ch.name for ch in self.channels) or "composite_empty"

    def send(
        self,
        symbol: str,
        message: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> DeliveryResult:
        if not self.channels:
            return DeliveryResult(
                delivered=False,
                channel=self.name,
                detail="No alert channels configured.",
            )
        results = [ch.send(symbol, message, metadata=metadata) for ch in self.channels]
        any_ok = any(r.delivered for r in results)
        details = " | ".join(f"{r.channel}: {r.detail}" for r in results)
        return DeliveryResult(delivered=any_ok, channel=self.name, detail=details)
