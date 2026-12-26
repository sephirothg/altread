"""Unit tests for Layer 3 Tailscale -> Mac Mini iMessage transports."""

from __future__ import annotations

import json
import subprocess
import unittest

from config.settings import Layer3Config
from layer3.imessage import IMessageChannel, IMessageSSHChannel, IMessageWebhookChannel


class _FakeHTTPResponse:
    def __init__(self, status: int = 200, body: str = '{"status":"sent"}') -> None:
        self.status = status
        self._body = body.encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args) -> None:
        return None


class TestLayer3IMessageTransports(unittest.TestCase):
    def test_webhook_channel_sends_json_with_bearer_token(self) -> None:
        captured = {}

        def fake_opener(req, timeout):
            captured["url"] = req.full_url
            captured["auth"] = req.headers.get("Authorization")
            captured["payload"] = json.loads(req.data.decode("utf-8"))
            return _FakeHTTPResponse(200)

        cfg = Layer3Config(
            imessage_enabled=True,
            imessage_webhook_url="http://100.64.0.10:8787/send",
            imessage_api_token="secret123",
            imessage_recipient="+15551234567",
        )
        channel = IMessageWebhookChannel(cfg, opener=fake_opener)
        res = channel.send("LAB", "Alert body", metadata={"event_id": "abc"})
        self.assertTrue(res.delivered)
        self.assertEqual(captured["url"], "http://100.64.0.10:8787/send")
        self.assertEqual(captured["auth"], "Bearer secret123")
        self.assertEqual(captured["payload"]["recipient"], "+15551234567")
        self.assertEqual(captured["payload"]["symbol"], "LAB")

    def test_webhook_channel_sends_to_multiple_comma_separated_recipients(self) -> None:
        sent_to = []

        def fake_opener(req, timeout):
            payload = json.loads(req.data.decode("utf-8"))
            sent_to.append(payload["recipient"])
            return _FakeHTTPResponse(200)

        cfg = Layer3Config(
            imessage_enabled=True,
            imessage_webhook_url="http://100.64.0.10:8787/send",
            imessage_api_token="secret123",
            imessage_recipient="+15550001111, +15550002222",
        )
        channel = IMessageWebhookChannel(cfg, opener=fake_opener)
        res = channel.send("LAB", "Multi-recipient alert")
        self.assertTrue(res.delivered)
        self.assertEqual(sent_to, ["+15550001111", "+15550002222"])

    def test_ssh_channel_quotes_message_safely_and_pipes_applescript(self) -> None:
        captured = {}

        def fake_runner(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["input"] = kwargs.get("input", "")
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

        cfg = Layer3Config(
            imessage_enabled=True,
            mac_mini_tailscale_host="100.64.0.10",
            mac_mini_ssh_user="macmini",
            mac_mini_ssh_port=2222,
            mac_mini_ssh_key_path="C:/keys/id_ed25519",
            imessage_recipient="+15551234567",
        )
        channel = IMessageSSHChannel(cfg, runner=fake_runner)
        res = channel.send("LAB", "Line 1\nIt's pumping!")
        self.assertTrue(res.delivered)
        self.assertIn("macmini@100.64.0.10", captured["cmd"])
        self.assertIn("-i", captured["cmd"])
        self.assertIn('tell application "Messages"', captured["input"])

    def test_ssh_channel_reports_failure_when_host_unconfigured(self) -> None:
        cfg = Layer3Config(
            imessage_enabled=True,
            mac_mini_tailscale_host="100.x.x.x",
            imessage_recipient="+15551234567",
        )
        channel = IMessageSSHChannel(cfg)
        res = channel.send("LAB", "test")
        self.assertFalse(res.delivered)
        self.assertIn("MAC_MINI_TAILSCALE_HOST", res.detail)

    def test_router_selects_disabled_webhook_or_ssh(self) -> None:
        disabled = IMessageChannel(Layer3Config(imessage_enabled=False))
        self.assertEqual(disabled.name, "imessage_disabled")
        self.assertTrue(disabled.send("LAB", "test").delivered)

        webhook_router = IMessageChannel(
            Layer3Config(
                imessage_enabled=True,
                imessage_transport="auto",
                imessage_webhook_url="http://100.64.0.10:8787/send",
            )
        )
        self.assertEqual(webhook_router.name, "imessage_webhook")

        ssh_router = IMessageChannel(
            Layer3Config(
                imessage_enabled=True,
                imessage_transport="auto",
                mac_mini_tailscale_host="100.64.0.10",
            )
        )
        self.assertEqual(ssh_router.name, "imessage_ssh")


if __name__ == "__main__":
    unittest.main()
