"""PythonLAB 历史 Tick 缓存和逐日回放。只有报告入口运行回测时才使用。"""

from collections import deque
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache
from importlib import import_module
from multiprocessing import get_context
from os import devnull, getpid
from pathlib import Path
from tempfile import TemporaryDirectory


@dataclass(frozen=True, repr=False)
class DownloadAccount:
    access_key: str
    access_secret: str
    id_suffix: str = ""


def error_code(message):
    """SDK 错误可能带请求地址或签名，只展示已知的服务状态。"""
    for code in ("REQUEST_EXPIRED", "NO_AVAILABLE_ORDER", "DATA_ALLOWED_TIMES_NOT_ENOUGH"):
        if code in str(message):
            return code
    return "请核对权限、网络和数据格式"


def date_ranges(days):
    """把还需补查的自然日重新合成左闭右开区间，跳过已成功的日期。"""
    start = end = None
    for day in sorted(days):
        if day != end:
            if start:
                yield start, end
            start = day
        end = day + timedelta(days=1)
    if start:
        yield start, end


def query_ticks(market, exchange, instrument_id, left, right):
    """SDK 可能在迭代中报错，也可能在日期条目的 hint 里返回错误。"""
    for attempt in range(2):
        rows = []
        error = None
        try:
            result = market.get_tick_data(
                exchange=exchange,
                instrument_id=instrument_id,
                start_date=left.isoformat(),
                end_date=right.isoformat(),
            )
            # 迭代中途额度用完时，保留此前已返回的日期。
            if isinstance(result, dict) and "date" in result:
                rows.append(result)
            elif isinstance(result, dict):
                error = error_code(result)
            elif isinstance(result, (list, tuple)):
                rows.extend(result)
            else:
                # 按需生成的清单中途被拒时，剩余日期留给下一账号重新查询。
                for row in result:
                    rows.append(row)
                    if not isinstance(row, dict) or row.get("url"):
                        continue
                    code = error_code(row)
                    if code in ("NO_AVAILABLE_ORDER", "DATA_ALLOWED_TIMES_NOT_ENOUGH"):
                        error = code
                        break
        except Exception as exc:  # SDK 没有专用的权限和签名异常类型
            error = error_code(exc)
        expired = error == "REQUEST_EXPIRED" or any(
            isinstance(row, dict)
            and not row.get("url")
            and error_code(row.get("hint") or row.get("code")) == "REQUEST_EXPIRED"
            for row in rows
        )
        if attempt or not expired:
            break
        print(f"[V2重试] {instrument_id} {left} 至 {right} 请求过期，重新查询")
    received = {}
    for row in rows:
        if isinstance(row, dict) and not row.get("date") and (row.get("hint") or row.get("code")):
            error = error_code(row.get("hint") or row.get("code"))
            continue
        try:
            day = date.fromisoformat(row["date"])
        except (KeyError, TypeError, ValueError):
            return {}, "Tick 清单日期无效"
        if not left <= day < right:
            return {}, "Tick 返回日期超出请求区间"
        if day in received:
            return {}, "Tick 清单日期重复"
        received[day] = dict(row, date=day.isoformat())
    return received, error


@lru_cache(maxsize=1)
def _worker_market(module, account):
    """只在子进程内调用。一个进程只用一组密钥，按需初始化一次。"""
    factory = import_module(module).MarketCenter
    return factory(key=account.access_key, sn=account.access_secret)


def _worker_query(module, account, exchange, instrument_id, start, end):
    # 密钥通过进程管道传入，不放到命令行。SDK 原始输出和异常可能包含签名。
    with open(devnull, "w", encoding="utf-8") as sink, redirect_stdout(sink), redirect_stderr(sink):
        try:
            client = _worker_market(module, account)
            rows, error = query_ticks(client, exchange, instrument_id, start, end)
            # 只传回下载必需的字段，不传 SDK 实例、响应对象或原始异常。
            result = {
                day: {
                    "date": row["date"],
                    "url": row.get("url"),
                    "hint": error_code(row.get("hint") or row.get("code")),
                }
                for day, row in rows.items()
            }
            return getpid(), result, error
        except Exception as exc:
            return getpid(), {}, "行情中心初始化失败 " + error_code(exc)


class TickSession:
    """备用账号独立查询签名清单，避免沿用主进程的首次登录。只保留一个取数进程。"""

    def __init__(self, module):
        self.module = module
        self.pool = self.account = None

    def close(self):
        if self.pool is not None:
            self.pool.shutdown()
            self.pool = self.account = None

    def query(self, account, label, exchange, instrument_id, start, end):
        try:
            if self.account != account:
                self.close()
                self.pool = ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn"))
                self.account = account
            task = self.pool.submit(
                _worker_query, self.module, account, exchange, instrument_id, start, end
            )
            pid, rows, error = task.result()
        except Exception as exc:
            self.close()
            return {}, f"独立取数进程失败 {type(exc).__name__}"
        print(f"[V2会话] 行情账号 {label} 独立取数进程 {pid}")
        return rows, error


class LocalFirstMarket:
    """多个行情账号共享一份本地缓存，只为缺口切换行情中心。"""

    def __init__(self, market, cache_dir, accounts=(), factory=None, warnings=None, prompt=None):
        self.market = market
        self.root = Path(cache_dir) / "ticks"
        self.accounts = list(accounts)
        self.factory = factory
        self.index = 0
        self.clients = {0: market} if market is not None else {}
        self.tick_session = None
        self.warnings = warnings if warnings is not None else []
        self.prompt = prompt

    def __getattr__(self, name):
        return getattr(self.market, name)

    def account_order(self):
        # 先记住起点，补齐即退出循环，不会触发临时输入。
        count = len(self.accounts) or 1
        first = self.index
        for offset in range(count):
            yield (first + offset) % count
        if not self.prompt:
            return
        # 多个合约都缺行情时整轮只问一次，临时账号只留在本轮内存中。
        prompt, self.prompt = self.prompt, None
        account = prompt()
        if not account:
            print("[V2取数] 跳过补充账号，继续使用可用行情。")
            return
        if any(account.access_key == item.access_key for item in self.accounts):
            print("[V2取数] 该账号已尝试，继续使用可用行情。")
            return
        self.accounts.append(account)
        yield len(self.accounts) - 1

    def isolated_ticks(self, index):
        # 首次使用首账号时沿用主进程。换过账号后，即使轮回首账号也隔离查询。
        return self.tick_session is not None and (index != 0 or self.tick_session.account is not None)

    def use_accounts(self, tried=None):
        for index in self.account_order():
            if tried is not None:
                if index in tried:
                    continue
                tried.add(index)
            suffix = self.accounts[index].id_suffix if self.accounts else ""
            label = suffix or f"Index: {index + 1}"
            # 合约信息仍由主进程读取。备用账号查询 Tick 时不用主进程的 SDK 登录态。
            isolated = tried is not None and self.isolated_ticks(index)
            if not isolated:
                if index not in self.clients:
                    account = self.accounts[index]
                    try:
                        self.clients[index] = self.factory(
                            key=account.access_key, sn=account.access_secret
                        )
                    except Exception as exc:
                        print(f"[V2取数] 行情账号 {label} 初始化失败 {error_code(exc)}")
                        continue
                self.market = self.clients[index]
            if self.index != index:
                print(f"[V2切换] 使用行情账号 {label}")
            self.index = index
            yield label

    def warn(self, message):
        self.warnings.append(message)
        print("[V2缺口]", message)

    def tick_path(self, exchange, instrument_id, day):
        return self.root / exchange / f"{day:%Y}" / f"{day:%m}" / f"{instrument_id}_{day:%Y%m%d}.csv"

    def get_tick_data(self, exchange, instrument_id, start_date, end_date, save_zip_stream=None):
        # 引擎按自然日保存文件，夜盘跨零点可能产生周六的 CSV，不能按工作日过滤。
        start, end = map(date.fromisoformat, (start_date, end_date))
        plan = []
        hits = 0
        cursor = start
        day = start
        while day < end:
            path = self.tick_path(exchange, instrument_id, day)
            if path.exists():
                if not path.is_file() or not path.stat().st_size:
                    raise ValueError(f"Tick 缓存无效，请检查后移走损坏文件再试 {path}")
                if cursor < day:
                    plan.append((cursor, day))
                plan.append((day, None))
                hits += 1
                cursor = day + timedelta(days=1)
            day += timedelta(days=1)
        if cursor < end:
            plan.append((cursor, end))

        print(f"[V2缓存] {exchange}:{instrument_id} 本地 {hits} 个文件，待查 {len(plan) - hits} 段")
        # 按时间顺序交还 SDK。本地条目只需日期。
        for left, right in plan:
            if right is None:
                yield {"date": left.isoformat()}
                continue
            yield from self.fill_gap(exchange, instrument_id, left, right, save_zip_stream)

    def download(self, save_zip_stream, row, path):
        """先解压到同盘临时目录，避免失败留下半份 CSV 被当作命中。"""
        if not row.get("url"):
            return "无下载地址 " + error_code(row.get("hint") or row.get("code"))
        if save_zip_stream is None:
            return None
        print("[V2下载]", path.name)
        cache = self.root.parent
        try:
            cache.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=cache) as folder:
                save_zip_stream(row["url"], folder)
                source = Path(folder) / path.relative_to(cache)
                if not source.is_file() or not source.stat().st_size:
                    return "Tick 文件缺失或为空"
                path.parent.mkdir(parents=True, exist_ok=True)
                source.replace(path)
        except Exception as exc:  # 下载异常可能包含签名地址
            return "Tick 下载或解压失败 " + error_code(exc)
        return None

    def fill_gap(self, exchange, instrument_id, left, right, save_zip_stream):
        # 失败后分裂出的日期段各自记录尝试过的账号。前一段耗尽账号不能跳过后一段。
        todo = deque([(left, right, set(), "无可用行情账号")])
        received, missing = {}, set()
        while todo:
            start, end, tried, reason = todo.popleft()
            label = next(self.use_accounts(tried), None)
            if label is None:
                self.warn(f"{exchange}:{instrument_id} {start} 至 {end}（不含结束日）未补齐，{reason}")
                continue

            print(f"[V2查询] 行情账号 {label} {instrument_id} {start} 至 {end}（不含结束日）")
            if self.isolated_ticks(self.index):
                rows, error = self.tick_session.query(
                    self.accounts[self.index], label, exchange, instrument_id, start, end
                )
            else:
                rows, error = query_ticks(self.market, exchange, instrument_id, start, end)
            if error:
                print(f"[V2取数] 行情账号 {label} {instrument_id} 清单查询失败 {error}")

            # 即使清单中有拒绝条目，也保留本批已签发的可用地址，不再向该账号请求失败日。
            failed = {}
            for day, row in sorted(rows.items()):
                path = self.tick_path(exchange, instrument_id, day)
                issue = self.download(save_zip_stream, row, path)
                if issue:
                    missing.add(day)
                    failed[day] = issue
                else:
                    received[day] = row
                    missing.discard(day)
                    if save_zip_stream is not None:
                        print(f"[V2落盘] 行情账号 {label} {instrument_id} {day} {path.stat().st_size} 字节")

            for offset in range((end - start).days):
                day = start + timedelta(days=offset)
                if day in rows:
                    continue
                # 正常空清单可能是休市。曾明确返回过的失败日期不能因换号后漏列而消失。
                if error:
                    failed[day] = error
                elif day in missing:
                    failed[day] = "清单未返回此前缺失的日期"
            if failed:
                first = min(failed)
                print(
                    f"[V2取数] 行情账号 {label} {instrument_id} {first} {failed[first]}，"
                    f"待补 {len(failed)} 日"
                )
                # 当前失败段优先换号。轮完的段放队尾，先用已有账号查完其余日期再提示补号。
                retries = []
                for a, b in date_ranges(failed):
                    reasons = {err for day, err in failed.items() if a <= day < b}
                    retries.append((a, b, tried.copy(), "、".join(sorted(reasons))))
                if len(tried) < len(self.accounts):
                    todo.extendleft(reversed(retries))
                else:
                    todo.extend(retries)
        for day in sorted(received):
            yield received[day]


@contextmanager
def local_first(engine, accounts=(), warnings=None, prompt=None):
    """只在本次 PythonLAB run 期间替换引擎构造器，不修改安装目录。"""
    original_frame = engine.BacktestingFrame
    original = engine.Engine
    if not hasattr(original, "handle_tick_file"):
        raise RuntimeError("PythonLAB 引擎版本不兼容，已停止以避免全量请求")

    # SDK 模块可以在新解释器导入。外部直接注入的行情对象仍按各自的工厂创建。
    module = getattr(getattr(engine, "__spec__", None), "name", None)
    session = TickSession(module) if accounts and module else None

    class LocalEngine(original):
        def __init__(self, *args, **kwargs):
            factory = getattr(engine, "MarketCenter", None)

            def open_market(key, sn):
                # 延迟到第一次取合约信息时创建真实行情中心，首个账号初始化失败也可换号。
                return LocalFirstMarket(None, self.config.cache_dir, accounts, factory, warnings, prompt)

            if accounts and factory:
                engine.MarketCenter = open_market
            try:
                super().__init__(*args, **kwargs)
            finally:
                if accounts and factory:
                    engine.MarketCenter = factory
            if not isinstance(self.market_center, LocalFirstMarket):
                self.market_center = LocalFirstMarket(
                    self.market_center, self.config.cache_dir, accounts, factory, warnings, prompt
                )
            self.market_center.tick_session = session
            self.files = {}
            print("[V2缓存目录]", self.market_center.root)

        def handle_tick_file(self, exchange, instrument_id):
            """订阅阶段只下载缺口、登记文件，不解析半年行情。"""
            market = self.market_center
            for label in market.use_accounts():
                try:
                    self.set_instrument_data(exchange, instrument_id)
                    if hasattr(self, "instruments_data") and instrument_id not in self.instruments_data:
                        raise ValueError("未返回合约信息")
                    break
                except Exception as exc:
                    print(f"[V2取数] 行情账号 {label} {instrument_id} 合约信息失败 {error_code(exc)}")
            else:
                market.warn(f"{exchange}:{instrument_id} 无合约信息，跳过该合约")
                return
            rows = market.get_tick_data(
                exchange, instrument_id, self.tick_start_date, self.tick_end_date, engine.save_zip_stream
            )
            for row in rows:
                day = row["date"]
                path = market.tick_path(exchange, instrument_id, date.fromisoformat(day))
                if not path.is_file() or not path.stat().st_size:
                    raise ValueError(f"Tick 文件缺失或为空 {path}")
                self.files.setdefault(day, []).append((exchange, instrument_id, path))
                # SDK 用 play_ticks 判断订阅状态。这里只保存文件路径，退订时仍可移除。
                self.play_ticks.setdefault(instrument_id, []).append(path)

        def daily_ticks(self, day):
            ticks = []
            natural_day = date.fromisoformat(day)
            for exchange, code, path in self.files[day]:
                if code not in self.play_ticks:
                    continue
                before = len(ticks)
                try:
                    for tick in engine.load_ticks(exchange=exchange, path=str(path), natural_day=day):
                        if tick.instrument_id != code or tick.datetime.date() != natural_day:
                            raise ValueError("合约或自然日与文件名不符")
                        ticks.append(tick)
                except Exception as exc:
                    raise ValueError(f"Tick 解析失败 {path}，请检查合约、自然日和文件内容") from exc
                if len(ticks) == before:
                    raise ValueError(f"Tick 文件无有效数据 {path}")
            # 与 SDK 全量排序一致，同时间戳保留合约订阅顺序和文件内顺序。
            ticks.sort(key=lambda tick: tick.datetime)
            return ticks

    class DailyFrame(original_frame):
        async def tick(self):
            """自然日只控制内存窗口。交易日、账户、策略和调度器跨文件连续运行。"""
            if session is not None:
                session.close()
            lab = self.engine
            lab.strategy = self.strategy
            scheduler = engine.Scheduler("PythonGO")
            trading_day = None
            last_time = None
            for index, day in enumerate(sorted(lab.files), 1):
                print(f"[V2逐日回放] {index}/{len(lab.files)} {day}", flush=True)
                ticks = lab.daily_ticks(day)
                try:
                    if not ticks:
                        continue
                    if last_time and ticks[0].datetime < last_time:
                        raise ValueError(f"Tick 文件跨日时间倒序 {day}，请检查缓存和系统时区")
                    last_time = ticks[-1].datetime
                    for tick in ticks:
                        if tick.instrument_id not in lab.play_ticks:
                            continue
                        if trading_day is None or trading_day != tick.trading_day:
                            try:
                                current = date.fromisoformat(str(tick.trading_day))
                            except ValueError:
                                raise ValueError(f"Tick 交易日无效 {tick.instrument_id} {day}") from None
                            if trading_day:
                                if current <= date.fromisoformat(str(trading_day)):
                                    raise ValueError(f"Tick 交易日倒序 {tick.instrument_id} {day}")
                                self.record_daily_result(trading_day)
                            trading_day = tick.trading_day
                            self.backtesting_result.trading_days.append(trading_day)
                        lab.current_ticks[tick.instrument_id] = tick
                        scheduler.scheduler.run_pending_jobs(tick.datetime)
                        self.strategy.on_tick(tick.copy())
                finally:
                    # 在下一次 load_ticks 前释放这一天的列表，仅保留各合约最新报价。
                    ticks.clear()
            if not trading_day:
                print("[V2缺口] 没有可用于回测的 Tick 数据，跳过回放。")
                return
            self.record_daily_result(trading_day)
            self.finish()

    engine.BacktestingFrame = DailyFrame
    engine.Engine = LocalEngine
    try:
        yield
    finally:
        engine.Engine = original
        engine.BacktestingFrame = original_frame
        if session is not None:
            session.close()
