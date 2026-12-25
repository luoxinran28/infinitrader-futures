"""不连接账户和行情服务。用与 PythonGO v2 同名的字段驱动真实策略回调。"""

import asyncio
import contextlib
import importlib
import io
import json
import os
import runpy
import shutil
import sys
import tempfile
import unittest
import weakref
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


class EngineStub:
    def handle_tick_file(self):
        pass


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
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "strategies" / "futures" / "20261221_v1"))
reporting = importlib.import_module("reports_v1")
with patch.dict(sys.modules, {"pythongo": SimpleNamespace(), "pythongo.base": base}):
    f = importlib.import_module("strategies_v1")

T = datetime(2026, 7, 1, 10)
M = timedelta(minutes=1)
CODE = "m2609"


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
        self.portfolio.report = reporting.BacktestReport()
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


class CacheTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.remote = Mock()
        self.market = reporting.LocalFirstMarket(self.remote, folder.name)

    def cache(self, day, content="tick"):
        folder = self.market.root / "SHFE" / day[:4] / day[4:6]
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"cu2609_{day}.csv").write_text(content)

    def rows(self, start="2026-05-28", end="2026-05-31"):
        return list(self.market.get_tick_data("SHFE", "cu2609", start, end))

    def test_all_local_including_saturday(self):
        for day in ("20260528", "20260529", "20260530"):
            self.cache(day)
        self.assertEqual(len(self.rows()), 3)
        self.remote.get_tick_data.assert_not_called()

    def test_only_gaps_and_order(self):
        for day in ("20260528", "20260530", "20260601"):
            self.cache(day)
        self.remote.get_tick_data.side_effect = [
            [{"date": "2026-05-29", "url": "test"}],
            [],
            [{"date": "2026-06-02", "url": "test"}],
        ]
        rows = self.rows(end="2026-06-03")
        self.assertEqual(
            [r["date"] for r in rows],
            ["2026-05-28", "2026-05-29", "2026-05-30", "2026-06-01", "2026-06-02"],
        )
        self.assertEqual(
            [
                (c.kwargs["start_date"], c.kwargs["end_date"])
                for c in self.remote.get_tick_data.call_args_list
            ],
            [("2026-05-29", "2026-05-30"), ("2026-05-31", "2026-06-01"), ("2026-06-02", "2026-06-03")],
        )

    def test_expired_request_retries_only_current_gap(self):
        self.cache("20260529")
        query = self.remote.get_tick_data
        query.side_effect = [
            [],
            Exception('{"code":"REQUEST_EXPIRED"}'),
            [{"date": "2026-05-30", "url": "test"}],
        ]
        self.assertEqual([row["date"] for row in self.rows()], ["2026-05-29", "2026-05-30"])
        self.assertEqual(query.call_args_list[1], query.call_args_list[2])

    def test_request_errors_stop(self):
        for code, calls in (("REQUEST_EXPIRED", 2), ("NO_AVAILABLE_ORDER", 1)):
            query = self.remote.get_tick_data
            query.reset_mock()
            query.side_effect = Exception(json.dumps({"code": code}))
            with self.assertRaisesRegex(Exception, code):
                self.rows()
            self.assertEqual(query.call_count, calls)

    def test_empty_cache_stops_before_request(self):
        self.cache("20260530", "")
        with self.assertRaisesRegex(ValueError, "cu2609_20260530"):
            self.rows()
        self.remote.get_tick_data.assert_not_called()

    def test_denied_stops_and_restores_engine(self):
        class Engine(EngineStub):
            def __init__(inner):
                inner.market_center = self.remote
                inner.config = SimpleNamespace(cache_dir=self.market.root.parent)

        engine = SimpleNamespace(Engine=Engine, BacktestingFrame=object)
        self.remote.get_tick_data.return_value = [{"date": "2026-05-28", "hint": "NO_AVAILABLE_ORDER"}]
        with self.assertRaisesRegex(RuntimeError, "NO_AVAILABLE_ORDER"), reporting.local_first(engine):
            self.market = engine.Engine().market_center
            self.rows()
        self.assertIs(engine.Engine, Engine)

    def test_daily_replay_releases_ticks_and_keeps_trading_day(self):
        class Engine(EngineStub):
            def __init__(inner):
                inner.market_center = self.remote
                inner.config = SimpleNamespace(cache_dir=self.market.root.parent)
                inner.play_ticks, inner.current_ticks = {}, {}
                inner.tick_start_date, inner.tick_end_date = "2026-05-29", "2026-05-31"

            def set_instrument_data(self, exchange, instrument_id):
                pass

        class Tick:
            def __init__(self, code, day, hour):
                self.instrument_id = code
                self.datetime = datetime.fromisoformat(day).replace(hour=hour)
                self.trading_day = "20260529" if hour == 9 else "20260601"

            def copy(self):
                return (self.datetime.hour, self.instrument_id)

        codes = ("cu2609", "au2612")
        for day in ("20260529", "20260530"):
            for code in codes:
                path = self.market.tick_path("SHFE", code, datetime.strptime(day, "%Y%m%d"))
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("test")
        events, refs = [], []

        def load(exchange, path, natural_day):
            code = Path(path).name.split("_")[0]
            if natural_day == "2026-05-30":
                self.assertTrue(all(ref() is None for ref in refs))
                return [Tick(code, natural_day, 1)]
            early = Tick(code, natural_day, 9)
            refs.append(weakref.ref(early))
            return [Tick(code, natural_day, 21), early]

        sdk = SimpleNamespace(
            Engine=Engine, BacktestingFrame=object, load_ticks=Mock(side_effect=load), Scheduler=Mock()
        )
        with reporting.local_first(sdk):
            frame = sdk.BacktestingFrame()
            frame.engine = sdk.Engine()
            frame.strategy = SimpleNamespace(on_tick=events.append)
            frame.record_daily_result = events.append
            frame.finish = Mock()
            frame.backtesting_result = SimpleNamespace(trading_days=[])
            for code in codes:
                frame.engine.handle_tick_file("SHFE", code)
            sdk.load_ticks.assert_not_called()
            asyncio.run(frame.tick())
            frame.finish.assert_called_once()
            self.assertEqual(frame.backtesting_result.trading_days, ["20260529", "20260601"])
            self.assertEqual(
                events,
                [
                    (9, codes[0]),
                    (9, codes[1]),
                    "20260529",
                    (21, codes[0]),
                    (21, codes[1]),
                    (1, codes[0]),
                    (1, codes[1]),
                    "20260601",
                ],
            )
            self.remote.get_tick_data.assert_not_called()
        self.assertIs(sdk.BacktestingFrame, object)


class StrategyTests(unittest.TestCase):
    def setUp(self):
        self.enter_output()
        self.f = f
        self.config = patch.dict(f.CONFIG)
        self.config.start()
        self.addCleanup(self.config.stop)
        self.reset_simulation(capital=1_000_000)

    def reset_simulation(self, capital=None):
        if capital is not None:
            f.CONFIG["capital"] = capital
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
        self.reset_simulation(100_000)  # 保留小账户的预算边界。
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
        b.equity = 985000
        b.update_risk()
        self.assertEqual(b.factor, 0)
        b.equity = 999990
        b.update_risk()
        self.assertEqual(b.factor, 0)
        b.base = b.equity = 950000
        b.paused = False
        b.update_risk()
        self.assertEqual(b.factor, 0.5)
        b.equity = 919990
        b.update_risk()
        b.equity, b.paused = 1_000_000, False
        b.update_risk()
        self.assertEqual(b.factor, 0)

    def test_signed_score_boundaries(self):
        self.assertEqual(f._score_direction(0), 0)
        for d in (1, -1):
            for value, expected in ((74.99, 0), (75, 0), (75.01, d), (100, d)):
                self.assertEqual(f._score_direction(d * value), expected)
            # 横盘后第一根跳动，慢斜率未达标，其他分项仍可产生方向。
            rows = [f.Bar(T + i * 60 * M, 100, 101, 99, 100, 100, i + 1) for i in range(59)]
            self.assertIsNone(f.trend(rows))
            self.assertIsNone(f.trend(rows + [rows[-1]._replace(oi=0)]))
            px = 100 + 3 * d
            rows.append(f.Bar(T + 59 * 60 * M, px, px + 1, px - 1, px, 50, 60))
            hour = f.trend(rows)
            self.assertLess(abs(hour.s10), f.CONFIG["slope"])
            self.assertEqual(hour.scores, {d: 60, -d: 0})
            self.assertEqual(hour.direction_score, d * 80)
            self.assertEqual(hour.kinds, {d: "B"})
            with patch.dict(f.CONFIG, min_score=80):
                self.assertFalse(f.trend(rows).kinds)
            # 放量只改变单侧排序分。持仓量不增长时方向净分从 60 降至 50。
            rows[-1] = rows[-1]._replace(volume=150)
            self.assertEqual(f.trend(rows).scores, {d: 75, -d: 15})
            self.assertEqual(f.trend(rows).direction_score, hour.direction_score)
            rows[-1] = rows[-1]._replace(oi=59)
            self.assertAlmostEqual(f.trend(rows).direction_score, d * 50 * 100 / 75)
            self.assertFalse(f.trend(rows).kinds)

    def test_score_without_hour_alignment_still_needs_minute_breakout(self):
        for d in (1, -1):
            rows = []
            for i, step in enumerate([0] * 50 + [2] * 3 + [0] * 6 + [6]):
                px = 100 + d * step
                rows.append(f.Bar(T - (60 - i) * 60 * M, px, px + 1, px - 1, px, 100, i + 1))
            hour = f.trend(rows)
            self.assertEqual(sum(b.close for b in rows[-5:]) / 5, hour.slow)
            self.assertEqual(hour.kinds, {d: "B"})
            series = f.Series("2300")
            series.hour, series.valid = hour, True
            start = T.replace(hour=9)
            for i in range(1, 22):
                series.append(f.Bar(start + i * M, 100, 101, 99, 100, 100, 60))
            self.assertIsNone(series.signal(CODE))
            px = 100 + 2 * d
            series.append(f.Bar(start + 22 * M, px, px, px, px, 100, 60))
            signal = series.signal(CODE)
            self.assertEqual((signal.direction, signal.kind, signal.score), (d, "B", 75))

    def test_hour_mirror_and_dedup(self):
        f = self.f
        for d in (1, -1):

            def bar(i, price):
                return f.Bar(T + i * M, price, price + 1, price - 1, price, 100, i + 2)

            rows = [bar(i, 100 + d * i) for i in range(60)]
            h = f.trend(rows)
            self.assertEqual(h.scores[d], 75)
            self.assertAlmostEqual(h.direction_score, d * 65 * 100 / 75)
            self.assertEqual(h.kinds, {d: "B"})
            self.assertAlmostEqual(h.adx, 100)
            flat = f.trend([bar(i, 100) for i in range(60)])
            self.assertFalse(flat.kinds)
            self.assertEqual(flat.direction_score, 0)
            x = f.Series("2300")
            for i in range(15):
                x.append(bar(i + 1, 100))
            for i in range(20):
                x.append(bar(i + 31, 100))
            x.hour, x.valid = h, True
            x.append(bar(51, 100 + 2 * d))
            signal = x.signal(CODE)
            self.assertEqual((signal.direction, signal.score), (d, 75))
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
        x.hour = f.Trend(T, 100, 99, 4, 0.2, 0.2, 30, 1, {1: 90, -1: 15}, {1: "B"}, {}, 100)
        for j in range(50, 58):
            px = 51 + j
            x.append(f.Bar(T + j * M, px, px, px, px, 10, 10))
            self.assertEqual(bool(x.signal(CODE)), j == 50)
        x.append(f.Bar(T + 59 * M, 110, 110, 110, 110, 10, 10))
        self.assertFalse(x.valid)
        self.assertIsNone(x.signal(CODE))

    def test_margin_hike_keeps_exit_active(self):
        self.reset_simulation(100_000)  # 保留小账户的预算边界。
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
                    if len(events) == 2:
                        self.assertEqual(h.direction_score, 100 * d)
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
            "pythongo.backtesting.engine": SimpleNamespace(
                Engine=EngineStub, BacktestingFrame=object, run=lambda **kw: calls.update(kw)
            ),
            "pythongo.backtesting.models": SimpleNamespace(Config=SimpleNamespace),
        }
        with (
            patch.dict(sys.modules, modules),
            patch.dict(os.environ, QUANTFAIR_ACCESS_KEY="test", QUANTFAIR_ACCESS_SECRET="example"),
        ):
            reporting.run_backtest(f)
        self.assertTrue(calls["strategy_cls"].backtest_enabled)
        self.assertEqual(calls["initial_capital"], 1_000_000)
        self.assertEqual((calls["start_date"], calls["end_date"]), (reporting.REPLAY_FROM, f.END))
        params = calls["strategy_params"]
        self.assertEqual(params.exchange.split(";"), ["SHFE"] * 15 + ["DCE"] * 9)
        self.assertEqual(params.instrument_id.split(";"), list(f.contracts()))

    def test_six_products_and_million_budget(self):
        self.assertEqual(self.b.equity, 1_000_000)
        expected = {
            "au": (1000, 0.02),
            "ru": (10, 5),
            "cu": (5, 10),
            "i": (100, 0.5),
            "m": (10, 1),
            "jd": (10, 1),
        }
        self.assertEqual(set(f.PRODUCTS), set(expected))
        self.assertEqual(set(reporting.PRODUCT_NAMES), set(expected))
        for p, (mult, step) in expected.items():
            spec = f.contract_spec(p + f.PRODUCTS[p].months[0], "20260701", 1, 200000)
            self.assertEqual((spec.mult, spec.tick), (mult, step))
            for direction in (1, -1):
                b = f.Book()
                order = b.request(spec, direction, 1, 1000, "B", 0, step * 2, T)
                b.fill(order, 1, 1000, 2, T)
                exit_order = b.request(spec, direction, 1, 1000, "TS", None, 0, T)
                b.fill(exit_order, 1, 1000 + direction * step, 2, T)
                self.assertAlmostEqual(b.cash, 1_000_000 + mult * step - 4)
        for direction in (1, -1):
            spec = f.contract_spec("au2612", "20260701", 1, 2000)
            self.assertEqual(f.order_size(spec, direction, 700, 1, self.b.budget(spec)), (0, "保证金"))

    def test_midnight_client_hours_and_night_ends(self):
        start = T.replace(hour=21)
        for p, length in {"au": 330, "cu": 240, "ru": 120, "i": 120, "m": 120, "jd": 0}.items():
            series = f.Series(f.PRODUCTS[p].night_end)
            for i in range(1, 332):
                series.append(f.Bar(start + i * M, 100, 101, 99, 100, 10, 1000))
            self.assertEqual(len(series.history), length // 60, p)
            self.assertIsNone(f._slot(start + (length + 1) * M, series.night))
            if length:
                self.assertEqual(f.session_start(start + length * M, series.night), start)
            if length >= 180:
                self.assertEqual(series.history[2].time, start + 180 * M)
        self.assertTrue(f._slot(start + 301 * M, "0230")[2])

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

    def test_volume_leader_per_product_and_ties(self):
        stamp = T.replace(hour=14, minute=55)
        high = f.Snapshot(10000, 100000, 20001, stamp)
        low = f.Snapshot(50000, 900000, 20000, stamp)
        candidates = {CODE: low, "m2701": high, "jd2609": low}
        for group in (candidates, dict(reversed(candidates.items()))):
            self.assertEqual(f.previous_leaders(group, "20260702"), {"m": "m2701", "jd": "jd2609"})
        high.volume = low.volume
        self.assertEqual(f.previous_leaders(candidates, "20260702")["m"], CODE)
        high.volume += 1
        high.stamp -= M
        self.assertEqual(f.previous_leaders(candidates, "20260702")["m"], CODE)

    def test_previous_day_only_and_no_spliced_months(self):
        yesterday = T.replace(hour=14, minute=59) - timedelta(days=1)
        self.sim.on_tick(tick(yesterday, price=1010))
        self.sim.on_tick(tick(yesterday, price=1000, code="m2701"))
        self.sim.on_tick(tick(T, price=1500, code="m2701", oi=500000, volume=999999))
        self.assertEqual(self.portfolio.main, {"m": CODE})
        self.assertEqual(self.portfolio.markets[CODE].series.minutes[-1].close, 1010)
        self.assertEqual(self.portfolio.markets["m2701"].series.minutes[-1].close, 1000)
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
            hour = f.Trend(T, 1000, 1000, 4, -direction, direction, 20, 0, {}, {}, {}, 0)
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
            self.assertEqual(book.cooldown["m"], T)
            book.attribution.mark(book, "20260701")
            self.assertAlmostEqual(
                sum(row.net for row in book.attribution.rows.values()), book.cash - 1_000_000
            )
            sim.finish()
            data = sim.portfolio.report.data()
            (trade,) = data["trades"]
            self.assertEqual([e["left"] for e in trade["fills"]], [3, 5, 6, 5, 0])
            opening, closing = ("买入", "卖出") if direction > 0 else ("卖出", "买入")
            self.assertEqual([e["order_side"] for e in trade["fills"]], [opening] * 3 + [closing] * 2)
            self.assertAlmostEqual(trade["net"], book.equity - 1_000_000)
            self.assertAlmostEqual(trade["fees"], book.fees)
            self.assertEqual(trade["side"], f.side(direction))
            self.assertAlmostEqual(data["days"][0]["net"]["m" + f.side(direction)], trade["net"])
            single = self.position(direction)
            single.review(hour, bars)
            self.assertIsNone(single.target)
            self.assertTrue(single.frozen)
            single.review(hour._replace(s10=-direction, close=1000 - direction), bars)
            self.assertEqual(single.reason, "REV")

    def test_neutral_cancels_entry_but_late_partial_fill_keeps_its_score(self):
        for d in (1, -1):
            self.reset_simulation()
            self.sim.on_tick(tick())
            self.portfolio.main = {"m": CODE}
            series = self.portfolio.markets[CODE].series
            series.valid = True
            series.hour = f.Trend(T, 1000, 1000, 4, d, d, 20, 0, {d: 80, -d: 20}, {d: "B"}, {}, 80 * d)
            order = self.b.request(self.s, d, 2, 1000, "B", 0, 4, T)
            order.score = series.hour.scores[d]
            self.sim.submit(order)
            self.sim.manage(CODE, True)
            self.assertFalse(self.sim.cancels)
            series.hour = series.hour._replace(kinds={}, scores={1: 20, -1: 20}, direction_score=0)
            self.sim.manage(CODE, True)
            self.assertEqual(self.sim.cancels, [1])
            self.sim.on_cancel(SimpleNamespace(order_id=1, instrument_id=CODE, cancel_volume=1))
            self.assertIn(order.ref, self.b.pending)
            self.sim.fill(1, 1, 1000)
            self.assertFalse(self.b.pending)
            # 空仓撤单后才收到成交，按既有异常退出规则清理，仍记录原信号分。
            position = self.b.positions[CODE]
            self.assertEqual((position.reason, position.target), ("EX", 0))
            self.assertEqual(self.b.executions[-1]["score"], 80)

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
        self.sim.finish()
        report = self.portfolio.report.data()
        self.assertEqual(len(report["trades"][0]["fills"]), 2)
        self.assertEqual(report["days"][0]["holdings"][0]["qty"], 2)
        self.assertEqual(report["days"][0]["net"]["m多"], -4)
        self.assertIn("期末仍有持仓", "".join(report["warnings"]))

    def test_report_roll_uses_same_contract_and_ignores_missing_close(self):
        end = T.replace(hour=15)
        for i, (old, new) in enumerate([(1000, 1600), (1010, 1500), (1030, 1470)]):
            stamp = end + timedelta(days=i)
            self.sim.on_tick(tick(stamp, old, CODE, oi=30000 if i == 0 else 10000))
            self.sim.on_tick(tick(stamp, new, "m2701", oi=20000))
        self.sim.on_tick(tick(T + timedelta(days=5), 1400, "m2701"))
        self.sim.finish()
        days = self.portfolio.report.days
        self.assertEqual(days[0]["market"], {})
        self.assertAlmostEqual(days[1]["market"]["m"], 0.01)
        self.assertEqual(days[2]["leaders"]["m"], "m2701")
        self.assertAlmostEqual(days[2]["market"]["m"], -0.02)
        self.assertEqual(days[3]["market"], {})

    def test_report_turns_neutral_and_reselection(self):
        report = self.portfolio.report
        self.sim.on_tick(tick())
        self.portfolio.main = {"m": CODE}
        report.begin_day(self.portfolio)
        for i, d in enumerate((1, 1, 0, 1, -1, 0, 0, -1)):
            stamp = T + i * 60 * M
            hour = SimpleNamespace(
                time=stamp,
                kinds={d: "B"} if d else {},
                scores={1: 45 + 30 * d, -1: 45 - 30 * d},
                direction_score=80 * d,
            )
            bar = SimpleNamespace(time=stamp, close=1000 + i)
            report.record_hour("20260701", CODE, bar, hour)
            report.record_hour("20260701", "m2701", bar, hour)
        self.assertEqual(
            [(e["prior"], e["side"], e["price"]) for e in report.turns],
            [
                (None, "多", 1000),
                ("多", "观望", 1002),
                ("观望", "多", 1003),
                ("多", "空", 1004),
                ("空", "观望", 1005),
                ("观望", "空", 1007),
            ],
        )
        self.assertEqual(report.turns[-1]["long"], 15)
        self.assertEqual(report.turns[-1]["direction_score"], -80)
        self.assertEqual([h[5] for h in report.hours if h[2] == CODE], [80, 80, 0, 80, -80, 0, 0, -80])
        self.assertEqual(
            [h[6:] for h in report.hours if h[2] == CODE],
            [[75, 15], [75, 15], [45, 45], [75, 15], [15, 75], [45, 45], [45, 45], [15, 75]],
        )
        self.assertTrue(all(len(h) == 4 for h in report.hours if h[2] != CODE))
        self.assertFalse(report.fills)
        self.portfolio.main.clear()
        report.begin_day(self.portfolio)
        self.portfolio.main = {"m": CODE}
        report.begin_day(self.portfolio)
        report.record_hour("20260702", CODE, bar, None)
        self.assertEqual(len(report.hours[-1]), 4)
        self.assertEqual(len(report.turns), 6)
        hour.kinds = {}
        hour.direction_score = 0
        report.record_hour("20260702", CODE, bar, hour)
        self.assertIsNone(report.turns[-1]["prior"])
        self.assertEqual(report.turns[-1]["side"], "观望")
        self.assertEqual(report.hours[-1][4:], ["观望", 0, 15, 75])

    def test_shared_windows_layout_without_report_in_client(self):
        src = Path(f.__file__).parent
        modules = {
            "pythongo": SimpleNamespace(),
            "pythongo.base": base,
            "reports_v1": None,
            "pythongo.backtesting.engine": SimpleNamespace(
                Engine=EngineStub, BacktestingFrame=object, run=Mock()
            ),
            "pythongo.backtesting.models": SimpleNamespace(Config=SimpleNamespace),
        }
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(sys.modules, modules),
            patch.object(sys, "path", [folder, *sys.path]),
            patch.dict(
                os.environ,
                QUANTFAIR_ACCESS_KEY="fake",
                QUANTFAIR_ACCESS_SECRET="fake",
                V1_OPEN_REPORT="0",
            ),
        ):
            root = Path(folder)
            (root / "self_strategy").mkdir()
            shutil.copy(src / "configs_v1.py", root)
            shutil.copy(f.__file__, root / "self_strategy/V1.py")
            sys.modules.pop("configs_v1")
            client = importlib.import_module("self_strategy.V1")
            self.assertIsNone(client.V1().portfolio.report)
            self.assertFalse(client.V1().backtest_enabled)
            self.assertEqual(Path(sys.modules["configs_v1"].__file__).parent, root)
            shutil.copy(src / "reports_v1.py", root)
            runpy.run_path(str(root / "reports_v1.py"), run_name="__main__")
            engine = modules["pythongo.backtesting.engine"].run
            lab = engine.call_args.kwargs["strategy_cls"]
            self.assertIsInstance(lab, client.V1)
            self.assertTrue(lab.backtest_enabled)
            self.assertIsNotNone(lab.portfolio.report)
            self.assertFalse((root / "backtest_reports").exists())

    def test_report_trading_day_floating_and_end_boundary(self):
        for direction in (1, -1):
            sim = Simulation()
            stamp = T.replace(hour=21)
            sim.on_tick(tick(stamp, day="20260702"))
            order = sim.portfolio.book.request(self.s, direction, 1, 1000, "P", 0, 4, stamp)
            sim.submit(order)
            sim.fill(1, 1, 1000)
            sim.on_tick(tick(stamp + M, 1000 + direction * 5, day="20260702"))
            sim.on_tick(tick(datetime.fromisoformat(f.END).replace(hour=10), 950))
            sim.finish()
            sim.finish()
            data = sim.portfolio.report.data()
            (row,) = data["days"]
            self.assertEqual(row["day"], "20260702")
            self.assertEqual(row["net"], {"m" + f.side(direction): 48})
            self.assertEqual(row["equity"], 1000048)
            self.assertEqual(row["holdings"][0]["floating"], 50)
            self.assertEqual(data["trades"][0]["fills"][0]["day"], row["day"])
            self.assertAlmostEqual(data["maxDD"], 2 / 1_000_000)

    def test_report_main_writes_once_no_credentials_or_warmup(self):
        def replay(strategy_cls, **kwargs):
            strategy_cls.on_start()
            strategy_cls.on_tick(tick(datetime(2026, 5, 19, 10)))
            strategy_cls.on_tick(tick())
            strategy_cls.on_stop()

        modules = {
            "pythongo.backtesting.engine": SimpleNamespace(
                Engine=EngineStub, BacktestingFrame=object, run=replay
            ),
            "pythongo.backtesting.models": SimpleNamespace(Config=SimpleNamespace),
        }
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(reporting, "__file__", str(Path(folder) / "V1.py")),
            patch.dict(sys.modules, modules),
            patch.dict(
                os.environ,
                QUANTFAIR_ACCESS_KEY="fake_key",
                QUANTFAIR_ACCESS_SECRET="fake_secret",
                V1_OPEN_REPORT="1",
            ),
            patch.dict(f.CONFIG, max_adds=1),
            patch("webbrowser.open") as browser,
        ):
            parameters = f.CONFIG.copy()
            reporting.run_backtest(f)
            self.assertEqual(f.CONFIG, parameters)
            (report,) = (Path(folder) / "backtest_reports").glob("V1_[0-9]*.html")
            browser.assert_called_once_with(report.resolve().as_uri())
            html = report.read_text(encoding="utf-8")
            self.assertNotIn("fake_key", html)
            self.assertNotIn("fake_secret", html)
            data = json.loads(html.split('id="report-data">')[1].split("</script>")[0])
            self.assertEqual([d["day"] for d in data["days"]], ["20260701"])
            self.assertIsNone(data["sharpe"])
            self.assertIn("没有成交", "".join(data["warnings"]))
            self.assertEqual(data["settings"]["max_adds"], 1)
            self.assertEqual(data["settings"]["min_score"], 75)
            self.assertNotIn(
                "</script><script>bad", reporting.report_html({"data": "</script><script>bad"})
            )
            browser.reset_mock()
            os.environ["V1_OPEN_REPORT"] = "0"
            reporting.run_backtest(f)
            browser.assert_not_called()
            self.assertEqual(len(list(report.parent.glob("*.html"))), 2)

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
        self.reset_simulation(100_000)  # 保留小账户的预算边界。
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
            self.assertTrue(sim.portfolio.report.hours)
            self.assertEqual(sim.portfolio.report.turns[-1]["side"], f.side(direction))

    def test_ranking_reserves_funds_before_next_quotes(self):
        self.reset_simulation(100_000)  # 保留小账户的预算边界。
        f.CONFIG["portfolio_margin"] = 0.016
        for code in (CODE, "jd2609"):
            self.sim.on_tick(tick(T.replace(hour=9, minute=20, second=59), price=1002, code=code))
            market = self.portfolio.markets[code]
            self.portfolio.main[code[:-4]] = code
            series = market.series
            for j in range(20):
                series.append(
                    f.Bar(T.replace(hour=9) + (j + 1) * M, 1000, 1000, 1000, 1000, 100, 10000),
                    "20260701",
                )
            score = 90 if code == "jd2609" else 70
            series.hour = f.Trend(
                T - 60 * M,
                1000,
                999,
                2,
                1,
                1,
                30,
                1,
                {1: score, -1: score - 65},
                {1: "B"},
                {},
                65 * 100 / 75,
            )
            series.valid = True
        self.sim.on_tick(tick(T.replace(hour=9, minute=21), price=1002))
        self.assertFalse(self.sim.orders)
        (order,) = self.b.pending.values()
        self.assertEqual(order.spec.code, "jd2609")
        self.assertEqual(self.b.stats["保证金"], 1)
        self.sim.on_tick(tick(T.replace(hour=9, minute=21), price=1002, code="jd2609"))
        self.assertEqual(self.sim.orders[0][1]["volume"], 1)

    def test_disabled_pyramiding_overpriced_entry_and_rejection(self):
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
        day = datetime.fromisoformat(reporting.REPLAY_FROM)
        leaders = set()
        while day < datetime.fromisoformat(f.END):
            if day.weekday() < 5:
                month = "2609" if day.month < 7 else "2701" if day.month < 11 else "2705"
                code = "m" + month
                for minute in range(60):
                    price = 1000 + day.day + minute // 10
                    stamp = day.replace(hour=9, minute=minute, second=59)
                    self.sim.on_tick(tick(stamp, price, code, volume=minute * 100 + 100))
                self.sim.on_tick(tick(day.replace(hour=15), price, code, volume=20000))
                if "m" in self.portfolio.main:
                    leaders.add(self.portfolio.main["m"])
            day += timedelta(days=1)
        self.assertEqual(leaders, {CODE, "m2701", "m2705"})
        self.assertEqual(self.portfolio.day, "20261221")
        self.assertEqual(set(self.b.attribution.windows), {"样本内", "样本外"})
        self.assertGreater(len(self.portfolio.markets["m2701"].series.history), 60)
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

    def test_first_history_query_rejected_still_loads_cache_and_account(self):
        def generator(callback, **kwargs):
            cached = SimpleNamespace(**self.minute_row(T))
            return SimpleNamespace(push_history_data=lambda: callback(cached))

        request = Mock(side_effect=Exception("查询的天数太多，超过的允许的最大天数[5]"))
        with patch.object(sys.modules["pythongo.utils"], "KLineGenerator", generator):
            item = self.restart_with_history(request)
        request.assert_called_once_with(
            exchange="DCE", instrument_id=CODE, day_count=-5, origin=None, style="M1", simply=False
        )
        self.assertEqual(item.series.minutes[-1].time, T)
        self.assertFalse(item.received)
        self.assertIn("[V1预热] 每合约回溯25个交易日，每批最多5天", self.messages)
        self.assertIn("最大天数[5]", " ".join(self.messages))
        self.assertIn("账户信息", " ".join(self.messages))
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

    def test_client_volume_leader_fixed_for_minute_and_reset_at_night(self):
        self.strategy.params_map.exchange = "DCE;DCE"
        self.strategy.params_map.instrument_id = CODE + ";m2701"
        self.restart_with_history(None, days=0)
        monitor = self.strategy.monitor
        monitor.on_tick(tick(T - M, volume=10000, oi=90000))
        monitor.on_tick(tick(T - M, code="m2701", volume=11000))
        monitor.on_bar("m2701", SimpleNamespace(**self.minute_row(T)))
        monitor.on_tick(tick(T, volume=12000))
        monitor.on_bar(CODE, SimpleNamespace(**self.minute_row(T)))
        self.now += M
        for code in ("m2701", CODE):
            monitor.on_bar(code, SimpleNamespace(**self.minute_row(self.now)))
        self.now = T.replace(hour=21, minute=1)
        monitor.on_tick(tick(self.now - M, code="m2701", day="20260702", volume=10))
        monitor.on_tick(tick(T, volume=99999))
        monitor.on_bar("m2701", SimpleNamespace(**self.minute_row(self.now)))
        notes = [line.split()[2] for line in self.messages if line.startswith("[观察池]")]
        self.assertEqual(notes, ["m2701", CODE, "m2701"])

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

    def test_six_product_monitor_and_removed_product(self):
        self.strategy.on_stop()
        params = self.strategy.params_map
        params.exchange = "SHFE;SHFE;SHFE;DCE;DCE;DCE"
        params.instrument_id = "au2704;ru2705;cu2702;i2705;m2705;jd2705"
        with patch.dict(f.CONFIG, monitor_history_days=0):
            self.strategy.on_start()
        self.assertEqual(list(self.strategy.monitor.observations), params.instrument_id.split(";"))
        self.assertFalse(self.strategy.trading)
        self.strategy.on_stop()
        params.exchange, params.instrument_id = "DCE", "c2705"
        with self.assertRaises(ValueError):
            self.strategy.on_start()

    def test_invalid_parameters(self):
        self.strategy.on_stop()
        self.strategy.params_map.instrument_id = "mMain"
        with self.assertRaises(ValueError):
            self.strategy.on_start()
        with patch.dict(f.CONFIG, holdings_throttle_min=0), self.assertRaises(ValueError):
            f.V1().on_start()
        for limit in (-1, 101):
            with patch.dict(f.CONFIG, min_score=limit), self.assertRaises(ValueError):
                f.V1().on_start()
