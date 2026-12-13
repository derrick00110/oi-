import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oi_monitor.broadcast import (
    HOLDING_RISE_PREFIX,
    HOLDING_STRONG_PREFIX,
    HOLDING_WARN_DIRECTION,
    HOLDING_WARN_PREFIX,
    MIN_DIRECTION_COOLDOWN_SEC,
    BroadcastBook,
    _front_cluster,
    _holding_warning,
    clean_rules,
    compose,
    default_rules,
    seconds_until_scan,
)
from oi_monitor.metrics import cycle_view, screen_change
from oi_monitor.trading import TradingDesk, sign_query
from oi_monitor.client import BinanceError


def row(symbol="BTCUSDT", base="BTC", move=6.5, oi_move=None, value_move=None, price_move=5.2, oi_value=7_600_000_000, funding=None, value_delta=460_000_000):
    change = {
        "oiPct": move if oi_move is None else oi_move,
        "oiValuePct": move if value_move is None else value_move,
        "oiDelta": 1000,
        "oiValueDelta": value_delta,
        "pricePct": price_move,
    }
    return {
        "symbol": symbol,
        "base": base,
        "price": 80000,
        "priceChangePercent": -4.2,
        "oi": 95000,
        "oiValue": oi_value,
        "marketCap": 1_600_000_000_000,
        "oiToMarketCapPct": 0.47,
        "fundingRate": funding,
        "changes": {"15m": change, "1h": change, "4h": change, "24h": change},
        "cycle": {
            "ready": True,
            "count": 5,
            "first": oi_value - value_delta,
            "fifth": oi_value,
            "oiValuePct": change["oiValuePct"],
            "pricePct": price_move,
            "oiValueDelta": value_delta,
            "ticks": [],
        },
    }


PREFIX = "\U0001F525 "
REPEAT = "\U0001F501 "
SHANGHAI_TZ = timezone(timedelta(hours=8))


def green_note(count: int) -> str:
    return f"\u3002\u26a0\ufe0f\u4eca\u65e5\u7b2c {count} \u6b21\u7eff\u8272\u64ad\u62a5"


def green_repeat(text: str, count: int) -> str:
    return REPEAT + text + green_note(count)


def shanghai_epoch(year, month, day, hour, minute, second=0) -> float:
    return datetime(year, month, day, hour, minute, second, tzinfo=SHANGHAI_TZ).timestamp()


def loose_rule():
    rule = dict(default_rules()[0])
    rule["dynamic"] = False
    rule["minAbsPct"] = 0.1
    rule["minOiValue"] = 0
    rule["maxOiValue"] = None
    rule["minPricePct"] = None
    return rule


def band_row(**kwargs):
    values = {"move": 12, "price_move": 6, "oi_value": 7_500_000}
    values.update(kwargs)
    return row(**values)


def _ticks(prices):
    return [{"at": index, "oiValue": 1, "price": price} for index, price in enumerate(prices)]


# Four, three, and two tick-to-tick price drops inside the 5-tick window.
FALLING_TICKS = [10, 9.7, 9.4, 9.2, 9.0]
THREE_DOWN_TICKS = [10, 9.5, 9.8, 9.2, 9.0]
TWO_DOWN_TICKS = [10, 9.0, 9.4, 9.6, 9.2]


def holding_row(
    symbol="MANTRAUSDT",
    base="MANTRA",
    move=3.0,
    price_move=-2.5,
    oi_value=20_600_000,
    value_delta=600_000,
    prices=FALLING_TICKS,
    ready=True,
):
    item = band_row(
        symbol=symbol,
        base=base,
        move=move,
        value_move=move,
        price_move=price_move,
        oi_value=oi_value,
        value_delta=value_delta,
    )
    item["cycle"]["ready"] = ready
    item["cycle"]["ticks"] = [] if prices is None else _ticks(prices)
    return item


class BroadcastTest(unittest.TestCase):
    def test_message_matches_chinese_alert_form(self):
        text = compose(band_row(), default_rules()[0])
        self.assertEqual(default_rules()[0]["metric"], "oiValuePct")
        self.assertIn("🟢 [BTCUSDT] 币安未平仓金额 +12.0%", text)
        self.assertIn("第 1 次到第 5 次刻度价格上涨 6.0%", text)
        self.assertIn("第 1 次刻度", text)
        self.assertIn("第 5 次刻度 750 万美元", text)
        self.assertNotIn("3600", text)
        self.assertIn("未平仓金额/市值比率：0.5%", text)
        self.assertIn("24 小时价格变动：-4.2%", text)
        self.assertIn("优先推报，做多信号", text)
        body = text.split("] ", 1)[1]
        self.assertNotRegex(body, r"[A-Za-z]")

        small_rule = loose_rule()
        small = compose(row(oi_value=4_500_000), small_rule)
        self.assertIn("450 万美元", small)

    def test_tiered_gate_four_forms_double_and_watershed(self):
        rule = default_rules()[0]
        self.assertTrue(rule["dynamic"])
        self.assertIn("优先推报，做多信号", compose(band_row(), rule))
        self.assertIn("可能为出货、洗盘或蓄力", compose(band_row(price_move=-3), rule))
        self.assertIn("可能为出货、洗盘或蓄力", compose(band_row(price_move=0.1), rule))
        self.assertIn("弃盘行情，需观望", compose(band_row(value_move=-12, price_move=-3), rule))
        self.assertIn("未平仓减少、价格上涨，需观望", compose(band_row(value_move=-12, price_move=3), rule))
        self.assertIsNone(compose(band_row(move=8.9), rule))
        self.assertIn("优先推报，做多信号", compose(band_row(move=9), rule))
        self.assertIsNone(compose(band_row(move=2, oi_move=20), rule))
        self.assertIsNone(compose(band_row(oi_value=4_000_000, move=9.9), rule))
        self.assertIn("优先推报，做多信号", compose(band_row(oi_value=4_000_000, move=10), rule))
        self.assertIn("弃盘行情，需观望", compose(band_row(oi_value=4_000_000, value_move=-10, price_move=-3), rule))
        self.assertIsNone(compose(band_row(oi_value=10_000_001, move=6.9), rule))
        self.assertIn("优先推报，做多信号", compose(band_row(oi_value=10_000_001, move=7), rule))
        self.assertIsNone(compose(band_row(oi_value=12_000_000, move=6.9), rule))
        self.assertIn("优先推报，做多信号", compose(band_row(oi_value=12_000_000, move=7), rule))
        self.assertIsNone(compose(band_row(oi_value=18_000_000, move=6.9), rule))
        self.assertIn("优先推报，做多信号", compose(band_row(oi_value=18_000_000, move=7), rule))
        self.assertIsNone(
            compose(band_row(oi_value=19_999_999.99, move=6.9, value_delta=-1_000_000, price_move=1), rule)
        )
        just_under = compose(
            band_row(oi_value=19_999_999.99, move=7, value_delta=-1_000_000, price_move=1), rule
        )
        self.assertIn("优先推报，做多信号", just_under)
        self.assertNotIn("\U0001F525", just_under)
        self.assertIn(
            "优先推报，做多信号",
            compose(band_row(oi_value=20_000_000, move=5, value_delta=-100_000, price_move=1), rule),
        )
        self.assertIsNone(
            compose(band_row(oi_value=20_000_000, move=4.9, value_delta=-100_000, price_move=1), rule)
        )

        doubled = compose(band_row(oi_value=10_000_000, value_delta=5_000_000, move=100, price_move=8), rule)
        self.assertIn("最高级别", doubled)
        self.assertIn("短时间翻倍", doubled)
        self.assertIn("优先推报，做多信号", doubled)

        crossed = compose(band_row(oi_value=20_100_000, value_delta=500_000, move=2.5, price_move=1), rule)
        self.assertIn("2000万关键分水岭", crossed)

        waiting = band_row(oi_value=6_000_000, value_delta=1_000_000, move=20, price_move=10)
        waiting["cycle"]["ready"] = False
        self.assertIsNone(compose(waiting, rule))

    def test_forms_follow_notional_not_quantity(self):
        rule = loose_rule()
        cases = [
            (2, 1, None, "🟢", "优先推报，做多信号"),
            (2, -1, None, "⚪", "可能为出货、洗盘或蓄力"),
            (2, 0.1, 0.0001, "⚪", "可能为出货、洗盘或蓄力"),
            (-2, 1, None, "⚪", "未平仓减少、价格上涨，需观望"),
            (-2, -1, None, "⚪", "弃盘行情，需观望"),
            (-2, 0.1, -0.00025, "⚪", "未平仓减少、价格持平，需观望"),
        ]
        for value_move, price_move, funding, mark, fact in cases:
            text = compose(row(value_move=value_move, oi_move=-value_move, price_move=price_move, funding=funding), rule, 0.5)
            self.assertTrue(text.startswith(mark), text)
            self.assertIn(fact, text)

        disguised = row(move=8, oi_move=-3, price_move=4)
        text = compose(disguised, rule, 0.5)
        self.assertIn("币安未平仓金额 +8.0%", text)
        self.assertIn("优先推报，做多信号", text)
        self.assertNotIn("未平仓减少", text)

    def test_fresh_scan_lands_just_after_each_five_minute_mark(self):
        base = 1_700_000_100
        base -= base % 300
        self.assertEqual(seconds_until_scan(base), 90)
        self.assertEqual(seconds_until_scan(base + 89), 1)
        self.assertEqual(seconds_until_scan(base + 90), 300)
        self.assertEqual(seconds_until_scan(base + 120), 270)
        self.assertLessEqual(seconds_until_scan(base + 1), 120)

    def test_threshold_cooldown_and_cap(self):
        with tempfile.TemporaryDirectory() as directory:
            book = BroadcastBook(Path(directory))
            quiet = book.evaluate([band_row(move=1.0)], 1000, now=1_000)
            self.assertEqual(quiet, [])
            first = book.evaluate([band_row()], 1000, now=1_000)
            self.assertEqual(len(first), 1)
            self.assertEqual(book.evaluate([band_row()], 1000, now=1_100), [])
            self.assertEqual(book.evaluate([band_row()], 2000, now=1_100), [])
            self.assertEqual(book.evaluate([band_row()], 3000, now=1_000 + 901), [])
            again = book.evaluate([band_row()], 4000, now=1_000 + MIN_DIRECTION_COOLDOWN_SEC)
            self.assertEqual(len(again), 1)

            book.settings["maxPerRound"] = 1
            plain = band_row(symbol="AAAUSDT", base="AAA", move=40)
            doubled = band_row(symbol="BBBUSDT", base="BBB", oi_value=10_000_000, value_delta=5_000_000, move=12)
            first_only = book.evaluate([plain, doubled], 8000, now=4_000)
            self.assertEqual(first_only[0]["symbol"], "BBBUSDT")
            self.assertIn("最高级别", first_only[0]["text"])

            book.settings["maxPerRound"] = 5
            rows = [band_row(symbol=f"C{i}USDT", base=f"C{i}", move=20 - i) for i in range(6)]
            burst = book.evaluate(rows, 9000, now=5_000)
            self.assertEqual(len(burst), 5)
            self.assertEqual(burst[0]["symbol"], "C0USDT")

    def test_each_five_minute_scan_checks_the_rolling_gate(self):
        step = 5 * 60 * 1000
        half = 30 * 60 * 1000
        base = 1_700_000_000_000
        base -= base % half

        def points(spec):
            rows = []
            for minute, amount in spec:
                rows.append({"timestamp": base + minute * 60 * 1000, "oi": amount / 10, "oiValue": amount, "supply": 0})
            return rows

        def watched(symbol, series, now_ms):
            view = cycle_view(series, now_ms)
            return {
                "symbol": symbol,
                "base": symbol.removesuffix("USDT"),
                "price": 10,
                "priceChangePercent": 0,
                "oi": 1,
                "oiValue": view["fifth"],
                "marketCap": None,
                "oiToMarketCapPct": None,
                "changes": {},
                "cycle": view,
                "snapshotAt": now_ms,
            }

        # :11:30 is inside the old 30-minute block, before the old verify minute (:25).
        first_now = base + 10 * 60 * 1000 + 90 * 1000
        second_now = first_now + step
        self.assertNotEqual(first_now % half, 0)
        self.assertLess(first_now, base + 25 * 60 * 1000)
        early_spec = [(-10, 10_000_000), (-5, 10_100_000), (0, 10_200_000), (5, 10_400_000), (10, 11_000_000)]
        early = points(early_spec)
        early_view = cycle_view(early, first_now)
        self.assertTrue(early_view["ready"])
        self.assertEqual([tick["at"] for tick in early_view["ticks"]], [base + minute * 60 * 1000 for minute, _amount in early_spec])
        early_gate = screen_change(early_view["fifth"], early_view["oiValuePct"], early_view["pricePct"], early_view["oiValueDelta"])
        self.assertEqual(early_gate["threshold"], 7)
        self.assertTrue(early_gate["qualified"])

        flat = points([(-10, 10_000_000), (-5, 10_000_000), (0, 10_000_000), (5, 10_000_000), (10, 10_000_000)])
        flat_view = cycle_view(flat, first_now)
        flat_gate = screen_change(flat_view["fifth"], flat_view["oiValuePct"], flat_view["pricePct"], flat_view["oiValueDelta"])
        self.assertTrue(flat_view["ready"])
        self.assertFalse(flat_gate["qualified"])
        jumped = points(
            [(-10, 10_000_000), (-5, 10_000_000), (0, 10_000_000), (5, 10_000_000), (10, 10_000_000), (15, 11_500_000)]
        )
        jumped_view = cycle_view(jumped, second_now)
        jumped_gate = screen_change(
            jumped_view["fifth"], jumped_view["oiValuePct"], jumped_view["pricePct"], jumped_view["oiValueDelta"]
        )
        self.assertTrue(jumped_view["ready"])
        self.assertEqual(jumped_view["ticks"][0]["at"], base - 5 * 60 * 1000)
        self.assertEqual(jumped_view["ticks"][-1]["at"], base + 15 * 60 * 1000)
        self.assertTrue(jumped_gate["qualified"])

        with tempfile.TemporaryDirectory() as directory:
            book = BroadcastBook(Path(directory))
            first = book.evaluate(
                [watched("AAAUSDT", early, first_now), watched("BBBUSDT", flat, first_now)],
                1000,
                now=1_000,
            )
            self.assertEqual([item["symbol"] for item in first], ["AAAUSDT"])
            second = book.evaluate(
                [
                    watched("AAAUSDT", points(early_spec + [(15, 11_200_000)]), second_now),
                    watched("BBBUSDT", jumped, second_now),
                ],
                2000,
                now=1_000 + 300,
            )
            self.assertEqual([item["symbol"] for item in second], ["BBBUSDT"])

    def test_same_direction_cooldown_is_thirty_minutes_and_configurable(self):
        self.assertGreaterEqual(default_rules()[0]["cooldownSec"], 30 * 60)
        longer = default_rules()
        longer[0]["cooldownSec"] = 45 * 60
        self.assertEqual(clean_rules(longer)[0]["cooldownSec"], 45 * 60)
        shorter = default_rules()
        shorter[0]["cooldownSec"] = 900
        with self.assertRaises(ValueError):
            clean_rules(shorter)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            saved = default_rules()
            saved[0]["cooldownSec"] = 900
            saved[0]["minAbsPct"] = 12
            (path / "rules.json").write_text(json.dumps(saved), encoding="utf-8")
            book = BroadcastBook(path)
            self.assertEqual(book.rules[0]["cooldownSec"], MIN_DIRECTION_COOLDOWN_SEC)
            self.assertEqual(book.rules[0]["minAbsPct"], 12)

            first = book.evaluate([band_row()], 1000, now=10_000)
            self.assertEqual(len(first), 1)
            self.assertEqual(book.evaluate([band_row()], 2000, now=10_000 + 300), [])
            self.assertEqual(book.evaluate([band_row()], 3000, now=10_000 + 900), [])
            self.assertEqual(book.evaluate([band_row()], 4000, now=10_000 + MIN_DIRECTION_COOLDOWN_SEC - 1), [])
            again = book.evaluate([band_row()], 5000, now=10_000 + MIN_DIRECTION_COOLDOWN_SEC)
            self.assertEqual(len(again), 1)
            opposite = book.evaluate(
                [band_row(value_move=-12, price_move=-3)],
                6000,
                now=10_000 + MIN_DIRECTION_COOLDOWN_SEC,
            )
            self.assertEqual(len(opposite), 1)
            self.assertIn("弃盘行情，需观望", opposite[0]["text"])

            book.replace_rules([{**default_rules()[0], "cooldownSec": 45 * 60}])
            held = book.evaluate([band_row(symbol="ZZZUSDT", base="ZZZ")], 7000, now=20_000)
            self.assertEqual(len(held), 1)
            self.assertEqual(book.evaluate([band_row(symbol="ZZZUSDT", base="ZZZ")], 8000, now=20_000 + 30 * 60), [])
            released = book.evaluate([band_row(symbol="ZZZUSDT", base="ZZZ")], 9000, now=20_000 + 45 * 60)
            self.assertEqual(len(released), 1)

    def test_emphasis_prefix_on_large_tick_open_interest(self):
        rule = default_rules()[0]
        cases = [
            (12, 6, 1_000_000, "🟢", "优先推报，做多信号"),
            (12, -3, 1_000_000, "⚪", "可能为出货、洗盘或蓄力"),
            (12, 0.1, 1_000_000, "⚪", "可能为出货、洗盘或蓄力"),
            (-12, -3, -1_000_000, "⚪", "弃盘行情，需观望"),
            (-12, 3, -1_000_000, "⚪", "未平仓减少、价格上涨，需观望"),
            (-12, 0.1, -1_000_000, "⚪", "未平仓减少、价格持平，需观望"),
        ]
        for move, price, delta, mark, fact in cases:
            large = compose(
                band_row(oi_value=22_000_000, value_move=move, move=move, price_move=price, value_delta=delta),
                rule,
            )
            self.assertTrue(large.startswith(PREFIX + mark + " ["), large)
            self.assertNotIn("\u3010", large)
            self.assertNotIn("\U0001F6A8", large)
            self.assertIn(fact, large)
            self.assertNotRegex(large.split("] ", 1)[1], r"[A-Za-z]")
            small = compose(
                band_row(oi_value=8_000_000, value_move=move, move=move, price_move=price, value_delta=delta),
                rule,
            )
            self.assertTrue(small.startswith(mark + " ["), small)
            self.assertNotIn("\U0001F525", small)
            self.assertIn(fact, small)

        exact = compose(
            band_row(oi_value=20_000_000, value_move=-6, move=-6, price_move=3, value_delta=-1_000_000),
            rule,
        )
        self.assertTrue(exact.startswith(PREFIX + "⚪ ["), exact)
        self.assertNotIn("关键分水岭", exact)

        below = compose(
            band_row(oi_value=19_999_999.99, value_move=-7, move=-7, price_move=3, value_delta=-1_000_000),
            rule,
        )
        self.assertTrue(below.startswith("⚪ ["), below)
        self.assertNotIn("\U0001F525", below)

        by_tick = band_row(oi_value=25_000_000, value_delta=1_000_000, move=6, price_move=3)
        by_tick["oiValue"] = 1_000_000
        self.assertTrue(compose(by_tick, rule).startswith(PREFIX + "🟢 ["))
        by_row = band_row(oi_value=8_000_000, value_delta=400_000, move=9, price_move=3)
        by_row["oiValue"] = 30_000_000
        quiet = compose(by_row, rule)
        self.assertTrue(quiet.startswith("🟢 ["), quiet)
        self.assertNotIn("\U0001F525", quiet)

        missing = compose(band_row(oi_value=25_000_000, value_delta=1_000_000, move=6, price_move=None), rule)
        self.assertTrue(missing.startswith(PREFIX + "⚪ ["), missing)
        self.assertIn("价格缺失，暂不判断", missing)
        self.assertIn("价格变动暂无", missing)

        crossed = compose(band_row(oi_value=20_100_000, value_delta=500_000, move=2.5, price_move=1), rule)
        self.assertEqual(
            crossed,
            PREFIX
            + "🟢 [BTCUSDT] 币安未平仓金额 +2.5%，第 1 次到第 5 次刻度价格上涨 1.0%，"
            + "第 1 次刻度 1960 万美元，第 5 次刻度 2010 万美元，未平仓金额：2010 万美元，"
            + "未平仓金额/市值比率：0.5%，24 小时价格变动：-4.2%。"
            + "未平仓金额达到2000万关键分水岭，庄家常在此离场或加速拉升。优先推报，做多信号",
        )

        doubled = compose(band_row(oi_value=10_000_000, value_delta=5_000_000, move=100, price_move=8), rule)
        self.assertTrue(doubled.startswith("🟢 ["), doubled)
        self.assertNotIn("\U0001F525", doubled)
        self.assertIn("最高级别", doubled)
        self.assertIn("短时间翻倍", doubled)

        doubled_large = compose(
            band_row(oi_value=30_000_000, value_delta=16_000_000, move=100, price_move=-4),
            rule,
        )
        self.assertTrue(doubled_large.startswith(PREFIX + "🟢 ["), doubled_large)
        self.assertLess(doubled_large.index("最高级别"), doubled_large.index("短时间翻倍"))
        self.assertLess(doubled_large.index("短时间翻倍"), doubled_large.index("未平仓金额达到2000万关键分水岭，庄家常在此离场或加速拉升"))
        self.assertLess(doubled_large.index("2000万关键分水岭"), doubled_large.index("可能为出货、洗盘或蓄力"))
        self.assertIsNone(compose(band_row(oi_value=25_000_000, value_delta=500_000, move=4.9, price_move=1), rule))

        fixed = compose(row(oi_value=90_000_000, value_move=4, price_move=2), loose_rule())
        self.assertTrue(fixed.startswith("🟢 ["), fixed)
        self.assertNotIn("\U0001F525", fixed)

    def test_front_cluster_order_keeps_a_holding_slot(self):
        self.assertEqual(_front_cluster("🟢"), "🟢")
        self.assertEqual(_front_cluster("⚪", fire=True), "🔥 ⚪")
        self.assertEqual(
            _front_cluster("🟢", repeat=True, holding=HOLDING_RISE_PREFIX, fire=True),
            "🔁 【持仓】 🔥 🟢",
        )
        self.assertEqual(
            _front_cluster("⚪", repeat=True, holding=True, fire=True),
            "🔁 🚨【持仓警示】 🔥 ⚪",
        )
        self.assertEqual(
            _front_cluster("⚪", holding=HOLDING_STRONG_PREFIX, fire=True),
            "🚨🚨【持仓重要提醒·连跌OI降共振】 🔥 ⚪",
        )
        self.assertNotIn("\U0001F4CC", _front_cluster("🟢", holding=HOLDING_RISE_PREFIX))
        self.assertFalse(_holding_warning({}))

    def test_green_repeat_note_starts_at_the_fourth_sent_broadcast(self):
        rule = default_rules()[0]
        sample = band_row(oi_value=25_000_000, value_delta=1_000_000, move=6, price_move=3)
        white = band_row(oi_value=25_000_000, value_delta=-1_000_000, value_move=-6, price_move=-3)
        other = band_row(symbol="ETHUSDT", base="ETH")
        base = compose(sample, rule)
        white_base = compose(white, rule)
        other_base = compose(other, rule)
        self.assertTrue(base.startswith(PREFIX + "🟢 ["))
        self.assertTrue(white_base.startswith(PREFIX + "⚪ ["))
        self.assertNotIn("绿色播报", base)
        self.assertNotIn("\u26a0", base)
        self.assertNotIn(REPEAT.strip(), base)
        start = shanghai_epoch(2026, 11, 22, 10, 0)
        step = MIN_DIRECTION_COOLDOWN_SEC
        with tempfile.TemporaryDirectory() as directory:
            book = BroadcastBook(Path(directory))
            for _ in range(6):
                hits = book.qualify([sample, white, other])
                texts = [hit["text"] for hit in hits]
                self.assertIn(base, texts)
                self.assertIn(white_base, texts)
                self.assertTrue(all("绿色播报" not in text and REPEAT.strip() not in text for text in texts))
            first = book.evaluate([sample], 1, now=start)
            self.assertEqual(first[0]["text"], base)
            self.assertEqual(book.evaluate([sample], 1, now=start + step), [])
            self.assertEqual(book.evaluate([sample], 2, now=start + 10), [])
            washed = book.evaluate([white], 3, now=start + 10)
            self.assertEqual(washed[0]["text"], white_base)
            eth = book.evaluate([other], 4, now=start)
            self.assertEqual(eth[0]["text"], other_base)
            second = book.evaluate([sample], 5, now=start + step)
            third = book.evaluate([sample], 6, now=start + 2 * step)
            self.assertEqual(second[0]["text"], base)
            self.assertEqual(third[0]["text"], base)

            resumed = BroadcastBook(Path(directory))
            fourth = resumed.evaluate([sample], 7, now=start + 3 * step)
            self.assertEqual(fourth[0]["text"], green_repeat(base, 4))
            self.assertTrue(fourth[0]["text"].startswith(REPEAT + PREFIX + "🟢 ["))
            self.assertTrue(fourth[0]["text"].endswith(green_note(4)))
            self.assertEqual(compose(sample, rule), base)
            fifth = resumed.evaluate([sample], 8, now=start + 4 * step)
            self.assertEqual(fifth[0]["text"], green_repeat(base, 5))
            eth_again = resumed.evaluate([other], 9, now=start + step)
            self.assertEqual(eth_again[0]["text"], other_base)

            path = Path(directory) / "broadcasts.json"
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["greenDaily"]["BTCUSDT"], {"day": "2026-11-22", "count": 5})
            saved["items"] = []
            saved["seen"] = {}
            path.write_text(json.dumps(saved), encoding="utf-8")
            kept = BroadcastBook(Path(directory))
            sixth = kept.evaluate([sample], 10, now=start + 5 * step)
            self.assertEqual(sixth[0]["text"], green_repeat(base, 6))

    def test_capped_and_other_direction_greens_do_not_share_a_count(self):
        plain = band_row(symbol="AAAUSDT", base="AAA", move=20)
        doubled = band_row(symbol="BBBUSDT", base="BBB", oi_value=10_000_000, value_delta=5_000_000, move=12)
        plain_base = compose(plain, default_rules()[0])
        start = shanghai_epoch(2026, 11, 22, 9, 0)
        step = MIN_DIRECTION_COOLDOWN_SEC
        with tempfile.TemporaryDirectory() as directory:
            book = BroadcastBook(Path(directory))
            for index in range(3):
                made = book.evaluate([plain], 10 + index, now=start + index * step)
                self.assertEqual(made[0]["text"], plain_base)
            book.settings["maxPerRound"] = 1
            capped = book.evaluate([plain, doubled], 20, now=start + 3 * step)
            self.assertEqual([item["symbol"] for item in capped], ["BBBUSDT"])
            self.assertNotIn("绿色播报", capped[0]["text"])
            book.settings["maxPerRound"] = 5
            fourth = book.evaluate([plain], 21, now=start + 3 * step)
            self.assertEqual(fourth[0]["text"], green_repeat(plain_base, 4))

    def test_green_count_resets_at_shanghai_midnight(self):
        sample = band_row()
        base = compose(sample, default_rules()[0])
        self.assertTrue(base.startswith("🟢 ["))
        step = MIN_DIRECTION_COOLDOWN_SEC
        with tempfile.TemporaryDirectory() as directory:
            book = BroadcastBook(Path(directory))
            late = shanghai_epoch(2026, 11, 22, 23, 50)
            nxt = shanghai_epoch(2026, 11, 23, 0, 20)
            self.assertEqual(book.evaluate([sample], 1, now=late)[0]["text"], base)
            self.assertEqual(book.evaluate([sample], 2, now=nxt)[0]["text"], base)

        with tempfile.TemporaryDirectory() as directory:
            book = BroadcastBook(Path(directory))
            start = shanghai_epoch(2026, 11, 22, 20, 0)
            for index in range(3):
                made = book.evaluate([sample], 10 + index, now=start + index * step)
                self.assertEqual(made[0]["text"], base)
            fourth = book.evaluate([sample], 13, now=start + 3 * step)
            self.assertEqual(fourth[0]["text"], green_repeat(base, 4))
            self.assertTrue(fourth[0]["text"].startswith(REPEAT + "🟢 ["))
            next_day = shanghai_epoch(2026, 11, 23, 10, 0)
            self.assertEqual(book.evaluate([sample], 14, now=next_day)[0]["text"], base)
            for index in range(1, 3):
                made = book.evaluate([sample], 14 + index, now=next_day + index * step)
                self.assertEqual(made[0]["text"], base)
            again = book.evaluate([sample], 17, now=next_day + 3 * step)
            self.assertEqual(again[0]["text"], green_repeat(base, 4))

    def test_saved_broadcasts_seed_the_green_count(self):
        at = int(shanghai_epoch(2026, 11, 22, 12, 0) * 1000)
        prefix = "\U0001F525\u3010OI\u22652000\u4e07\u3011 🟢 [BTCUSDT] 大额"
        items = [
            {"id": 1, "at": at, "symbol": "BTCUSDT", "text": "🟢 [BTCUSDT] 旧播报"},
            {"id": 2, "at": at + 1_800_000, "symbol": "BTCUSDT", "text": prefix},
            {
                "id": 3,
                "at": at + 3_600_000,
                "symbol": "BTCUSDT",
                "text": "🟢 [BTCUSDT] 再一条" + green_note(9),
            },
            {"id": 4, "at": at, "symbol": "BTCUSDT", "text": "⚪ [BTCUSDT] 白色"},
            {"id": 5, "at": at - 86_400_000, "symbol": "BTCUSDT", "text": "🟢 [BTCUSDT] 昨天"},
            {"id": 6, "at": at, "symbol": "ETHUSDT", "text": "🟢 [ETHUSDT] 别的币"},
            {"id": 7, "at": 0, "symbol": "BTCUSDT", "text": "🟢 [BTCUSDT] 没有时间"},
            {"id": 8, "at": at, "symbol": "", "text": "🟢 [ ] 没有币种"},
        ]
        sample = band_row(oi_value=25_000_000, value_delta=1_000_000, move=6, price_move=3)
        base = compose(sample, default_rules()[0])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "broadcasts.json").write_text(
                json.dumps({"nextId": 9, "items": items, "seen": {}}),
                encoding="utf-8",
            )
            book = BroadcastBook(path)
            made = book.evaluate([sample], 1, now=shanghai_epoch(2026, 11, 22, 18, 0))
            self.assertEqual(made[0]["text"], green_repeat(base, 4))

    def test_two_rules_share_one_green_count_per_symbol(self):
        rules = default_rules()
        extra = dict(rules[0])
        extra["id"] = "oi-extra"
        sample = band_row()
        base = compose(sample, rules[0])
        start = shanghai_epoch(2026, 11, 22, 15, 0)
        step = MIN_DIRECTION_COOLDOWN_SEC
        with tempfile.TemporaryDirectory() as directory:
            book = BroadcastBook(Path(directory))
            book.replace_rules([rules[0], extra])
            first = book.evaluate([sample], 1, now=start)
            self.assertEqual([item["text"] for item in first], [base, base])
            second = book.evaluate([sample], 2, now=start + step)
            self.assertEqual(second[0]["text"], base)
            self.assertEqual(second[1]["text"], green_repeat(base, 4))

    def test_fixed_rule_counts_green_broadcasts_without_the_tick_prefix(self):
        rule = loose_rule()
        sample = row(oi_value=50_000_000, value_move=4, price_move=2)
        base = compose(sample, rule)
        self.assertTrue(base.startswith("🟢 ["))
        self.assertNotIn("\U0001F525", base)
        start = shanghai_epoch(2026, 11, 22, 11, 0)
        step = MIN_DIRECTION_COOLDOWN_SEC
        with tempfile.TemporaryDirectory() as directory:
            book = BroadcastBook(Path(directory))
            book.replace_rules([rule])
            for index in range(3):
                made = book.evaluate([sample], 100 + index, now=start + index * step)
                self.assertEqual(made[0]["text"], base)
            fourth = book.evaluate([sample], 104, now=start + 3 * step)
            self.assertEqual(fourth[0]["text"], green_repeat(base, 4))
            self.assertNotIn(PREFIX, fourth[0]["text"])

    def test_holding_rise_fall_and_strong_alerts(self):
        rule = default_rules()[0]
        held = ["MANTRAUSDT"]
        rise = compose(
            holding_row(move=6, price_move=3, oi_value=21_200_000, value_delta=1_200_000),
            rule,
            holdings=held,
        )
        self.assertEqual(
            rise,
            "【持仓】 🔥 🟢 [MANTRAUSDT] 币安未平仓金额 +6.0%，第 1 次到第 5 次刻度价格上涨 3.0%，"
            + "第 1 次刻度 2000 万美元，第 5 次刻度 2120 万美元，未平仓金额：2120 万美元，"
            + "未平仓金额/市值比率：0.5%，24 小时价格变动：-4.2%。优先推报，做多信号",
        )
        self.assertNotIn("\U0001F4CC", rise)
        self.assertNotIn("🚨", rise)
        self.assertTrue(green_repeat(rise, 4).startswith("🔁 【持仓】 🔥 🟢 ["))
        self.assertTrue(green_repeat(rise, 4).endswith(green_note(4)))
        self.assertLess(rise.index("【持仓】"), rise.index("🔥"))
        self.assertLess(rise.index("🔥"), rise.index("🟢"))
        self.assertIsNone(
            compose(
                holding_row(move=3, price_move=2, oi_value=8_000_000, value_delta=200_000),
                rule,
                holdings=held,
            )
        )
        plain_rise = compose(
            holding_row(symbol="BTCUSDT", base="BTC", move=6, price_move=3, oi_value=21_200_000, value_delta=1_200_000),
            rule,
            holdings=held,
        )
        self.assertTrue(plain_rise.startswith("🔥 🟢 ["), plain_rise)
        self.assertNotIn("【持仓】", plain_rise)

        text = compose(holding_row(), rule, holdings=held)
        self.assertEqual(
            text,
            HOLDING_WARN_PREFIX
            + " "
            + PREFIX
            + "⚪ [MANTRAUSDT] 币安未平仓金额 +3.0%，第 1 次到第 5 次刻度价格下跌 2.5%，"
            + "第 1 次刻度 2000 万美元，第 5 次刻度 2060 万美元，未平仓金额：2060 万美元，"
            + "未平仓金额/市值比率：0.5%，24 小时价格变动：-4.2%。"
            + "持仓币价格下跌，需紧盯。可能为出货、洗盘或蓄力",
        )
        self.assertNotIn("🚨🚨", text)
        self.assertLess(text.index("🚨"), text.index("🔥"))
        self.assertLess(text.index("🔥"), text.index("⚪"))

        down = holding_row(move=-3, price_move=-2, oi_value=7_760_000, value_delta=-240_000)
        down_text = compose(down, rule, holdings=held)
        self.assertEqual(
            down_text,
            HOLDING_STRONG_PREFIX
            + " ⚪ [MANTRAUSDT] 币安未平仓金额 -3.0%，第 1 次到第 5 次刻度价格下跌 2.0%，"
            + "第 1 次刻度 800 万美元，第 5 次刻度 776 万美元，未平仓金额：776 万美元，"
            + "未平仓金额/市值比率：0.5%，24 小时价格变动：-4.2%。"
            + "持仓币连续下跌且未平仓金额同步下降，重要提醒，需紧盯。弃盘行情，需观望",
        )
        self.assertNotIn("🔥", down_text)
        self.assertNotIn("【持仓】 ", down_text)

        self.assertIn("持仓币价格下跌，需紧盯。", compose(holding_row(move=3, price_move=-2), rule, holdings=held))
        self.assertIsNone(compose(holding_row(move=3, price_move=-1.999), rule, holdings=held))
        self.assertIsNone(compose(holding_row(move=2.999, price_move=-2.5), rule, holdings=held))
        self.assertIsNone(compose(holding_row(move=4, price_move=-1.9, oi_value=8_000_000, value_delta=300_000), rule, holdings=held))
        self.assertIsNone(compose(holding_row(move=2.9, price_move=-3, oi_value=8_000_000, value_delta=200_000), rule, holdings=held))
        self.assertIsNone(compose(holding_row(symbol="BTCUSDT", base="BTC"), rule, holdings=held))
        mild_steps = compose(
            holding_row(prices=TWO_DOWN_TICKS, move=-4, price_move=-2.5, oi_value=8_000_000, value_delta=-300_000),
            rule,
            holdings=held,
        )
        self.assertTrue(mild_steps.startswith(HOLDING_WARN_PREFIX + " "), mild_steps)
        self.assertNotIn("重要提醒", mild_steps)
        oi_up = compose(
            holding_row(prices=THREE_DOWN_TICKS, move=4, price_move=-2.5, oi_value=8_000_000, value_delta=300_000),
            rule,
            holdings=held,
        )
        self.assertTrue(oi_up.startswith(HOLDING_WARN_PREFIX + " "), oi_up)
        self.assertNotIn("重要提醒", oi_up)
        strong = compose(
            holding_row(prices=THREE_DOWN_TICKS, move=-4, price_move=-2.5, oi_value=8_000_000, value_delta=-300_000),
            rule,
            holdings=held,
        )
        self.assertTrue(strong.startswith(HOLDING_STRONG_PREFIX + " "), strong)
        self.assertIn("持仓币连续下跌且未平仓金额同步下降，重要提醒，需紧盯。弃盘行情，需观望", strong)
        missing_ticks = compose(
            holding_row(prices=None, move=-4, price_move=-2.5, oi_value=8_000_000, value_delta=-300_000),
            rule,
            holdings=held,
        )
        self.assertTrue(missing_ticks.startswith(HOLDING_WARN_PREFIX + " "), missing_ticks)
        self.assertNotIn("重要提醒", missing_ticks)
        waiting = holding_row()
        waiting["cycle"]["ready"] = False
        self.assertIsNone(compose(waiting, rule, holdings=held))

        crossed = holding_row(move=8.4, price_move=-2.5, oi_value=20_600_000, value_delta=1_600_000)
        crossed_text = compose(crossed, rule, holdings=held)
        self.assertTrue(crossed_text.startswith(HOLDING_WARN_PREFIX + " " + PREFIX + "⚪ ["), crossed_text)
        watershed = "未平仓金额达到2000万关键分水岭，庄家常在此离场或加速拉升"
        self.assertLess(crossed_text.index(watershed), crossed_text.index("持仓币价格下跌，需紧盯。"))
        self.assertLess(crossed_text.index("持仓币价格下跌，需紧盯。"), crossed_text.index("可能为出货、洗盘或蓄力"))

        shallow = compose(
            holding_row(move=-9, price_move=-1, oi_value=8_000_000, value_delta=-700_000),
            rule,
            holdings=held,
        )
        self.assertTrue(shallow.startswith("⚪ ["), shallow)
        self.assertNotIn("【持仓】", shallow)
        self.assertNotIn("🚨", shallow)
        self.assertIn("弃盘行情，需观望", shallow)

        outsider = compose(band_row(value_move=-12, price_move=-3), rule, holdings=held)
        self.assertTrue(outsider.startswith("⚪ ["), outsider)
        self.assertNotIn("持仓", outsider)
        self.assertIn("弃盘行情，需观望", outsider)

        fixed = compose(
            row(symbol="MANTRAUSDT", base="MANTRA", value_move=-4, price_move=-1),
            loose_rule(),
            holdings=held,
        )
        self.assertTrue(fixed.startswith("⚪ ["), fixed)
        self.assertNotIn("🚨", fixed)
        fixed_up = compose(
            row(symbol="MANTRAUSDT", base="MANTRA", value_move=4, price_move=2),
            loose_rule(),
            holdings=held,
        )
        self.assertTrue(fixed_up.startswith("【持仓】 🟢 ["), fixed_up)
        self.assertNotIn("\U0001F4CC", fixed_up)
        self.assertNotIn("🚨", fixed_up)

    def test_holding_warning_uses_its_own_cooldown_key(self):
        green = band_row(symbol="MANTRAUSDT", base="MANTRA", move=12, price_move=6)
        warn = holding_row(move=3, price_move=-2.5, oi_value=7_500_000, value_delta=200_000)
        down = holding_row(move=-3, price_move=-2.5, oi_value=7_500_000, value_delta=-200_000)
        with tempfile.TemporaryDirectory() as directory:
            book = BroadcastBook(Path(directory))
            self.assertEqual(book.holdings.list(), ["MANTRAUSDT"])
            first = book.evaluate([green], 1, now=10_000)
            self.assertEqual(len(first), 1)
            self.assertTrue(first[0]["text"].startswith("【持仓】 🟢 ["), first[0]["text"])
            self.assertNotIn("\U0001F4CC", first[0]["text"])
            self.assertNotIn("🚨", first[0]["text"])
            warned = book.evaluate([warn], 2, now=10_000 + 300)
            self.assertEqual(len(warned), 1)
            self.assertTrue(warned[0]["text"].startswith(HOLDING_WARN_PREFIX + " "), warned[0]["text"])
            self.assertIn("持仓币价格下跌，需紧盯。", warned[0]["text"])
            self.assertIn(f"oi-dynamic|MANTRAUSDT|{HOLDING_WARN_DIRECTION}", book.seen)
            self.assertIn("oi-dynamic|MANTRAUSDT|up", book.seen)
            self.assertNotIn("oi-dynamic|MANTRAUSDT|down", book.seen)
            self.assertEqual(book.evaluate([warn], 3, now=10_000 + 600), [])
            self.assertEqual(book.evaluate([down], 4, now=10_000 + 900), [])
            self.assertEqual(book.evaluate([green], 5, now=10_000 + 900), [])
            quiet = book.evaluate([band_row(value_move=-12, price_move=-3)], 6, now=10_000)
            self.assertEqual(len(quiet), 1)
            self.assertNotIn("持仓", quiet[0]["text"])
            self.assertTrue(quiet[0]["text"].startswith("⚪ ["))
            again = book.evaluate([warn], 7, now=10_000 + 300 + MIN_DIRECTION_COOLDOWN_SEC)
            self.assertEqual(len(again), 1)
            self.assertIn(f"oi-dynamic|MANTRAUSDT|{HOLDING_WARN_DIRECTION}", book.seen)

            book.holdings.remove("MANTRA")
            self.assertEqual(book.qualify([warn]), [])
            loud = holding_row(move=-12, price_move=-3, oi_value=8_000_000, value_delta=-1_000_000)
            plain = book.qualify([loud])
            self.assertEqual(len(plain), 1)
            self.assertNotIn("持仓", plain[0]["text"])
            self.assertIn("弃盘行情，需观望", plain[0]["text"])
            book.holdings.add("MANTRA")
            warned_again = book.qualify([loud])
            self.assertTrue(warned_again[0]["text"].startswith(HOLDING_STRONG_PREFIX), warned_again[0]["text"])

    def test_disabled_order_never_signs_a_request(self):
        class Finder:
            def find_row(self, _symbol):
                return {"price": 100}

        with tempfile.TemporaryDirectory() as directory:
            desk = TradingDesk(Path(directory), Finder())
            preview = desk.preview({"symbol": "BTCUSDT", "side": "BUY", "type": "MARKET", "quantity": "0.01"})
            self.assertTrue(preview["ok"])
            self.assertAlmostEqual(preview["notional"], 1.0)
            self.assertFalse(preview["willSend"])
            too_big = desk.preview({"symbol": "BTCUSDT", "side": "BUY", "type": "MARKET", "quantity": "100"})
            self.assertFalse(too_big["ok"])
            with self.assertRaises(BinanceError):
                desk.submit({"symbol": "BTCUSDT", "side": "BUY", "type": "MARKET", "quantity": "0.01", "confirm": "下单"})

    def test_signature_is_hmac_sha256_of_the_query(self):
        query = "symbol=BTCUSDT&side=BUY&type=MARKET&quantity=1&recvWindow=5000&timestamp=1600000000000"
        self.assertEqual(
            sign_query("test-secret", query),
            "80dccb3f2d1f3a61ad360f3ed1619bd675b02434e58f0f7c72b83f1ecb19f2a8",
        )


if __name__ == "__main__":
    unittest.main()
