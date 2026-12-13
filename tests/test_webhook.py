import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oi_monitor.broadcast import (
    BroadcastBook,
    authorization_value,
    clean_settings,
    default_settings,
    deliver_webhook,
    post_webhook,
    queue_webhooks,
    webhook_payload,
)
from server import BroadcastLoop, Handler


TOKEN = "super-secret-token"
URL = "https://example.test/hook"


class _Response:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return b""


def _item(item_id=1, text="播报正文", symbol="BTCUSDT"):
    return {"id": item_id, "text": text, "symbol": symbol, "extra": "not-in-body"}


class WebhookDeliveryTest(unittest.TestCase):
    def test_payload_stays_the_same_without_a_token(self):
        seen = {}

        def fake_open(request, timeout=0):
            seen["timeout"] = timeout
            seen["method"] = request.get_method()
            seen["auth"] = request.get_header("Authorization")
            seen["body"] = json.loads(request.data.decode("utf-8"))
            seen["type"] = request.get_header("Content-type")
            seen["agent"] = request.get_header("User-agent")
            return _Response()

        with patch("urllib.request.urlopen", fake_open):
            post_webhook(URL, _item(), timeout=5)

        self.assertEqual(seen["method"], "POST")
        self.assertEqual(seen["timeout"], 5)
        self.assertIsNone(seen["auth"])
        self.assertEqual(
            seen["body"],
            {
                "id": 1,
                "symbol": "BTCUSDT",
                "text": "播报正文",
                "count": 1,
                "ids": [1],
                "broadcasts": [{"id": 1, "symbol": "BTCUSDT", "text": "播报正文"}],
            },
        )
        self.assertNotIn("extra", json.dumps(seen["body"], ensure_ascii=False))
        self.assertEqual(seen["type"], "application/json; charset=utf-8")
        self.assertEqual(seen["agent"], "oi-monitor")
        self.assertIsNone(deliver_webhook("", _item(), token=TOKEN))

    def test_token_is_sent_as_bearer_and_not_doubled(self):
        cases = {
            TOKEN: f"Bearer {TOKEN}",
            f"Bearer {TOKEN}": f"Bearer {TOKEN}",
            "bearer lowercase": "Bearer bearer lowercase",
            "   spaced   ": "Bearer spaced",
        }
        for token, expected in cases.items():
            with self.subTest(token=token):
                seen = {}

                def fake_open(request, timeout=0, _seen=seen):
                    _seen["auth"] = request.get_header("Authorization")
                    _seen["body"] = json.loads(request.data.decode("utf-8"))
                    return _Response()

                with patch("urllib.request.urlopen", fake_open):
                    self.assertIsNone(deliver_webhook(URL, _item(), token=token))
                self.assertEqual(seen["auth"], expected)
                self.assertEqual(set(seen["body"]), {"id", "symbol", "text", "count", "ids", "broadcasts"})
                self.assertEqual(set(seen["body"]["broadcasts"][0]), {"id", "symbol", "text"})
                self.assertNotIn(token.strip(), json.dumps({k: v for k, v in seen.items() if k != "auth"}))

    def test_authorization_value_rejects_header_injection(self):
        self.assertEqual(authorization_value(f"Bearer {TOKEN}"), f"Bearer {TOKEN}")
        self.assertEqual(authorization_value(TOKEN), f"Bearer {TOKEN}")
        self.assertIsNone(authorization_value(""))
        self.assertIsNone(authorization_value("   "))
        self.assertIsNone(authorization_value(f"{TOKEN}\r\nX-Injected: 1"))

    def test_failure_is_returned_without_the_token(self):
        def fake_open(request, timeout=0):
            self.assertEqual(request.get_header("Authorization"), f"Bearer {TOKEN}")
            raise urllib.error.URLError(f"down {TOKEN}")

        with patch("urllib.request.urlopen", fake_open):
            error = deliver_webhook(URL, _item(), token=TOKEN)
        self.assertIsNotNone(error)
        self.assertNotIn(TOKEN, error)
        self.assertIn("down", error)

    def test_queue_does_not_block_and_logs_failures_without_the_token(self):
        entered = threading.Event()
        release = threading.Event()
        calls = []
        auths = []

        def fake_open(request, timeout=0):
            body = json.loads(request.data.decode("utf-8"))
            calls.append(body["ids"])
            auths.append(request.get_header("Authorization"))
            entered.set()
            release.wait(2)
            raise urllib.error.URLError(f"down {TOKEN}")

        with patch("urllib.request.urlopen", fake_open):
            started = time.perf_counter()
            try:
                thread = queue_webhooks(URL, [_item(1), _item(2)], TOKEN)
                elapsed = time.perf_counter() - started
                self.assertIsNotNone(thread)
                self.assertLess(elapsed, 0.5)
                self.assertTrue(entered.wait(1))
                with self.assertLogs("oi-monitor", level="WARNING") as caught:
                    release.set()
                    thread.join(2)
                    self.assertFalse(thread.is_alive())
            finally:
                release.set()
        self.assertEqual(calls, [[1, 2]])
        self.assertEqual(auths, [f"Bearer {TOKEN}"])
        logged = "\n".join(caught.output)
        self.assertIn("webhook 发送失败", logged)
        self.assertNotIn(TOKEN, logged)
        self.assertIsNone(queue_webhooks("", [_item()], TOKEN))
        self.assertIsNone(queue_webhooks(URL, [], TOKEN))

    def test_unexpected_error_logs_once_without_the_token(self):
        calls = []

        def fake_open(request, timeout=0):
            body = json.loads(request.data.decode("utf-8"))
            calls.append(body["ids"])
            raise RuntimeError(TOKEN)

        with patch("urllib.request.urlopen", fake_open):
            with self.assertLogs("oi-monitor", level="WARNING") as caught:
                thread = queue_webhooks(URL, [_item(1), _item(2)], TOKEN)
                thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(calls, [[1, 2]])
        self.assertNotIn(TOKEN, "\n".join(caught.output))
        self.assertIn("webhook 发送失败", "\n".join(caught.output))


class WebhookSettingsTest(unittest.TestCase):
    def test_settings_round_trip_masks_token_and_keeps_it_on_disk(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            book = BroadcastBook(path)
            public = book.update_settings(
                {"webhookUrl": f"{URL}?key={TOKEN}", "webhookToken": f"Bearer {TOKEN}"}
            )
            raw = json.dumps(public)
            self.assertNotIn(TOKEN, raw)
            self.assertEqual(public["webhookToken"], "Bearer ***")
            self.assertTrue(public["webhookTokenSet"])
            self.assertEqual(public["webhookUrl"], f"{URL}?***")
            self.assertTrue(public["webhookSet"])
            self.assertNotIn(TOKEN, json.dumps(book.snapshot()))

            stored = json.loads((path / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(stored["webhookToken"], f"Bearer {TOKEN}")
            self.assertEqual(book.webhook_delivery(), (f"{URL}?key={TOKEN}", f"Bearer {TOKEN}"))

            again = book.update_settings({"webhookToken": "Bearer ***", "priceChopPct": 0.8})
            self.assertEqual(again["priceChopPct"], 0.8)
            self.assertEqual(book.webhook_delivery()[1], f"Bearer {TOKEN}")
            self.assertNotIn(TOKEN, json.dumps(again))

            cleared = book.update_settings({"webhookToken": ""})
            self.assertEqual(cleared["webhookToken"], "")
            self.assertFalse(cleared["webhookTokenSet"])
            self.assertEqual(book.webhook_delivery()[1], "")

    def test_plain_token_mask_is_not_written_back(self):
        with tempfile.TemporaryDirectory() as directory:
            book = BroadcastBook(Path(directory))
            book.update_settings({"webhookToken": TOKEN, "webhookUrl": URL})
            kept = book.update_settings({"webhookToken": "***"})
            self.assertEqual(kept["webhookToken"], "***")
            self.assertEqual(book.webhook_delivery()[1], TOKEN)
            seen = {}

            def fake_open(request, timeout=0):
                seen["auth"] = request.get_header("Authorization")
                return _Response()

            with patch("urllib.request.urlopen", fake_open):
                url, token = book.webhook_delivery()
                self.assertIsNone(deliver_webhook(url, _item(), token=token))
            self.assertEqual(seen["auth"], f"Bearer {TOKEN}")

    def test_invalid_token_is_rejected_without_echoing_it(self):
        current = default_settings()
        with self.assertRaises(ValueError) as raised:
            clean_settings({"webhookToken": f"{TOKEN}\nX-Injected: 1"}, current)
        self.assertNotIn(TOKEN, str(raised.exception))
        with self.assertRaises(ValueError):
            clean_settings({"webhookToken": "x" * 4097}, current)
        with self.assertRaises(ValueError):
            clean_settings({"webhookToken": True}, current)
        untouched = clean_settings({"priceChopPct": 1}, {**current, "webhookToken": TOKEN})
        self.assertEqual(untouched["webhookToken"], TOKEN)

    def test_env_applies_at_startup_and_overrides_saved_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "settings.json").write_text(
                json.dumps({"webhookUrl": "https://saved.example/hook", "webhookToken": "saved-token-value"}),
                encoding="utf-8",
            )
            book = BroadcastBook(path)
            self.assertEqual(book.webhook_delivery(), ("https://saved.example/hook", "saved-token-value"))

            with patch.dict(
                os.environ,
                {"OI_WEBHOOK_URL": "https://env.example/hook", "OI_WEBHOOK_TOKEN": f"Bearer {TOKEN}"},
            ):
                self.assertEqual(book.webhook_delivery()[1], "saved-token-value")
                restarted = BroadcastBook(path)
            self.assertEqual(restarted.webhook_delivery(), ("https://env.example/hook", f"Bearer {TOKEN}"))
            self.assertNotIn(TOKEN, json.dumps(restarted.public_settings()))
            self.assertNotIn("saved-token-value", json.dumps(restarted.snapshot()))
            self.assertNotIn("env.example", (path / "settings.json").read_text(encoding="utf-8"))

    def test_invalid_env_is_skipped(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "settings.json").write_text(
                json.dumps({"webhookUrl": "https://saved.example/hook", "webhookToken": "saved-token-value"}),
                encoding="utf-8",
            )
            with patch.dict(
                os.environ,
                {"OI_WEBHOOK_URL": "ftp://nope", "OI_WEBHOOK_TOKEN": f"bad\n{TOKEN}"},
            ), self.assertLogs("oi-monitor", level="WARNING") as caught:
                book = BroadcastBook(path)
            self.assertEqual(book.webhook_delivery(), ("https://saved.example/hook", "saved-token-value"))
            logged = "\n".join(caught.output)
            self.assertIn("OI_WEBHOOK_URL 无效", logged)
            self.assertIn("OI_WEBHOOK_TOKEN 无效", logged)
            self.assertNotIn(TOKEN, logged)
            self.assertNotIn("ftp://nope", logged)

    def test_reloaded_book_keeps_a_token_saved_through_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            book = BroadcastBook(path)
            book.update_settings({"webhookUrl": URL, "webhookToken": TOKEN})
            reloaded = BroadcastBook(path)
            self.assertEqual(reloaded.webhook_delivery(), (URL, TOKEN))
            self.assertNotIn(TOKEN, json.dumps(reloaded.snapshot()))


class WebhookApiTest(unittest.TestCase):
    def _handler(self, method, path, body=b""):
        handler = Handler.__new__(Handler)
        handler.path = path
        handler.rfile = io.BytesIO(body)
        handler.headers = {"Content-Length": str(len(body))}
        handler.command = method
        captured = {}

        def send_json(status, payload):
            captured["status"] = status
            captured["raw"] = json.dumps(payload, ensure_ascii=False)

        handler.send_json = send_json
        return handler, captured

    def test_settings_and_broadcast_apis_never_return_the_token(self):
        with tempfile.TemporaryDirectory() as directory:
            book = BroadcastBook(Path(directory))
            body = json.dumps(
                {"webhookUrl": f"{URL}?key={TOKEN}", "webhookToken": TOKEN}
            ).encode("utf-8")
            with patch("server.BOOK", book):
                post, posted = self._handler("POST", "/api/settings", body)
                post.do_POST()
                get, listed = self._handler("GET", "/api/broadcasts")
                get.do_GET()
            self.assertEqual(posted["status"], 200)
            self.assertNotIn(TOKEN, posted["raw"])
            self.assertIn("***", posted["raw"])
            self.assertEqual(listed["status"], 200)
            self.assertNotIn(TOKEN, listed["raw"])
            self.assertIn(TOKEN, (Path(directory) / "settings.json").read_text(encoding="utf-8"))

    def test_invalid_token_error_does_not_echo_the_secret(self):
        with tempfile.TemporaryDirectory() as directory:
            book = BroadcastBook(Path(directory))
            body = json.dumps({"webhookToken": f"{TOKEN}\nbad"}).encode("utf-8")
            with patch("server.BOOK", book):
                post, posted = self._handler("POST", "/api/settings", body)
                post.do_POST()
            self.assertEqual(posted["status"], 400)
            self.assertNotIn(TOKEN, posted["raw"])


class ScanLoopWebhookTest(unittest.TestCase):
    def test_tick_returns_while_webhook_is_still_sending(self):
        entered = threading.Event()
        release = threading.Event()
        done = threading.Event()
        seen = {}

        def slow(url, items, timeout=5, token=""):
            seen["calls"] = seen.get("calls", 0) + 1
            seen["token"] = token
            seen["url"] = url
            seen["items"] = items
            entered.set()
            release.wait(2)
            done.set()

        with tempfile.TemporaryDirectory() as directory:
            book = BroadcastBook(Path(directory))
            book.update_settings({"webhookUrl": URL, "webhookToken": TOKEN})
            book.evaluate = lambda *args, **kwargs: [_item()]

            class Monitor:
                def scan(self, limit, fresh=True):
                    return {"rows": [], "snapshotAt": 1, "requested": 1, "returned": 0}

            loop = BroadcastLoop(Monitor(), book)
            with patch("server.MEMORY.record_scan", lambda *args, **kwargs: None), patch(
                "oi_monitor.broadcast.post_webhook", slow
            ):
                try:
                    with self.assertLogs("oi-monitor", level="INFO") as caught:
                        started = time.perf_counter()
                        loop.tick()
                        elapsed = time.perf_counter() - started
                    self.assertLess(elapsed, 0.5)
                    self.assertEqual(book.last_error, "")
                    self.assertTrue(entered.wait(1))
                finally:
                    release.set()
                self.assertTrue(done.wait(2))
            logged = "\n".join(caught.output)
            self.assertIn("播报正文", logged)
            self.assertNotIn(TOKEN, logged)
            self.assertEqual(seen["calls"], 1)
            self.assertEqual(seen["token"], TOKEN)
            self.assertNotIn(TOKEN, seen["url"])
            self.assertEqual(len(seen["items"]), 1)
            self.assertEqual(
                webhook_payload(seen["items"]),
                {
                    "id": 1,
                    "symbol": "BTCUSDT",
                    "text": "播报正文",
                    "count": 1,
                    "ids": [1],
                    "broadcasts": [{"id": 1, "symbol": "BTCUSDT", "text": "播报正文"}],
                },
            )

    def test_tick_keeps_going_when_webhook_fails(self):
        auths = []

        def fake_open(request, timeout=0):
            auths.append(request.get_header("Authorization"))
            raise urllib.error.URLError(f"down {TOKEN}")

        with tempfile.TemporaryDirectory() as directory:
            book = BroadcastBook(Path(directory))
            book.update_settings({"webhookUrl": URL, "webhookToken": TOKEN})
            book.evaluate = lambda *args, **kwargs: [_item(1), _item(2)]

            class Monitor:
                def scan(self, limit, fresh=True):
                    return {"rows": [], "snapshotAt": 1, "requested": 1, "returned": 0}

            loop = BroadcastLoop(Monitor(), book)
            threads = []
            real_queue = queue_webhooks

            def spy(url, items, token=""):
                thread = real_queue(url, items, token)
                threads.append(thread)
                return thread

            with patch("server.MEMORY.record_scan", lambda *args, **kwargs: None), patch(
                "server.queue_webhooks", spy
            ), patch("urllib.request.urlopen", fake_open), self.assertLogs("oi-monitor", level="INFO") as caught:
                loop.tick()
                self.assertEqual(book.last_error, "")
                self.assertEqual(len(threads), 1)
                threads[0].join(2)
                self.assertFalse(threads[0].is_alive())
            logged = "\n".join(caught.output)
            self.assertEqual(auths, [f"Bearer {TOKEN}"])
            self.assertIn("webhook 发送失败", logged)
            self.assertNotIn(TOKEN, logged)

    def test_each_scan_round_posts_exactly_once(self):
        single = {
            "id": 7,
            "at": 55,
            "symbol": "BTCUSDT",
            "base": "BTC",
            "text": "🟢 [BTCUSDT] 币安未平仓金额 +6.0%，第 1 次到第 5 次刻度价格上涨 1.2%",
            "extra": "not-in-body",
        }
        buyback = _round_item(
            10,
            "ETHUSDT",
            "ETH",
            "🔔【平仓币买回提醒】 [ETHUSDT] 平仓后已出现 2 次绿色播报（OI 与价格共振上涨），"
            "未平仓金额：750 万美元，价格 0.42，未平仓金额 +12.0%，第 1 次到第 5 次刻度价格上涨 6.0%",
        )
        sky = _round_item(
            11,
            "SKYAIUSDT",
            "SKYAI",
            "⚪ [SKYAIUSDT] 币安未平仓金额 -3.0%，第 1 次到第 5 次刻度价格下跌 10.7%，可能为出货、洗盘或蓄力",
        )
        stop = _round_item(
            12,
            "MANTRAUSDT",
            "MANTRA",
            "🚨【持仓止损提醒·跌破-12.5%】 [MANTRAUSDT] 参考价 1.25，现价 1.09，涨跌 -12.8%",
        )
        aria = _round_item(
            13,
            "ARIAUSDT",
            "ARIA",
            "🟢 [ARIAUSDT] 币安未平仓金额 +6.5%，第 1 次到第 5 次刻度价格上涨 0.9%，优先推报，做多信号",
        )
        rounds = [[single], [buyback, sky, stop, aria]]
        posted = []
        threads = []
        real_queue = queue_webhooks

        def fake_open(request, timeout=0):
            posted.append(json.loads(request.data.decode("utf-8")))
            return _Response()

        def spy(url, items, token=""):
            thread = real_queue(url, items, token)
            threads.append(thread)
            return thread

        with tempfile.TemporaryDirectory() as directory:
            book = BroadcastBook(Path(directory))
            book.update_settings({"webhookUrl": URL, "webhookToken": TOKEN})

            def evaluate(*_args, **_kwargs):
                return rounds.pop(0)

            book.evaluate = evaluate

            class Monitor:
                def scan(self, limit, fresh=True):
                    return {"rows": [], "snapshotAt": 1, "requested": 1, "returned": 0}

            loop = BroadcastLoop(Monitor(), book)
            with patch("server.MEMORY.record_scan", lambda *args, **kwargs: None), patch(
                "server.queue_webhooks", spy
            ), patch("urllib.request.urlopen", fake_open), self.assertLogs("oi-monitor", level="INFO"):
                loop.tick()
                loop.tick()
            for thread in threads:
                thread.join(2)

        self.assertEqual(len(threads), 2)
        self.assertTrue(all(not thread.is_alive() for thread in threads))

        self.assertEqual(len(posted), 2)
        self.assertEqual(
            posted[0],
            {
                "id": 7,
                "symbol": "BTCUSDT",
                "text": single["text"],
                "count": 1,
                "ids": [7],
                "broadcasts": [
                    {"id": 7, "symbol": "BTCUSDT", "text": single["text"], "at": 55},
                ],
            },
        )
        self.assertNotIn("extra", json.dumps(posted[0], ensure_ascii=False))
        batch = posted[1]
        self.assertEqual(set(batch), {"text", "count", "ids", "broadcasts"})
        self.assertEqual(batch["count"], 4)
        self.assertEqual(batch["ids"], [10, 12, 13, 11])
        self.assertEqual([item["text"] for item in batch["broadcasts"]], [buyback["text"], stop["text"], aria["text"], sky["text"]])
        self.assertEqual([item["at"] for item in batch["broadcasts"]], [10, 12, 13, 11])
        header, *bodies = batch["text"].split("\n\n")
        self.assertEqual(
            header,
            "📦 本轮合并 4 币：🔔 ETH +6.0%｜🚨 MANTRA -12.8%｜🟢 ARIA +0.9%｜⚪ SKYAI -10.7%",
        )
        self.assertEqual(bodies, [buyback["text"], stop["text"], aria["text"], sky["text"]])


def _round_item(item_id, symbol, base, text):
    return {
        "id": item_id,
        "at": item_id,
        "symbol": symbol,
        "base": base,
        "text": text,
        "fact": "keep-off-wire",
    }


class WebhookBatchPayloadTest(unittest.TestCase):
    def test_single_text_is_unchanged_and_keeps_at(self):
        text = "🟢 [BTCUSDT] 币安未平仓金额 +6.0%，第 1 次到第 5 次刻度价格上涨 1.2%"
        payload = webhook_payload([{"id": 4, "symbol": "BTCUSDT", "text": text, "at": 99, "extra": "nope"}])
        self.assertEqual(payload["text"], text)
        self.assertEqual(payload["id"], 4)
        self.assertEqual(payload["symbol"], "BTCUSDT")
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["ids"], [4])
        self.assertEqual(payload["broadcasts"], [{"id": 4, "symbol": "BTCUSDT", "text": text, "at": 99}])

    def test_green_rising_sorts_ahead_of_white_without_reshuffling_a_group(self):
        first_green = _round_item(
            1, "BBBUSDT", "BBB", "🟢 [BBBUSDT] 币安未平仓金额 +2.0%，第 1 次到第 5 次刻度价格上涨 1.0%"
        )
        white = _round_item(
            2, "AAAUSDT", "AAA", "⚪ [AAAUSDT] 币安未平仓金额 -1.0%，第 1 次到第 5 次刻度价格下跌 2.0%"
        )
        second_green = _round_item(
            3, "CCCUSDT", "CCC", "🟢 [CCCUSDT] 币安未平仓金额 +4.0%，第 1 次到第 5 次刻度价格上涨 3.0%"
        )
        original = [first_green, white, second_green]
        payload = webhook_payload(original)
        self.assertEqual([item["id"] for item in original], [1, 2, 3])
        self.assertEqual(payload["ids"], [1, 3, 2])
        self.assertEqual(payload["count"], 3)
        header, *bodies = payload["text"].split("\n\n")
        self.assertEqual(header, "📦 本轮合并 3 币：🟢 BBB +1.0%｜🟢 CCC +3.0%｜⚪ AAA -2.0%")
        self.assertEqual(bodies, [first_green["text"], second_green["text"], white["text"]])
        self.assertNotIn("keep-off-wire", json.dumps(payload, ensure_ascii=False))

    def test_summary_uses_price_then_open_interest_then_direction(self):
        flat = _round_item(1, "XUSDT", "X", "⚪ [XUSDT] 币安未平仓金额 +3.0%，第 1 次到第 5 次刻度价格持平")
        missing = _round_item(
            2, "YUSDT", "", "🟢 [YUSDT] 币安未平仓金额 +8.0%，第 1 次到第 5 次刻度的价格变动暂无"
        )
        emphasis = _round_item(
            3,
            "SOLUSDT",
            "SOL",
            "🔔🔔【老币着重提醒】 [SOLUSDT] 平仓后已连续 4 次绿色播报（OI 与价格共振上涨），需重点关注",
        )
        tia = _round_item(
            4, "TIAUSDT", "TIA", "⚪ [TIAUSDT] 币安未平仓金额 -1.0%，第 1 次到第 5 次刻度价格下跌 1.4%"
        )
        payload = webhook_payload([tia, emphasis, missing, flat])
        self.assertEqual(payload["ids"], [3, 2, 4, 1])
        header = payload["text"].split("\n\n", 1)[0]
        self.assertEqual(header, "📦 本轮合并 4 币：🔔 SOL 上涨｜🟢 Y +8.0%｜⚪ TIA -1.4%｜⚪ X 0%")
        self.assertEqual(payload["broadcasts"][1]["symbol"], "YUSDT")


if __name__ == "__main__":
    unittest.main()
