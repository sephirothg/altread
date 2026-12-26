"""Unit tests for Telegram Bot alert delivery, subscriber store, and on-demand commands."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from config.settings import Layer1Config, Layer3Config
from config.watchlist import CoinConfig
from layer1.binance_client import MockMarketDataClient
from layer1.poller import Layer1Poller
from layer3.alert_manager import Layer3AlertManager
from layer3.channels import AlertChannel, DeliveryResult
from layer3.telegram import CompositeAlertChannel, TelegramAlertChannel, TelegramSubscriberStore
from layer3.telegram_bot import TelegramOnDemandBot


class _FakeHTTPResp:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.status = 200

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResp:
        return self

    def __exit__(self, *args) -> None:
        return None


class _StubChannel(AlertChannel):
    def __init__(self, channel_name: str, ok: bool = True) -> None:
        self._name = channel_name
        self._ok = ok
        self.calls: list[str] = []

    @property
    def name(self) -> str:
        return self._name

    def send(self, symbol: str, message: str, *, metadata=None) -> DeliveryResult:
        self.calls.append(symbol)
        return DeliveryResult(delivered=self._ok, channel=self._name, detail="stub")


class TestTelegramIntegration(unittest.TestCase):
    def test_subscriber_store_persists_and_merges_static_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tg_chats.json"
            store = TelegramSubscriberStore(path)
            self.assertTrue(store.subscribe("10001", label="alice", chat_type="private"))
            self.assertFalse(store.subscribe("10001", label="alice", chat_type="private"))
            self.assertTrue(store.subscribe("-20002", label="friends_group", chat_type="group"))

            reloaded = TelegramSubscriberStore(path)
            ids = reloaded.list_chat_ids(static_ids=("99999", "10001"))
            self.assertEqual(ids, ["99999", "10001", "-20002"])

            self.assertTrue(reloaded.unsubscribe("10001"))
            self.assertEqual(reloaded.list_chat_ids(), ["-20002"])

    def test_telegram_channel_sends_to_static_and_subscribed_chats(self) -> None:
        sent_chats: list[str] = []

        def fake_opener(req, timeout):
            body = json.loads(req.data.decode("utf-8"))
            sent_chats.append(str(body["chat_id"]))
            return _FakeHTTPResp({"ok": True, "result": {"message_id": 42}})

        with tempfile.TemporaryDirectory() as tmp:
            store = TelegramSubscriberStore(Path(tmp) / "chats.json")
            store.subscribe("222222", label="friend")
            cfg = Layer3Config(
                telegram_enabled=True,
                telegram_bot_token="123456:TEST_TOKEN",
                telegram_chat_ids=("111111",),
            )
            ch = TelegramAlertChannel(cfg, subscriber_store=store, opener=fake_opener)
            res = ch.send("CATI", "Test alert message")
            self.assertTrue(res.delivered)
            self.assertEqual(sent_chats, ["111111", "222222"])

    def test_composite_channel_broadcasts_to_telegram_and_imessage(self) -> None:
        c1 = _StubChannel("telegram_bot", ok=True)
        c2 = _StubChannel("imessage_webhook", ok=False)
        comp = CompositeAlertChannel([c1, c2])
        res = comp.send("LAB", "hello")
        self.assertTrue(res.delivered)
        self.assertEqual(c1.calls, ["LAB"])
        self.assertEqual(c2.calls, ["LAB"])

    def test_on_demand_bot_commands_and_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TelegramSubscriberStore(Path(tmp) / "chats.json")
            cfg = Layer3Config(
                telegram_enabled=True,
                telegram_bot_token="123456:TEST_TOKEN",
                telegram_auto_subscribe=True,
                telegram_subscribers_path=Path(tmp) / "chats.json",
                quiet_hours_enabled=False,
            )
            channel = TelegramAlertChannel(cfg, subscriber_store=store)
            coins = [
                CoinConfig(symbol="CATI", binance_symbol="CATIUSDT"),
                CoinConfig(symbol="LAB", binance_symbol="LABUSDT"),
            ]
            poller = Layer1Poller(
                config=Layer1Config(),
                market_client=MockMarketDataClient(),
                watchlist_loader=lambda: coins,
                dry_run=True,
            )
            # Warm one cycle so /list and /risk have cached snapshots
            poller.poll_once()

            mgr = Layer3AlertManager(cfg, channel=channel, dry_run=True)
            bot = TelegramOnDemandBot(cfg, channel, poller, mgr)

            # /start auto-subscribes and prints chat ID
            reply_start = bot.handle_message("555001", "/start", chat_title="owner")
            assert reply_start is not None
            self.assertIn("555001", reply_start)
            self.assertIn("已订阅实时警报", reply_start)
            self.assertTrue(store.is_subscribed("555001"))

            # Shorthand /cati returns full structured Chinese report
            reply_cati = bot.handle_message("555001", "/cati@henryinthenight_bot")
            assert reply_cati is not None
            self.assertIn("CATI", reply_cati)
            self.assertIn("最新价：", reply_cati)
            self.assertIn("▸ 巨鲸多侧：", reply_cati)
            self.assertIn("▸ 聪明钱净流：", reply_cati)
            self.assertIn("▸ 最新参照：", reply_cati)

            # Ad-hoc symbol outside watchlist: /s SOL and Chinese ticker /s 牛来
            reply_sol = bot.handle_message("555001", "/s sol")
            assert reply_sol is not None
            self.assertIn("SOL", reply_sol)
            self.assertIn("最新价：", reply_sol)

            reply_cn = bot.handle_message("555001", "/s 牛来")
            assert reply_cn is not None
            self.assertIn("牛来", reply_cn)
            self.assertIn("最新价：", reply_cn)

            # @bot mention syntax in group chats (without leading slash)
            reply_at_en = bot.handle_message("555001", "@henryinthenight_bot cati")
            assert reply_at_en is not None
            self.assertIn("CATI", reply_at_en)
            reply_at_cn = bot.handle_message("555001", "@henryinthenight_bot 牛来")
            assert reply_at_cn is not None
            self.assertIn("牛来", reply_at_cn)

            # /list and /risk
            reply_list = bot.handle_message("555001", "/list")
            assert reply_list is not None
            self.assertIn("/cati", reply_list)
            self.assertIn("/lab", reply_list)

            reply_risk = bot.handle_message("555001", "/risk")
            assert reply_risk is not None
            self.assertIn("CATI", reply_risk)
            self.assertIn("五维风险评分", reply_risk)

            # /unsubscribe
            reply_unsub = bot.handle_message("555001", "/unsubscribe")
            assert reply_unsub is not None
            self.assertFalse(store.is_subscribed("555001"))

            # Allowlist enforcement
            cfg_locked = Layer3Config(
                telegram_enabled=True,
                telegram_bot_token="123456:TEST_TOKEN",
                telegram_allowed_chat_ids=("555001",),
            )
            bot_locked = TelegramOnDemandBot(cfg_locked, channel, poller, mgr)
            denied = bot_locked.handle_message("999999", "/cati")
            assert denied is not None
            self.assertIn("白名单", denied)
            # /myid still works so friends can get their chat ID to request access
            myid = bot_locked.handle_message("999999", "/myid")
            assert myid is not None
            self.assertIn("999999", myid)


if __name__ == "__main__":
    unittest.main()
