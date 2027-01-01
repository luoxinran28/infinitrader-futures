"""从 V2 报告提取可对外展示的统计量。不运行 HTML 或导入策略。"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from itertools import groupby
from pathlib import Path
from statistics import mean, stdev

# 只允许预先核对过的品种名，原文件中的任意自由文本均不进入标题或 PDF。
PRODUCTS = {"au": "黄金", "ag": "白银", "ru": "天然橡胶", "jd": "鸡蛋", "p": "棕榈油"}
OPEN_WARNING = "期末仍有持仓或在途委托。权益按最后可见价格计算，胜率仅统计完整交易。"


class ReportError(ValueError):
    """可直接显示给调用者的错误，不包含原始报告字段值。"""


class _Reader(HTMLParser):
    def __init__(self):
        super().__init__()
        self.payload = None
        self.reading = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and attrs.get("id") == "report-data":
            if attrs.get("type") != "application/json" or self.payload is not None:
                raise ReportError("report-data 必须是唯一的 application/json 数据块。")
            self.payload = ""
            self.reading = True

    def handle_data(self, text):
        if self.reading:
            self.payload += text

    def handle_endtag(self, tag):
        if tag == "script":
            self.reading = False


def _number(value):
    if type(value) not in (float, int) or not math.isfinite(value):
        raise ReportError("报告含缺失或无效数值。")
    return value


def _money(value):
    # 消除浮点尾差，保留分及更高精度以便核对原始金额。
    return round(_number(value), 8)


def _day(value):
    if not isinstance(value, str) or len(value) != 8 or not value.isascii() or not value.isdigit():
        raise ReportError("报告交易日应为 8 位数字。")
    return date(int(value[:4]), int(value[4:6]), int(value[6:]))


def _check(actual, expected, field, tol=0.01):
    if abs(_number(actual) - expected) > tol:
        raise ReportError(f"{field}与报告数据不符，请先核对原 HTML。")


@dataclass(frozen=True)
class Day:
    day: date
    equity: float
    pnl: float
    drawdown: float
    contributions: dict[str, float]
    market: dict[str, float]

    def net(self, product="", side=""):
        return sum(
            v for k, v in self.contributions.items() if k.startswith(product) and k.endswith(side)
        )


@dataclass(frozen=True)
class Trade:
    product: str
    side: str
    pnl: float
    end: date


@dataclass(frozen=True)
class Period:
    days: list[Day]
    previous: Day | None

    @property
    def end(self):
        return self.days[-1]

    @property
    def base(self):
        return self.days[0].equity - self.days[0].pnl

    @property
    def pnl(self):
        return self.end.equity - self.base

    @property
    def change(self):
        return self.end.equity / self.base - 1

    @property
    def max_dd(self):
        peak, dd = self.base, 0
        for row in self.days:
            peak = max(peak, row.equity)
            dd = max(dd, 1 - row.equity / peak)
        return dd

    def net(self, product):
        return self.end.net(product) - (self.previous.net(product) if self.previous else 0)


@dataclass(frozen=True)
class Report:
    products: tuple[str, ...]
    days: list[Day]
    closed: list[Trade]
    unfinished: int
    pending: bool
    split: int
    capital: float
    annual: float | None
    sharpe: float | None
    fees: float
    max_dd: float
    dd_date: date | None
    max_loss: float
    loss_date: date | None

    @property
    def name(self):
        names = [PRODUCTS[p] for p in self.products]
        return "与".join(names) if len(names) <= 2 else "、".join(names[:-1]) + "与" + names[-1]

    @property
    def title(self):
        return self.name + "期货组合"

    @property
    def filename(self):
        return f"{self.title}_历史回测_{self.days[0].day:%Y%m%d}-{self.days[-1].day:%Y%m%d}.pdf"

    @property
    def full(self):
        return Period(self.days, None)

    @property
    def months(self):
        result = []
        for _, rows in groupby(self.days, key=lambda r: (r.day.year, r.day.month)):
            result.append(Period(list(rows), result[-1].end if result else None))
        return result

    @property
    def segments(self):
        i = self.split
        if 0 < i < len(self.days):
            return [Period(self.days[:i], None), Period(self.days[i:], self.days[i - 1]), self.full]
        return [self.full]

    def trades(self, product="", side="", period=None):
        return [
            t.pnl
            for t in self.closed
            if (not product or product == t.product)
            and (not side or side == t.side)
            and (not period or period.days[0].day <= t.end <= period.end.day)
        ]

    def market_curve(self, product):
        level = 1
        result = []
        for row in self.days:
            if product not in row.market:
                result.append(None)  # 缺失行情不补零，也不跨缺口连线。
            else:
                level *= 1 + row.market[product]
                result.append(100 * (level - 1))
        return result


def _parse(raw):
    if raw.get("version") != "V2" or raw.get("legacy"):
        raise ReportError("只支持带有 report-data 的 V2 历史回测报告。")
    names = raw["products"]
    if (
        not names
        or not isinstance(names, dict)
        or any(p not in PRODUCTS or names[p] != PRODUCTS[p] for p in names)
    ):
        raise ReportError("品种名称与输出工具的品种表不符。")
    if raw.get("absent") or any(w != OPEN_WARNING for w in raw["warnings"]):
        raise ReportError("原报告存在行情、核算或其他待核实告警，未生成对外版。")
    capital = _money(raw["capital"])
    if capital <= 0 or not raw["days"]:
        raise ReportError("初始资金或交易日无效。")
    keys = {p + s for p in names for s in "多空"}
    days, returns = [], []
    prev = peak = capital
    for entry in raw["days"]:
        day = _day(entry["day"])
        if days and day <= days[-1].day:
            raise ReportError("交易日重复或没有按时间升序排列。")
        net = {k: _money(v) for k, v in entry["net"].items()}
        if net.keys() - keys:
            raise ReportError("日终贡献中出现未知品种或方向。")
        equity = _money(entry["equity"])
        if equity <= 0:
            raise ReportError("存在非正日终权益，无法计算完整收益序列。")
        peak = max(peak, equity)
        _check(equity, capital + sum(net.values()), "品种净贡献合计")
        _check(entry["pnl"], equity - prev, "日终权益变动")
        _check(entry["drawdown"], equity / peak - 1, "日终回撤", 1e-8)
        market = {p: _number(entry["market"][p]) for p in names if entry["market"].get(p) is not None}
        days.append(Day(day, equity, _money(entry["pnl"]), entry["drawdown"], net, market))
        returns.append(equity / prev - 1)
        prev = equity
    seen = {d.day for d in days}
    split = _day(raw["split"])

    def optional_day(key):
        when = _day(raw[key]) if raw.get(key) else None
        if when and when not in seen:
            raise ReportError("回撤或回吐日期不在交易日内。")
        return when

    closed = []
    opened = []
    costs = 0
    for row in raw["trades"]:
        p, s = row["product"], row["side"]
        if p not in names or s not in ("多", "空"):
            raise ReportError("交易品种或方向不符。")
        # 仅使用末笔的所属交易日和是否平清，不保留价格、时间、原因或仓量。
        final = row["fills"][-1]
        end = _day(final["day"])
        if end not in seen or _number(final["left"]) < 0:
            raise ReportError("交易轮次的归属或状态无效。")
        costs += _money(row["fees"])
        if final["left"] == 0:
            closed.append(Trade(p, s, _money(row["net"]), end))
        else:
            opened.append((p, s))
    _check(raw["fees"], costs, "手续费")
    last = raw["days"][-1]
    if len(last["holdings"]) != len(opened):
        raise ReportError("期末持仓与未平交易轮次不符。")
    for p in names:
        for s in "多空":
            if (p, s) not in opened:
                pnl = sum(t.pnl for t in closed if t.product == p and t.side == s)
                _check(pnl, days[-1].net(p, s), "已平交易净额")
    annual = raw["annual"]
    sharpe = raw["sharpe"]
    if annual is not None:
        _check(
            annual,
            (prev / capital) ** (252 / len(days)) - 1,
            "年化收益率",
            max(1e-8, abs(_number(annual)) * 1e-8),
        )
    if sharpe is not None:
        if len(returns) < 2 or stdev(returns) == 0:
            raise ReportError("夏普比率缺少有效样本。")
        _check(sharpe, mean(returns) * math.sqrt(252) / stdev(returns), "夏普比率", 1e-6)
    max_dd, max_loss = _number(raw["maxDD"]), _money(raw["maxLoss"])
    if max_dd < 0 or max_loss < 0:
        raise ReportError("盘中回撤和回吐必须为非负数。")
    return Report(
        tuple(names),
        days,
        closed,
        len(opened),
        bool(last["pending"]),
        sum(d.day < split for d in days),
        capital,
        annual,
        sharpe,
        costs,
        max_dd,
        optional_day("maxDDDay"),
        max_loss,
        optional_day("maxLossDay"),
    )


def load_report(path: Path) -> Report:
    """解析静态 JSON 并核对账目。禁止将源 HTML、未筛选的 JSON 或异常原文透传。"""
    reader = _Reader()
    try:
        reader.feed(path.read_text(encoding="utf-8-sig"))
        reader.close()
        if reader.reading or not reader.payload:
            raise ReportError("未找到完整的 report-data 数据块。")
        return _parse(json.loads(reader.payload))
    except ReportError:
        raise
    except (
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        ArithmeticError,
        RecursionError,
    ):
        raise ReportError("HTML 数据不完整或格式与 V2 报告不符。") from None
