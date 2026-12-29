"""PythonLAB 历史 Tick 缓存和逐日回放。只有报告入口运行回测时才使用。"""

from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path


def error_code(message):
    """SDK 错误可能带请求地址或签名，只展示已知的服务状态。"""
    for code in ("REQUEST_EXPIRED", "NO_AVAILABLE_ORDER", "DATA_ALLOWED_TIMES_NOT_ENOUGH"):
        if code in str(message):
            return code
    return "请核对权限、网络和数据格式"


class LocalFirstMarket:
    """只拆分 Tick 清单请求，合约信息等其他接口仍使用原行情中心。"""

    def __init__(self, market, cache_dir):
        self.market = market
        self.root = Path(cache_dir) / "ticks"

    def __getattr__(self, name):
        return getattr(self.market, name)

    def tick_path(self, exchange, instrument_id, day):
        return self.root / exchange / f"{day:%Y}" / f"{day:%m}" / f"{instrument_id}_{day:%Y%m%d}.csv"

    def get_tick_data(self, exchange, instrument_id, start_date, end_date):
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
            print(f"[V2查询] {instrument_id} {left} 至 {right}（不含结束日）")
            # SDK 用普通 Exception 返回错误。仅在签名过期时重新请求当前缺口一次。
            for attempt in range(2):
                try:
                    rows = list(
                        self.market.get_tick_data(
                            exchange=exchange,
                            instrument_id=instrument_id,
                            start_date=left.isoformat(),
                            end_date=right.isoformat(),
                        )
                    )
                    # 有的清单把错误放在无下载地址的日期条目中。整段检查后再交给下载器。
                    if any(
                        isinstance(row, dict)
                        and not row.get("url")
                        and error_code(row.get("hint")) == "REQUEST_EXPIRED"
                        for row in rows
                    ):
                        raise RuntimeError("REQUEST_EXPIRED")
                    break
                except Exception as exc:  # noqa: BLE001 - SDK 的签名和权限异常没有专用类型
                    code = error_code(exc)
                    if code != "REQUEST_EXPIRED":
                        raise RuntimeError(
                            f"Tick 查询失败 {instrument_id} {left} 至 {right} {code}"
                        ) from None
                    if attempt:
                        raise RuntimeError(
                            f"{instrument_id} {left} 至 {right} 请求再次过期（REQUEST_EXPIRED），"
                            "请同步 Windows 系统时间并检查网络后重跑"
                        ) from None
                    print(f"[V2重试] {instrument_id} {left} 至 {right} 请求过期，重新查询")
            received = {}
            for row in rows:
                try:
                    day = date.fromisoformat(row["date"])
                except (KeyError, TypeError, ValueError):
                    raise ValueError(f"Tick 清单日期无效 {instrument_id} {left} 至 {right}") from None
                if not left <= day < right:
                    raise ValueError(f"Tick 返回日期超出请求区间 {instrument_id} {day}")
                if day in received:
                    raise ValueError(f"Tick 清单日期重复 {instrument_id} {day}")
                if not row.get("url"):
                    raise RuntimeError(
                        f"Tick 下载失败 {exchange}:{instrument_id} {day} "
                        f"{error_code(row.get('hint'))}，停止回测以免缺数据"
                    )
                received[day] = dict(row, date=day.isoformat())
            for day in sorted(received):
                yield received[day]


@contextmanager
def local_first(engine):
    """只在本次 PythonLAB run 期间替换引擎构造器，不修改安装目录。"""
    original_frame = engine.BacktestingFrame
    original = engine.Engine
    if not hasattr(original, "handle_tick_file"):
        raise RuntimeError("PythonLAB 引擎版本不兼容，已停止以避免全量请求")

    class LocalEngine(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.market_center = LocalFirstMarket(self.market_center, self.config.cache_dir)
            self.files = {}
            print("[V2缓存目录]", self.market_center.root)

        def handle_tick_file(self, exchange, instrument_id):
            """订阅阶段只下载缺口、登记文件，不解析半年行情。"""
            self.set_instrument_data(exchange, instrument_id)
            market = self.market_center
            rows = market.get_tick_data(
                exchange, instrument_id, self.tick_start_date, self.tick_end_date
            )
            for row in rows:
                day = row["date"]
                path = market.tick_path(exchange, instrument_id, date.fromisoformat(day))
                if not path.exists() and row.get("url"):
                    print("[V2下载]", instrument_id, day)
                    try:
                        engine.save_zip_stream(row["url"], self.config.cache_dir)
                    except Exception as exc:  # noqa: BLE001 - 避免回显带签名的下载地址
                        raise RuntimeError(f"Tick 下载或解压失败 {path} {error_code(exc)}") from None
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
                raise ValueError("没有可用于回测的 Tick 数据")
            self.record_daily_result(trading_day)
            self.finish()

    engine.BacktestingFrame = DailyFrame
    engine.Engine = LocalEngine
    try:
        yield
    finally:
        engine.Engine = original
        engine.BacktestingFrame = original_frame
