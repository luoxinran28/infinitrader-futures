"""不连接账户和行情服务。用与 PythonGO v2 同名的字段驱动真实策略回调。"""

import contextlib
import importlib
import io
import os
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


class StrategyStub:
    def on_start(self):
        self.trading = True

    def on_stop(self):
        self.trading = False

    def on_tick(self, tick):
        pass

    def on_trade(self, trade, log):
        pass

    def on_cancel(self, order):
        pass

    def on_order(self, order):
        pass


base = SimpleNamespace(
    BaseParams=SimpleNamespace,
    BaseState=SimpleNamespace,
    BaseStrategy=StrategyStub,
    Field=lambda default, title: default,
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "strategies" / "futures"))
with patch.dict(sys.modules, {"pythongo": SimpleNamespace(), "pythongo.base": base}):
    f = importlib.import_module("20261221_futures_v1")

T = datetime(2026, 7, 1, 10)
M = timedelta(minutes=1)
CODE = "c2609"


def tick(stamp=T, price=1000, code=CODE, day=None, volume=10000, oi=20000, **fields):
    values = {
        "instrument_id": code,
        "datetime": stamp,
        "trading_day": day or stamp.strftime("%Y%m%d"),
        "last_price": price,
        "bid_price1": price - 1,
        "ask_price1": price + 1,
        "open_interest": oi,
        "turnover": price * volume * 10,
        "volume": volume,
        "upper_limit_price": 2000,
        "lower_limit_price": 50,
    }
    return SimpleNamespace(**(values | fields))


class Simulation(f.V1):
    """手工控制成交、撤单的到达时间，只提供策略实际调用的方法。"""

    def __init__(self):
        super().__init__()
        self.backtest_enabled = True
        self.on_start()
        self.orders = []
        self.cancels = []

    def send_order(self, **kwargs):
        self.orders.append(("open", kwargs))
        return len(self.orders)

    def auto_close_position(self, **kwargs):
        self.orders.append(("close", kwargs))
        return len(self.orders)

    def cancel_order(self, order_id):
        self.cancels.append(order_id)
        return 0

    def fill(self, order_id, qty, price, trade_id="1"):
        order = self.orders[order_id - 1][1]
        self.on_trade(
            SimpleNamespace(
                instrument_id=order["instrument_id"],
                order_id=order_id,
                memo=order["memo"],
                trade_id=trade_id,
                volume=qty,
                price=price,
            )
        )


class StrategyTests(unittest.TestCase):
    def setUp(self):
        self.enter_output()
        self.f = f
        self.config = patch.dict(f.CONFIG)
        self.config.start()
        self.addCleanup(self.config.stop)
        self.sim = Simulation()
        self.portfolio = self.sim.portfolio
        self.b = self.portfolio.book
        self.s = f.contract_spec(CODE, "20260701", 50, 2000)._replace(long=0.16, short=0.16)

    def enter_output(self):
        ctx = contextlib.redirect_stdout(io.StringIO())
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)

    def position(self, d=1, layers=(3,), price=100):
        position = f.Position(self.s, d, price, 4)
        for layer, qty in enumerate(layers):
            position.increase(layer, qty, price, 4)
        return position

    def test_budget_and_pyramid(self):
        f = self.f
        f.CONFIG["slip_ticks"] = 0
        for d in (1, -1):
            price = 1000
            p = self.position(d, price=price)
            b = self.b.budget(self.s)
            self.assertEqual(f.order_size(self.s, d, price, 4, b), (3, "OK"))
            self.assertEqual(f.order_size(self.s, d, price, 11, b)[0], 1)
            self.assertEqual(f.order_size(self.s, d, price, 20, b)[0], 0)
            px = price + 10 * d
            p.stop = px - 8 * d
            self.assertEqual(f.order_size(self.s, d, px, 4, b, p), (0, "回撤预算"))
            p.stop = price + 5 * d
            self.assertEqual(f.order_size(self.s, d, px, 4, b, p)[0], 2)
            p.increase(1, 2, px, 4)
            self.assertEqual(f.order_size(self.s, d, px + 3 * d, 4, b, p)[0], 0)
            p.stop = px
            self.assertEqual(f.order_size(self.s, d, px + 3 * d, 4, b, p)[0], 1)
            p.increase(2, 1, px + 3 * d, 4)
            self.assertEqual(f.order_size(self.s, d, px + 6 * d, 4, b, p)[0], 0)
            p = self.position(d, price=price)
            p.stop = price - d
            self.assertEqual(f.order_size(self.s, d, price + 3 * d, 4, b, p)[1], "未保本")
            self.assertEqual(
                f.order_size(self.s._replace(long=0.6, short=0.6), d, price, 4, b)[1], "保证金"
            )
            self.assertEqual(f.order_size(self.s, d, price, 4, b._replace(chain=990))[0], 0)

    def test_partial_and_reserve(self):
        b, s = self.b, self.s
        r = b.request(s, 1, 6, 100, "B", 0, 4, T)
        self.assertEqual(b.budget(s).margin, 960)
        b.fill(r, 1, 100, 1, T)
        b.fill(r, 2, 100, 2, T)
        del b.pending[r.ref]
        p = b.positions[CODE]
        self.assertEqual(p.batches, [3])
        p.stop = 108
        r = b.request(s, 1, 2, 110, "P", 1, 4, T)
        b.fill(r, 1, 110, 1, T)
        del b.pending[r.ref]
        self.assertEqual(p.batches, [3, 1])
        self.assertEqual(self.f.order_size(s, 1, 115, 4, b.budget(s), p)[1], "递减取整")

    def test_daily_loss_and_drawdown(self):
        b = self.b
        b.equity = 98500
        b.update_risk()
        self.assertEqual(b.factor, 0)
        b.equity = 99999
        b.update_risk()
        self.assertEqual(b.factor, 0)
        b.base = b.equity = 95000
        b.paused = False
        b.update_risk()
        self.assertEqual(b.factor, 0.5)
        b.equity = 91999
        b.update_risk()
        b.equity, b.paused = 100000, False
        b.update_risk()
        self.assertEqual(b.factor, 0)

    def test_hour_mirror_and_dedup(self):
        f = self.f
        for d in (1, -1):

            def bar(i, price):
                return f.Bar(T + i * M, price, price + 1, price - 1, price, 100, i + 2)

            h = f.trend([bar(i, 100 + d * i) for i in range(60)])
            self.assertEqual(h.scores[d], 75)
            self.assertEqual(h.kinds, {d: "B"})
            self.assertAlmostEqual(h.adx, 100)
            flat = f.trend([bar(i, 100) for i in range(60)])
            self.assertFalse(flat.kinds)
            x = f.Series("2300")
            for i in range(15):
                x.append(bar(i + 1, 100))
            for i in range(20):
                x.append(bar(i + 31, 100))
            x.hour, x.valid = h, True
            x.append(bar(51, 100 + 2 * d))
            self.assertEqual(x.signal(CODE).direction, d)
            self.assertIsNone(x.signal(CODE))
            x.append(bar(52, 100 + 4 * d))
            self.assertIsNone(x.signal(CODE))
            x.hour = h._replace(kinds={d: "P"}, turns={d: T})
            self.assertEqual(x.signal(CODE).kind, "P")
            self.assertIsNone(x.signal(CODE))

    def test_missing_minute_and_rearm(self):
        f = self.f
        x = f.Series("2300")
        for j in range(1, 16):
            x.append(f.Bar(T + j * M, 100, 100, 100, 100, 10, 10))
        for j in range(31, 50):
            x.append(f.Bar(T + j * M, 100, 100, 100, 100, 10, 10))
        x.valid = True
        x.hour = f.Trend(T, 100, 99, 4, 0.2, 0.2, 30, 1, {1: 90}, {1: "B"}, {})
        for j in range(50, 58):
            px = 51 + j
            x.append(f.Bar(T + j * M, px, px, px, px, 10, 10))
            self.assertEqual(bool(x.signal(CODE)), j == 50)
        x.append(f.Bar(T + 59 * M, 110, 110, 110, 110, 10, 10))
        self.assertFalse(x.valid)
        self.assertIsNone(x.signal(CODE))

    def test_margin_hike_keeps_exit_active(self):
        b = self.b
        p = b.positions[CODE] = self.position(price=1000)
        p.spec = self.s._replace(long=0.95)
        b.check_limits()
        self.assertEqual(b.factor, 0)
        self.assertIsNone(p.target)
        p.trail(990, 4)
        self.sim.on_tick(tick(price=990))
        (r,) = b.pending.values()
        self.assertEqual((r.reason, r.qty), ("SL", 3))

    def test_pullback_expires(self):
        f = self.f
        # 先缓升，再局部回落，快斜率转正时慢线仍然向上。
        prices = list(range(100, 160)) + [158, 157, 156, 155, 154, 159, 162, 165, 166, 167, 168]
        for d in (1, -1):
            rows = []
            events = []
            for i, px in enumerate(prices):
                price = 200 + d * (px - 100)
                rows.append(f.Bar(T + i * M, price, price + 1, price - 1, price, 100, i + 1))
                h = f.trend(rows)
                if h and h.kinds.get(d) == "P":
                    events.append(h.turns[d])
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0], events[1])
            self.assertEqual(h.kinds.get(d), "B")

    def test_pythonlab_start_and_no_live_trading(self):
        with self.assertRaises(RuntimeError):
            f.V1().submit(None)
        with self.assertRaises(RuntimeError):
            self.sim.on_start()
        calls = {}
        modules = {
            "pythongo.backtesting.engine": SimpleNamespace(run=lambda **kw: calls.update(kw)),
            "pythongo.backtesting.models": SimpleNamespace(Config=SimpleNamespace),
        }
        with (
            patch.dict(sys.modules, modules),
            patch.dict(os.environ, QUANTFAIR_ACCESS_KEY="test", QUANTFAIR_ACCESS_SECRET="example"),
        ):
            f.main()
        self.assertTrue(calls["strategy_cls"].backtest_enabled)
        self.assertEqual(calls["initial_capital"], 100000)
        self.assertEqual((calls["start_date"], calls["end_date"]), (f.REPLAY_FROM, f.END))
        params = calls["strategy_params"]
        self.assertEqual(params.exchange.split(";"), ["DCE"] * 6)
        self.assertEqual(params.instrument_id.split(";"), list(f.contracts()))

    def test_session_anchors_night_and_tail(self):
        self.assertEqual(f._slot(T, "2300"), (60, 15, False))
        self.assertEqual(f._slot(T + 75 * M, "2300"), (120, 15, False))
        self.assertEqual(f._slot(T + 255 * M, "2300"), (180, 45, False))
        self.assertTrue(f._slot(T + 256 * M, "2300")[2])
        self.assertIsNone(f._slot(T + 20 * M, "2300"))
        self.assertEqual(f._slot(T.replace(hour=0), "0230"), (180, 150, False))
        self.assertTrue(f._slot(T.replace(hour=2, minute=16), "0230")[2])
        self.sim.on_tick(tick(T.replace(hour=21), day="20260702", volume=40))
        self.sim.on_tick(tick(T.replace(hour=21, second=59), day="20260702", volume=45))
        self.b.paused = True
        self.sim.on_tick(tick(T + timedelta(days=1), volume=70))
        market = self.portfolio.markets[CODE]
        self.assertTrue(self.b.paused)
        self.assertEqual(market.series.minutes[-1].volume, 45)
        self.assertEqual(market.bar.volume, 25)

    def test_previous_day_only_and_no_spliced_months(self):
        yesterday = T.replace(hour=14, minute=59) - timedelta(days=1)
        self.sim.on_tick(tick(yesterday, price=1010))
        self.sim.on_tick(tick(yesterday, price=1000, code="c2701"))
        self.sim.on_tick(tick(T, price=1500, code="c2701", oi=500000))
        self.assertEqual(self.portfolio.main, {"c": CODE})
        self.assertEqual(self.portfolio.markets[CODE].series.minutes[-1].close, 1010)
        self.assertEqual(self.portfolio.markets["c2701"].series.minutes[-1].close, 1000)
        self.assertFalse(self.sim.orders)
        self.assertFalse(
            f.previous_leaders({CODE: f.Snapshot(50000, 1000000, 20000, yesterday)}, "20260801")
        )

    def test_one_reduction_then_full_exit_and_cooldown(self):
        f.CONFIG["slip_ticks"] = 0
        for direction in (1, -1):
            sim = Simulation()
            sim.on_tick(tick())
            book = sim.portfolio.book
            for layer, count in enumerate((3, 2, 1)):
                order = book.request(self.s, direction, count, 1000, "B", layer, 4, T)
                sim.submit(order)
                sim.fill(layer + 1, count, 1000 + direction * (0, 10, 13)[layer])
                book.positions[CODE].stop = 1000 + direction * (5, 10, 10)[layer]
            position = book.positions[CODE]
            self.assertEqual(position.batches, [3, 2, 1])
            hour = f.Trend(T, 1000, 1000, 4, -direction, direction, 20, 0, {}, {}, {})
            bars = [f.Bar(T, 1000, 1001, 999, 1000, 1, 1)] * 5 + [
                f.Bar(T, 1000, 1002, 998, 1000 - 2 * direction, 1, 1)
            ]
            position.review(hour, bars)
            self.assertEqual((position.reason, position.target), ("RED", 5))
            sim.manage(CODE, True)
            sim.fill(4, 1, 1000)
            position.review(hour, bars)
            self.assertTrue(position.reduced and position.frozen)
            self.assertIsNone(position.target)
            position.review(hour._replace(time=T + 60 * M, close=1000 - direction), bars)
            self.assertEqual((position.reason, position.target), ("TF", 0))
            sim.manage(CODE, True)
            self.assertEqual(sim.orders[-1][1]["volume"], 5)
            sim.fill(5, 5, 1000)
            self.assertFalse(book.positions)
            self.assertEqual(book.cooldown["c"], T)
            book.attribution.mark(book, "20260701")
            self.assertAlmostEqual(
                sum(row.net for row in book.attribution.rows.values()), book.cash - 100000
            )
            single = self.position(direction)
            single.review(hour, bars)
            self.assertIsNone(single.target)
            self.assertTrue(single.frozen)
            single.review(hour._replace(s10=-direction, close=1000 - direction), bars)
            self.assertEqual(single.reason, "REV")

    def test_cancel_before_partial_trade_and_duplicate_callback(self):
        self.sim.on_tick(tick())
        order = self.b.request(self.s, 1, 3, 1000, "B", 0, 4, T)
        self.sim.submit(order)
        self.sim.on_cancel(SimpleNamespace(order_id=1, instrument_id=CODE, cancel_volume=1))
        self.assertIn(order.ref, self.b.pending)
        self.sim.fill(1, 1, 1000)
        self.sim.fill(1, 1, 1000)
        self.assertEqual(self.b.positions[CODE].qty, 1)
        self.sim.fill(1, 1, 1000, "2")
        self.assertEqual(self.b.positions[CODE].batches, [2])
        self.assertFalse(self.b.pending)

    def test_stop_preempts_pending_add_and_limit_down(self):
        self.sim.on_tick(tick())
        initial = self.b.request(self.s, 1, 3, 1000, "B", 0, 4, T)
        self.sim.submit(initial)
        self.sim.fill(1, 3, 1000)
        position = self.b.positions[CODE]
        position.trail(1020, 4)
        position.trail(1019, 10)
        self.assertEqual(position.stop, 1012)
        add = self.b.request(self.s, 1, 1, 1020, "P", 1, 4, T)
        self.sim.submit(add)
        self.sim.on_tick(tick(T + timedelta(seconds=1), price=1012, bid_price1=0))
        self.assertEqual(self.sim.cancels, [2])
        self.assertEqual(position.target, 0)
        self.assertEqual(len(self.sim.orders), 2)
        self.sim.on_tick(tick(T + timedelta(seconds=2), price=1011))
        self.assertEqual(self.sim.orders[-1][0], "close")
        self.assertEqual(self.sim.orders[-1][1]["volume"], 3)
        self.sim.fill(3, 3, 1010)
        self.sim.fill(2, 1, 1020)
        self.assertEqual(self.b.positions[CODE].target, 0)
        self.sim.on_tick(tick(T + timedelta(seconds=3), price=1010))
        self.sim.fill(4, 1, 1010)
        self.assertFalse(self.b.positions)

    def test_hard_exit_while_reducing_no_overclose(self):
        self.sim.on_tick(tick())
        position = self.b.positions[CODE] = self.position(layers=(6, 4, 2), price=1000)
        position.target, position.reason = 10, "RED"
        self.sim.manage(CODE, True)
        position.exit("SL")
        self.sim.manage(CODE, True)
        self.assertEqual(self.sim.cancels, [1])
        self.assertEqual([item.qty for item in self.b.pending.values()], [2, 10])
        self.sim.on_cancel(SimpleNamespace(order_id=1, instrument_id=CODE, cancel_volume=2))
        self.sim.manage(CODE, True)
        self.assertEqual([item.qty for item in self.b.pending.values()], [10, 2])

    def test_trading_day_reprice_and_delivery(self):
        self.sim.on_tick(tick())
        position = self.b.positions[CODE] = self.position(layers=(3,), price=1000)
        position.trail(1010, 4)
        with patch.dict(f.TERMS, {("20260702", CODE): (0.95, 0.95, 8, "20260702", 50)}):
            self.sim.on_tick(tick(T.replace(hour=21), price=1010, day="20260702"))
        self.assertEqual((position.avg, position.stop, position.spec.long), (1000, 1002, 0.95))
        self.assertEqual((position.target, position.reason), (0, "RC"))
        self.assertEqual(self.b.factor, 0)

    def test_full_warmup_to_next_tick_fill_both_directions(self):
        for direction in (1, -1):
            sim = Simulation()
            for i in range(20):
                stamp = T.replace(hour=9) - timedelta(days=20 - i)
                volume = 0
                for start, length in ((0, 75), (90, 60), (270, 90)):
                    for j in range(length):
                        volume += 100
                        stamp_tick = stamp + (start + j) * M + timedelta(seconds=59)
                        price = 1000 + direction * (3 * i + min(2, (volume // 100 - 1) // 60))
                        sim.on_tick(tick(stamp_tick, price, volume=volume, oi=20000 + volume))
            # 第 20 日之后已预热。下一日先走 20 根整理，随后一分钟突破。
            stamp = T.replace(hour=9)
            price = 1000 + direction * 59
            for j in range(21):
                sim.on_tick(tick(stamp + j * M + timedelta(seconds=59), price, volume=100 * (j + 1)))
            self.assertTrue(sim.portfolio.markets[CODE].series.valid)
            self.assertGreaterEqual(len(sim.portfolio.markets[CODE].series.history), 60)
            sim.on_tick(tick(stamp + 21 * M + timedelta(seconds=59), price + direction * 2, volume=2200))
            self.assertFalse(sim.orders)
            sim.on_tick(tick(stamp + 22 * M, price + direction * 2, volume=2300))
            self.assertEqual(len(sim.orders), 1)
            self.assertFalse(sim.portfolio.book.positions)
            self.assertEqual(sim.orders[0][1]["order_direction"], "buy" if direction > 0 else "sell")
            sim.fill(1, 1, price + direction * 2)
            self.assertEqual(sim.portfolio.book.positions[CODE].qty, 1)
            sim.on_stop()

    def test_ranking_reserves_funds_before_next_quotes(self):
        f.CONFIG["portfolio_margin"] = 0.016
        for code in (CODE, "m2609"):
            self.sim.on_tick(tick(T.replace(hour=9, minute=20, second=59), price=1002, code=code))
            market = self.portfolio.markets[code]
            self.portfolio.main[code[0]] = code
            series = market.series
            for j in range(20):
                series.append(
                    f.Bar(T.replace(hour=9) + (j + 1) * M, 1000, 1000, 1000, 1000, 100, 10000),
                    "20260701",
                )
            score = 90 if code == "m2609" else 70
            series.hour = f.Trend(T - 60 * M, 1000, 999, 2, 1, 1, 30, 1, {1: score}, {1: "B"}, {})
            series.valid = True
        self.sim.on_tick(tick(T.replace(hour=9, minute=21), price=1002))
        self.assertFalse(self.sim.orders)
        (order,) = self.b.pending.values()
        self.assertEqual(order.spec.code, "m2609")
        self.assertEqual(self.b.stats["保证金"], 1)
        self.sim.on_tick(tick(T.replace(hour=9, minute=21), price=1002, code="m2609"))
        self.assertEqual(self.sim.orders[0][1]["volume"], 1)

    def test_no_add_no_overpriced_entry_and_rejection(self):
        f.CONFIG["max_adds"] = 0
        position = self.position(price=1000)
        position.stop = 1005
        self.assertEqual(f.order_size(self.s, 1, 1010, 4, self.b.budget(self.s), position)[0], 0)
        self.assertIsNone(f.entry_price(self.s, 1, f.Quote(1999, 1998, 2000)))
        self.assertIsNone(f.entry_price(self.s, 1, f.Quote(1000, 990, 1010)))
        self.sim.on_tick(tick())
        order = self.b.request(self.s, 1, 1, 1000, "B", 0, 4, T)
        self.sim.submit(order)
        self.sim.on_error({"orderID": "1", "errCode": "0001"})
        self.assertFalse(self.b.pending)
        self.assertFalse(self.b.positions)

    def test_six_calendar_months_synthetic_ticks(self):
        """跨整个默认区间，用人工工作日和报价检查换月、预热与期末记账，不测收益。"""
        day = datetime.fromisoformat(f.REPLAY_FROM)
        leaders = set()
        while day < datetime.fromisoformat(f.END):
            if day.weekday() < 5:
                month = "2609" if day.month < 7 else "2701" if day.month < 11 else "2705"
                code = "c" + month
                for minute in range(60):
                    price = 1000 + day.day + minute // 10
                    stamp = day.replace(hour=9, minute=minute, second=59)
                    self.sim.on_tick(tick(stamp, price, code, volume=minute * 100 + 100))
                self.sim.on_tick(tick(day.replace(hour=15), price, code, volume=20000))
                if "c" in self.portfolio.main:
                    leaders.add(self.portfolio.main["c"])
            day += timedelta(days=1)
        self.assertEqual(leaders, {CODE, "c2701", "c2705"})
        self.assertEqual(self.portfolio.day, "20261221")
        self.assertEqual(set(self.b.attribution.windows), {"样本内", "样本外"})
        self.assertGreater(len(self.portfolio.markets["c2701"].series.history), 60)
        self.assertGreater(len(self.portfolio.activity), 0)
        self.sim.on_stop()


class MonitorTests(unittest.TestCase):
    """用固定北京时间和只读接口重放客户端事件。没有真实账号，也不启动后台线程。"""

    def setUp(self):
        self.now = T
        self.messages = []
        self.strategy = f.V1()
        self.strategy.output = self.messages.append
        self.strategy.params_map = f.Params(exchange="DCE", instrument_id=CODE, investor_id="")
        self.strategy.get_investor_data = lambda index: SimpleNamespace(investor_id="12345678")
        self.funds = SimpleNamespace(
            investor="12345678",
            account="A",
            available=80000,
            dynamic_rights=100000,
            pre_balance=99000,
            margin=20000,
            frozen_margin=0,
            position_profit=1000,
        )
        self.strategy.get_account_fund_data = lambda investor: self.funds
        self.long = SimpleNamespace(position=3, close_available=2, open_avg_price=1000)
        self.short = SimpleNamespace(position=1, close_available=1, open_avg_price=1050)
        self.strategy.get_all_position = lambda simple: {
            "12345678": {CODE: {"1": SimpleNamespace(long=self.long, short=self.short)}}
        }
        self.strategy.send_order = self.strategy.auto_close_position = self.strategy.cancel_order = (
            self.fail
        )
        timer = SimpleNamespace(start=lambda: None, stop=lambda: None, add_job=lambda **kwargs: None)
        utils = SimpleNamespace(
            Scheduler=lambda: timer,
            KLineGenerator=lambda **kw: SimpleNamespace(
                push_history_data=lambda: None, tick_to_kline=lambda data: None
            ),
        )
        for change in [
            patch.object(f, "beijing_now", lambda: self.now),
            patch.dict(sys.modules, {"pythongo.utils": utils}),
        ]:
            change.start()
            self.addCleanup(change.stop)
        self.strategy.on_start()
        self.monitor = self.strategy.monitor

    def restart_with_history(self, query, days=25):
        self.strategy.on_stop()
        self.messages.clear()
        center = SimpleNamespace(get_kline_data_by_day=query)
        modules = {
            "pythongo.core": SimpleNamespace(MarketCenter=lambda: center),
            "pythongo.classdef": SimpleNamespace(KLineData=lambda row: SimpleNamespace(**row)),
        }
        with patch.dict(sys.modules, modules), patch.dict(f.CONFIG, monitor_history_days=days):
            self.strategy.on_start()
        return self.strategy.monitor.observations[CODE]

    @staticmethod
    def minute_row(stamp):
        return {
            "datetime": stamp,
            "open": 1000,
            "high": 1001,
            "low": 999,
            "close": 1000,
            "volume": 100,
            "open_interest": 10000,
        }

    def test_history_pages_reverse_order_overlap_and_partial_batch(self):
        calls = []
        pages = [range(21), range(20, 41), range(40, 60)]

        def query(**kwargs):
            calls.append((kwargs["day_count"], kwargs["origin"]))
            return [self.minute_row(T - i * M) for i in pages[len(calls) - 1]]

        item = self.restart_with_history(query, days=12)
        utc = datetime.fromisoformat("2026-07-01T02:00:00+00:00")
        before = int(utc.timestamp() * 1000) - 1
        self.assertEqual(calls, [(-5, None), (-5, before - 1200000), (-2, before - 2400000)])
        self.assertEqual(item.series.index, 60)
        self.assertEqual(item.series.history[-1].time, T)
        self.assertIsNone(item.series.hour)
        self.assertFalse(item.received)

    def test_history_complete_hours_across_five_batches(self):
        # 合成 25 个工作日，每天只提供 3 个完整日盘小时。
        sessions = [T - timedelta(days=i) for i in range(1, 40)]
        sessions = [t for t in sessions if t.weekday() < 5][:25]
        pages = []
        for start in range(0, 25, 5):
            pages.append(
                [
                    self.minute_row(day + i * M)
                    for day in sessions[start : start + 5]
                    for i in [*range(-59, 16), *range(31, 91), *range(211, 256)]
                ]
            )
        query = Mock(side_effect=pages)
        item = self.restart_with_history(query)
        self.assertEqual([call.kwargs["day_count"] for call in query.call_args_list], [-5] * 5)
        self.assertEqual(len(item.series.history), 75)
        self.assertEqual(item.series.hour.time, sessions[0] + 255 * M)
        self.assertFalse(item.received)

    def test_history_http_error_keeps_partial_data_and_second_contract(self):
        calls = []
        self.strategy.params_map.exchange = "DCE;DCE"
        self.strategy.params_map.instrument_id = CODE + ";m2705"

        def query(instrument_id, day_count, **kwargs):
            calls.append((instrument_id, day_count))
            if len(calls) == 1:
                return [self.minute_row(T)]
            raise Exception("查询的天数太多，超过的允许的最大天数[5]")  # noqa: TRY002 - 复现平台异常

        item = self.restart_with_history(query)
        self.assertEqual(calls, [(CODE, -5), (CODE, -5), ("m2705", -5)])
        self.assertEqual(item.series.index, 1)
        self.assertIn("预热提示", " ".join(self.messages))
        self.assertIn("V1只读", " ".join(self.messages))
        self.assertFalse(self.strategy.trading)

    def test_history_stops_at_repeated_page_or_empty_or_disabled(self):
        for days, rows, expected in [(25, [self.minute_row(T)], 2), (25, [], 1), (0, [], 0)]:
            query = Mock(return_value=rows)
            self.restart_with_history(query, days)
            self.assertEqual(query.call_count, expected)

    def test_client_never_trades_or_adopts_positions(self):
        self.assertFalse(self.strategy.trading)
        self.assertIn("V1管理0笔", " ".join(self.messages))
        self.assertNotIn("12345678", " ".join(self.messages))
        self.assertIn("多3手 投保1 可平2手", " ".join(self.messages))
        self.assertIn("空1手 投保1 可平1手", " ".join(self.messages))
        self.strategy.on_tick(tick(T, price=1020))
        self.strategy.on_trade(SimpleNamespace())
        self.assertIn("浮盈比例+2.00%", " ".join(self.messages))
        self.assertFalse(self.strategy.portfolio.book.positions)
        self.assertFalse(self.strategy.portfolio.book.pending)
        self.strategy.on_stop()
        self.assertTrue(self.monitor.stopped)
        self.strategy.on_start()
        self.assertIsNot(self.strategy.monitor, self.monitor)

    def test_gap_alert_throttle_and_change(self):
        self.messages.clear()
        self.now += M
        self.monitor.sample()
        self.assertFalse(self.messages)
        self.long.position = 4
        self.now += M
        self.monitor.sample()
        self.assertIn("多4手", " ".join(self.messages))
        self.messages.clear()
        self.now += 5 * M
        self.monitor.sample()
        self.assertIn("1m有效 0/5", " ".join(self.messages))
        self.strategy.on_stop()
        self.messages.clear()
        self.now += 5 * M
        self.monitor.sample()
        self.assertFalse(self.messages)

    def test_failed_account_query_not_empty_and_retry(self):
        self.messages.clear()
        self.strategy.get_account_fund_data = lambda investor: None
        self.now += M
        self.monitor.sample()
        self.assertIn("未核实", " ".join(self.messages))
        self.assertNotIn("账户返回0笔", " ".join(self.messages))
        self.strategy.get_account_fund_data = lambda investor: self.funds
        self.now += M
        self.monitor.sample()
        self.assertIn("账户返回2笔", " ".join(self.messages))

    def test_fallback_does_not_repair_coverage(self):
        item = self.monitor.observations[CODE]
        for i in range(1, 6):
            stamp = T + i * M
            bar = SimpleNamespace(
                datetime=stamp,
                open=1000,
                high=1001,
                low=999,
                close=1000 + i,
                volume=100,
                open_interest=10000,
            )
            item.append(bar, stamp, history=True)
        self.assertFalse(item.received)
        self.assertEqual(item.display_price(T + 6 * M)[0], 1005)
        self.assertIn("5m", item.display_price(T + 6 * M)[1])
        item.latest_tick = (T + 6 * M, 1011)
        self.assertEqual(item.display_price(T + 6 * M)[0], 1011)
        self.assertIsNone(item.display_price(T + 10 * M)[0])
        self.assertFalse(item.received)

    def test_invalid_parameters(self):
        self.strategy.on_stop()
        self.strategy.params_map.instrument_id = "cMain"
        with self.assertRaises(ValueError):
            self.strategy.on_start()
        with patch.dict(f.CONFIG, holdings_throttle_min=0), self.assertRaises(ValueError):
            f.V1().on_start()
