"""Layer 3 alert delivery channels including Tailscale -> Mac Mini iMessage transports."""

from __future__ import annotations

import json
import logging
import subprocess
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from config.settings import Layer3Config

logger = logging.getLogger(__name__)

# AppleScript passed via stdin to `osascript -` on Mac Mini.
# Reads recipient and message from argv so quotes/newlines/emojis are always safe.
_MAC_OSASCRIPT_IMESSAGE = """
on run argv
    set targetHandle to item 1 of argv
    set msgText to item 2 of argv
    tell application "Messages"
        set targetService to 1st account whose service type = iMessage
        set targetBuddy to participant targetHandle of targetService
        send msgText to targetBuddy
    end tell
end run
""".strip()


@dataclass(slots=True)
class DeliveryResult:
    """Outcome of attempting to deliver an alert through a channel."""

    delivered: bool
    channel: str
    detail: str


class AlertChannel(ABC):
    """Abstract alert transport interface (iMessage, webhook, etc.)."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Channel identifier."""

    @abstractmethod
    def send(
        self,
        symbol: str,
        message: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> DeliveryResult:
        """Deliver an alert message."""


def parse_recipients(raw: str) -> list[str]:
    """Split comma/semicolon-separated iMessage recipients cleanly."""
    parts = [item.strip() for item in raw.replace(";", ",").split(",")]
    seen: set[str] = set()
    out: list[str] = []
    for p in parts:
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


class IMessageWebhookChannel(AlertChannel):
    """Send iMessage via a lightweight HTTP bridge running on Mac Mini over Tailscale."""

    def __init__(
        self,
        config: Layer3Config,
        *,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.config = config
        self._opener = opener or urllib.request.urlopen

    @property
    def name(self) -> str:
        return "imessage_webhook"

    def _send_one(
        self,
        url: str,
        recipient: str,
        symbol: str,
        message: str,
        metadata: dict[str, Any] | None,
    ) -> tuple[bool, str]:
        payload = {
            "recipient": recipient,
            "message": message,
            "symbol": symbol,
            "metadata": metadata or {},
        }
        headers = {"Content-Type": "application/json"}
        if self.config.imessage_api_token:
            headers["Authorization"] = f"Bearer {self.config.imessage_api_token}"

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with self._opener(req, timeout=self.config.imessage_timeout_seconds) as resp:
                status = getattr(resp, "status", 200)
                body = resp.read().decode("utf-8", errors="replace")[:200]
                if 200 <= status < 300:
                    return True, f"HTTP {status} -> {recipient}"
                return False, f"HTTP {status} ({recipient}): {body}"
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:200]
            return False, f"HTTP {exc.code} ({recipient}): {body}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return False, f"Network error ({recipient}): {exc}"

    def send(
        self,
        symbol: str,
        message: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> DeliveryResult:
        url = self.config.imessage_webhook_url.strip()
        recipients = parse_recipients(self.config.imessage_recipient)
        if not url:
            return DeliveryResult(
                delivered=False,
                channel=self.name,
                detail="IMESSAGE_WEBHOOK_URL is not configured.",
            )
        if not recipients:
            return DeliveryResult(
                delivered=False,
                channel=self.name,
                detail="IMESSAGE_RECIPIENT is not configured.",
            )

        ok_details: list[str] = []
        err_details: list[str] = []
        for recipient in recipients:
            ok, detail = self._send_one(url, recipient, symbol, message, metadata)
            if ok:
                ok_details.append(detail)
            else:
                err_details.append(detail)

        if ok_details and not err_details:
            return DeliveryResult(
                delivered=True,
                channel=self.name,
                detail="Webhook accepted: " + "; ".join(ok_details),
            )
        if ok_details and err_details:
            return DeliveryResult(
                delivered=True,
                channel=self.name,
                detail="Partial delivery | OK: " + "; ".join(ok_details) + " | ERR: " + "; ".join(err_details),
            )
        return DeliveryResult(
            delivered=False,
            channel=self.name,
            detail="Webhook failed: " + "; ".join(err_details),
        )


class IMessageSSHChannel(AlertChannel):
    """Send iMessage by invoking `osascript` on Mac Mini over Tailscale SSH."""

    def __init__(
        self,
        config: Layer3Config,
        *,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self.config = config
        self._runner = runner or subprocess.run

    @property
    def name(self) -> str:
        return "imessage_ssh"

    @staticmethod
    def _shell_quote_posix(value: str) -> str:
        return "'" + value.replace("'", "'\"'\"'") + "'"

    def build_ssh_command(self, recipient: str, message: str) -> list[str]:
        """Build the OpenSSH argv list targeting the Mac Mini over Tailscale."""
        host = self.config.mac_mini_tailscale_host.strip()
        user = self.config.mac_mini_ssh_user.strip()
        target = f"{user}@{host}" if user else host

        cmd = [
            "ssh",
            "-p",
            str(self.config.mac_mini_ssh_port),
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={int(max(3, self.config.imessage_timeout_seconds))}",
        ]
        if self.config.mac_mini_ssh_key_path.strip():
            cmd.extend(["-i", self.config.mac_mini_ssh_key_path.strip()])

        remote_cmd = (
            "osascript - "
            f"{self._shell_quote_posix(recipient)} "
            f"{self._shell_quote_posix(message)}"
        )
        cmd.extend([target, remote_cmd])
        return cmd

    def send(
        self,
        symbol: str,
        message: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> DeliveryResult:
        host = self.config.mac_mini_tailscale_host.strip()
        recipients = parse_recipients(self.config.imessage_recipient)
        if not host or host == "100.x.x.x":
            return DeliveryResult(
                delivered=False,
                channel=self.name,
                detail="MAC_MINI_TAILSCALE_HOST is not configured.",
            )
        if not recipients:
            return DeliveryResult(
                delivered=False,
                channel=self.name,
                detail="IMESSAGE_RECIPIENT is not configured.",
            )

        ok_list: list[str] = []
        err_list: list[str] = []
        for recipient in recipients:
            cmd = self.build_ssh_command(recipient, message)
            try:
                proc = self._runner(
                    cmd,
                    input=_MAC_OSASCRIPT_IMESSAGE,
                    text=True,
                    capture_output=True,
                    timeout=self.config.imessage_timeout_seconds,
                    check=False,
                )
            except FileNotFoundError:
                return DeliveryResult(
                    delivered=False,
                    channel=self.name,
                    detail="OpenSSH client (`ssh`) not found on PATH.",
                )
            except subprocess.TimeoutExpired:
                err_list.append(f"timeout({recipient})")
                continue
            except OSError as exc:
                err_list.append(f"os_err({recipient}): {exc}")
                continue

            if proc.returncode == 0:
                ok_list.append(recipient)
            else:
                stderr = (proc.stderr or proc.stdout or "").strip()[:160]
                err_list.append(f"exit={proc.returncode}({recipient}): {stderr}")

        if ok_list and not err_list:
            return DeliveryResult(
                delivered=True,
                channel=self.name,
                detail=f"Sent iMessage to {', '.join(ok_list)} via Tailscale SSH ({host})",
            )
        if ok_list:
            return DeliveryResult(
                delivered=True,
                channel=self.name,
                detail=f"Partial SSH delivery | OK: {', '.join(ok_list)} | ERR: {'; '.join(err_list)}",
            )
        return DeliveryResult(
            delivered=False,
            channel=self.name,
            detail="SSH/osascript failed: " + "; ".join(err_list),
        )


class IMessageChannel(AlertChannel):
    """Router selecting disabled placeholder, Tailscale HTTP webhook, or Tailscale SSH."""

    def __init__(
        self,
        config: Layer3Config,
        *,
        webhook_channel: AlertChannel | None = None,
        ssh_channel: AlertChannel | None = None,
    ) -> None:
        self.config = config
        self._webhook = webhook_channel or IMessageWebhookChannel(config)
        self._ssh = ssh_channel or IMessageSSHChannel(config)

    @property
    def name(self) -> str:
        if not self.config.imessage_enabled:
            return "imessage_disabled"
        return self._resolve_delegate().name

    def _resolve_delegate(self) -> AlertChannel:
        mode = self.config.imessage_transport.strip().lower()
        if mode == "webhook":
            return self._webhook
        if mode == "ssh":
            return self._ssh
        # auto: use webhook when configured, else ssh
        if self.config.imessage_webhook_url.strip():
            return self._webhook
        return self._ssh

    def send(
        self,
        symbol: str,
        message: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> DeliveryResult:
        if not self.config.imessage_enabled:
            target = self.config.imessage_recipient or "<IMESSAGE_RECIPIENT unset>"
            host = self.config.mac_mini_tailscale_host or "<MAC_MINI_TAILSCALE_HOST unset>"
            logger.info(
                "L3 iMessage DISABLED (set IMESSAGE_ENABLED=true to send) | host=%s | to=%s | %s",
                host,
                target,
                symbol,
            )
            return DeliveryResult(
                delivered=True,
                channel="imessage_disabled",
                detail=(
                    f"Simulated delivery to {target} via Mac Mini ({host}); "
                    "IMESSAGE_ENABLED=false."
                ),
            )

        delegate = self._resolve_delegate()
        result = delegate.send(symbol, message, metadata=metadata)
        if result.delivered:
            logger.info("L3 iMessage SENT via %s for %s: %s", result.channel, symbol, result.detail)
        else:
            logger.error(
                "L3 iMessage FAILED via %s for %s: %s", result.channel, symbol, result.detail
            )
        return result


# Backwards-compatible alias for earlier skeleton imports.
IMessagePlaceholderChannel = IMessageChannel
