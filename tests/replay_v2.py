"""只读本地 PythonLAB CSV，默认只回放 V2 方案 B 常规撮合，不加载 SDK。"""

import argparse
import csv
import importlib
import json
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
V1 = ROOT / "strategies" / "20261221_v1"
V2 = ROOT / "strategies" / "20261229_v2"
PLANS = {"v1": "V1原配置", "budget": "只换激进预算", "v2": "V2方案B"}
BUDGET = (
    "initial_margin",
    "product_margin",
    "portfolio_margin",
    "product_risk",
    "chain_risk",
    "portfolio_risk",
)


class CpuLimiter:
    """用进程 CPU 时间与实际耗时控制平均单核占用，不改变行情时间和交易回调。"""

    def __init__(self, limit):
        self.share = limit / 100
        self.started = self.wall = time.perf_counter()
        self.cpu_started = self.cpu = time.process_time()

    def wait(self, finish=False):
        if self.share == 1:
            return
        cpu = time.process_time()
        used = cpu - self.cpu
        # 每约 50 毫秒调整一次。磁盘读取等自然等待已经计入实际耗时。
        if not finish and used < 0.05 * self.share:
            return
        deadline = self.wall + used / self.share
        now = time.perf_counter()
        # 系统唤醒稍晚时，下一次少等相应的时间。长时间空闲后重新计时。
        self.wall = max(now, deadline)
        self.cpu = cpu
        if deadline > now:
            time.sleep(deadline - now)

    def summary(self, plan, count):
        self.wait(finish=True)
        elapsed = time.perf_counter() - self.started
        used = time.process_time() - self.cpu_started
        print(
            f"[回放耗时] {plan} {count}条 Tick 实耗{elapsed:.2f}秒 "
            f"CPU用时{used:.2f}秒 平均单核占用{used / elapsed:.1%}",
            flush=True,
        )


@dataclass(slots=True)
class Tick:
    datetime: datetime
    instrument_id: str
    trading_day: str
    last_price: float
    volume: int
    turnover: float
    open_interest: float
    bid_price1: float
    bid_volume1: int
    ask_price1: float
    ask_volume1: int
    upper_limit_price: float
    lower_limit_price: float


def daily_files(root, config, products):
    """按配置顺序登记，不用自然日个数推断交易日数，也不为休市日补线。"""
    files = defaultdict(dict)
    missing = []
    for product in products:
        spec = config.ALL_PRODUCTS[product]
        for month in spec.months:
            code = product + month
            days = []
            for path in (root / spec.exchange).glob(f"*/*/{code}_????????.csv"):
                day = date.fromisoformat(path.stem[-8:]).isoformat()
                if not config.REPLAY_FROM <= day < config.END:
                    continue
                if (
                    path.parent.parts[-2:] != (day[:4], day[5:7])
                    or not path.is_file()
                    or not path.stat().st_size
                ):
                    raise ValueError(f"Tick 缓存路径错误或为空 {path}")
                files[day][code] = path
                days.append(day)
            if not days:
                missing.append(code)
            else:
                print(f"{code} {min(days)} 至 {max(days)} 共{len(days)}个自然日文件")
    if missing:
        raise FileNotFoundError(
            f"{config.REPLAY_FROM} 至 {config.END}（不含）未找到 {'、'.join(missing)}，停止本组，不下载、不补值"
        )
    return dict(sorted(files.items()))


def read_ticks(path, code, day, limiter):
    """当前缓存按 Unix 毫秒记录时刻。显式换算北京时间，与运行机器的时区无关。"""
    midnight = datetime.fromisoformat(day)
    base = (midnight - datetime(1970, 1, 1, 8)) // timedelta(milliseconds=1)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.reader(stream)
        fields = next(rows, [])
        try:
            stamp, instrument, trading, last, volume, turnover, oi, bid, bv, ask, av, high, low = (
                fields.index(key)
                for key in (
                    "Timestamp",
                    "InstrumentID",
                    "TradingDay",
                    "LastPrice",
                    "Volume",
                    "Turnover",
                    "OpenInterest",
                    "BidPrice1",
                    "BidVolume1",
                    "AskPrice1",
                    "AskVolume1",
                    "UpperLimitPrice",
                    "LowerLimitPrice",
                )
            )
            count = 0
            previous = None
            for row in rows:
                if not row:
                    continue
                ms = int(row[stamp]) - base
                if row[instrument] != code or not 0 <= ms < 86_400_000:
                    raise ValueError("合约或自然日不符")
                if row[trading] != previous:
                    previous = row[trading]
                    trading_day = date.fromisoformat(previous).strftime("%Y%m%d")
                count += 1
                if count % 1024 == 0:
                    limiter.wait()
                yield Tick(
                    midnight + timedelta(milliseconds=ms),
                    code,
                    trading_day,
                    float(row[last]),
                    int(float(row[volume])),
                    float(row[turnover]),
                    float(row[oi]),
                    float(row[bid] or 0),
                    int(float(row[bv] or 0)),
                    float(row[ask] or 0),
                    int(float(row[av] or 0)),
                    float(row[high]),
                    float(row[low]),
                )
            if not count:
                raise ValueError("无 Tick 行")
        except (IndexError, ValueError, csv.Error) as exc:
            raise ValueError(f"Tick 解析失败 {path} 第{rows.line_num}行，{exc}") from exc


class LocalBase:
    """只实现策略用到的回调。成交、限价和可平量均取自本地行情与模拟账本。"""

    def on_start(self):
        pass

    def on_tick(self, tick):
        self.tick = tick

    def on_order(self, order):
        pass

    def on_trade(self, trade, log):
        pass

    def get_position(self, instrument_id):
        # 离线对照只提供账本合计可平量。平台实际今昨仓分平另用合成回调覆盖。
        side = SimpleNamespace(
            td_close_available=self.portfolio.book.positions[instrument_id].qty, yd_close_available=0
        )
        return SimpleNamespace(long=side, short=side)

    def match(self, instrument_id, order_direction, volume, price, memo, **kwargs):
        tick = self.tick
        if tick.instrument_id != instrument_id:
            raise RuntimeError("模拟撮合须使用本合约当前 Tick")
        buy = order_direction == "buy"
        fill = tick.ask_price1 if buy else tick.bid_price1
        if fill <= 0 or (fill > price if buy else fill < price):
            return -1
        qty = volume
        if self.stress:
            qty = min(volume, tick.ask_volume1 if buy else tick.bid_volume1)
            step = self.submitting.spec.tick
            fill = round(min(price, fill + step) if buy else max(price, fill - step), 10)
        # 先发终态委托回报，再发成交。压力组只吃一档，余量当笔撤销。
        order_id = self.portfolio.book.seq
        ref = {"instrument_id": instrument_id, "order_id": order_id, "memo": memo}
        status = "全部成交" if qty == volume else "部成部撤" if qty else "已撤销"
        self.on_order(SimpleNamespace(**ref, traded_volume=qty, status=status))
        if qty:
            self.on_trade(SimpleNamespace(**ref, trade_id=str(order_id), volume=qty, price=fill))
        return order_id

    send_order = auto_close_position = match


def observe(strategy, module):
    """旁路记录相同口径的盘中回撤、互斥暂停分钟和保护线变化。"""
    portfolio = strategy.portfolio
    book = portfolio.book
    start, end = module.START.replace("-", ""), module.END.replace("-", "")
    minutes = Counter()
    audit = {
        "minutes": minutes,
        "max_loss": 0,
        "max_loss_day": None,
        "max_dd": 0,
        "max_dd_day": None,
        "protection": [],
    }
    peak = module.CONFIG["capital"]
    update_risk = book.update_risk
    close_minute = portfolio.close_minute

    def update():
        nonlocal peak
        update_risk()
        if start <= portfolio.day < end:
            peak = max(peak, book.equity)
            loss = peak - book.equity
            if loss > audit["max_loss"]:
                audit["max_loss"], audit["max_loss_day"] = loss, portfolio.day
            drawdown = 1 - book.equity / peak
            if drawdown > audit["max_dd"]:
                audit["max_dd"], audit["max_dd_day"] = drawdown, portfolio.day

    def close():
        close_minute()
        if start <= portfolio.day < end:
            minutes[book.risk_note()] += 1

    book.update_risk = update
    portfolio.close_minute = close
    return audit


def unique_hours(data):
    """跨品种收盘切片交错时，旧报告可能重复记录同一根小时线。只合并内容完全相同的行。"""
    hours = {}
    for row in data["hours"]:
        key = tuple(row[:3])
        if key in hours and (hours[key] != row or data["version"] == "V2"):
            raise ValueError(f"重复或冲突的小时记录 {key} {hours[key]} {row}")
        hours[key] = row
    data["audit"]["duplicate_hours"] = len(data["hours"]) - len(hours)
    data["hours"] = list(hours.values())


def check_fills(data, module):
    """按成交价和实成量独立重算成本、已实现损益，逐日对余仓和含浮盈的分品种贡献。"""
    by_day = defaultdict(list)
    for trade in data["trades"]:
        code = trade["code"]
        direction = 1 if trade["side"] == "多" else -1
        qty = avg = 0
        for fill in trade["fills"]:
            spec = module.contract_spec(code, fill["day"], 0, 0)
            lots, price = fill["qty"], fill["price"]
            fee = lots * spec.fee / 2
            if not 0 < lots <= spec.maximum or abs(fee - fill["fee"]) > 0.005:
                raise ValueError(f"{fill['ref']} 单笔手数或费用错误")
            net = -fee
            if fill["action"].startswith(("开", "加")):
                avg = (avg * qty + price * lots) / (qty + lots)
                qty += lots
            else:
                net += direction * (price - avg) * spec.mult * lots
                qty -= lots
            if qty < 0 or qty != fill["left"] or abs(net - fill["net"]) > 0.005:
                raise ValueError(f"{fill['ref']} 余量或净额错误")
            by_day[fill["day"]].append((code, trade["side"], qty, net))

    realized, positions = Counter(), {}
    for row in data["days"]:
        for code, side, qty, net in by_day.pop(row["day"], []):
            realized[code[:-4] + side] += net
            if qty:
                positions[code] = (side, qty)
            else:
                positions.pop(code)
        holdings = row["holdings"]
        if positions != {h["code"]: (h["side"], h["qty"]) for h in holdings}:
            raise ValueError(f"{row['day']} 逐笔余仓与持仓不符")
        daily = realized.copy()
        for h in holdings:
            daily[h["code"][:-4] + h["side"]] += h["floating"]
        if any(abs(daily[k] - row["net"].get(k, 0)) > 0.005 for k in daily.keys() | row["net"].keys()):
            raise ValueError(f"{row['day']} 分品种贡献不符")
    if by_day:
        raise ValueError("存在未纳入交易日的成交")


def check(data, audit, plan, stress):
    if data["stats"].get("乱序Tick"):
        raise ValueError("回放出现乱序 Tick，请核对交易日和时间戳")
    days = data["days"]
    last = days[-1]
    capital = data["capital"]
    floating = sum(p["floating"] for p in last["holdings"])
    trades = data["trades"]
    fees = sum(t["fees"] for t in trades)
    net = last["equity"] - capital
    if abs(net - floating - sum(t["net"] for t in trades)) > 0.005 or abs(fees - data["fees"]) > 0.005:
        raise ValueError("成交、费用、浮盈亏与期末权益不符")
    for row in days:
        if abs(row["equity"] - capital - sum(row["net"].values())) > 0.005:
            raise ValueError(f"{row['day']} 品种贡献与权益不符")
    if abs(audit["max_dd"] - data["maxDD"]) > 1e-12:
        raise ValueError("盘中最大回撤与逐笔估值不符")
    if "riskMinutes" in data and (
        audit["minutes"] != data["riskMinutes"]
        or audit["max_dd_day"] != data["maxDDDay"]
        or audit["max_loss_day"] != data["maxLossDay"]
        or abs(audit["max_loss"] - data["maxLoss"]) > 0.005
    ):
        raise ValueError("报告与盘中复核不符")
    minutes = audit["minutes"]
    first = trades[0]["fills"][0] if trades else None
    return {
        "方案": plan,
        "撮合": "盘口限量加一跳" if stress else "买一卖一全量",
        "交易日": len(days),
        "有效主力小时": sum(len(h) > 4 for h in data["hours"]),
        "方向切换": sum(bool(t["prior"]) for t in data["turns"]),
        "首仓": len(trades),
        "加仓": sum(g["entries"] for g in data["groups"] if g["layer"]),
        "净损益": round(net, 2),
        "收益率": f"{net / capital:.4%}",
        "最大回撤": f"{data['maxDD']:.5%}",
        "最大回吐": round(audit["max_loss"], 2),
        "最大回撤交易日": audit["max_dd_day"],
        "最大回吐交易日": audit["max_loss_day"],
        "复核分钟": sum(minutes.values()),
        "超限暂停": f"{minutes['保证金或风险超限'] / sum(minutes.values()):.5%}" if minutes else None,
        "费用": round(fees, 2),
        "分品种": {
            p: round(sum(last["net"].get(p + s, 0) for s in ("多", "空")), 2) for p in data["products"]
        },
        "浮盈亏": round(floating, 2),
        "持仓": last["holdings"],
        "期末权益": round(last["equity"], 2),
        "末21日": round(last["equity"] - days[-22]["equity"], 2) if len(days) > 21 else None,
        "首笔": [first[k] for k in ("time", "code", "side", "qty", "price")] if first else None,
    }


def run(args):
    key, products, files, compare, cpu_limit = args
    plan = PLANS[key]
    version = "v2" if key == "v2" else "v1"
    limiter = CpuLimiter(cpu_limit)
    base = SimpleNamespace(
        BaseParams=SimpleNamespace,
        BaseState=SimpleNamespace,
        BaseStrategy=LocalBase,
        Field=lambda default, title: default,
    )
    # 每组独立装载。生产配置、磁盘源文件和其他组均不变。
    with (
        patch.object(sys, "path", [str(V2), str(V1), *sys.path]),
        patch.dict(sys.modules, {"pythongo": SimpleNamespace(), "pythongo.base": base}),
    ):
        config = importlib.import_module("configs_v2")
        module = importlib.import_module("strategies_" + version)
        reports = importlib.import_module("reports_" + version)
        if any(
            getattr(reports, k) != getattr(config, k)
            for k in ("REPLAY_FROM", "START", "OUT_OF_SAMPLE", "END")
        ):
            raise ValueError("对照组日期不一致")
        # 前两组保留 V1 的账户回撤规则，其余共用参数仍须一致。
        shared = module.CONFIG.keys() - BUDGET
        if version == "v1":
            shared -= {"halve_dd", "stop_dd"}
        if any(module.CONFIG[k] != config.CONFIG.get(k) for k in shared) or module.TERMS != config.TERMS:
            raise ValueError("三组须使用相同本金、成本、共用非预算参数及逐日覆盖")
        universe = {p: config.ALL_PRODUCTS[p] for p in products}
        module.PRODUCTS = reports.PRODUCTS = universe
        reports.PRODUCT_NAMES = config.PRODUCT_NAMES
        module.CONFIG = reports.CONFIG = dict(module.CONFIG)
        if key == "budget":
            module.CONFIG.update({k: config.CONFIG[k] for k in BUDGET})
        module.print = lambda *args, **kwargs: None
        strategies, audits = [], []
        for stress in ((False, True) if compare else (False,)):
            strategy = getattr(module, version.upper())()
            strategy.stress = stress
            strategy.backtest_enabled = True
            strategy.portfolio.report = reports.BacktestReport()
            strategy.on_start()
            strategies.append(strategy)
            audits.append(observe(strategy, module))

        trail = module.Position.trail

        def record(pos, price, atr):
            old = pos.stop
            started = getattr(pos, "trailing", False)
            trail(pos, price, atr)
            if pos.direction * (pos.stop - old) < 0:
                raise ValueError("保护价放松")
            if old == pos.stop and started == getattr(pos, "trailing", False):
                return
            if pos.spec.code == "au2610" or pos.round_id.endswith("-1"):
                for strategy, audit in zip(strategies, audits):
                    if strategy.portfolio.book.positions.get(pos.spec.code) is pos:
                        audit["protection"].append(
                            [
                                pos.round_id,
                                pos.spec.code,
                                str(strategy.portfolio.now),
                                price,
                                atr,
                                pos.extreme,
                                pos.initial,
                                pos.stop,
                            ]
                        )

        module.Position.trail = record
        callbacks = [strategy.on_tick for strategy in strategies]
        count = 0
        for index, (day, paths) in enumerate(files.items(), 1):
            ticks = [
                tick for code, path in paths.items() for tick in read_ticks(path, code, day, limiter)
            ]
            ticks.sort(key=lambda t: t.datetime)
            limiter.wait()
            count += len(ticks)
            for number, tick in enumerate(ticks, 1):
                for on_tick in callbacks:
                    on_tick(tick)
                if number % 1024 == 0:
                    limiter.wait()
            ticks.clear()
            limiter.wait()
            if index % 10 == 0 or index == len(files):
                print(f"[逐日回放] {plan} {index}/{len(files)} {day} 累计{count}条", flush=True)
        results = {}
        for strategy, audit in zip(strategies, audits):
            strategy.finish()
            data = strategy.portfolio.report.data()
            data["audit"] = audit
            unique_hours(data)
            check_fills(data, module)
            data["summary"] = check(data, audit, plan, strategy.stress)
            data["ticks"] = count
            name = key + ("_stress" if strategy.stress else "_normal")
            results[name] = data
        limiter.summary(plan, count)
        return results


def save_results(folder, results, products, reports):
    """只处理复盘副本，标清本地撮合口径。"""
    folder.mkdir(parents=True)
    for name, result in results.items():
        data = deepcopy(result)
        data["warnings"].insert(
            0,
            f"离线复核，仅含 {'、'.join(products)}。{data['summary']['撮合']}，"
            "未使用平台撮合。上期所按模拟账本合计可平量处理，未拆分今昨仓。",
        )
        if data["version"] == "V2":
            for trade in data["trades"]:
                for fill in trade["fills"]:
                    fill["limit_note"] = fill["limit_note"].replace("今仓可平", "模拟可平量")
        (folder / f"{name}.json").write_text(
            json.dumps(data, ensure_ascii=False, allow_nan=False), encoding="utf-8"
        )
        if data["version"] == "V2":
            (folder / f"{name}.html").write_text(reports.report_html(data), encoding="utf-8")
    print("本地验证明细", folder)


def compare_results(results):
    """按同一批行情核对各组的选月与方向。"""
    reference = results["v2_normal"]
    hours = [h for h in reference["hours"] if len(h) > 4]
    leaders = [(d["day"], d["leaders"]) for d in reference["days"]]
    for data in results.values():
        if data is reference:
            continue
        if (
            data["ticks"] != reference["ticks"]
            or [(d["day"], d["leaders"]) for d in data["days"]] != leaders
        ):
            raise ValueError("行情数量、交易日或选月不一致")
        if [h for h in data["hours"] if len(h) > 4] != hours or data["turns"] != reference["turns"]:
            raise ValueError("主力方向或评分不一致")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ticks", type=Path, default=ROOT / "ticks")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--three", action="store_true", help="仅验收 au、ru、jd")
    group.add_argument("--four", action="store_true", help="仅验收 au、ru、jd、p，忽略当前分组")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--v2-only", dest="compare", action="store_false", help="只跑 V2 方案 B 常规撮合（默认）"
    )
    mode.add_argument("--compare", action="store_true", help="显式启用三种方案的常规、压力六组对照")
    parser.set_defaults(compare=False)
    parser.add_argument(
        "--workers", type=int, default=1, choices=(1, 2, 3), help="仅对照时生效，同时回放的方案数（默认 1）"
    )
    parser.add_argument(
        "--cpu-limit",
        type=int,
        default=60,
        metavar="PERCENT",
        help="每个回放进程的平均单核占用目标（1 至 100，默认 60，100 不限速）",
    )
    parser.add_argument("--save", action="store_true", help="保存本次核对明细和 V2 离线报告")
    args = parser.parse_args()
    if not 1 <= args.cpu_limit <= 100:
        parser.error("--cpu-limit 必须是 1 至 100 的整数")
    with patch.object(sys, "path", [str(V2), *sys.path]):
        config = importlib.import_module("configs_v2")
        reports = importlib.import_module("reports_v2")
    products = tuple(config.PRODUCTS)
    if args.four:
        products = ("au", "ru", "jd", "p")
    elif args.three:
        products = ("au", "ru", "jd")
    print("仅使用本地 Tick，验证品种", "、".join(products), flush=True)
    mode_name = "三种方案常规及压力撮合" if args.compare else "V2方案B 常规撮合"
    workers = args.workers if args.compare else 1
    print(f"[回放设置] {mode_name} 并发{workers} 每进程单核目标{args.cpu_limit}%", flush=True)
    try:
        files = daily_files(args.ticks, config, products)
    except (FileNotFoundError, ValueError) as exc:
        parser.error(str(exc))
    if args.compare:
        jobs = [(key, products, files, True, args.cpu_limit) for key in PLANS]
        results = {}
        with ProcessPoolExecutor(workers) as pool:
            for batch in pool.map(run, jobs):
                results.update(batch)
    else:
        # 日常回测只读一遍行情，不启动进程池，也不构造压力账户。
        results = run(("v2", products, files, False, args.cpu_limit))
    # 仅预热有文件也不能把品种贡献填成 0。以 V2 实际进入评估期的有效行情为准。
    absent = results["v2_normal"]["absent"]
    if absent:
        parser.error(f"评估期未收到 {'、'.join(absent)} 的有效 Tick，停止本组，不补值")
    if args.compare:
        compare_results(results)
    for data in results.values():
        print(json.dumps(data["summary"], ensure_ascii=False))
        print("重复小时记录", data["audit"]["duplicate_hours"])
        for warning in data["warnings"]:
            print("[复核警告]", warning)
    if args.save:
        folder = ROOT / "backtest_reports" / f"validation_v2_{datetime.now():%Y%m%d_%H%M%S_%f}"
        save_results(folder, results, products, reports)


if __name__ == "__main__":
    main()
