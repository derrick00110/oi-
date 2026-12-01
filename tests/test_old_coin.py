"""Old coins: closed holdings stay marked for seven days.

A removed holding is an old coin from closed_at until seven days later.
Regular broadcasts keep their text and gain a 【老币】 prefix. Two rising
greens still send the buy-back alert, and the coin stays watched. Four
consecutive rising greens, and every further one, also send an emphasis
alert. A sent broadcast that is not a rising green clears that streak.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oi_monitor.broadcast import (
    BUYBACK_PREFIX,
    MIN_DIRECTION_COOLDOWN_SEC,
    OLD_COIN_EMPHASIS_PREFIX,
    OLD_COIN_PREFIX,
    BroadcastBook,
    compose,
    default_rules,
)
from oi_monitor.holdings import OLD_COIN_GREEN_STREAK, OLD_COIN_WINDOW_MS, HoldingsBook


CLOSED = 1_700_000_000
WINDOW_SEC = OLD_COIN_WINDOW_MS // 1000
STEP = MIN_DIRECTION_COOLDOWN_SEC


def row(symbol="MANTRAUSDT", base="MANTRA", move=12, price_move=6, oi_value=7_500_000, price=0.42, value_delta=800_000):
    change = {
        "oiPct": move,
        "oiValuePct": move,
        "oiDelta": 1000,
        "oiValueDelta": value_delta,
        "pricePct": price_move,
    }
    return {
        "symbol": symbol,
        "base": base,
        "price": price,
        "priceChangePercent": -4.2,
        "oi": 95000,
        "oiValue": oi_value,
        "marketCap": 1_600_000_000_000,
        "oiToMarketCapPct": 0.47,
        "fundingRate": None,
        "changes": {"15m": change, "1h": change, "4h": change, "24h": change},
        "cycle": {
            "ready": True,
            "count": 5,
            "first": oi_value - value_delta,
            "fifth": oi_value,
            "oiValuePct": move,
            "pricePct": price_move,
            "oiValueDelta": value_delta,
            "ticks": [],
        },
    }


def green(symbol="MANTRAUSDT", base="MANTRA"):
    return row(symbol=symbol, base=base)


def white(symbol="MANTRAUSDT", base="MANTRA"):
    return row(symbol=symbol, base=base, move=-12, price_move=-3, price=0.4, value_delta=-900_000)


def doubled_down(symbol="MANTRAUSDT", base="MANTRA"):
    """Green mark from a doubled notional while the price itself falls."""
    return row(symbol=symbol, base=base, move=100, price_move=-3, oi_value=10_000_000, price=2, value_delta=5_000_000)


def emphasis(symbol: str, streak: int) -> str:
    return (
        f"{OLD_COIN_EMPHASIS_PREFIX} [{symbol}] "
        f"平仓后已连续 {streak} 次绿色播报（OI 与价格共振上涨），需重点关注"
    )


def daily_repeat(text: str, count: int) -> str:
    return f"\U0001F501 {text}\u3002\u26a0\ufe0f\u4eca\u65e5\u7b2c {count} \u6b21\u7eff\u8272\u64ad\u62a5"


class OldCoinBroadcastTest(unittest.TestCase):
    def test_prefix_streak_buyback_and_emphasis(self):
        rule = default_rules()[0]
        sample = green()
        plain = compose(sample, rule)
        faded = white()
        faded_text = compose(faded, rule)
        other = green("BTCUSDT", "BTC")
        other_text = compose(other, rule)
        self.assertTrue(plain.startswith("🟢 [MANTRAUSDT]"))
        self.assertTrue(faded_text.startswith("⚪ [MANTRAUSDT]"))
        self.assertNotIn("【老币】", plain)
        self.assertNotIn("【持仓】", plain)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            book = BroadcastBook(path)
            removed = book.holdings.remove("MANTRA", now=CLOSED - 10)
            watch = removed["closed_watch"][0]
            self.assertEqual(watch["symbol"], "MANTRAUSDT")
            self.assertEqual(watch["green_count"], 0)
            self.assertEqual(watch["green_streak"], 0)
            self.assertEqual(watch["expires_at"] - watch["closed_at"], OLD_COIN_WINDOW_MS)

            start = CLOSED
            first = book.evaluate([sample, other], 1, now=start)
            self.assertEqual(first[0]["text"], f"{OLD_COIN_PREFIX} {plain}")
            self.assertEqual(first[1]["text"], other_text)
            self.assertNotIn("【老币】", first[1]["text"])
            self.assertEqual(book.holdings.public()["closed_watch"][0]["green_streak"], 1)

            # Same snapshot and the cooldown do not count a second time.
            self.assertEqual(book.evaluate([sample], 1, now=start + 10), [])
            self.assertEqual(book.evaluate([sample], 2, now=start + 10), [])
            self.assertEqual(book.holdings.public()["closed_watch"][0]["green_streak"], 1)

            second = book.evaluate([sample], 3, now=start + STEP)
            self.assertEqual(second[0]["text"], f"{OLD_COIN_PREFIX} {plain}")
            self.assertEqual(
                second[1]["text"],
                "🔔【平仓币买回提醒】 [MANTRAUSDT] 平仓后已出现 2 次绿色播报（OI 与价格共振上涨），"
                "未平仓金额：750 万美元，价格 0.42，未平仓金额 +12.0%，第 1 次到第 5 次刻度价格上涨 6.0%",
            )
            self.assertTrue(second[1]["text"].startswith(BUYBACK_PREFIX))
            self.assertNotIn("🟢", second[1]["text"])
            self.assertNotIn("🔁", second[1]["text"])
            self.assertNotIn("【老币】", second[1]["text"])
            held = book.holdings.public()["closed_watch"][0]
            self.assertEqual(held["green_count"], 2)
            self.assertEqual(held["green_streak"], 2)

            third = book.evaluate([sample], 4, now=start + 2 * STEP)
            self.assertEqual(len(third), 1)
            self.assertEqual(third[0]["text"], f"{OLD_COIN_PREFIX} {plain}")
            self.assertNotIn("买回", third[0]["text"])
            self.assertNotIn("着重", third[0]["text"])
            self.assertEqual(book.holdings.public()["closed_watch"][0]["green_streak"], 3)

            book.settings["maxPerRound"] = 1
            fourth = book.evaluate([sample], 5, now=start + 3 * STEP)
            self.assertEqual(fourth[0]["text"], f"{OLD_COIN_PREFIX} {daily_repeat(plain, 4)}")
            self.assertEqual(fourth[1]["text"], emphasis("MANTRAUSDT", 4))
            self.assertNotIn("🟢", fourth[1]["text"])
            self.assertNotIn("🔁", fourth[1]["text"])
            self.assertNotIn("今日第", fourth[1]["text"])
            self.assertEqual(fourth[1]["ruleId"], "old-coin-emphasis")
            self.assertEqual(book.holdings.public()["closed_watch"][0]["green_streak"], OLD_COIN_GREEN_STREAK)

            restarted = BroadcastBook(path)
            restarted.settings["maxPerRound"] = 1
            fifth = restarted.evaluate([sample], 6, now=start + 4 * STEP)
            self.assertEqual(fifth[0]["text"], f"{OLD_COIN_PREFIX} {daily_repeat(plain, 5)}")
            self.assertEqual(fifth[1]["text"], emphasis("MANTRAUSDT", 5))
            self.assertEqual(restarted.holdings.public()["closed_watch"][0]["green_count"], 5)
            self.assertEqual(restarted.holdings.public()["closed_watch"][0]["green_streak"], 5)

            # A louder coin taking the only slot must not clear the streak.
            loud = green("BTCUSDT", "BTC")
            loud["cycle"]["oiValuePct"] = 40
            loud["changes"]["1h"]["oiValuePct"] = 40
            missed = restarted.evaluate([faded, loud], 7, now=start + 5 * STEP)
            self.assertEqual([item["symbol"] for item in missed], ["BTCUSDT"])
            self.assertEqual(restarted.holdings.public()["closed_watch"][0]["green_streak"], 5)

            washed = restarted.evaluate([faded], 8, now=start + 6 * STEP)
            self.assertEqual(washed[0]["text"], f"{OLD_COIN_PREFIX} {faded_text}")
            self.assertNotIn("🟢", washed[0]["text"])
            self.assertEqual(restarted.holdings.public()["closed_watch"][0]["green_streak"], 0)
            self.assertEqual(restarted.holdings.public()["closed_watch"][0]["green_count"], 5)

            # Daily green count keeps going. The consecutive streak starts over,
            # so the next rising green is not an emphasis alert.
            again = restarted.evaluate([sample], 9, now=start + 7 * STEP)
            self.assertEqual(len(again), 1)
            self.assertEqual(again[0]["text"], f"{OLD_COIN_PREFIX} {daily_repeat(plain, 6)}")
            self.assertNotIn("着重", again[0]["text"])
            self.assertEqual(restarted.holdings.public()["closed_watch"][0]["green_streak"], 1)

            doubled = doubled_down()
            doubled_text = compose(doubled, rule)
            self.assertIn("🟢", doubled_text)
            self.assertNotIn("优先推报，做多信号", doubled_text)
            marked = restarted.evaluate([doubled], 10, now=start + 8 * STEP)
            self.assertEqual(marked[0]["text"], f"{OLD_COIN_PREFIX} {daily_repeat(doubled_text, 7)}")
            self.assertEqual(len(marked), 1)
            self.assertEqual(restarted.holdings.public()["closed_watch"][0]["green_streak"], 0)
            self.assertEqual(restarted.holdings.public()["closed_watch"][0]["green_count"], 6)

    def test_rehold_removes_the_old_coin(self):
        rule = default_rules()[0]
        sample = green("ETHUSDT", "ETH")
        plain = compose(sample, rule)
        held = compose(sample, rule, holdings=["ETHUSDT"])
        self.assertTrue(held.startswith("【持仓】 "))
        self.assertNotIn("【老币】", held)

        with tempfile.TemporaryDirectory() as directory:
            book = BroadcastBook(Path(directory))
            book.holdings.add("ETH", entry_price=10)
            book.holdings.remove("ETH", now=CLOSED)
            sent = book.evaluate([sample], 1, now=CLOSED + 30)
            self.assertEqual(sent[0]["text"], f"{OLD_COIN_PREFIX} {plain}")
            book.holdings.add("ETH", entry_price=11)
            self.assertEqual(book.holdings.public()["closed_watch"], [])
            restored = next(item for item in book.holdings.public()["holdings"] if item["symbol"] == "ETHUSDT")
            self.assertEqual(restored["entry_price"], 11)
            nxt = book.evaluate([sample], 2, now=CLOSED + 30 + STEP)
            self.assertEqual(nxt[0]["text"], held)
            self.assertNotIn("【老币】", nxt[0]["text"])
            self.assertNotIn("买回", nxt[0]["text"])
            self.assertNotIn("着重", nxt[0]["text"])
            self.assertEqual(book.holdings.public()["closed_watch"], [])

    def test_expires_after_seven_days_and_resets(self):
        rule = default_rules()[0]
        sample = green()
        plain = compose(sample, rule)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            book = BroadcastBook(path)
            book.holdings.remove("MANTRA", now=CLOSED)
            early = book.evaluate([sample], 1, now=CLOSED + 60)
            self.assertEqual(early[0]["text"], f"{OLD_COIN_PREFIX} {plain}")
            self.assertEqual(book.holdings.public()["closed_watch"][0]["green_streak"], 1)

            just_before = CLOSED + WINDOW_SEC - 40 * 60
            still = book.evaluate([sample], 2, now=just_before)
            self.assertEqual(still[0]["text"], f"{OLD_COIN_PREFIX} {plain}")
            self.assertEqual(book.holdings.public()["closed_watch"][0]["green_streak"], 2)
            self.assertGreater(book.holdings.public()["closed_watch"][0]["expires_at"], int(just_before * 1000))

            boundary = book.evaluate([sample], 3, now=CLOSED + WINDOW_SEC)
            self.assertEqual(boundary[0]["text"], plain)
            self.assertNotIn("【老币】", boundary[0]["text"])
            self.assertNotIn("着重", "".join(item["text"] for item in boundary))
            self.assertNotIn("买回", "".join(item["text"] for item in boundary))
            self.assertEqual(book.holdings.public()["closed_watch"], [])
            stored = json.loads((path / "holdings.json").read_text(encoding="utf-8"))
            self.assertEqual(stored["closed_watch"], [])
            self.assertEqual(BroadcastBook(path).holdings.public()["closed_watch"], [])

            book.holdings.add("MANTRA", entry_price=1)
            book.holdings.remove("MANTRA", now=CLOSED + WINDOW_SEC + 10)
            fresh = book.evaluate([sample], 4, now=CLOSED + WINDOW_SEC + 10 + STEP)
            self.assertEqual(fresh[0]["text"], f"{OLD_COIN_PREFIX} {plain}")
            renewed = book.holdings.public()["closed_watch"][0]
            self.assertEqual(renewed["green_count"], 1)
            self.assertEqual(renewed["green_streak"], 1)

    def test_legacy_watch_keeps_closed_at_and_defaults_the_streak(self):
        closed_at = CLOSED * 1000
        payload = {
            "holdings": [{"symbol": "MANTRAUSDT", "entry_price": 1.5, "stop_armed": True}],
            "closed_watch": [{"symbol": "ETHUSDT", "closedAt": closed_at, "greenCount": 1}],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "holdings.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            book = BroadcastBook(path)
            watch = book.holdings.public()["closed_watch"][0]
            self.assertEqual(watch["symbol"], "ETHUSDT")
            self.assertEqual(watch["closed_at"], closed_at)
            self.assertEqual(watch["green_count"], 1)
            self.assertEqual(watch["green_streak"], 0)
            self.assertEqual(watch["expires_at"], closed_at + OLD_COIN_WINDOW_MS)
            raw = json.loads((path / "holdings.json").read_text(encoding="utf-8"))
            self.assertNotIn("green_streak", raw["closed_watch"][0])
            self.assertNotIn("green_count", raw["closed_watch"][0])

            sample = green("ETHUSDT", "ETH")
            plain = compose(sample, default_rules()[0])
            sent = book.evaluate([sample], 1, now=CLOSED + 3600)
            self.assertEqual(sent[0]["text"], f"{OLD_COIN_PREFIX} {plain}")
            self.assertTrue(sent[-1]["text"].startswith(f"{BUYBACK_PREFIX} [ETHUSDT]"))
            self.assertIn("平仓后已出现 2 次绿色播报", sent[-1]["text"])
            saved = book.holdings.public()["closed_watch"][0]
            self.assertEqual(saved["green_count"], 2)
            self.assertEqual(saved["green_streak"], 1)
            self.assertEqual(saved["closed_at"], closed_at)
            rewritten = json.loads((path / "holdings.json").read_text(encoding="utf-8"))
            self.assertEqual(rewritten["closed_watch"][0]["green_streak"], 1)
            self.assertEqual(rewritten["closed_watch"][0]["closed_at"], closed_at)
            self.assertIn("ETHUSDT", (path / "holdings.json").read_text(encoding="utf-8"))


class OldCoinReplaceTest(unittest.TestCase):
    def test_replacing_the_list_closes_only_the_coins_that_leave(self):
        with tempfile.TemporaryDirectory() as directory:
            book = HoldingsBook(Path(directory))
            book.add("SOL", entry_price=2)
            book.remove("SOL", now=CLOSED)
            self.assertEqual(book.note_long_green("SOLUSDT", (CLOSED + 10) * 1000)["green_streak"], 1)

            replaced = book.replace(["ETH"], now=CLOSED + 20)
            self.assertEqual(replaced["holdings"], ["ETHUSDT"])
            sol = next(item for item in replaced["closed_watch"] if item["symbol"] == "SOLUSDT")
            mantra = next(item for item in replaced["closed_watch"] if item["symbol"] == "MANTRAUSDT")
            self.assertEqual(sol["green_streak"], 1)
            self.assertEqual(sol["green_count"], 1)
            self.assertEqual(sol["closed_at"], CLOSED * 1000)
            self.assertEqual(mantra["green_streak"], 0)
            self.assertEqual(mantra["green_count"], 0)
            self.assertEqual(mantra["closed_at"], (CLOSED + 20) * 1000)
            self.assertEqual(mantra["expires_at"], mantra["closed_at"] + OLD_COIN_WINDOW_MS)

            again = book.replace(["ETH", "SOL"], now=CLOSED + 30)
            symbols = [item["symbol"] for item in again["closed_watch"]]
            self.assertEqual(symbols, ["MANTRAUSDT"])
            self.assertEqual(again["closed_watch"][0]["closed_at"], mantra["closed_at"])
            sol_held = next(item for item in book.public()["holdings"] if item["symbol"] == "SOLUSDT")
            self.assertIsNone(sol_held["entry_price"])
            eth = next(item for item in book.public()["holdings"] if item["symbol"] == "ETHUSDT")
            self.assertIsNone(eth["entry_price"])

            # Putting SOL back on the list above started it with an empty price.
            # A second replace that keeps the same coins must not close them again.
            book.add("ETH", entry_price=8)
            kept = book.replace(["SOL", "ETH"], now=CLOSED + 40)
            self.assertEqual([item["symbol"] for item in kept["closed_watch"]], ["MANTRAUSDT"])
            self.assertEqual(kept["closed_watch"][0]["green_count"], 0)
            eth = next(item for item in book.public()["holdings"] if item["symbol"] == "ETHUSDT")
            self.assertEqual(eth["entry_price"], 8)

            with self.assertRaises(ValueError):
                book.replace("ETH")


if __name__ == "__main__":
    unittest.main()
