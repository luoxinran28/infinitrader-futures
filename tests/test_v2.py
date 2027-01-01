"""不连接账户和行情服务。用与 PythonGO v2 同名的字段驱动真实策略回调。"""

import asyncio
import contextlib
import importlib
import io
import json
import os
import runpy
import shutil
import subprocess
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
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "strategies" / "20261229_v2"))
fetch = importlib.import_module("fetch_data_v2")
config = importlib.import_module("configs_v2")
# 全品种回归独立于本次分组，部署测试和默认离线入口仍读取当前配置。
with patch.object(config, "PRODUCTS", config.ALL_PRODUCTS):
    reporting = importlib.import_module("reports_v2")
    with patch.dict(sys.modules, {"pythongo": SimpleNamespace(), "pythongo.base": base}):
        f = importlib.import_module("strategies_v2")

T = datetime(2026, 7, 1, 10)
M = timedelta(minutes=1)
CODE = "p2609"
FOUR_PRODUCTS = ("au", "ru", "jd", "p")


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


class Simulation(f.V2):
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


class AccountTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "accounts_v2.json"
        self.enterContext(patch.object(reporting, "__file__", str(root / "reports_v2.py")))
        self.prompt = self.enterContext(patch.object(reporting, "getpass"))
        self.enterContext(
            patch.dict(os.environ, QUANTFAIR_ACCESS_KEY="env-key", QUANTFAIR_ACCESS_SECRET="env-secret")
        )

    def test_local_accounts_in_order_and_no_identity_in_repr(self):
        rows = [
            {"ID": "本地备注", "AccessKey": " test-first ", "AccessSecret": " fake-first "},
            {"AccessKey": "", "AccessSecret": ""},
            {"AccessKey": "test-first", "AccessSecret": "duplicate"},
            {"AccessKey": "test-second", "AccessSecret": "fake-second"},
        ]
        self.path.write_text(json.dumps({"accounts": rows}, ensure_ascii=False), encoding="utf-8-sig")
        accounts = reporting.load_accounts()
        self.assertEqual(
            accounts,
            [
                fetch.DownloadAccount("test-first", "fake-first", "本地备注"),
                fetch.DownloadAccount("test-second", "fake-second"),
            ],
        )
        self.prompt.assert_not_called()
        self.assertNotIn("test-first", repr(accounts))
        self.assertNotIn("fake-first", repr(accounts))
        self.assertNotIn("本地备注", repr(accounts))

    def test_account_log_uses_id_suffix_or_one_based_index(self):
        ids = ["  主账号0012 ", "短号", "四个字符", "  ", None, 123456, 0]
        rows = [
            {"ID": value, "AccessKey": f"key-{i}", "AccessSecret": "secret"}
            for i, value in enumerate(ids)
        ]
        rows.append({"AccessKey": "no-id", "AccessSecret": "secret"})
        self.path.write_text(json.dumps({"accounts": rows}), encoding="utf-8")
        market = fetch.LocalFirstMarket(None, self.path.parent, reporting.load_accounts(), Mock())
        with contextlib.redirect_stdout(io.StringIO()) as output:
            labels = list(market.use_accounts())
        self.assertEqual(
            labels, ["0012", "短号", "四个字符", "Index: 4", "Index: 5", "3456", "0", "Index: 8"]
        )
        self.assertNotIn("主账号", output.getvalue())
        self.assertNotIn("secret", output.getvalue())

    def test_missing_file_and_example_keep_single_account_fallback(self):
        expected = [fetch.DownloadAccount("env-key", "env-secret")]
        self.assertEqual(reporting.load_accounts(), expected)
        shutil.copy(Path(fetch.__file__).with_name("accounts_v2.example.json"), self.path)
        self.assertEqual(reporting.load_accounts(), expected)
        self.prompt.assert_not_called()
        self.prompt.side_effect = [" interactive ", " fake "]
        with patch.dict(os.environ, QUANTFAIR_ACCESS_KEY="", QUANTFAIR_ACCESS_SECRET=""):
            self.assertEqual(reporting.load_accounts(), [fetch.DownloadAccount("interactive", "fake")])
        self.assertEqual(self.prompt.call_count, 2)

    def test_invalid_local_config_fails_without_echo_or_prompt(self):
        for invalid in (
            "bad-json-fake-secret",
            '{"accounts": "fake-secret"}',
            '{"accounts": ["fake-secret"]}',
            '{"accounts": [{"AccessKey": "fake-secret", "AccessSecret": ""}]}',
            '{"accounts": [{"AccessKey": 1, "AccessSecret": "fake-secret"}]}',
        ):
            self.path.write_text(invalid, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "accounts_v2.json") as caught:
                reporting.load_accounts()
            self.assertNotIn("fake-secret", str(caught.exception))
        self.prompt.assert_not_called()

    def test_optional_account_skips_blank_or_unavailable_hidden_input(self):
        with contextlib.redirect_stdout(io.StringIO()):
            cases = (["  "], ["new", ""], [EOFError()], [OSError()], [reporting.GetPassWarning()])
            for answers in cases:
                self.prompt.reset_mock()
                self.prompt.side_effect = answers
                self.assertIsNone(reporting.prompt_account())
                self.assertEqual(self.prompt.call_count, len(answers))


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.remote = Mock()
        self.market = fetch.LocalFirstMarket(self.remote, folder.name)

    def cache(self, day, content="tick", root=None, code="ru2609"):
        folder = (Path(root) / "ticks" if root else self.market.root) / "SHFE" / day[:4] / day[4:6]
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{code}_{day}.csv").write_text(content)

    def rows(self, start="2026-05-28", end="2026-05-31"):
        return list(self.market.get_tick_data("SHFE", "ru2609", start, end))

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

    def test_request_errors_warn_and_continue(self):
        for code, calls in (("REQUEST_EXPIRED", 2), ("NO_AVAILABLE_ORDER", 1)):
            query = self.remote.get_tick_data
            query.reset_mock()
            query.side_effect = Exception(json.dumps({"code": code}))
            self.assertEqual(self.rows(), [])
            self.assertIn(code, self.market.warnings[-1])
            self.assertEqual(query.call_count, calls)

    def test_expired_during_iteration_does_not_repeat_returned_dates(self):
        def expired():
            yield {"date": "2026-05-28", "url": "old"}
            raise RuntimeError("REQUEST_EXPIRED")

        rows = [{"date": f"2026-05-{day}", "url": "new"} for day in (28, 29, 30)]
        self.remote.get_tick_data.side_effect = [expired(), reversed(rows)]
        self.assertEqual(self.rows(), rows)
        self.assertEqual(self.remote.get_tick_data.call_count, 2)

    def test_expired_hint_retries_only_once_before_downloading(self):
        query = self.remote.get_tick_data
        self.cache("20260528")
        invalid = [{"date": "2026-05-30", "hint": "REQUEST_EXPIRED"}]
        query.side_effect = [invalid, [{"date": "2026-05-30", "url": "renewed"}]]
        self.assertEqual(self.rows()[-1]["url"], "renewed")
        self.assertEqual(query.call_args_list[0], query.call_args_list[1])
        self.assertEqual(query.call_args.kwargs["start_date"], "2026-05-29")
        query.reset_mock()
        query.side_effect = [invalid, invalid]
        self.assertEqual(self.rows(), [{"date": "2026-05-28"}])
        self.assertIn("REQUEST_EXPIRED", self.market.warnings[-1])
        self.assertEqual(query.call_count, 2)

    def test_empty_cache_stops_before_request(self):
        self.cache("20260530", "")
        with self.assertRaisesRegex(ValueError, "ru2609_20260530"):
            self.rows()
        self.remote.get_tick_data.assert_not_called()

    def test_denied_warns_and_restores_engine(self):
        class Engine(EngineStub):
            def __init__(inner):
                inner.market_center = self.remote
                inner.config = SimpleNamespace(cache_dir=self.market.root.parent)

        engine = SimpleNamespace(Engine=Engine, BacktestingFrame=object)
        self.remote.get_tick_data.return_value = [{"date": "2026-05-28", "hint": "NO_AVAILABLE_ORDER"}]
        with fetch.local_first(engine):
            self.market = engine.Engine().market_center
            self.assertEqual(self.rows(), [])
            self.assertIn("NO_AVAILABLE_ORDER", self.market.warnings[-1])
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

        codes = ("ru2609", "au2612")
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
            Engine=Engine,
            BacktestingFrame=object,
            load_ticks=Mock(side_effect=load),
            Scheduler=Mock(),
            save_zip_stream=Mock(),
        )
        with fetch.local_first(sdk):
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
            sdk.save_zip_stream.assert_not_called()
        self.assertIs(sdk.BacktestingFrame, object)

    def engine(self, load):
        class Engine(EngineStub):
            def __init__(inner):
                inner.market_center = self.remote
                inner.config = SimpleNamespace(cache_dir=self.market.root.parent)
                inner.play_ticks, inner.current_ticks = {}, {}
                inner.tick_start_date, inner.tick_end_date = "2026-05-28", "2026-05-31"

            def set_instrument_data(self, exchange, instrument_id):
                pass

        return SimpleNamespace(
            Engine=Engine, BacktestingFrame=object, load_ticks=load, save_zip_stream=Mock()
        )

    def account_engine(self, *clients):
        """仿照 PythonLAB 通过 MarketCenter(key=..., sn=...) 读取合约信息和 Tick 清单。"""
        accounts = [
            fetch.DownloadAccount(f"test-key-{i}", f"test-secret-{i}") for i in range(len(clients))
        ]
        sdk = self.engine(Mock())
        sdk.Scheduler = Mock()
        sdk.MarketCenter = Mock(side_effect=clients)

        class Engine(sdk.Engine):
            def __init__(inner):
                super().__init__()
                inner.instruments_data = {}
                inner.market_center = sdk.MarketCenter(
                    key=accounts[0].access_key, sn=accounts[0].access_secret
                )

            def set_instrument_data(inner, exchange, instrument_id):
                result = inner.market_center.get_instrument_data(
                    exchange=exchange, instrument_id=instrument_id
                )
                if result:
                    inner.instruments_data[instrument_id] = result

        sdk.Engine = Engine
        return sdk, accounts

    def test_account_labels_in_initialization_switch_instrument_and_query_logs(self):
        backup = Mock()
        sdk, accounts = self.account_engine(RuntimeError(), self.remote, backup)
        self.remote.get_instrument_data.return_value = None
        backup.get_tick_data.return_value = []
        accounts = [
            fetch.DownloadAccount(item.access_key, item.access_secret, suffix)
            for item, suffix in zip(accounts, ("1234", "备用", ""))
        ]
        with fetch.local_first(sdk, accounts):
            sdk.Engine().handle_tick_file("SHFE", "ru2609")
        log = self.output.getvalue()
        self.assertIn("行情账号 1234 初始化失败", log)
        self.assertIn("使用行情账号 备用", log)
        self.assertIn("行情账号 备用 ru2609 合约信息失败", log)
        self.assertIn("使用行情账号 Index: 3", log)
        self.assertIn("[V2查询] 行情账号 Index: 3 ru2609", log)

    def test_credit_error_switches_once_and_reuses_successful_account(self):
        backup, unused = Mock(), Mock()
        sdk, accounts = self.account_engine(self.remote, backup, unused)
        self.remote.get_tick_data.side_effect = RuntimeError(
            "DATA_ALLOWED_TIMES_NOT_ENOUGH test-secret-0"
        )
        backup.get_tick_data.side_effect = [
            [{"date": "2026-05-28", "url": "ru2609"}],
            [{"date": "2026-05-28", "url": "au2612"}],
        ]
        sdk.save_zip_stream.side_effect = lambda url, folder: self.cache(
            "20260528", root=folder, code=url
        )
        factory = sdk.MarketCenter
        warnings = []
        prompt = Mock()
        with fetch.local_first(sdk, accounts, warnings, prompt):
            lab = sdk.Engine()
            self.assertIs(sdk.MarketCenter, factory)
            for code in ("ru2609", "au2612"):
                lab.handle_tick_file("SHFE", code)
            self.assertEqual(list(lab.play_ticks), ["ru2609", "au2612"])
            self.assertEqual([entry[1] for entry in lab.files["2026-05-28"]], list(lab.play_ticks))
        self.assertEqual(factory.call_count, 2)
        factory.assert_called_with(key="test-key-1", sn="test-secret-1")
        self.remote.get_tick_data.assert_called_once()
        self.assertEqual(backup.get_tick_data.call_count, 2)
        self.assertEqual(self.remote.get_tick_data.call_args, backup.get_tick_data.call_args_list[0])
        self.assertEqual(sdk.save_zip_stream.call_count, 2)
        prompt.assert_not_called()
        self.assertNotIn("test-secret", self.output.getvalue())
        self.assertFalse(warnings)

    def test_optional_account_after_exhaustion_only_retries_missing_and_stays_in_memory(self):
        backup, extra = Mock(), Mock()
        sdk, accounts = self.account_engine(self.remote, backup)
        sdk.MarketCenter.side_effect = [self.remote, backup, extra]
        self.remote.get_tick_data.return_value = [
            {"date": "2026-05-28", "url": "28"},
            {"date": "2026-05-29", "hint": "DATA_ALLOWED_TIMES_NOT_ENOUGH"},
        ]
        backup.get_tick_data.side_effect = RuntimeError("NO_AVAILABLE_ORDER")
        extra.get_tick_data.side_effect = [[{"date": "2026-05-29", "url": "29"}], []]
        sdk.save_zip_stream.side_effect = lambda url, folder: self.cache("202605" + url, root=folder)
        warnings = []
        with (
            patch.object(reporting, "getpass", side_effect=[" temp-key ", " temp-secret "]) as prompt,
            fetch.local_first(sdk, accounts, warnings, reporting.prompt_account),
        ):
            lab = sdk.Engine()
            lab.handle_tick_file("SHFE", "ru2609")
            self.assertEqual(list(lab.files), ["2026-05-28", "2026-05-29"])
            lab.handle_tick_file("SHFE", "au2612")
        self.assertEqual(len(accounts), 2)
        self.assertEqual(prompt.call_count, 2)
        sdk.MarketCenter.assert_called_with(key="temp-key", sn="temp-secret")
        first, second = extra.get_tick_data.call_args_list
        self.assertEqual(first, backup.get_tick_data.call_args)
        self.assertEqual(first.kwargs["start_date"], "2026-05-29")
        self.assertEqual(first.kwargs["end_date"], "2026-05-30")
        self.assertEqual(second.kwargs["instrument_id"], "au2612")
        self.assertFalse(warnings)
        self.assertNotIn("temp-key", self.output.getvalue())
        self.assertNotIn("temp-secret", self.output.getvalue())

    def test_blank_optional_account_asks_once_then_keeps_cached_files_and_warns_in_html(self):
        self.cache("20260529")
        backup = Mock()
        sdk, accounts = self.account_engine(self.remote, backup)
        for client in (self.remote, backup):
            client.get_tick_data.side_effect = RuntimeError("DATA_ALLOWED_TIMES_NOT_ENOUGH signed-url")
        root = self.market.root.parent
        path = root / "accounts_v2.json"
        rows = [
            {"ID": "private-note", "AccessKey": item.access_key, "AccessSecret": item.access_secret}
            for item in accounts
        ]
        original = json.dumps({"accounts": rows})
        path.write_text(original, encoding="utf-8")

        def replay(config, strategy_cls, **kwargs):
            self.assertEqual(config.access_key, accounts[0].access_key)
            lab = sdk.Engine()
            lab.handle_tick_file("SHFE", "ru2609")
            lab.handle_tick_file("SHFE", "au2612")
            self.assertEqual(list(lab.files), ["2026-05-29"])
            strategy_cls.on_start()
            strategy_cls.on_tick(tick(code="ru2609"))
            strategy_cls.on_stop()

        sdk.run = Mock(side_effect=replay)
        modules = {
            "pythongo.backtesting.engine": sdk,
            "pythongo.backtesting.models": SimpleNamespace(Config=SimpleNamespace),
        }
        with (
            patch.object(reporting, "__file__", str(root / "reports_v2.py")),
            patch.object(reporting, "getpass", return_value="") as prompt,
            patch.dict(sys.modules, modules),
            patch.dict(os.environ, V2_OPEN_REPORT="0"),
        ):
            reporting.run_backtest(f)
        sdk.run.assert_called_once()
        prompt.assert_called_once()
        self.assertEqual(self.remote.get_tick_data.call_count, 3)
        self.assertEqual(backup.get_tick_data.call_count, 3)
        self.assertEqual(path.read_text(encoding="utf-8"), original)
        (report,) = (root / "backtest_reports").glob("*.html")
        html = report.read_text(encoding="utf-8")
        self.assertIn("仅按可用数据回放", html)
        self.assertIn("ru2609 2026-05-28", html)
        self.assertIn("au2612 2026-05-28", html)
        self.assertIn("[V2查询] 行情账号 note ru2609", self.output.getvalue())
        self.assertNotIn("行情账号 note", html)
        for private in ("test-key", "test-secret", "private-note", "signed-url"):
            self.assertNotIn(private, self.output.getvalue() + html)

    def test_duplicate_or_failed_temporary_account_does_not_loop(self):
        for account, calls in (
            (fetch.DownloadAccount("test-key-0", "duplicate"), 1),
            (fetch.DownloadAccount("new", "invalid"), 2),
        ):
            sdk, accounts = self.account_engine(self.remote)
            extra = Mock()
            extra.get_tick_data.side_effect = RuntimeError("NO_AVAILABLE_ORDER")
            sdk.MarketCenter.side_effect = [self.remote, extra]
            self.remote.get_tick_data.side_effect = RuntimeError("NO_AVAILABLE_ORDER")
            warnings, prompt = [], Mock(return_value=account)
            with fetch.local_first(sdk, accounts, warnings, prompt):
                lab = sdk.Engine()
                lab.handle_tick_file("SHFE", "ru2609")
                self.assertFalse(lab.files)
            self.assertEqual(len(warnings), 1)
            self.assertEqual(sdk.MarketCenter.call_count, calls)
            prompt.assert_called_once()

    def test_ag2612_resume_with_sixth_account_despite_process_cached_login(self):
        # 模拟 SDK 在同一进程内锁定第一次登录。只让 5583 能补 17 日之后的缺口。
        ids = ("7104", "1611", "6276", "2800", "8611", "5583", "7472", "1729", "1506", "1521")
        root = self.market.root.parent
        rows = [
            {"ID": "模拟-" + tail, "AccessKey": f"fake-key-{i}", "AccessSecret": f"fake-sn-{i}"}
            for i, tail in enumerate(ids)
        ]
        (root / "accounts_v2.json").write_text(json.dumps({"accounts": rows}), encoding="utf-8")
        with patch.object(reporting, "__file__", str(root / "reports_v2.py")):
            accounts = reporting.load_accounts()
        # 在临时目录提供可由独立 Python 进程导入的假 SDK，核对密钥对和实际请求身份。
        module = "fake_shfe_market"
        (root / f"{module}.py").write_text(
            """
from pathlib import Path

first_login = None

class MarketCenter:
    def __init__(self, key, sn):
        global first_login
        index = int(key.removeprefix("fake-key-"))
        if sn != f"fake-sn-{index}":
            raise ValueError("mismatched pair")
        if first_login is None:
            first_login = index
        self.index = first_login

    def get_instrument_data(self, **kwargs):
        return True

    def get_tick_data(self, exchange, instrument_id, start_date, end_date):
        with Path(__file__).with_suffix(".log").open("a") as out:
            print(self.index, instrument_id, start_date, end_date, file=out)
        result = []
        for day in (15, 16, 17, 18, 22, 23):
            stamp = f"2026-06-{day}"
            if start_date <= stamp < end_date:
                row = {"date": stamp}
                if self.index == 5 or (self.index == 0 and day <= 16):
                    row["url"] = f"fake-signed/{self.index}/{day}"
                else:
                    row["hint"] = "NO_AVAILABLE_ORDER"
                result.append(row)
        return result
""",
            encoding="utf-8",
        )
        self.enterContext(patch.object(sys, "path", [str(root), *sys.path]))
        sdk = importlib.import_module(module)
        self.addCleanup(sys.modules.pop, module, None)

        class Engine(self.engine(Mock()).Engine):
            def __init__(inner):
                super().__init__()
                inner.market_center = sdk.MarketCenter(key="fake-key-0", sn="fake-sn-0")

            def set_instrument_data(inner, exchange, instrument_id):
                inner.market_center.get_instrument_data(exchange=exchange, instrument_id=instrument_id)

        sdk.Engine = Engine
        sdk.BacktestingFrame = object

        def download(url, folder):
            _, index, day = url.split("/")
            self.cache("202606" + day, ids[int(index)], root=folder, code="ag2612")

        sdk.save_zip_stream = download
        warnings, prompt = [], Mock(return_value=None)
        self.cache("20260614", "old", code="ag2612")
        with fetch.local_first(sdk, accounts, warnings, prompt):
            lab = sdk.Engine()
            lab.tick_start_date, lab.tick_end_date = "2026-06-14", "2026-12-22"
            lab.handle_tick_file("SHFE", "ag2612")
        trace = (root / f"{module}.log").read_text().splitlines()
        self.assertEqual(
            trace,
            [
                "0 ag2612 2026-06-15 2026-12-22",
                *(f"{i} ag2612 2026-06-17 2026-06-19" for i in range(1, 6)),
                "5 ag2612 2026-06-22 2026-06-24",
            ],
        )
        self.assertEqual(
            [p.read_text() for p in lab.play_ticks["ag2612"]],
            ["old", "7104", "7104", "5583", "5583", "5583", "5583"],
        )
        self.assertFalse(warnings)
        prompt.assert_not_called()
        log = self.output.getvalue()
        self.assertIn("[V2会话] 行情账号 5583 独立取数进程", log)
        self.assertEqual(log.count("[V2落盘] 行情账号 5583 ag2612"), 4)
        self.assertNotIn("行情账号 7472", log)
        for private in ("fake-key", "fake-sn", "fake-signed", "模拟-"):
            self.assertNotIn(private, log)

    def test_denied_first_span_does_not_exhaust_backups_for_later_days(self):
        backup, last = Mock(), Mock()
        sdk, accounts = self.account_engine(self.remote, backup, last)
        denied = {"date": "2026-05-28", "hint": "NO_AVAILABLE_ORDER"}
        self.remote.get_tick_data.return_value = [
            denied,
            {"date": "2026-05-30", "hint": "NO_AVAILABLE_ORDER"},
        ]
        backup.get_tick_data.side_effect = [[denied], [{"date": "2026-05-30", "url": "ok"}]]
        last.get_tick_data.side_effect = [
            [denied],
            [{"date": "2026-05-30", "hint": "NO_AVAILABLE_ORDER"}],
        ]
        sdk.save_zip_stream.side_effect = lambda url, folder: self.cache("20260530", root=folder)
        warnings = []
        prompt = Mock(side_effect=lambda: self.assertEqual(backup.get_tick_data.call_count, 2))
        with fetch.local_first(sdk, accounts, warnings, prompt):
            lab = sdk.Engine()
            lab.handle_tick_file("SHFE", "ru2609")
        prompt.assert_called_once()
        self.assertEqual(list(lab.files), ["2026-05-30"])
        self.assertEqual(len(warnings), 1)
        self.assertIn("2026-05-28 至 2026-05-29", warnings[0])
        self.assertEqual(backup.get_tick_data.call_count, 2)

    def test_switch_twice_on_interrupted_listing_then_partial_download(self):
        advanced_after_denial = Mock()

        def stream():
            yield {"date": "2026-05-28", "url": "first-28"}
            yield {"date": "2026-05-29", "code": "NO_AVAILABLE_ORDER"}
            advanced_after_denial()

        backup, last = Mock(), Mock()
        sdk, accounts = self.account_engine(self.remote, backup, last)
        self.remote.get_tick_data.return_value = stream()
        backup.get_tick_data.return_value = [
            {"date": "2026-05-29", "url": "second-29"},
            {"date": "2026-05-30", "url": "partial-30"},
        ]
        last.get_tick_data.return_value = [{"date": "2026-05-30", "url": "third-30"}]

        def download(url, folder):
            self.cache("202605" + url[-2:], url, root=folder)
            if url == "partial-30":
                raise RuntimeError("DATA_ALLOWED_TIMES_NOT_ENOUGH private-url")

        sdk.save_zip_stream.side_effect = download
        warnings, prompt = [], Mock()
        with fetch.local_first(sdk, accounts, warnings, prompt):
            lab = sdk.Engine()
            lab.handle_tick_file("SHFE", "ru2609")
        for client, day in ((self.remote, "28"), (backup, "29"), (last, "30")):
            client.get_tick_data.assert_called_once_with(
                exchange="SHFE",
                instrument_id="ru2609",
                start_date="2026-05-" + day,
                end_date="2026-05-31",
            )
        self.assertEqual(
            [p.read_text() for p in lab.play_ticks["ru2609"]],
            ["first-28", "second-29", "third-30"],
        )
        advanced_after_denial.assert_not_called()
        prompt.assert_not_called()
        self.assertFalse(warnings)
        self.assertNotIn("private-url", self.output.getvalue())

    def test_latest_query_error_replaces_previous_accounts_denial(self):
        backup = Mock()
        sdk, accounts = self.account_engine(self.remote, backup)
        self.remote.get_tick_data.return_value = [
            {"date": "2026-05-28", "hint": "NO_AVAILABLE_ORDER"}
        ]
        backup.get_tick_data.side_effect = RuntimeError("DATA_ALLOWED_TIMES_NOT_ENOUGH")
        warnings = []
        with fetch.local_first(sdk, accounts, warnings):
            sdk.Engine().handle_tick_file("SHFE", "ru2609")
        self.assertEqual(len(warnings), 1)
        self.assertIn("DATA_ALLOWED_TIMES_NOT_ENOUGH", warnings[0])
        self.assertNotIn("NO_AVAILABLE_ORDER", warnings[0])

    def test_mid_list_credit_failure_keeps_success_and_only_retries_remaining_ranges(self):
        def partial():
            yield {"date": "2026-05-29", "url": "29"}
            raise RuntimeError("DATA_ALLOWED_TIMES_NOT_ENOUGH")

        backup = Mock()
        sdk, accounts = self.account_engine(self.remote, backup)
        self.remote.get_tick_data.return_value = partial()
        backup.get_tick_data.side_effect = [
            {"code": "NO_AVAILABLE_ORDER"},
            [{"hint": "DATA_ALLOWED_TIMES_NOT_ENOUGH"}],
        ]
        sdk.save_zip_stream.side_effect = lambda url, folder: self.cache("202605" + url, root=folder)
        warnings = []
        with fetch.local_first(sdk, accounts, warnings):
            lab = sdk.Engine()
            lab.handle_tick_file("SHFE", "ru2609")
            self.assertEqual(list(lab.files), ["2026-05-29"])
        self.assertEqual(backup.get_tick_data.call_count, 2)
        self.assertIn("NO_AVAILABLE_ORDER", warnings[0])
        self.assertIn("DATA_ALLOWED_TIMES_NOT_ENOUGH", warnings[1])
        self.assertNotIn("2026-05-29 至", "".join(warnings))

    def test_partial_download_only_retries_failed_dates_and_discards_partial_csv(self):
        backup = Mock()
        sdk, accounts = self.account_engine(self.remote, backup)
        self.remote.get_tick_data.return_value = [
            {"date": "2026-05-30", "hint": "DATA_ALLOWED_TIMES_NOT_ENOUGH"},
            {"date": "2026-05-29", "url": "good"},
            {"date": "2026-05-28", "url": "broken"},
        ]
        backup.get_tick_data.side_effect = [
            [{"date": "2026-05-28", "url": "retry"}],
            [{"date": "2026-05-30", "url": "last"}],
        ]

        def download(url, folder):
            day = {"good": "29", "broken": "28", "retry": "28", "last": "30"}[url]
            self.cache("202605" + day, url, root=folder)
            if url == "broken":
                raise OSError("test-secret-signed-url")

        sdk.save_zip_stream.side_effect = download
        warnings = []
        with fetch.local_first(sdk, accounts, warnings):
            lab = sdk.Engine()
            lab.handle_tick_file("SHFE", "ru2609")
            self.assertEqual(list(lab.files), ["2026-05-28", "2026-05-29", "2026-05-30"])
            saved = [p.read_text() for p in lab.play_ticks["ru2609"]]
            self.assertEqual(saved, ["retry", "good", "last"])
        self.assertEqual(
            [
                (c.kwargs["start_date"], c.kwargs["end_date"])
                for c in backup.get_tick_data.call_args_list
            ],
            [("2026-05-28", "2026-05-29"), ("2026-05-30", "2026-05-31")],
        )
        self.assertFalse(warnings)
        self.assertNotIn("test-secret", self.output.getvalue())
        # 下一轮全命中，不再查询任何清单，也不初始化备用账号。
        sdk, accounts = self.account_engine(Mock(), Mock())
        with fetch.local_first(sdk, accounts):
            lab = sdk.Engine()
            lab.handle_tick_file("SHFE", "ru2609")
            self.assertEqual(len(lab.files), 3)
            lab.market_center.market.get_tick_data.assert_not_called()
            sdk.save_zip_stream.assert_not_called()
            sdk.MarketCenter.assert_called_once()

    def test_exhaustion_preserves_cached_days_and_replays_next_product(self):
        self.cache("20260529")
        backup = Mock()
        sdk, accounts = self.account_engine(self.remote, backup)
        self.remote.get_tick_data.side_effect = [
            [{"date": "2026-05-28", "url": "partial"}],
            [{"date": "2026-05-30", "hint": "NO_AVAILABLE_ORDER"}],
            [{"date": "2026-05-28", "url": "au2612"}],
        ]
        # 第一段备用账号漏列已失败的日期，第二段两个账号都明确失败。
        backup.get_tick_data.side_effect = [[], RuntimeError("DATA_ALLOWED_TIMES_NOT_ENOUGH")]

        def download(url, folder):
            if url == "partial":
                self.cache("20260528", "partial", root=folder)
                raise ValueError("test-secret-url")
            self.cache("20260528", root=folder, code=url)

        def load(exchange, path, natural_day):
            code = Path(path).name.split("_")[0]
            return [
                SimpleNamespace(
                    datetime=datetime.fromisoformat(natural_day),
                    trading_day=natural_day.replace("-", ""),
                    instrument_id=code,
                    copy=lambda: code,
                )
            ]

        sdk.save_zip_stream.side_effect = download
        sdk.load_ticks.side_effect = load
        warnings = []
        with fetch.local_first(sdk, accounts, warnings):
            frame = sdk.BacktestingFrame()
            frame.engine = sdk.Engine()
            frame.strategy = Mock()
            frame.record_daily_result, frame.finish = Mock(), Mock()
            frame.backtesting_result = SimpleNamespace(trading_days=[])
            for code in ("ru2609", "au2612"):
                frame.engine.handle_tick_file("SHFE", code)
            self.assertFalse((self.market.root / "SHFE/2026/05/ru2609_20260528.csv").exists())
            asyncio.run(frame.tick())
            events = [c.args[0] for c in frame.strategy.on_tick.call_args_list]
            self.assertEqual(events, ["au2612", "ru2609"])
            self.assertEqual(frame.backtesting_result.trading_days, ["20260528", "20260529"])
            frame.finish.assert_called_once()
        self.assertEqual(len(warnings), 2)
        self.assertIn("ru2609 2026-05-28", warnings[0])
        self.assertIn("ru2609 2026-05-30", warnings[1])
        self.assertEqual(self.remote.get_tick_data.call_count, 3)
        self.assertEqual(backup.get_tick_data.call_count, 2)
        self.assertNotIn("test-secret", self.output.getvalue() + str(warnings))

    def test_constructor_and_contract_lookup_can_use_backups(self):
        backup = Mock()
        sdk, accounts = self.account_engine(RuntimeError("test-secret-0"), self.remote, backup)
        self.remote.get_instrument_data.side_effect = RuntimeError("test-secret-1")
        backup.get_tick_data.return_value = []
        factory = sdk.MarketCenter
        warnings = []
        with fetch.local_first(sdk, accounts, warnings):
            lab = sdk.Engine()
            self.assertIs(sdk.MarketCenter, factory)
            lab.handle_tick_file("SHFE", "ru2609")
            self.assertIn("ru2609", lab.instruments_data)
            self.remote.get_tick_data.assert_not_called()
            backup.get_tick_data.assert_called_once()
        self.assertFalse(warnings)
        self.assertNotIn("test-secret", self.output.getvalue())

    def test_no_contract_info_skips_only_that_contract_and_no_ticks_skips_settlement(self):
        backup = Mock()
        sdk, accounts = self.account_engine(self.remote, backup)
        self.remote.get_instrument_data.return_value = None
        backup.get_instrument_data.side_effect = [RuntimeError("test-secret"), True]
        backup.get_tick_data.return_value = []
        warnings = []
        with fetch.local_first(sdk, accounts, warnings):
            frame = sdk.BacktestingFrame()
            frame.engine = sdk.Engine()
            frame.strategy = Mock()
            frame.record_daily_result, frame.finish = Mock(), Mock()
            for code in ("ru2609", "au2612"):
                frame.engine.handle_tick_file("SHFE", code)
            asyncio.run(frame.tick())
            frame.record_daily_result.assert_not_called()
            frame.finish.assert_not_called()
        self.assertEqual(len(warnings), 1)
        self.assertIn("ru2609 无合约信息", warnings[0])
        self.assertEqual(backup.get_tick_data.call_args.kwargs["instrument_id"], "au2612")
        self.assertIn("跳过回放", self.output.getvalue())
        self.assertNotIn("test-secret", self.output.getvalue())

    def test_download_only_missing_file_and_restore_after_bad_data(self):
        self.cache("20260528")
        self.cache("20260530")
        self.remote.get_tick_data.return_value = [{"date": "2026-05-29", "url": "mock"}]
        sdk = self.engine(Mock(return_value=[]))
        original = sdk.Engine
        sdk.save_zip_stream.side_effect = lambda url, folder: self.cache("20260529", root=folder)
        with self.assertRaisesRegex(ValueError, "ru2609_20260529"), fetch.local_first(sdk):
            lab = sdk.Engine()
            lab.handle_tick_file("SHFE", "ru2609")
            self.assertEqual(list(lab.files), ["2026-05-28", "2026-05-29", "2026-05-30"])
            sdk.save_zip_stream.assert_called_once()
            url, temp_dir = sdk.save_zip_stream.call_args.args
            self.assertEqual(url, "mock")
            self.assertEqual(Path(temp_dir).parent, lab.config.cache_dir)
            self.assertFalse(Path(temp_dir).exists())
            sdk.load_ticks.assert_not_called()
            lab.daily_ticks("2026-05-29")
        self.assertIs(sdk.Engine, original)
        self.assertIs(sdk.BacktestingFrame, object)
        for load in (Mock(side_effect=ValueError("坏行")), Mock(return_value=[tick()])):
            sdk = self.engine(load)
            with fetch.local_first(sdk):
                lab = sdk.Engine()
                lab.handle_tick_file("SHFE", "ru2609")
                with self.assertRaisesRegex(ValueError, "Tick 解析失败.*ru2609_20260528"):
                    lab.daily_ticks("2026-05-28")

    def test_invalid_response_and_failed_download(self):
        for rows, reason in (
            ([{"date": "2026-05-31", "url": "mock"}], "超出"),
            ([{"date": "2026-05-28", "url": "mock"}] * 2, "重复"),
            ([{"url": "mock"}], "日期无效"),
        ):
            self.remote.get_tick_data.return_value = rows
            self.assertEqual(self.rows(), [])
            self.assertIn(reason, self.market.warnings[-1])
        self.remote.get_tick_data.return_value = [{"date": "2026-05-28", "url": "mock"}]
        sdk = self.engine(Mock())
        warnings = []
        with fetch.local_first(sdk, warnings=warnings):
            lab = sdk.Engine()
            lab.handle_tick_file("SHFE", "ru2609")
            self.assertFalse(lab.files)
            self.assertIn("文件缺失或为空", warnings[-1])
        sdk.save_zip_stream.side_effect = Exception("不可回显下载地址")
        with fetch.local_first(sdk, warnings=warnings):
            lab = sdk.Engine()
            lab.handle_tick_file("SHFE", "ru2609")
            self.assertFalse(lab.files)
            self.assertIn("下载或解压失败", warnings[-1])
        self.assertNotIn("不可回显", self.output.getvalue() + str(warnings))

    def test_invalid_or_reversed_trading_day_restores_engine(self):
        self.cache("20260528")
        self.remote.get_tick_data.return_value = []
        for bad, reason in (("20261301", "交易日无效"), ("20260527", "交易日倒序")):
            rows = [
                SimpleNamespace(
                    instrument_id="ru2609",
                    datetime=datetime(2026, 5, 28, 9, i),
                    trading_day=day,
                    copy=Mock(),
                )
                for i, day in enumerate(("20260528", bad))
            ]
            sdk = self.engine(Mock(return_value=rows))
            sdk.Scheduler = Mock()
            original = sdk.Engine
            with self.assertRaisesRegex(ValueError, reason), fetch.local_first(sdk):
                frame = sdk.BacktestingFrame()
                frame.engine = sdk.Engine()
                frame.engine.handle_tick_file("SHFE", "ru2609")
                frame.strategy = Mock()
                frame.backtesting_result = SimpleNamespace(trading_days=[])
                frame.record_daily_result = Mock()
                frame.finish = Mock()
                asyncio.run(frame.tick())
            self.assertIs(sdk.Engine, original)
            self.assertIs(sdk.BacktestingFrame, object)
            self.assertEqual(frame.strategy.on_tick.call_count, 1)
            frame.record_daily_result.assert_not_called()
            frame.finish.assert_not_called()


class ReplayTests(unittest.TestCase):
    """用临时 CSV 检查离线验收入口，不从仓库行情目录取数。"""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def cache(self, code, day, quotes=((0, 1000), (60, 1000))):
        product = f.PRODUCTS[code[:-4]]
        path = self.root / product.exchange / day[:4] / day[4:6] / f"{code}_{day}.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.strptime(day, "%Y%m%d").replace(hour=9)
        ms = (stamp - datetime(1970, 1, 1, 8)) // timedelta(milliseconds=1)
        with path.open("w", encoding="utf-8") as stream:
            stream.write(
                "InstrumentID,Timestamp,TradingDay,Volume,LastPrice,Turnover,OpenInterest,"
                "BidPrice1,BidVolume1,AskPrice1,AskVolume1,UpperLimitPrice,LowerLimitPrice\n"
            )
            for i, (seconds, last) in enumerate(quotes, 1):
                bid, ask = round(last - product.tick_size, 2), round(last + product.tick_size, 2)
                stream.write(
                    f"{code},{ms + 1000 * seconds},{day},{i * 100},{last},{i * 250000},"
                    f"{20000 + i * 100},{bid},20,{ask},40,30000,20\n"
                )

    def replay(self, *args, script=None):
        script = script or Path(__file__).with_name("replay_v2.py")
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(script), "--ticks", str(self.root), *args],
            check=False,
            capture_output=True,
            encoding="utf-8",
            timeout=30,
        )

    def test_replay_mode_and_cpu_limit_arguments(self):
        for limit in ("0", "-1", "101", "60.5", "abc"):
            result = self.replay("--cpu-limit", limit)
            self.assertEqual(result.returncode, 2)
            self.assertIn("--cpu-limit", result.stderr)
            self.assertNotIn("仅使用本地 Tick", result.stdout)
        conflict = self.replay("--v2-only", "--compare")
        self.assertEqual(conflict.returncode, 2)
        self.assertIn("--compare", conflict.stderr)
        self.assertNotIn("仅使用本地 Tick", conflict.stdout)

    def test_cpu_limiter_credits_io_wait_and_skips_unlimited(self):
        with patch.object(sys, "path", [str(Path(__file__).parent), *sys.path]):
            replay = importlib.import_module("replay_v2")
        with patch.object(replay, "time") as clock:
            clock.process_time.return_value = clock.perf_counter.return_value = 0
            limiter = replay.CpuLimiter(60)
            clock.process_time.return_value = 0.06
            clock.perf_counter.return_value = 0.07
            limiter.wait()
            # 已有 10 毫秒的 I/O 等待，只需补 30 毫秒就达到 60%。
            self.assertAlmostEqual(clock.sleep.call_args.args[0], 0.03)
            clock.sleep.reset_mock()
            clock.process_time.return_value = 0.12
            clock.perf_counter.return_value = 0.30
            limiter.wait()
            clock.sleep.assert_not_called()
            unlimited = replay.CpuLimiter(100)
            clock.process_time.return_value = 1.12
            clock.perf_counter.return_value = 1.30
            unlimited.wait(finish=True)
            clock.sleep.assert_not_called()

    def test_single_v2_save_needs_no_v1_or_sdk_and_writes_only_normal(self):
        for code in f.contracts():
            self.cache(code, "20260622")
        # 只复制回放脚本和 V2 源码，输出留在本测试的临时目录中。
        script = self.root / "tests" / "replay_v2.py"
        script.parent.mkdir()
        shutil.copy(Path(__file__).with_name(script.name), script)
        src = Path(f.__file__).parent
        dest = self.root / "strategies" / src.name
        dest.mkdir(parents=True)
        for path in src.glob("*_v2.py"):
            shutil.copy(path, dest)
        result = self.replay("--v2-only", "--cpu-limit", "100", "--save", script=script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("每进程单核目标100%", result.stdout)
        self.assertIn("[回放耗时]", result.stdout)
        (folder,) = (self.root / "backtest_reports").glob("validation_v2_*")
        self.assertEqual({p.name for p in folder.iterdir()}, {"v2_normal.json", "v2_normal.html"})
        data = json.loads((folder / "v2_normal.json").read_text(encoding="utf-8"))
        self.assertEqual(data["summary"]["方案"], "V2方案B")
        self.assertEqual(data["summary"]["撮合"], "买一卖一全量")
        self.assertEqual(data["ticks"], 2 * sum(len(p.months) for p in config.PRODUCTS.values()))
        self.assertIn("离线复核", (folder / "v2_normal.html").read_text(encoding="utf-8"))

    def test_four_products_require_real_coverage_in_evaluation(self):
        for code in f.contracts():
            if not code.startswith("p"):
                self.cache(code, "20260622")
        missing = self.replay("--four")
        self.assertEqual(missing.returncode, 2)
        self.assertIn("p2609、p2701、p2705", missing.stderr)
        self.assertNotIn("净损益", missing.stdout)
        for month in f.PRODUCTS["p"].months:
            self.cache("p" + month, "20260618")
        warmup = self.replay("--four")
        self.assertEqual(warmup.returncode, 2)
        self.assertIn("评估期未收到 p 的有效 Tick", warmup.stderr)
        self.assertNotIn("净损益", warmup.stdout)
        for month in f.PRODUCTS["p"].months:
            self.cache("p" + month, "20260622")
        for args, products in (
            ((), list(config.ACTIVE_PRODUCTS)),
            (("--four",), list(FOUR_PRODUCTS)),
            (("--three",), ["au", "ru", "jd"]),
        ):
            result = self.replay(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
            rows = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["方案"], rows[0]["撮合"]), ("V2方案B", "买一卖一全量"))
            self.assertIn("并发1 每进程单核目标60%", result.stdout)
            for row in rows:
                self.assertEqual(list(row["分品种"]), products)
                self.assertEqual((row["交易日"], row["复核分钟"]), (1, 1))
                self.assertIsNone(row["最大回撤交易日"])
                self.assertIsNone(row["最大回吐交易日"])
                self.assertNotIn("首次停止新增交易日", row)
            self.assertIn("无有效首仓测算", result.stdout)

    def test_synthetic_four_products_open_and_close_with_both_matchers(self):
        # 全部为人工报价。前 20 个工作日预热，首个评估日四品种同分钟突破。
        first = datetime(2026, 5, 25)
        days = [first + timedelta(days=i) for i in range(32)]
        minutes = (*range(75), *range(90, 150), *range(270, 360))
        for code, product in f.contracts().items():
            if product not in FOUR_PRODUCTS:
                continue
            settings = f.PRODUCTS[product]
            leader = code == product + settings.months[0]
            direction = 1 if product in ("au", "p") else -1
            base = {"au": 847, "ru": 14100, "jd": 4100, "p": 8040}[product]
            for index, day in enumerate(d for d in days if d.weekday() < 5):
                quotes = []
                for i, minute in enumerate(minutes if leader else (0, 359)):
                    delta = 3 * index + min(2, i // 60)
                    if index == 20:
                        delta = 59 if i < 21 else 61 if i < 30 else 71 if i < 40 else 64
                    last = round(base + direction * delta * settings.tick_size, 2)
                    quotes.append((minute * 60 + (0 if i == 22 else 59), last))
                self.cache(code, day.strftime("%Y%m%d"), quotes)
        result = self.replay("--four", "--compare", "--cpu-limit", "100")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
        self.assertEqual(len(rows), 6)
        self.assertEqual(len({(r["方案"], r["撮合"]) for r in rows}), 6)
        normal, stress = [row for row in rows if row["方案"] == "V2方案B"]
        # 同一批 Tick 限速、单独回放，逐项核对常规组结果。
        single = self.replay("--four", "--v2-only", "--cpu-limit", "60")
        self.assertEqual(single.returncode, 0, single.stderr)
        summary = [json.loads(line) for line in single.stdout.splitlines() if line.startswith("{")]
        self.assertEqual(summary, [normal])
        for row in (normal, stress):
            self.assertEqual((row["交易日"], row["有效主力小时"], row["方向切换"]), (4, 48, 8))
            self.assertEqual((row["首仓"], row["持仓"]), (4, []))
            self.assertEqual(row["首笔"][:4], ["2026-06-22 09:22:00", "au2608", "多", 4])
            self.assertTrue(all(row["分品种"][p] for p in FOUR_PRODUCTS))
            self.assertEqual(sum(row["分品种"].values()), row["期末权益"] - 3_000_000)
        self.assertEqual((normal["首笔"][-1], stress["首笔"][-1]), (848.24, 848.26))
        self.assertEqual((normal["费用"], stress["费用"]), (484, 328))


class StrategyTests(unittest.TestCase):
    def setUp(self):
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.dict(f.CONFIG))
        self.reset_simulation()

    def reset_simulation(self):
        self.sim = Simulation()
        self.portfolio = self.sim.portfolio
        self.b = self.portfolio.book
        self.s = f.contract_spec(CODE, "20260701", 50, 2000)

    def position(self, direction, price=100, atr=2, qty=6):
        p = f.Position(self.s, direction, price, atr)
        p.increase(0, qty, price, atr)
        return p

    def test_defaults_and_palm_oil(self):
        self.assertEqual(
            (reporting.REPLAY_FROM, f.START, f.OUT_OF_SAMPLE, f.END),
            ("2026-05-18", "2026-06-22", "2026-11-22", "2026-12-22"),
        )
        self.assertEqual(f.VERSION, "V2")
        self.assertIs(f.CONFIG, reporting.CONFIG)
        self.assertEqual(list(f.PRODUCTS), ["au", "ag", "ru", "jd", "p"])
        self.assertEqual(
            list(f.contracts()),
            [
                "au2608",
                "au2610",
                "au2612",
                "au2702",
                "au2704",
                "ag2608",
                "ag2609",
                "ag2610",
                "ag2611",
                "ag2612",
                "ag2701",
                "ag2702",
                "ag2703",
                "ag2704",
                "ru2609",
                "ru2701",
                "ru2705",
                "jd2609",
                "jd2701",
                "jd2705",
                "p2609",
                "p2701",
                "p2705",
            ],
        )
        self.assertEqual(reporting.PRODUCT_NAMES["p"], "棕榈油")
        p = f.PRODUCTS["p"]
        self.assertEqual(
            (p.exchange, p.chain, p.night_end, p.multiplier, p.tick_size),
            ("DCE", "oilseed", "2300", 10, 1),
        )
        self.assertEqual(self.b.cash, 3_000_000)
        self.assertTrue({"halve_dd", "stop_dd"}.isdisjoint(f.CONFIG))
        for key, value in {
            "initial_margin": 0.20,
            "product_margin": 0.30,
            "portfolio_margin": 0.60,
            "cash_reserve": 0.10,
            "product_risk": 0.015,
            "chain_risk": 0.02,
            "portfolio_risk": 0.04,
            "daily_loss": 0.015,
            "stop_atr": 2,
            "first_price_atr": 1.25,
            "trail_start_atr": 2,
            "trail_atr": 2.5,
            "preclose_minutes": 5,
            "preclose_loss_atr": 0.75,
            "add_atr": 0.5,
            "max_adds": 2,
            "min_score": 75,
            "fee": 4,
            "slip_ticks": 1,
            "margin": 0.15,
            "max_lots": 50,
        }.items():
            self.assertEqual(f.CONFIG[key], value, key)
        self.assertEqual(f._cost(self.s), 24)
        for d in f.DIRECTIONS:
            b = f.Book()
            b.fill(b.request(self.s, d, 1, 100, "B", 0, 2, T), 1, 100, 2, T)
            b.fill(b.request(self.s, d, 1, 100, "REV", None, 2, T), 1, 100 + d, 2, T)
            self.assertEqual(b.equity + 6, b.cash)

    def test_first_price_then_trailing_cannot_loosen_stop(self):
        for d in f.DIRECTIONS:
            p = self.position(d)
            initial = 100 - 4 * d
            self.assertEqual((p.first_price, p.first_atr, p.initial, p.stop), (100, 2, initial, initial))
            p.trail(100 + 2 * d, 0.1)
            self.assertEqual((p.first_protected, p.trailing, p.stop), (False, False, initial))
            p.trail(100 + 3 * d, 0.1)
            self.assertEqual((p.first_protected, p.trailing, p.stop), (True, False, 100))
            p.trail(100 + 4 * d, 2)
            self.assertEqual((p.first_protected, p.trailing, p.stop), (True, True, 100))
            self.assertIsNone(p.target)
            p.trail(100, 0.1)  # 优先查旧线，不能用本笔骤降的 ATR 改写退出原因。
            self.assertEqual((p.reason, p.target, p.stop), ("FP", 0, 100))

    def test_first_price_uses_first_fill_and_original_atr(self):
        for d in f.DIRECTIONS:
            p = self.position(d, atr=4, qty=2)
            p.increase(0, 2, 100 + 2 * d, 4)
            p.increase(1, 1, 100 + 3 * d, 8)
            self.assertNotEqual(p.avg, p.first_price)
            p.trail(100 + 4 * d, 1)
            self.assertEqual((p.first_protected, p.stop), (False, 100 - 8 * d))
            p.trail(100 + 5 * d, 10)
            self.assertEqual((p.first_protected, p.trailing, p.stop), (True, False, 100))
            p.trail(100 - 2 * d, 10)
            self.assertEqual((p.reason, p.target, p.mark), ("FP", 0, 100 - 2 * d))

    def test_gold_activation_at_exact_tick(self):
        gold = f.contract_spec("au2610", "20260701", 1, 2000)
        for d in f.DIRECTIONS:
            p = f.Position(gold, d, 900, 0.02)
            p.increase(0, 1, 900, 0.02)
            p.trail(900 + d * 0.02, 0.02)
            self.assertFalse(p.trailing)
            p.trail(900 + d * 0.04, 0.02)
            self.assertTrue(p.trailing)
            self.assertEqual(p.stop, 900)

    def test_fractional_tick_boundary_for_activation_and_add(self):
        gold = f.contract_spec("au2610", "20260701", 1, 2000)
        for d, base, reached in ((1, 900.08, 900.16), (-1, 900.02, 899.94)):
            before = round(reached - d * gold.tick, 2)
            p = f.Position(gold, d, base, 0.064)
            p.increase(0, 1, base, 0.064)
            p.trail(before, 0.01)
            self.assertFalse(p.first_protected)
            p.trail(reached, 0.5)
            self.assertEqual((p.first_protected, p.trailing, p.stop), (True, False, base))

            p = f.Position(gold, d, base, 0.04)
            p.increase(0, 4, base, 0.04)
            p.trail(before, 0.04)
            self.assertFalse(p.trailing)
            p.trail(reached, 0.04)
            self.assertTrue(p.trailing)
            self.assertEqual(p.stop, base)

            # 上一批实成价距计划价 0.08，恰好是该批委托 ATR 的一半。
            first = base - d * 2
            p = f.Position(gold, d, first, 0.16)
            p.increase(0, 3, first, 0.16)
            p.increase(1, 2, base, 0.16)
            budget = self.b.budget(gold)
            self.assertFalse(self.portfolio.profitable(p, before))
            self.assertEqual(f.order_size(gold, d, before, 0.16, budget, p), (0, "浮盈或间距"))
            self.assertTrue(self.portfolio.profitable(p, reached))
            self.assertEqual(f.order_size(gold, d, reached, 0.16, budget, p), (1, "OK"))

    def test_old_line_first_and_sl_until_it_moves(self):
        f.CONFIG["first_price_atr"] = 3  # 自定义更晚的首价保护，跟踪已经启动仍可能是初始线。
        for d in f.DIRECTIONS:
            for started in (False, True):
                p = self.position(d)
                p.trail(100 + (4 if started else 3) * d, 10)
                self.assertEqual(p.trailing, started)
                self.assertEqual(p.initial, p.stop)
                old = p.extreme
                p.trail(p.initial - d, 0.1)
                self.assertEqual((p.stop, p.extreme, p.target, p.reason), (p.initial, old, 0, "SL"))

    def test_rounding_and_shrinking_atr_can_trigger_immediately(self):
        for d in f.DIRECTIONS:
            p = self.position(d)
            p.trail(100 + 8 * d, 2.1)  # 候选 102.75 或 97.25，向保护外侧取整。
            self.assertEqual((p.first_protected, p.trailing, p.stop), (True, True, 100 + 2 * d))
            p.trail(100 + 9 * d, 6)
            self.assertEqual((p.stop, p.extreme), (100 + 2 * d, 100 + 9 * d))
            p.trail(100 + 5 * d, 1.2)
            self.assertEqual((p.stop, p.reason, p.target), (100 + 6 * d, "TS", 0))
            gold = f.contract_spec("au2610", "20260701", 1, 2000)
            p = f.Position(gold, d, 100, 0.02)
            p.trail(100 + 0.10 * d, 0.03)
            self.assertEqual(p.stop, round(100 + 0.02 * d, 2))

    def test_independent_stop_start_and_trail_parameters(self):
        f.CONFIG.update(stop_atr=1.5, first_price_atr=2.75, trail_start_atr=3, trail_atr=1)
        for d in f.DIRECTIONS:
            p = self.position(d)
            p.trail(100 + 5 * d, 1)
            self.assertEqual(p.stop, 100 - 3 * d)
            p.trail(100 + 6 * d, 3)
            self.assertEqual(p.stop, 100 + 3 * d)
            p.trail(100 + 7 * d, None)
            self.assertEqual(p.stop, 100 + 4 * d)
            self.assertEqual(p.first_atr, 2)

    def test_protection_parameters_checked_before_accessing_sdk(self):
        invalid = (0, -1, float("inf"), float("nan"), True, "1.25")
        for key, values in (
            ("first_price_atr", invalid),
            ("preclose_loss_atr", invalid),
            ("preclose_minutes", (0, -1, 90, 5.0, True, None)),
        ):
            for value in values:
                with self.subTest(key=key, value=value), patch.dict(f.CONFIG, {key: value}):
                    with self.assertRaisesRegex(ValueError, key):
                        Simulation()
                    with self.assertRaisesRegex(ValueError, key):
                        reporting.run_backtest(f)
        with patch.dict(f.CONFIG, preclose_minutes=10, preclose_loss_atr=1, trail_start_atr=0):
            f.validate_protection()
            self.assertTrue(f._preclose(T.replace(hour=2, minute=20), "0230"))
            self.assertFalse(f._preclose(T.replace(hour=2, minute=25), "0230"))
            self.assertTrue(f._preclose(T.replace(hour=23, minute=55), "0005"))

    def test_preclose_only_at_session_end_and_at_first_atr_threshold(self):
        sessions = {"au2610": (2, 25), "ru2609": (22, 55), "jd2609": None, CODE: (22, 55)}
        for d in f.DIRECTIONS:
            hour = f.Trend(T, 1000, 1000, 50, d, d, 20, 0, {}, {}, {}, 0)
            for code, night in sessions.items():
                spec = f.contract_spec(code, "20260701", 50, 2000)
                for hm in ((10, 10), (11, 25), (14, 54), (14, 55), (14, 56), (22, 55), (2, 25)):
                    with self.subTest(d=d, code=code, hm=hm):
                        p = f.Position(spec, d, 1000, 4 * spec.tick)
                        p.increase(0, 2, 1000, 4 * spec.tick)
                        p.increase(0, 2, 1000 + 2 * d * spec.tick, 4 * spec.tick)
                        stamp = T.replace(hour=hm[0], minute=hm[1])
                        close = round(1000 - 3 * d * spec.tick, 2)
                        bar = f.Bar(stamp, 1000, max(1000, close), min(1000, close), close, 1, 1)
                        # 逆向两跳时，距均价已达三跳，距首价仍差一跳。盘中高低点不触发。
                        p.review(hour, [bar._replace(close=round(close + d * spec.tick, 2))])
                        self.assertIsNone(p.target)
                        p.review(hour, [bar])
                        if hm == (14, 55) or hm == night:
                            self.assertEqual((p.target, p.reason, p.qty), (0, "GB", 4))
                        else:
                            self.assertIsNone(p.target)

    def test_preclose_preserves_exit_priority_and_skips_trailing(self):
        stamp = T.replace(hour=14, minute=55)
        for d in f.DIRECTIONS:
            hour = f.Trend(T, 100 - d, 100, 2, -d, d, 20, 0, {}, {}, {}, 0)
            bars = [f.Bar(stamp - i * M, 100, 101, 99, 100, 1, 1) for i in range(5, 0, -1)]
            bars.append(f.Bar(stamp, 100, 103, 97, 100 - 3 * d, 1, 1))
            p = self.position(d, atr=4)
            p.review(None, bars)
            p.review(hour, [])
            self.assertIsNone(p.target)
            p.increase(1, 2, 100 + d, 4)
            p.review(hour, bars)
            self.assertEqual((p.target, p.reason), (6, "RED"))
            p.review(hour, bars)
            self.assertEqual((p.target, p.reason), (6, "RED"))
            p.review(hour._replace(time=T + 60 * M), bars)
            self.assertEqual((p.target, p.reason), (0, "TF"))
            p = self.position(d, atr=4)
            p.review(hour._replace(s10=-d), bars)
            self.assertEqual((p.target, p.reason), (0, "REV"))
            p = self.position(d, atr=4)
            p.trail(p.initial, 4)
            p.review(hour, bars)
            self.assertEqual((p.target, p.reason), (0, "SL"))
            p = self.position(d, atr=4)
            p.trail(100 + 8 * d, 4)
            p.review(hour, bars)
            self.assertTrue(p.trailing)
            self.assertIsNone(p.target)
            p.trail(bars[-1].close, 4)
            self.assertEqual((p.target, p.reason), (0, "FP"))
            with patch.dict(f.CONFIG, preclose_loss_atr=1):
                p = self.position(d, atr=4)
                p.review(hour, bars)
                self.assertIsNone(p.target)
                p.review(hour, [bars[-1]._replace(close=100 - 4 * d)])
                self.assertEqual((p.target, p.reason), (0, "GB"))

    def test_preclose_waits_for_fresh_quote_and_partial_execution(self):
        stamp = T.replace(hour=14, minute=55)
        second = timedelta(seconds=1)
        for d in f.DIRECTIONS:
            for terminal_first in (True, False):
                self.reset_simulation()
                sim = self.sim
                sim.on_tick(tick(stamp - M))
                sim.submit(self.b.request(self.s, d, 3, 1000, "B", 0, 4, stamp - M))
                sim.fill(1, 3, 1000)
                pos = self.b.positions[CODE]
                series = self.portfolio.markets[CODE].series
                series.hour = f.Trend(T, 1000, 1000, 10, d, d, 20, 0, {}, {}, {}, 0)
                sim.on_tick(tick(stamp - second, 1000 - 3 * d))
                self.assertIsNone(pos.target)
                sim.on_tick(tick(stamp, code="p2701"))  # 其他月份只封线，不能用旧报价。
                self.assertEqual((pos.target, pos.reason, pos.qty), (0, "GB", 3))
                sim.on_tick(tick(stamp + second, bid_price1=0, ask_price1=0))
                self.assertEqual(len(sim.orders), 1)
                sim.on_tick(tick(stamp + 2 * second, 1000 + d))
                order = sim.by_id[2]
                self.assertEqual((order.reason, order.qty, order.price), ("GB", 3, 1000 - d))
                done = SimpleNamespace(
                    order_id=2, instrument_id=CODE, traded_volume=1, status="部成部撤"
                )
                if terminal_first:
                    sim.on_order(done)
                    self.assertEqual(pos.qty, 3)
                else:
                    sim.fill(2, 1, 1000)
                    self.assertEqual(pos.qty, 2)
                sim.on_tick(tick(stamp + 3 * second))
                self.assertEqual(len(sim.orders), 2)
                if terminal_first:
                    sim.fill(2, 1, 1000)
                else:
                    sim.on_order(done)
                sim.fill(2, 1, 1000)  # 重复成交回报不能扣第二次。
                self.assertEqual((pos.qty, pos.target), (2, 0))
                sim.on_tick(tick(stamp + 4 * second))
                self.assertEqual((sim.by_id[3].reason, sim.by_id[3].qty), ("GB", 2))
                sim.fill(3, 2, 1000)
                self.assertFalse(self.b.positions or self.b.pending)
                sim.finish()
                fills = self.portfolio.report.data()["trades"][0]["fills"]
                self.assertEqual([e["reason"] for e in fills], ["突破", "长休市前降险", "长休市前降险"])

    def test_first_price_protection_snapshot_and_gap_fill(self):
        for d in f.DIRECTIONS:
            self.reset_simulation()
            self.sim.on_tick(tick())
            self.sim.submit(self.b.request(self.s, d, 2, 1000, "B", 0, 4, T))
            self.sim.fill(1, 2, 1000)
            self.sim.on_tick(tick(T + M, 1000 + 5 * d))
            snapshot = reporting.BacktestReport()
            snapshot.record(self.portfolio)
            held = snapshot.days[0]["holdings"][0]
            self.assertEqual(
                (held["first_protected"], held["trailing"], held["stop"]), (True, False, 1000)
            )
            self.sim.on_tick(tick(T + 2 * M, 1000 - 2 * d))
            self.assertEqual((self.sim.by_id[2].reason, self.b.positions[CODE].qty), ("FP", 2))
            self.sim.fill(2, 2, 1000 - 3 * d)
            self.sim.finish()
            trade = self.portfolio.report.data()["trades"][0]
            self.assertEqual(trade["net"], -68)  # 实际逆向三跳 × 两手 × 10 元，另计 8 元费用。
            event = trade["fills"][-1]
            self.assertEqual(
                (event["reason"], event["stop"], event["price"]), ("首价保护", 1000, 1000 - 3 * d)
            )
            self.assertTrue(event["first_protected"])
            self.assertFalse(event["trailing"])

    def test_gold_and_rubber_preclose_use_night_bar_then_shfe_close_limits(self):
        def check_night(code, h, minute, base, atr, d):
            stamp = T.replace(hour=h, minute=minute)
            day = "20260701" if h == 2 else "20260702"
            self.reset_simulation()
            sim = self.sim
            step = f.PRODUCTS[code[:-4]].tick_size

            def quote(when, last):
                return tick(
                    when,
                    last,
                    code,
                    day,
                    bid_price1=last - step,
                    ask_price1=last + step,
                    upper_limit_price=2 * base,
                )

            sim.on_tick(quote(stamp - M, base))
            market = self.portfolio.markets[code]
            sim.submit(self.b.request(market.spec, d, 3, base, "B", 0, atr, stamp - M))
            sim.fill(1, 3, base)
            market.series.hour = f.Trend(
                stamp.replace(minute=0), base, base, atr, d, d, 20, 0, {}, {}, {}, 0
            )
            sim.on_tick(quote(stamp - timedelta(seconds=1), round(base - d * 0.75 * atr, 2)))
            active = SimpleNamespace(td_close_available=1, yd_close_available=2)
            sim.get_position = Mock(return_value=SimpleNamespace(long=active, short=active))
            sim.on_tick(quote(stamp, base))  # 新报价已回到首价，决策只看刚收完的分钟。
            self.assertEqual((sim.by_id[2].reason, sim.by_id[2].qty), ("GB", 1))
            sim.fill(2, 1, base - d * step)
            active.td_close_available = 0
            sim.on_tick(quote(stamp + timedelta(seconds=1), base))
            self.assertEqual((sim.by_id[3].reason, sim.by_id[3].qty), ("GB", 2))
            sim.fill(3, 2, base - d * step)
            self.assertFalse(self.b.positions or self.b.pending)
            self.assertEqual(self.b.fills["GB", None, d], 3)
            self.assertEqual(self.portfolio.day, day)

        for d in f.DIRECTIONS:
            with self.subTest(d=d, product="au"):
                check_night("au2610", 2, 25, 900, 0.08, d)
            with self.subTest(d=d, product="ru"):
                check_night("ru2609", 22, 55, 15000, 20, d)

    def test_partial_add_reduce_day_and_round_do_not_move_anchor(self):
        for d in f.DIRECTIONS:
            sim = Simulation()
            first = datetime(2026, 11, 20, 14, 55)
            code = "p2705"
            sim.on_tick(tick(first, code=code))
            book = sim.portfolio.book
            spec = sim.portfolio.markets[code].spec
            order = book.request(spec, d, 6, 1000 + 2 * d, "B", 0, 2, first)
            sim.submit(order)
            sim.fill(1, 2, 1000)
            sim.fill(1, 4, 1000 + d, "2")
            p = book.positions[code]
            self.assertEqual(
                (p.first_price, p.first_atr, p.last_price, p.batches), (1000, 2, 1000 + d, [6])
            )
            p.trail(1000 + 4 * d, 3)
            self.assertTrue(p.trailing)
            p.trail(1000 + 20 * d, 2)
            stop = p.stop
            add = book.request(spec, d, 3, 1000 + 16 * d, "P", 1, 7, first)
            sim.submit(add)
            sim.fill(2, 3, 1000 + 16 * d)
            self.assertEqual((p.last_price, p.last_atr, p.stop), (1000 + 16 * d, 7, stop))
            p.frozen, p.reason, p.target = True, "RED", 6
            sim.manage(code, True)
            sim.fill(3, 3, 1000 + 16 * d)
            self.assertTrue(p.reduced)
            self.assertIsNone(p.target)
            sim.on_tick(tick(first.replace(hour=21, minute=0), 1000 + 17 * d, code, "20261123"))
            self.assertEqual(
                (p.first_price, p.first_atr, p.extreme, p.stop), (1000, 2, 1000 + 20 * d, stop)
            )
            self.assertTrue(p.trailing)
            sim.on_tick(tick(first.replace(hour=21, minute=1), stop, code, "20261123"))
            sim.fill(4, 6, stop)
            self.assertNotIn(code, book.positions)
            order = book.request(spec, -d, 1, 900, "B", 0, 5, sim.portfolio.now)
            sim.submit(order)
            sim.fill(5, 1, 900)
            q = book.positions[code]
            self.assertEqual(
                (q.first_price, q.first_atr, q.extreme, q.stop, q.trailing),
                (900, 5, 900, 900 + 10 * d, False),
            )
            self.assertFalse(q.first_protected)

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

    def test_pullback_expires(self):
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
            f.V2().submit(None)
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
            tempfile.TemporaryDirectory() as folder,
            patch.object(reporting, "__file__", str(Path(folder) / "reports_v2.py")),
            patch.dict(sys.modules, modules),
            patch.dict(os.environ, QUANTFAIR_ACCESS_KEY="test", QUANTFAIR_ACCESS_SECRET="example"),
        ):
            reporting.run_backtest(f)
        self.assertTrue(calls["strategy_cls"].backtest_enabled)
        self.assertEqual(calls["initial_capital"], 3_000_000)
        self.assertEqual((calls["start_date"], calls["end_date"]), (reporting.REPLAY_FROM, f.END))
        params = calls["strategy_params"]
        self.assertEqual(params.exchange.split(";"), ["SHFE"] * 17 + ["DCE"] * 6)
        self.assertEqual(params.instrument_id.split(";"), list(f.contracts()))

    def test_midnight_client_hours_and_night_ends(self):
        start = T.replace(hour=21)
        for p, length in {"au": 330, "ru": 120, "jd": 0, "p": 120}.items():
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
        candidates = {CODE: low, "p2701": high, "jd2609": low}
        for group in (candidates, dict(reversed(candidates.items()))):
            self.assertEqual(f.previous_leaders(group, "20260702"), {"p": "p2701", "jd": "jd2609"})
        high.volume = low.volume
        self.assertEqual(f.previous_leaders(candidates, "20260702")["p"], CODE)
        high.volume += 1
        high.stamp -= M
        self.assertEqual(f.previous_leaders(candidates, "20260702")["p"], CODE)

    def test_previous_day_only_and_no_spliced_months(self):
        yesterday = T.replace(hour=14, minute=59) - timedelta(days=1)
        self.sim.on_tick(tick(yesterday, price=1010))
        self.sim.on_tick(tick(yesterday, price=1000, code="p2701"))
        self.sim.on_tick(tick(T, price=1500, code="p2701", oi=500000, volume=999999))
        self.assertEqual(self.portfolio.main, {"p": CODE})
        self.assertEqual(self.portfolio.markets[CODE].series.minutes[-1].close, 1010)
        self.assertEqual(self.portfolio.markets["p2701"].series.minutes[-1].close, 1000)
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
            self.assertEqual(book.cooldown["p"], T)
            book.attribution.mark(book, "20260701")
            self.assertAlmostEqual(
                sum(row.net for row in book.attribution.rows.values()), book.cash - 3_000_000
            )
            sim.finish()
            data = sim.portfolio.report.data()
            (trade,) = data["trades"]
            self.assertEqual([e["left"] for e in trade["fills"]], [3, 5, 6, 5, 0])
            opening, closing = ("买入", "卖出") if direction > 0 else ("卖出", "买入")
            self.assertEqual([e["order_side"] for e in trade["fills"]], [opening] * 3 + [closing] * 2)
            self.assertAlmostEqual(trade["net"], book.equity - 3_000_000)
            self.assertAlmostEqual(trade["fees"], book.fees)
            self.assertEqual(trade["side"], f.side(direction))
            self.assertAlmostEqual(data["days"][0]["net"]["p" + f.side(direction)], trade["net"])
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
            self.portfolio.main = {"p": CODE}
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
        self.assertEqual(report["days"][0]["net"]["p多"], -4)
        self.assertIn("期末仍有持仓", "".join(report["warnings"]))

    def test_blank_trade_id_allows_partial_fills_and_deduplicates_after_completion(self):
        self.sim.on_tick(tick())
        request = self.b.request(self.s, 1, 3, 1000, "B", 0, 2, T)
        self.sim.submit(request)
        self.sim.on_order(
            SimpleNamespace(order_id=1, instrument_id=CODE, traded_volume=2, status="部成部撤")
        )
        self.assertFalse(self.b.positions)
        with self.assertRaisesRegex(ValueError, "无效成交"):
            self.sim.fill(1, 3, 1000, "")
        self.assertFalse(self.b.positions)
        self.sim.fill(1, 1, 1000, "")
        self.assertIn(request.ref, self.b.pending)
        self.sim.fill(1, 1, 1000, "")
        self.assertFalse(self.b.pending)
        self.sim.fill(1, 1, 1000, "")
        self.assertEqual((self.b.positions[CODE].qty, self.b.fees), (2, 4))
        self.assertEqual(len(self.b.executions), 2)

    def test_terminal_report_cannot_change_holdings_and_duplicates_are_ignored(self):
        self.sim.on_tick(tick())
        order = self.b.request(self.s, -1, 3, 1000, "P", 0, 2, T)
        self.sim.submit(order)
        done = SimpleNamespace(order_id=1, instrument_id=CODE, traded_volume=3, status="全部成交")
        self.sim.on_order(done)
        self.sim.on_order(done)
        self.assertEqual((self.b.fees, self.b.positions), (0, {}))
        self.assertIn(order.ref, self.b.pending)
        self.sim.fill(1, 1, 1000, "A")
        self.sim.fill(1, 1, 1000, "A")
        self.sim.fill(1, 2, 999, "B")
        self.sim.on_order(done)
        self.sim.fill(1, 2, 999, "B")
        self.assertFalse(self.b.pending or self.sim.by_id)
        self.assertEqual((self.b.positions[CODE].qty, self.b.fees), (3, 6))
        self.assertEqual(
            (self.b.positions[CODE].first_price, self.b.positions[CODE].last_price), (1000, 999)
        )

    def test_conflicting_terminal_reports_keep_reservation(self):
        self.sim.on_tick(tick())
        order = self.b.request(self.s, 1, 3, 1000, "P", 0, 2, T)
        self.sim.submit(order)
        self.sim.on_order(
            SimpleNamespace(order_id=1, instrument_id=CODE, traded_volume=2, status="部成部撤")
        )
        with self.assertRaisesRegex(RuntimeError, "委托与成交不一致"):
            self.sim.on_cancel(SimpleNamespace(order_id=1, instrument_id=CODE, cancel_volume=3))
        self.assertIn(order.ref, self.b.pending)
        self.assertEqual(order.expected, 2)
        self.assertFalse(self.b.positions)
        self.sim.fill(1, 2, 1000)
        self.assertFalse(self.b.pending)

    def test_synchronous_blank_callback_after_completion_does_not_reopen_order(self):
        self.sim.on_tick(tick())

        def send_order(**kwargs):
            event = SimpleNamespace(order_id=42, instrument_id=CODE, volume=2, price=1000)
            self.sim.on_trade(event)
            self.sim.on_trade(event)
            return event.order_id

        self.sim.send_order = send_order
        self.sim.submit(self.b.request(self.s, -1, 2, 1000, "B", 0, 2, T))
        self.assertEqual((self.b.positions[CODE].qty, self.b.fees), (2, 4))
        self.assertFalse(self.b.pending or self.sim.by_id)

    def test_report_roll_uses_same_contract_and_ignores_missing_close(self):
        end = T.replace(hour=15)
        for i, (old, new) in enumerate([(1000, 1600), (1010, 1500), (1030, 1470)]):
            stamp = end + timedelta(days=i)
            self.sim.on_tick(tick(stamp, old, CODE, oi=30000 if i == 0 else 10000))
            self.sim.on_tick(tick(stamp, new, "p2701", oi=20000))
        self.sim.on_tick(tick(T + timedelta(days=5), 1400, "p2701"))
        self.sim.finish()
        days = self.portfolio.report.days
        self.assertEqual(days[0]["market"], {})
        self.assertAlmostEqual(days[1]["market"]["p"], 0.01)
        self.assertEqual(days[2]["leaders"]["p"], "p2701")
        self.assertAlmostEqual(days[2]["market"]["p"], -0.02)
        self.assertEqual(days[3]["market"], {})

    def test_report_turns_neutral_and_reselection(self):
        report = self.portfolio.report
        self.sim.on_tick(tick())
        self.portfolio.main = {"p": CODE}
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
            report.record_hour("20260701", "p2701", bar, hour)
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
        self.portfolio.main = {"p": CODE}
        report.begin_day(self.portfolio)
        bar.time += timedelta(days=1)
        report.record_hour("20260702", CODE, bar, None)
        self.assertEqual(len(report.hours[-1]), 4)
        self.assertEqual(len(report.turns), 6)
        bar.time += 60 * M
        hour.time = bar.time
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
            "reports_v2": None,
            "fetch_data_v2": None,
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
                V2_OPEN_REPORT="0",
            ),
        ):
            root = Path(folder)
            (root / "self_strategy").mkdir()
            shutil.copy(src / "configs_v2.py", root)
            shutil.copy(f.__file__, root / "self_strategy/V2.py")
            sys.modules.pop("configs_v2")
            client = importlib.import_module("self_strategy.V2")
            self.assertIsNone(client.V2().portfolio.report)
            self.assertFalse(client.V2().backtest_enabled)
            self.assertEqual(Path(sys.modules["configs_v2"].__file__).parent, root)
            shutil.copy(src / "fetch_data_v2.py", root)
            sys.modules.pop("fetch_data_v2")
            shutil.copy(src / "reports_v2.py", root)
            runpy.run_path(str(root / "reports_v2.py"), run_name="__main__")
            engine = modules["pythongo.backtesting.engine"].run
            lab = engine.call_args.kwargs["strategy_cls"]
            self.assertEqual(Path(sys.modules["fetch_data_v2"].__file__).parent, root)
            self.assertIsInstance(lab, client.V2)
            self.assertTrue(lab.backtest_enabled)
            self.assertIsNotNone(lab.portfolio.report)
            self.assertFalse((root / "backtest_reports").exists())
            # 四文件同级时，直接执行策略文件也只创建一个模拟实例。
            shutil.copy(src / "strategies_v2.py", root)
            sys.modules.pop("reports_v2")
            engine.reset_mock()
            runpy.run_path(str(root / "strategies_v2.py"), run_name="__main__")
            engine.assert_called_once()
            lab = engine.call_args.kwargs["strategy_cls"]
            self.assertTrue(lab.backtest_enabled)
            self.assertEqual(type(lab).__name__, "V2")
            self.assertIsNotNone(lab.portfolio.report)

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
            self.assertEqual(row["net"], {"p" + f.side(direction): 48})
            self.assertEqual(row["equity"], 3000048)
            self.assertEqual(row["holdings"][0]["floating"], 50)
            self.assertEqual(data["trades"][0]["fills"][0]["day"], row["day"])
            self.assertAlmostEqual(data["maxDD"], 2 / 3_000_000)
            self.assertEqual(data["maxDDDay"], "20260702")
            self.assertEqual(data["maxLossDay"], "20260702")
            self.assertEqual(row["drawdown"], 0)

    def test_report_peak_drawdown_and_largest_amount_can_fall_on_different_days(self):
        # 第一天回撤 10%，第二天只回撤 8%，但回吐的金额更大。第三天持平不改日期。
        for day, values in (
            ("20260701", (2_700_000, 3_000_000)),
            ("20260702", (5_000_000, 4_600_000)),
            ("20260703", (4_600_000,)),
        ):
            self.portfolio.change_day(day)
            for equity in values:
                self.b.cash = equity
                self.portfolio.revalue()
        self.portfolio.daily_summary()
        data = self.portfolio.report.data()
        self.assertAlmostEqual(data["maxDD"], 0.10)
        self.assertEqual(data["maxDDDay"], "20260701")
        self.assertEqual((data["maxLoss"], data["maxLossDay"]), (400_000, "20260702"))
        self.assertEqual([d["drawdown"] for d in data["days"]], [0, 0, 0])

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
            patch.object(reporting, "__file__", str(Path(folder) / "V2.py")),
            patch.dict(sys.modules, modules),
            patch.dict(
                os.environ,
                QUANTFAIR_ACCESS_KEY="fake_key",
                QUANTFAIR_ACCESS_SECRET="fake_secret",
                V2_OPEN_REPORT="1",
            ),
            patch.dict(f.CONFIG, max_adds=1),
            patch("webbrowser.open") as browser,
        ):
            parameters = f.CONFIG.copy()
            reporting.run_backtest(f)
            self.assertEqual(f.CONFIG, parameters)
            (report,) = (Path(folder) / "backtest_reports").glob("V2_au_ag_ru_jd_p_*.html")
            self.assertRegex(report.name, r"^V2_au_ag_ru_jd_p_\d{8}_\d{6}_\d{6}\.html$")
            browser.assert_called_once_with(report.resolve().as_uri())
            html = report.read_text(encoding="utf-8")
            self.assertNotIn("fake_key", html)
            self.assertNotIn("fake_secret", html)
            self.assertNotIn("fake_key", self.output.getvalue())
            self.assertNotIn("fake_secret", self.output.getvalue())
            data = json.loads(html.split('id="report-data">')[1].split("</script>")[0])
            self.assertEqual([d["day"] for d in data["days"]], ["20260701"])
            self.assertIsNone(data["maxDDDay"])
            self.assertIsNone(data["maxLossDay"])
            self.assertIn("权益回撤仅供复盘", html)
            self.assertIn("权益回撤仅供复盘", self.output.getvalue())
            self.assertIn("首价保护1.25 ATR", self.output.getvalue())
            self.assertIn("长休市前5分钟逆向0.75 ATR降险", self.output.getvalue())
            for retired in ("回撤减半", "回撤停止", "首次停止日"):
                self.assertNotIn(retired, html)
                self.assertNotIn(retired, self.output.getvalue())
            self.assertIsNone(data["sharpe"])
            self.assertIn("没有成交", "".join(data["warnings"]))
            self.assertEqual(data["settings"]["max_adds"], 1)
            self.assertEqual(data["settings"]["min_score"], 75)
            self.assertNotIn(
                "</script><script>bad", reporting.report_html({"data": "</script><script>bad"})
            )
            browser.reset_mock()
            os.environ["V2_OPEN_REPORT"] = "0"
            reporting.run_backtest(f)
            browser.assert_not_called()
            self.assertEqual(len(list(report.parent.glob("*.html"))), 2)

    def test_report_filename_follows_selected_products(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(reporting, "__file__", str(Path(folder) / "reports_v2.py")),
            patch.dict(os.environ, V2_OPEN_REPORT="0"),
            patch.object(reporting, "datetime") as clock,
        ):
            clock.now.return_value = datetime(2026, 12, 29, 18, 34, 41, 616172)
            for codes in (("au", "ru"), ("jd", "p"), ("ru", "au")):
                report = Mock(days=[T])
                report.data.return_value = {"products": {p: reporting.PRODUCT_NAMES[p] for p in codes}}
                path = reporting.save_report(SimpleNamespace(report=report))
                self.assertEqual(path.name, f"V2_{codes[0]}_{codes[1]}_20261229_183441_616172.html")
                self.assertTrue(path.is_file())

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
        f.CONFIG["capital"] = 100_000
        self.reset_simulation()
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

    def test_six_calendar_months_synthetic_ticks(self):
        """跨整个默认区间，用人工工作日和报价检查换月、预热与期末记账，不测收益。"""
        day = datetime.fromisoformat(reporting.REPLAY_FROM)
        leaders = set()
        while day < datetime.fromisoformat(f.END):
            if day.weekday() < 5:
                month = "2609" if day.month < 7 else "2701" if day.month < 11 else "2705"
                code = "p" + month
                for minute in range(60):
                    price = 1000 + day.day + minute // 10
                    stamp = day.replace(hour=9, minute=minute, second=59)
                    self.sim.on_tick(tick(stamp, price, code, volume=minute * 100 + 100))
                self.sim.on_tick(tick(day.replace(hour=15), price, code, volume=20000))
                if "p" in self.portfolio.main:
                    leaders.add(self.portfolio.main["p"])
            day += timedelta(days=1)
        self.assertEqual(leaders, {CODE, "p2701", "p2705"})
        self.assertEqual(self.portfolio.day, "20261221")
        self.assertEqual(set(self.b.attribution.windows), {"前段", "末段"})
        self.assertGreater(len(self.portfolio.markets["p2701"].series.history), 60)
        self.assertGreater(len(self.portfolio.activity), 0)
        self.sim.on_stop()

    def test_budget_limits_and_remaining_stop_risk(self):
        budget = f.Budget(100_000, 100_000, 0, 0, 0, 1)
        for d in f.DIRECTIONS:
            limits = {}
            self.assertEqual(f.order_size(self.s, d, 1000, 2, budget, limits=limits), (13, "OK"))
            self.assertEqual(
                limits,
                {
                    "单笔上限": 50,
                    "首仓保证金": 13,
                    "品种保证金": 20,
                    "组合保证金": 40,
                    "现金留存": 60,
                    "品种风险": 23,
                    "产业链风险": 31,
                    "组合风险": 62,
                },
            )
            self.assertEqual(f.size_note(limits, 13, "OK"), "首仓保证金")
            # 以限价重估原有 13 手。品种上限一共 20 手，不能再加 20 手。
            p = self.position(d, 1000 - 20 * d, qty=13)
            p.stop = 1000 - 4 * d
            self.assertEqual(f.order_size(self.s, d, 1000, 2, budget, p), (7, "OK"))
            # 每手从市价到保护价的回吐为 40 元，另加 24 元成本，整笔浮盈不抵扣。
            self.assertEqual(f._risk(self.s, d, 1000, p.stop), 64)
            # 组合预算只剩 18 手，扣掉本仓 13 手后恰好还能加 5 手。
            remaining = budget._replace(risk=4000 - 18 * 64)
            self.assertEqual(f.order_size(self.s, d, 1000, 2, remaining, p), (5, "OK"))
            self.assertEqual(f.order_size(self.s, d, 1000, 2, budget._replace(available=11_500))[0], 1)
            self.assertEqual(
                f.order_size(self.s, d, 1000, 2, budget._replace(margin=58_501)), (0, "保证金")
            )
            self.assertEqual(f.order_size(self.s, d, 1000, 2, budget._replace(chain=1936))[0], 1)
            self.assertEqual(
                f.order_size(self.s, d, 1000, 2, budget._replace(risk=3937)), (0, "止损风险预算")
            )
            self.assertEqual(f.order_size(self.s, d, 1000, 2, budget._replace(factor=0)), (0, "暂停"))

    def test_pending_margin_chain_and_partial_with_actual_fills(self):
        for d in f.DIRECTIONS:
            self.reset_simulation()
            b = self.b
            r = b.request(self.s, d, 6, 1000, "B", 0, 2, T)
            same_chain = self.s._replace(code="p2701")
            before = b.budget(same_chain)
            self.assertEqual(
                (before.margin, before.available, before.risk, before.chain), (9000, 2_991_000, 384, 384)
            )
            self.assertEqual(b.budget(self.s._replace(chain="eggs")).chain, 0)
            b.fill(r, 2, 1000, 4, T)
            self.portfolio.revalue()
            self.assertEqual(
                b.budget(same_chain), before._replace(equity=2_999_996, available=2_990_996)
            )
            self.assertEqual(b.budget(self.s).risk, 4 * 64)
            # 在途平仓不提前释放存量。
            b.pending.pop(r.ref)
            b.request(self.s, d, 1, 1000, "SL", None, 2, T)
            self.assertEqual((b.budget(same_chain).margin, b.budget(same_chain).risk), (3000, 128))

    def test_palm_oil_capacity_from_guide_at_fixed_equity(self):
        # 对照策略说明的手数算例。多空报价不同，按保证金计算的可加手数也不同。
        spec = f.contract_spec(CODE, "20260701", 5000, 10000)
        for d, extra in ((1, 26), (-1, 27)):
            book = f.Book()
            limits = {}
            qty, reason = f.order_size(spec, d, 8000, 45, book.budget(spec), limits=limits)
            self.assertEqual((qty, reason, f.size_note(limits, qty, reason)), (48, "OK", "品种风险"))
            position = book.positions[CODE] = f.Position(spec, d, 8000, 45)
            position.increase(0, qty, 8000, 45)
            self.assertEqual(f._risk(spec, d, 8000, position.stop), 924)
            position.trail(8000 + d * 200, 45)
            position.trail(8000 + d * 100, 45)
            self.assertEqual(position.stop, 8000 + d * 87)
            book.margin = f._margin(spec, d, position.mark) * qty
            book.available = book.equity - book.margin
            limits = {}
            lots, reason = f.order_size(spec, d, position.mark, 45, book.budget(spec), position, limits)
            self.assertEqual((lots, reason), (extra, "OK"))
            self.assertEqual(f.size_note(limits, lots, reason), "品种保证金")
            self.assertEqual(limits["递减取整"], 32)

    def test_guide_example_first_entry_two_adds_and_protection(self):
        # 第 2.4 节沿用 V1 的入场价和加仓价，用 V2 参数逐步复算，多空镜像。
        spec = f.contract_spec(CODE, "20260701", 1000, 5000)
        for d in f.DIRECTIONS:
            book = f.Book()
            limits = {}
            qty, reason = f.order_size(spec, d, 3000, 20, book.budget(spec), limits=limits)
            self.assertEqual(
                (qty, reason, limits["首仓保证金"], limits["品种风险"]), (50, "OK", 133, 106)
            )
            pos = book.positions[CODE] = f.Position(spec, d, 3000, 20)
            pos.increase(0, qty, 3000, 20)
            for move, line in ((24, -40), (25, 0), (39, 0), (40, 0), (60, 10)):
                pos.trail(3000 + d * move, 20)
                self.assertEqual(pos.stop, 3000 + d * line)
            # 在 V1 原算例的极值处试算，2.5 ATR 跟踪使保本条件最多允许 16 手。
            price = 3000 + d * 30
            self.assertEqual(f.order_size(spec, d, price, 20, book.budget(spec), pos), (16, "OK"))
            pos.trail(3000 + d * 70, 20)
            self.assertEqual(pos.stop, 3000 + d * 20)
            for layer, move, lots, net in ((1, 30, 33, 4708), (2, 40, 16, 1124)):
                price = 3000 + d * move
                pos.trail(price, 20)
                book.margin = f._margin(spec, d, price) * pos.qty
                book.available = book.equity - book.margin
                self.assertEqual(f.order_size(spec, d, price, 20, book.budget(spec), pos), (lots, "OK"))
                pos.increase(layer, lots, price, 20)
                self.assertAlmostEqual(
                    (d * (pos.stop - pos.avg) * spec.mult - f._cost(spec)) * pos.qty, net
                )
            pos.trail(3000 + d * 20, 20)
            self.assertEqual((pos.qty, pos.reason, pos.target), (99, "TS", 0))

    def test_add_requires_new_profit_spacing_decreasing_and_breakeven(self):
        budget = self.b.budget(self.s)
        for d in f.DIRECTIONS:
            p = self.position(d, 1000)
            self.assertEqual(f.order_size(self.s, d, 1000 - d, 2, budget, p), (0, "浮盈或间距"))
            self.assertEqual(f.order_size(self.s, d, 1000 + 3 * d, 2, budget, p), (0, "未保本"))
            p.trail(1000 + 20 * d, 2)
            self.assertEqual(f.order_size(self.s, d, 1000 + 18 * d, 2, budget, p), (4, "OK"))
            p.increase(1, 4, 1000 + 18 * d, 6)
            self.assertEqual(f.order_size(self.s, d, 1000 + 20 * d, 2, budget, p), (0, "浮盈或间距"))
            self.assertEqual(f.order_size(self.s, d, 1000 + 21 * d, 2, budget, p), (2, "OK"))
            p.increase(2, 2, 1000 + 21 * d, 2)
            self.assertEqual(f.order_size(self.s, d, 1000 + 25 * d, 2, budget, p), (0, "禁止加仓"))
            p = self.position(d, 1000)
            p.trail(1000 + 20 * d, 2)
            p.increase(1, 1, 1000 + 18 * d, 2)
            self.assertEqual(f.order_size(self.s, d, 1000 + 21 * d, 2, budget, p), (0, "递减取整"))
            p = self.position(d, 1000)
            p.stop = 1000 + 4 * d
            # 原仓盈利扣费 96 元，每加一手至少占用 44 元，第三手不能保本。
            self.assertEqual(f.order_size(self.s, d, 1000 + 6 * d, 2, budget, p), (2, "OK"))

    def test_existing_excess_blocks_every_product_then_recovers(self):
        other = f.contract_spec("jd2609", "20260701", 1, 2000)
        for d in f.DIRECTIONS:
            self.reset_simulation()
            p = self.b.positions[CODE] = self.position(d, 1000, atr=45, qty=50)
            self.portfolio.revalue()
            self.assertIsNone(p.target)
            self.assertTrue(self.b.over_limit)
            self.assertEqual(self.b.risk_note(), "保证金或风险超限")
            self.assertEqual(f.order_size(other, d, 1000, 2, self.b.budget(other)), (0, "暂停"))
            p.trail(1000 - 3 * d, 45)
            self.portfolio.revalue()
            self.assertFalse(self.b.over_limit)
            self.assertEqual(self.b.factor, 1)
            self.assertEqual(f.order_size(other, d, 1000, 2, self.b.budget(other)), (50, "OK"))
            for key in ("product_margin", "portfolio_margin", "chain_risk", "portfolio_risk"):
                with patch.dict(f.CONFIG, {key: 0.001}):
                    self.portfolio.revalue()
                    self.assertTrue(self.b.over_limit, key)
                    self.assertEqual(self.b.budget(other).factor, 0)
                self.portfolio.revalue()
                self.assertEqual(self.b.factor, 1)

    def test_daily_loss_pauses_only_until_next_trading_day(self):
        b = self.b
        b.peak = 4_000_000
        for equity, factor in ((2_955_001, 1), (2_955_000, 0), (3_000_000, 0)):
            b.equity = equity
            b.update_risk()
            self.assertEqual(b.factor, factor)
        self.assertTrue(b.paused)
        self.assertEqual(b.risk_note(), "当日亏损暂停开加")
        self.portfolio.change_day("20260702")
        self.assertFalse(b.paused)
        self.assertEqual((b.factor, b.risk_note()), (1, "允许评估开加"))
        self.assertEqual(b.max_loss, 1_045_000)

    def test_drawdown_boundaries_only_change_statistics(self):
        # 令日初权益等于当前权益，排除日亏暂停。每手止损风险 1,224 元。
        for d in f.DIRECTIONS:
            self.reset_simulation()
            b = self.b
            b.peak = 4_000_000
            for loss in (199_999, 200_000, 200_001, 319_999, 320_000, 320_001, 600_000):
                with self.subTest(direction=d, loss=loss):
                    b.cash = b.base = b.peak - loss
                    self.portfolio.revalue()
                    self.assertEqual((b.factor, b.risk_note()), (1, "允许评估开加"))
                    lots = int(b.equity * 0.015 // 1224)
                    self.assertEqual(f.order_size(self.s, d, 1000, 60, b.budget(self.s)), (lots, "OK"))
                    self.assertAlmostEqual(b.max_dd, loss / 4_000_000)
                    self.assertEqual(b.max_loss, loss)
            b.cash = b.peak
            self.portfolio.revalue()
            self.assertAlmostEqual(b.max_dd, 0.15)
            self.assertEqual((b.max_loss, b.risk_note()), (600_000, "允许评估开加"))

    def submit_breakout_below_peak(self, d, peak):
        self.reset_simulation()
        self.sim.on_tick(tick())
        self.portfolio.main = {"p": CODE}
        series = self.portfolio.markets[CODE].series
        series.valid = True
        series.hour = f.Trend(T, 1000, 1000, 45, d, d, 20, 0, {d: 80, -d: 20}, {d: "B"}, {}, 80 * d)
        self.b.peak = peak
        self.portfolio.revalue()
        self.portfolio.reserve(f.Signal(80, CODE, d, "B", 45, T))
        self.sim.on_tick(tick(T + timedelta(seconds=1)))
        self.assertEqual(self.sim.orders[0][1]["volume"], 48)

    def test_partial_fill_crossing_drawdown_keeps_remainder_and_position(self):
        # 盘中高点的 92% 为 2,999,936 元。首批 32 手手续费 64 元，恰好触及原 8% 线。
        for d in f.DIRECTIONS:
            self.submit_breakout_below_peak(d, 3_260_800)
            self.assertLess(self.b.drawdown, 0.08)
            self.sim.fill(1, 32, 1000, "A")
            self.assertAlmostEqual(self.b.drawdown, 0.08)
            self.sim.on_tick(tick(T + timedelta(seconds=2), 1000 - d))
            self.assertGreater(self.b.drawdown, 0.08)
            (order,) = self.b.pending.values()
            self.assertEqual((order.qty, order.done), (48, 32))
            self.assertFalse(self.sim.cancels)
            self.sim.fill(1, 16, 1000, "B")
            position = self.b.positions[CODE]
            self.assertEqual((position.qty, position.target), (48, None))
            self.assertFalse(self.b.pending)
            self.sim.on_tick(tick(T + timedelta(seconds=3), position.initial))
            self.assertEqual((position.reason, self.sim.orders[-1][0]), ("SL", "close"))
            self.sim.fill(2, 48, position.initial)
            self.assertFalse(self.b.positions or self.b.pending)

    def test_deep_drawdown_allows_entry_add_and_strategy_exit_in_both_directions(self):
        for d in f.DIRECTIONS:
            self.submit_breakout_below_peak(d, 4_000_000)
            sim, book = self.sim, self.b
            self.assertEqual(book.max_dd, 0.25)
            # 首仓终态先到，实成分两笔到，重复回报不应改变仓位。
            done = SimpleNamespace(order_id=1, instrument_id=CODE, traded_volume=48, status="全部成交")
            sim.on_order(done)
            self.assertFalse(book.positions)
            sim.fill(1, 24, 1000, "A")
            sim.fill(1, 24, 1000, "A")
            self.assertEqual(book.positions[CODE].qty, 24)
            sim.fill(1, 24, 1000, "B")
            pos = book.positions[CODE]
            self.assertEqual((pos.qty, pos.target), (48, None))
            sim.on_tick(tick(T + timedelta(seconds=50), 1000 + 200 * d))
            self.assertTrue(book.over_limit)
            sim.on_tick(tick(T + timedelta(seconds=59), 1000 + 100 * d))
            self.assertFalse(book.over_limit)
            self.portfolio.reserve(f.Signal(80, CODE, d, "B", 45, T + M))
            sim.on_tick(tick(T + M, 1000 + 100 * d))
            self.assertEqual(sim.orders[1][1]["volume"], 32)
            # 加仓实成先到，终态后到。触及移动保护前没有平仓指令。
            sim.fill(2, 32, 1000 + 100 * d)
            sim.on_order(
                SimpleNamespace(order_id=2, instrument_id=CODE, traded_volume=32, status="全部成交")
            )
            self.assertEqual((pos.qty, pos.target, pos.stop), (80, None, 1000 + 87 * d))
            self.assertFalse(sim.cancels or book.pending)
            self.assertEqual([kind for kind, _ in sim.orders], ["open", "open"])
            sim.on_tick(tick(T + M + timedelta(seconds=1), pos.stop))
            self.assertEqual((pos.reason, pos.target, sim.orders[2][0]), ("TS", 0, "close"))
            sim.fill(3, 50, pos.stop)
            sim.on_tick(tick(T + M + timedelta(seconds=2), pos.stop))
            sim.fill(4, 30, pos.stop)
            self.assertEqual(book.fills["TS", None, d], 80)
            self.assertFalse(book.positions or book.pending)
            self.assertEqual(book.risk_note(), "允许评估开加")
            sim.finish()
            data = self.portfolio.report.data()
            self.assertEqual(data["maxDDDay"], "20260701")
            self.assertGreater(data["maxDD"], 0.25)
            self.assertEqual(data["maxLoss"], 1_000_096)
            fills = data["trades"][0]["fills"]
            self.assertEqual(len(fills), 5)
            self.assertEqual(fills[0]["dd_before"], 0.25)
            self.assertAlmostEqual(fills[1]["dd_before"], (1_000_000 + 48) / 4_000_000)
            self.assertAlmostEqual(fills[2]["dd_before"], (1_000_096 - 48_000) / 4_000_000)
            self.assertEqual(data["riskMinutes"], {"允许评估开加": 1})
            html = reporting.report_html(data)
            self.assertIn("首仓前回撤", html)
            self.assertIn("成交前回撤", html)
            for obsolete in ("haltDay", "halve_dd", "stop_dd", "净值回撤暂停开加", "新增风险减半"):
                self.assertNotIn(obsolete, html)

    def test_same_price_ticks_continue_exits_over_fifty(self):
        for d in f.DIRECTIONS:
            self.reset_simulation()
            self.sim.on_tick(tick())
            initial = self.b.request(self.s, d, 50, 1000, "B", 0, 2, T)
            self.sim.submit(initial)
            self.sim.fill(1, 50, 1000)
            p = self.b.positions[CODE]
            p.trail(1000 + 20 * d, 2)
            add = self.b.request(self.s, d, 33, 1000 + 18 * d, "P", 1, 2, T)
            self.sim.submit(add)
            self.sim.fill(2, 33, 1000 + 18 * d)
            self.assertEqual((p.qty, p.target), (83, None))
            line = p.stop
            for i, qty in enumerate((50, 33), 1):
                self.sim.on_tick(tick(T + timedelta(seconds=i), line))
                self.assertEqual(self.sim.orders[-1][1]["volume"], qty)
                self.assertEqual(self.sim.orders[-1][0], "close")
                self.sim.fill(2 + i, qty, line)
                self.sim.fill(2 + i, qty, line)
                self.assertEqual(
                    self.b.executions[-1]["limit_note"], "单笔上限" if i == 1 else "目标平仓量"
                )
            self.assertFalse(self.b.positions or self.b.pending)
            self.assertEqual(self.b.fills["TS", None, d], 83)
            self.assertEqual(self.b.fees, 332)

    def test_shfe_exit_rechecks_today_then_yesterday_on_identical_prices(self):
        code = "au2610"
        for d in f.DIRECTIONS:
            self.reset_simulation()
            self.sim.on_tick(tick(T, 900, code))
            spec = self.portfolio.markets[code].spec
            self.sim.submit(self.b.request(spec, d, 4, 900, "B", 0, 2, T))
            self.sim.fill(1, 4, 900)
            self.b.positions[code].exit("TS")
            active = SimpleNamespace(td_close_available=1, yd_close_available=3)
            other = SimpleNamespace(td_close_available=0, yd_close_available=0)
            actual = SimpleNamespace(
                long=active if d == 1 else other, short=active if d == -1 else other
            )
            self.sim.get_position = Mock(side_effect=[None, actual, actual])
            self.sim.on_tick(tick(T + timedelta(seconds=1), 900, code))
            self.assertEqual(len(self.sim.orders), 1)
            self.assertEqual(self.b.stats["持仓待核对"], 1)
            for i, qty in ((2, 1), (3, 3)):
                self.sim.on_tick(tick(T + timedelta(seconds=i), 900, code))
                self.assertEqual(self.sim.orders[-1][1]["volume"], qty)
                self.sim.fill(i, qty, 900)
                self.assertIn("今仓可平" if i == 2 else "昨仓可平", self.b.executions[-1]["limit_note"])
                active.td_close_available = 0
            self.assertFalse(self.b.positions or self.b.pending)

    def test_new_fill_excess_rf_on_next_identical_quote(self):
        for d in f.DIRECTIONS:
            self.reset_simulation()
            self.sim.on_tick(tick())
            self.sim.submit(self.b.request(self.s, d, 50, 1000, "B", 0, 45, T))
            self.sim.fill(1, 50, 1000)
            position = self.b.positions[CODE]
            self.assertEqual((position.reason, position.target), ("RF", 0))
            self.sim.on_tick(tick(T + timedelta(milliseconds=500)))
            self.assertEqual(self.sim.orders[-1][0], "close")
            self.sim.fill(2, 50, 1000)
            self.assertEqual(self.b.factor, 1)
            self.assertEqual(self.b.fills["RF", None, d], 50)

    def test_hard_exit_preempts_partial_red_without_overclose(self):
        for d in f.DIRECTIONS:
            self.reset_simulation()
            self.sim.on_tick(tick())
            self.sim.submit(self.b.request(self.s, d, 50, 1000, "B", 0, 2, T))
            self.sim.fill(1, 50, 1000)
            p = self.b.positions[CODE]
            p.trail(1000 + 20 * d, 2)
            self.sim.submit(self.b.request(self.s, d, 25, 1000 + 18 * d, "P", 1, 2, T))
            self.sim.fill(2, 25, 1000 + 18 * d)
            p.target, p.reason = 50, "RED"
            self.sim.manage(CODE, True)
            self.sim.fill(3, 10, p.stop)
            p.exit("TS")
            self.sim.manage(CODE, True)
            self.assertEqual(self.sim.cancels, [3])
            self.assertEqual([r.qty - r.done for r in self.b.pending.values()], [15, 50])
            self.sim.on_cancel(SimpleNamespace(order_id=3, instrument_id=CODE, cancel_volume=15))
            self.sim.on_tick(tick(T + timedelta(seconds=1), p.stop))
            self.assertEqual([r.qty for r in self.b.pending.values()], [50, 15])
            self.sim.fill(5, 15, p.stop)
            self.sim.fill(4, 50, p.stop)
            self.assertFalse(self.b.pending or self.b.positions)
            self.assertEqual(self.b.fills["TS", None, d], 65)

    def test_full_exit_cancels_add_and_late_fill_is_ex(self):
        for d in f.DIRECTIONS:
            self.reset_simulation()
            self.sim.on_tick(tick())
            self.sim.submit(self.b.request(self.s, d, 3, 1000, "B", 0, 2, T))
            self.sim.fill(1, 3, 1000)
            p = self.b.positions[CODE]
            p.trail(1000 + 20 * d, 2)
            self.sim.submit(self.b.request(self.s, d, 1, 1000 + 18 * d, "P", 1, 2, T))
            self.sim.on_tick(tick(T + timedelta(seconds=1), p.stop, bid_price1=0, ask_price1=0))
            self.assertEqual(self.sim.cancels, [2])
            self.assertEqual(len(self.sim.orders), 2)
            self.sim.on_tick(tick(T + timedelta(seconds=2), p.stop))
            self.sim.fill(3, 3, p.stop)
            self.sim.fill(2, 1, 1000 + 18 * d)
            self.assertEqual(self.b.positions[CODE].reason, "EX")
            self.sim.on_tick(tick(T + timedelta(seconds=3), p.stop))
            self.sim.fill(4, 1, p.stop)
            self.assertFalse(self.b.positions or self.b.pending)

    def test_hour_precedes_signal_and_report_does_not_consume_events(self):
        for d in f.DIRECTIONS:
            self.reset_simulation()
            price = 1000 + 3 * d
            self.sim.on_tick(tick(T - timedelta(seconds=1), price=price, volume=100, oi=20001))
            self.portfolio.main = {"p": CODE}
            report = self.portfolio.report
            report.begin_day(self.portfolio)
            series = self.portfolio.markets[CODE].series
            for i in range(59):
                series.history.append(f.Bar(T - (59 - i) * 60 * M, 1000, 1001, 999, 1000, 100, 20000))
                series.append(f.Bar(T - (59 - i) * M, 1000, 1001, 999, 1000, 1, 20000), "20260701")
            self.assertIsNone(series.hour)
            with patch.object(series, "signal", wraps=series.signal) as signal:
                self.sim.on_tick(tick(T, price=price, volume=200, oi=20002))
                self.assertEqual(series.hour.time, T)
                self.assertEqual(series.hour.direction_score, 80 * d)
                signal.assert_called_once_with(CODE)
                order = self.sim.by_id[1]
                self.assertEqual(order.score, series.hour.scores[d])
                self.assertNotEqual(order.score, abs(series.hour.direction_score))
                self.sim.fill(1, order.qty, price)
                levels = dict(series.levels)
                state = vars(self.b.positions[CODE]).copy()
                self.sim.finish()
                data = report.data()
                html = reporting.report_html(data)
                self.assertEqual(report.data(), data)
                self.assertEqual(series.levels, levels)
                self.assertEqual(vars(self.b.positions[CODE]), state)
                signal.assert_called_once_with(CODE)
                self.assertEqual(data["turns"][0]["direction_score"], 80 * d)
                fill = data["trades"][0]["fills"][0]
                self.assertEqual((fill["score"], fill["direction_score"]), (order.score, 80 * d))
                self.assertEqual(
                    (fill["initial"], fill["first_protected"], fill["trailing"], fill["stop"]),
                    (state["initial"], False, False, state["initial"]),
                )
                self.assertIn("单笔上限", fill["limit_note"])
                self.assertEqual(data["riskMinutes"], {"允许评估开加": 1})
                self.assertIn("au", data["absent"])
                self.assertNotIn("p", data["absent"])
                for key in (
                    "stop_atr",
                    "first_price_atr",
                    "trail_atr",
                    "trail_start_atr",
                    "preclose_minutes",
                    "preclose_loss_atr",
                    "product_risk",
                    "portfolio_risk",
                    "initial_margin",
                ):
                    self.assertEqual(data["settings"][key], f.CONFIG[key])
                for view in (
                    "回测总览",
                    "资金曲线",
                    "品种对比",
                    "多空分析",
                    "信号分析",
                    "交易明细",
                    "买卖与转向",
                    "初始保护",
                    "首价保护",
                    "移动止损",
                    "长休市前降险",
                    "手数限制",
                ):
                    self.assertIn(view, html)

    def test_reservation_can_only_shrink_and_invalid_quotes_cancel(self):
        for d in f.DIRECTIONS:
            for outcome in ("持平", "缩量", "超价", "过期", "停板", "观望"):
                self.reset_simulation()
                self.sim.on_tick(tick())
                self.portfolio.main = {"p": CODE}
                market = self.portfolio.markets[CODE]
                h = f.Trend(T, 1000, 1000, 2, d, d, 20, 0, {d: 80, -d: 20}, {d: "B"}, {}, 80 * d)
                market.series.hour, market.series.valid = h, True
                self.portfolio.reserve(f.Signal(80, CODE, d, "B", 2, T))
                (order,) = self.b.pending.values()
                self.assertEqual(order.qty, 50)
                order.qty = 7
                quote = tick(T + timedelta(seconds=1))
                if outcome == "缩量":
                    # 保留 30 万元后，只剩 6500 元可用于本单。
                    self.b.available = 306_500
                elif outcome == "超价":
                    quote = tick(T + timedelta(seconds=1), 1000 + d)
                elif outcome == "过期":
                    quote = tick(T + timedelta(seconds=11))
                elif outcome == "停板":
                    quote = tick(T + timedelta(seconds=1), lower_limit_price=998)
                elif outcome == "观望":
                    market.series.hour = h._replace(kinds={}, direction_score=0)
                self.sim.on_tick(quote)
                if outcome in ("持平", "缩量"):
                    self.assertEqual(self.sim.orders[0][1]["volume"], 7 if outcome == "持平" else 4)
                    self.assertFalse(self.b.positions)
                else:
                    self.assertFalse(self.sim.orders or self.b.pending, outcome)

    def test_roll_blocks_new_month_and_old_month_add_but_keeps_stop(self):
        for d in f.DIRECTIONS:
            self.reset_simulation()
            new = "p2701"
            self.sim.on_tick(tick())
            self.sim.on_tick(tick(code=new))
            self.portfolio.main = {"p": new}
            signal = f.Signal(80, new, d, "B", 2, T)
            for code in (CODE, new):
                series = self.portfolio.markets[code].series
                series.hour = f.Trend(
                    T, 1000, 1000, 2, d, d, 20, 0, {d: 80, -d: 20}, {d: "B"}, {}, 80 * d
                )
                series.valid = True
            old = self.b.request(self.s, d, 6, 1000, "B", 0, 2, T)
            self.portfolio.reserve(signal)
            self.assertEqual(len(self.b.pending), 1)
            self.sim.submit(old)
            self.sim.fill(1, 6, 1000)
            p = self.b.positions[CODE]
            self.portfolio.reserve(signal)
            self.assertEqual(self.b.stats["冷却或旧仓或在途"], 2)
            self.assertFalse(self.b.pending)
            self.sim.on_tick(tick(T + timedelta(seconds=1), 1000 + 20 * d))
            self.assertTrue(p.trailing)
            self.b.request(self.s, d, 1, 1000 + 21 * d, "B", 1, 2, T)
            self.sim.manage(CODE, True)
            self.assertFalse(self.b.pending)
            self.sim.on_tick(tick(T + timedelta(seconds=2), p.stop))
            self.sim.fill(2, 6, p.stop)
            self.portfolio.reserve(signal)
            self.assertEqual(self.b.stats["冷却或旧仓或在途"], 3)
            self.assertFalse(self.b.pending)

    def test_mirror_rc_and_terms_reprice(self):
        for d in f.DIRECTIONS:
            self.reset_simulation()
            self.sim.on_tick(tick())
            self.sim.submit(self.b.request(self.s, d, 4, 1000, "B", 0, 2, T))
            self.sim.fill(1, 4, 1000)
            pos = self.b.positions[CODE]
            with patch.dict(f.TERMS, {("20260702", CODE): (0.25, 0.30, 8, "20260702", 2)}):
                self.sim.on_tick(tick(T.replace(hour=21), day="20260702"))
            self.assertEqual((pos.reason, pos.target, pos.initial), ("RC", 0, 1000 - 4 * d))
            self.assertEqual(self.b.margin, 10_000 if d == 1 else 12_000)
            self.assertEqual(self.sim.orders[-1][1]["volume"], 2)
            self.sim.fill(2, 2, 1000)
            self.assertEqual(self.b.fees, 16)
            self.assertEqual(pos.qty, 2)

    def test_missing_quote_protection_and_neutral_do_not_force_reversal(self):
        for d in f.DIRECTIONS:
            self.reset_simulation()
            self.sim.on_tick(tick())
            self.sim.submit(self.b.request(self.s, d, 4, 1000, "B", 0, 2, T))
            self.sim.fill(1, 4, 1000)
            pos = self.b.positions[CODE]
            series = self.portfolio.markets[CODE].series
            series.hour = f.Trend(T, 1000, 1000, 4, 0, 0, 20, 0, {1: 25, -1: 25}, {}, {}, 0)
            series.valid = False
            self.sim.on_tick(tick(T + 3 * M, 1000 + 12 * d))
            self.assertEqual(pos.stop, 1000 + 2 * d)
            self.assertIsNone(pos.target)
            series.hour = None
            self.sim.on_tick(tick(T + 4 * M, 1000 + 13 * d))
            self.assertEqual(pos.stop, 1000 + 3 * d)
            self.sim.on_tick(tick(T + 4 * M + timedelta(seconds=1), pos.stop))
            self.assertEqual((pos.target, pos.reason), (0, "TS"))
            self.assertEqual(self.sim.orders[-1][0], "close")

    def test_same_timestamp_at_session_end_is_one_report_hour(self):
        report = self.portfolio.report
        report.leaders = {CODE}
        h = f.Trend(T, 1000, 1000, 2, 1, 1, 20, 0, {1: 80, -1: 20}, {1: "B"}, {}, 80)
        bar = f.Bar(T, 1000, 1001, 999, 1000, 100, 20000)
        for _ in range(3):
            report.record_hour("20260701", CODE, bar, h)
        self.assertEqual((len(report.hours), len(report.turns)), (1, 1))


class MonitorTests(unittest.TestCase):
    """用固定北京时间和只读接口重放客户端事件。没有真实账号，也不启动后台线程。"""

    def setUp(self):
        self.now = T
        self.messages = []
        self.strategy = f.V2()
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

    def test_client_never_trades_or_adopts_positions(self):
        self.assertFalse(self.strategy.trading)
        with self.assertRaises(RuntimeError):
            self.strategy.cancel_request(None)
        with self.assertRaises(RuntimeError):
            self.strategy.submit(None)
        self.assertIsNone(self.strategy.portfolio.report)
        self.assertIn("V2管理0笔", " ".join(self.messages))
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
        self.strategy.params_map.instrument_id = CODE + ";p2701"
        self.restart_with_history(None, days=0)
        monitor = self.strategy.monitor
        monitor.on_tick(tick(T - M, volume=10000, oi=90000))
        monitor.on_tick(tick(T - M, code="p2701", volume=11000))
        monitor.on_bar("p2701", SimpleNamespace(**self.minute_row(T)))
        monitor.on_tick(tick(T, volume=12000))
        monitor.on_bar(CODE, SimpleNamespace(**self.minute_row(T)))
        self.now += M
        for code in ("p2701", CODE):
            monitor.on_bar(code, SimpleNamespace(**self.minute_row(self.now)))
        self.now = T.replace(hour=21, minute=1)
        monitor.on_tick(tick(self.now - M, code="p2701", day="20260702", volume=10))
        monitor.on_tick(tick(T, volume=99999))
        monitor.on_bar("p2701", SimpleNamespace(**self.minute_row(self.now)))
        notes = [line.split()[2] for line in self.messages if line.startswith("[观察池]")]
        self.assertEqual(notes, ["p2701", CODE, "p2701"])

    def test_four_product_monitor_and_removed_product(self):
        self.strategy.on_stop()
        params = self.strategy.params_map
        params.exchange = "SHFE;SHFE;DCE;DCE"
        params.instrument_id = "au2704;ru2705;jd2705;p2705"
        with patch.dict(f.CONFIG, monitor_history_days=0):
            self.strategy.on_start()
        self.assertEqual(list(self.strategy.monitor.observations), params.instrument_id.split(";"))
        self.assertFalse(self.strategy.trading)
        self.strategy.on_stop()
        params.exchange, params.instrument_id = "DCE", "m2705"
        with self.assertRaises(ValueError):
            self.strategy.on_start()

    def test_invalid_parameters(self):
        self.strategy.on_stop()
        self.strategy.params_map.instrument_id = "pMain"
        with self.assertRaises(ValueError):
            self.strategy.on_start()
        with patch.dict(f.CONFIG, holdings_throttle_min=0), self.assertRaises(ValueError):
            f.V2().on_start()
        for limit in (-1, 101):
            with patch.dict(f.CONFIG, min_score=limit), self.assertRaises(ValueError):
                f.V2().on_start()
