"""F1 商品期货双向波段。整份复制为无限易 pyStrategy/F1.py，执行 python F1.py。
只在 PythonLAB 回测入口启用报单。密钥通过环境变量或运行时输入，不写入源码。
"""

import itertools
import os
from collections import Counter, deque, namedtuple
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from getpass import getpass
from math import ceil, floor, isfinite

from pythongo.base import BaseParams, BaseState, BaseStrategy, Field

# 一、回测设置。交易日区间左闭右开，回放提前开始，只预热不交易。
REPLAY_FROM = "2026-05-18"
START = "2026-06-22"
OUT_OF_SAMPLE = "2026-11-22"
END = "2026-12-22"
VERSION = "F1"


@dataclass(frozen=True)
class Product:
    exchange: str
    chain: str
    night_end: str
    multiplier: int
    tick_size: float
    months: tuple
    spread_ticks: int = 2
    minutes_left: int = 5
    # 可按品种限制开加仓的收线时段，例如 ((2100, 2130), (900, 915))。退出不受影响。
    blocked_windows: tuple = ()


# 按日历事先列出候选月份，不能把期末主力回填到过去。增删行会改变数据额度。
PRODUCTS = {
    "c": Product("DCE", "grain", "2300", 10, 1, ("2609", "2701", "2705")),
    "m": Product("DCE", "oilseed", "2300", 10, 1, ("2609", "2701", "2705")),
    # "rb": Product("SHFE", "steel", "2300", 10, 1, ("2610", "2701", "2705")),
}

CONFIG = {
    "capital": 100_000,
    # 研究假设。fee 为每手双边费用，slip_ticks 为每边风险预留和限价容忍度。
    "margin": 0.15,
    "fee": 4.0,
    "slip_ticks": 1,
    "max_lots": 50,
    "min_oi": 10_000,
    "min_volume": 5_000,
    "exit_days": 35,
    "limit_ticks": 3,
    "quote_seconds": 10,
    "order_seconds": 20,
    "warmup": 60,
    "period": 14,
    "slope": 0.15,
    "adx": 20,
    "width": 0.10,
    "flat_fast": 0.10,
    "min_score": 65,
    "min_gap": 15,
    "pull_hours": 2,
    "breakout": 20,
    "reset": 5,
    "weak": 5,
    "stop_atr": 2.0,
    "add_atr": 0.5,
    "max_adds": 2,
    "initial_margin": 0.05,
    "product_margin": 0.30,
    "portfolio_margin": 0.25,
    "cash_reserve": 0.10,
    "product_risk": 0.003,
    "chain_risk": 0.01,
    "portfolio_risk": 0.02,
    "daily_loss": 0.015,
    "halve_dd": 0.05,
    "stop_dd": 0.08,
}

# 可用带日期的历史快照覆盖研究假设。键为 (交易日, 合约)，值为
# (多保证金率, 空保证金率, 双边费用上界, 最迟退出日 YYYYMMDD, 单笔上限)。
TERMS = {}

Bar = namedtuple("Bar", "time open high low close volume oi")
Trend = namedtuple("Trend", "time close slow atr s5 s10 adx er scores kinds turns")
Spec = namedtuple("Spec", "code product chain mult tick long short fee low high deadline maximum")
Quote = namedtuple("Quote", "last bid ask")
Budget = namedtuple("Budget", "equity available margin risk chain factor")
Signal = namedtuple("Signal", "score code direction kind atr time")

DIRECTIONS = (1, -1)
MINUTE = timedelta(minutes=1)


def _price(value, tick, up):
    units = value / tick
    return round((ceil(units - 1e-9) if up else floor(units + 1e-9)) * tick, 10)


def _stop(spec, direction, extreme, atr):
    return _price(extreme - direction * CONFIG["stop_atr"] * atr, spec.tick, direction < 0)


def _extreme(rows, direction):
    return max(bar.high for bar in rows) if direction > 0 else min(bar.low for bar in rows)


def _percentile(values, fraction):
    i = (len(values) - 1) * fraction
    return values[int(i)] + (values[ceil(i)] - values[int(i)]) * (i - int(i))


def _wilder(rows, period):
    """首个 TR 使用前收，前 n 个 DX 的均值为 ADX 初值。"""
    true_range = positive_dm = negative_dm = adx = 0.0
    ratios = []
    for i, (previous, bar) in enumerate(itertools.pairwise(rows), 1):
        up, down = bar.high - previous.high, previous.low - bar.low
        decay = 1.0 if i <= period else 1.0 - 1.0 / period
        true_range = true_range * decay + max(bar.high, previous.close) - min(bar.low, previous.close)
        positive_dm = positive_dm * decay + (up if up > max(0, down) else 0)
        negative_dm = negative_dm * decay + (down if down > max(0, up) else 0)
        if i >= period:
            dx = (
                100 * abs(positive_dm - negative_dm) / (positive_dm + negative_dm)
                if positive_dm + negative_dm
                else 0.0
            )
            adx = adx * (1 if i < 2 * period else decay) + dx / period
            ratios.append(true_range / period / bar.close)
    return true_range / period, adx, ratios


def trend(rows):
    """仅传入收完的小时线。两侧独立评分，先检查回调恢复，再判断突破。"""
    period, pull_hours = CONFIG["period"], CONFIG["pull_hours"]
    if len(rows) < max(CONFIG["warmup"], period + 41, 2 * period, pull_hours + 13):
        return None
    atr, adx, ratios = _wilder(rows, period)
    if atr <= 0 or min(rows[-1].oi, rows[-2].oi) <= 0:
        return None
    closes = [bar.close for bar in rows]

    def ma(k, ago):
        end = len(closes) - ago
        return sum(closes[end - k : end]) / k

    fast, slow = ma(5, 0), ma(10, 0)
    slope = [(ma(5, j) - ma(5, j + 3)) / atr for j in range(pull_hours + 1)]
    s5, s10 = slope[0], (slow - ma(10, 3)) / atr
    width = abs(fast - slow) / atr
    flat = width < CONFIG["width"] and abs(s5) < CONFIG["flat_fast"]
    path = sum(abs(previous - bar) for previous, bar in zip(closes[-11:-1], closes[-10:]))
    er = abs(closes[-1] - closes[-11]) / path if path else 0
    base = sum(bar.volume for bar in rows[-6:-1]) / 5.0
    if not base:
        return None
    volume_ratio = rows[-1].volume / base
    hist = sorted(ratios[-41:-1])
    volume_score = (
        15 if volume_ratio >= 1.5 else 10 if volume_ratio >= 1 else 5 if volume_ratio >= 0.7 else 0
    )
    volume_score += 10 * (_percentile(hist, 0.15) <= ratios[-1] <= _percentile(hist, 0.80))
    scores, kinds, turns = {}, {}, {}
    for direction in DIRECTIONS:
        aligned = direction * (fast - slow) > 0 and direction * s5 > 0
        qualifies = direction * s10 >= CONFIG["slope"]
        # 当前必须顺向，回溯到最近一次非顺向斜率，恢复事件最多保留两根。
        turn = next((j for j in range(pull_hours) if direction * slope[j + 1] <= 0), None)
        pull = (
            turn is not None
            and direction * s5 > 0
            and qualifies
            and all(direction * (ma(10, j) - ma(10, j + 3)) > 0 for j in range(1, turn + 2))
        )
        if pull:
            turns[direction] = rows[-1 - turn].time
        moving = direction * (closes[-1] - closes[-2]) > 0
        broke = direction * (closes[-1] - _extreme(rows[-4:-1], direction)) > 0
        score = (
            volume_score
            + 15 * qualifies
            + 10 * (direction * s5 > 0)
            + 10 * (aligned and width >= CONFIG["width"])
        )
        score += 10 * (direction * (closes[-1] - fast) > 0) + 5 * moving + 10 * (broke or pull)
        if moving:
            score += 15 if rows[-1].oi > rows[-2].oi else 5
        scores[direction] = score
        if qualifies and adx >= CONFIG["adx"] and not flat and (pull or aligned):
            kinds[direction] = "P" if pull else "B"
    for direction in list(kinds):
        if (
            scores[direction] < CONFIG["min_score"]
            or scores[direction] - scores[-direction] < CONFIG["min_gap"]
        ):
            del kinds[direction]
    return Trend(rows[-1].time, closes[-1], slow, atr, s5, s10, adx, er, scores, kinds, turns)


def _hm(value):
    return int(value[:2]) * 60 + int(value[2:])


def _slot(t, night):
    """收线标签。日盘累计交易分钟，夜盘单独锚定 21:00。返回序号、剩余连续时间、尾段。"""
    m = t.hour * 60 + t.minute
    offset = 0
    for start, end in ((540, 615), (630, 690), (810, 900)):
        if start < m <= end:
            i = offset + m - start
            return i, end - m, i > 180
        offset += end - start
    if night:
        length = (_hm(night) - 1260) % 1440
        i = (m - 1260) % 1440
        if 0 < i <= length:
            return i, length - i, i > length // 60 * 60
    return None


# 二、每个月份独立合成小时线。序号必须连续，缺失分钟不补造。
class Series:
    def __init__(self, night, minutes_left=5):
        self.minutes_left = minutes_left
        self.bucket_key = None
        self.night = night
        self.history = deque(maxlen=max(160, CONFIG["warmup"]))
        self.minutes = deque(maxlen=max(CONFIG["breakout"], CONFIG["weak"]) + 1)
        self.bucket = []
        self.hour = None
        self.levels, self.consumed = {}, {}
        self.index = 0
        self.valid = False

    def append(self, bar, trading_day=None):
        slot = _slot(bar.time, self.night)
        if not slot or (self.minutes and bar.time <= self.minutes[-1].time):
            return
        i, _, _ = slot
        self.minutes.append(bar)
        self.index += 1
        night_session = bar.time.hour >= 21 or bar.time.hour < 8
        key = (trading_day or bar.time.date(), night_session, (i - 1) // 60)
        if key != self.bucket_key:
            if self.bucket and self.bucket_key[:2] == key[:2] and len(self.bucket) != 60:
                self.valid = False
            self.bucket_key = key
            self.bucket = []
        self.bucket.append(bar)
        if len(self.bucket) != (i - 1) % 60 + 1:
            self.valid = False
        if i % 60 == 0:
            self.valid = len(self.bucket) == 60
            if self.valid:
                bucket = self.bucket
                self.history.append(
                    Bar(
                        bar.time,
                        bucket[0].open,
                        _extreme(bucket, 1),
                        _extreme(bucket, -1),
                        bar.close,
                        sum(value.volume for value in bucket),
                        bar.oi,
                    )
                )
                self.hour = trend(list(self.history))
        for direction, (level, _) in list(self.levels.items()):
            if direction * (bar.close - level) <= 0:
                del self.levels[direction]

    def signal(self, code):
        hour, bars = self.hour, list(self.minutes)
        lookback = CONFIG["breakout"]
        if not hour or not self.valid or len(bars) <= lookback or not hour.kinds:
            return
        bar = bars[-1]
        _, left, tail = _slot(bar.time, self.night)
        if tail or left < self.minutes_left:
            return
        for direction, kind in hour.kinds.items():
            level = _extreme(bars[-lookback - 1 : -1] if kind == "B" else bars[-2:-1], direction)
            if direction * (bar.close - level) <= 0:
                continue
            if kind == "P":
                if self.consumed.get(direction) == hour.turns[direction]:
                    continue
                self.consumed[direction] = hour.turns[direction]
            else:
                if direction in self.levels:
                    previous_level, index = self.levels[direction]
                    if (
                        self.index - index <= CONFIG["reset"]
                        or direction * (level - previous_level) <= 0
                    ):
                        continue
                    # 前高/低之后须有完整整理区，连续单边创新高/低不算新事件。
                    if direction * (_extreme(bars[-CONFIG["reset"] - 1 : -1], direction) - level) >= 0:
                        continue
                self.levels[direction] = (level, self.index)
            return Signal(hour.scores[direction], code, direction, kind, hour.atr, bar.time)


def _margin(spec, direction, price):
    return spec.mult * price * (spec.long if direction > 0 else spec.short)


def _cost(spec):
    return spec.fee + 2 * CONFIG["slip_ticks"] * spec.tick * spec.mult


def _risk(spec, direction, price, stop):
    return max(0.0, direction * (price - stop)) * spec.mult + _cost(spec)


# 三、每个实际月份一轮持仓。target 为 None 表示没有平仓任务，0 表示必须平清。
class Position:
    def __init__(self, spec, direction, price, atr):
        self.spec, self.direction = spec, direction
        self.qty, self.avg, self.batches = 0, 0.0, []
        self.extreme = self.mark = price
        self.initial = self.stop = _stop(spec, direction, price, atr)
        self.last_price, self.last_atr = price, atr
        self.weak = self.target = None
        self.frozen = self.reduced = False
        self.reason = ""
        self.round_id = None

    def increase(self, layer, qty, price, atr):
        if len(self.batches) == layer:
            self.batches.append(0)
        self.batches[layer] += qty
        self.avg = (self.avg * self.qty + price * qty) / (self.qty + qty)
        self.qty += qty
        self.last_price, self.last_atr = price, atr
        self.trail(price, atr)

    def exit(self, reason):
        if self.target != 0:
            self.target, self.reason = 0, reason

    def trail(self, price, atr):
        direction = self.direction
        self.mark = price
        if direction * (price - self.stop) <= 0:
            self.exit("SL" if self.stop == self.initial else "TS")
            return
        if direction * (price - self.extreme) > 0:
            self.extreme = price
        line = _stop(self.spec, direction, self.extreme, atr)
        if direction * (line - self.stop) > 0:
            self.stop = line
        if direction * (price - self.stop) <= 0:
            self.exit("TS")

    def review(self, hour, bars):
        if not hour or self.target == 0:
            return
        direction = self.direction
        adverse_close = direction * (hour.close - hour.slow) < 0
        if direction * hour.s10 <= -CONFIG["slope"] and adverse_close:
            self.exit("REV")
        elif self.weak:
            if hour.time > self.weak and direction * hour.s5 < 0 and adverse_close:
                self.exit("TF")
            elif (
                direction * hour.s5 > 0
                and direction * hour.s10 > 0
                and direction * (hour.close - hour.slow) > 0
            ):
                self.weak = None
        elif direction * hour.s5 < 0 and direction * hour.s10 > -CONFIG["slope"]:
            period = CONFIG["weak"]
            if (
                len(bars) > period
                and direction * (bars[-1].close - _extreme(bars[-period - 1 : -1], -direction)) < 0
            ):
                self.weak = hour.time
                if not self.frozen and len(self.batches) > 1:
                    self.target, self.reason = self.qty - self.batches[-1], "RED"
                self.frozen = True


def order_size(spec, direction, price, atr, budget, position=None):
    """budget.margin 含旧仓和挂单，risk/chain 排除待重算的本仓。"""
    equity = budget.equity
    if not budget.factor or equity <= 0:
        return 0, "暂停"
    held, cap = 0, CONFIG["initial_margin"]
    maximum = spec.maximum
    if position:
        layer = len(position.batches)
        if (
            position.direction != direction
            or position.frozen
            or position.target is not None
            or layer > min(2, CONFIG["max_adds"])
        ):
            return 0, "禁止加仓"
        if (
            direction * (price - position.avg) * spec.mult <= _cost(spec)
            or direction * (price - position.last_price) < CONFIG["add_atr"] * position.last_atr
        ):
            return 0, "浮盈或间距"
        maximum = min(maximum, position.batches[0] * (3 - layer) // 3, position.batches[-1] - 1)
        held, cap = position.qty, CONFIG["product_margin"]
    if maximum < 1:
        return 0, "递减取整"
    unit = _margin(spec, direction, price)
    money = min(
        equity * min(cap, CONFIG["product_margin"]) - held * unit,
        equity * CONFIG["portfolio_margin"] - budget.margin,
        budget.available - equity * CONFIG["cash_reserve"],
    )
    maximum = min(maximum, floor(money / unit))
    if maximum < 1:
        return 0, "保证金"
    stop = position.stop if position else _stop(spec, direction, price, atr)
    limit = min(
        equity * CONFIG["product_risk"],
        equity * CONFIG["portfolio_risk"] - budget.risk,
        equity * CONFIG["chain_risk"] - budget.chain,
    )
    risk_per_lot = _risk(spec, direction, price, stop)
    if stop <= 0 or direction * (price - stop) <= 0:
        return 0, "止损"
    # 浮盈不能抵扣市价到止损的回撤。先扣原有持仓风险，再缩减新增手数。
    existing_risk = held * risk_per_lot
    maximum = min(maximum, floor((limit - existing_risk) * budget.factor / risk_per_lot))
    if maximum < 1:
        return 0, "回撤预算"
    for qty in range(maximum, 0, -1):
        if position:
            # 在保护价一次性平清后，整轮持仓至少净保本。
            net = direction * ((stop - position.avg) * held + (stop - price) * qty) * spec.mult - (
                held + qty
            ) * _cost(spec)
            if net < 0:
                continue
        return qty, "OK"
    return 0, "未保本"


# 四、委托与内存账本。委托只冻结预算，成交回报才改变手数和成本。
class Request:
    def __init__(self, spec, direction, qty, price, reason, layer, atr, stamp, seq):
        self.spec, self.direction, self.qty, self.price = spec, direction, qty, price
        self.reason, self.layer, self.atr, self.time = reason, layer, atr, stamp
        self.opening = layer is not None
        side = "L" if direction > 0 else "S"
        action = f"{reason}{layer}" if self.opening else reason
        self.ref = f"{VERSION}-{side}{action}-{seq}"
        self.expected = None  # 终态回报中的累计成交量，可能先于成交明细到达
        self.sent = False
        self.score = None
        self.done = 0
        self.cancel_at = None
        self.order_id = None


class Book:
    def __init__(self):
        self.positions, self.pending, self.cooldown = {}, {}, {}
        self.new_fills = set()
        self.stats, self.fills = Counter(), Counter()
        self.cash = self.equity = self.base = CONFIG["capital"]
        self.peak = self.equity
        self.max_dd = self.fees = self.margin = 0.0
        self.available = self.cash
        self.seq = 0
        self.factor = 1.0
        self.attribution = Attribution()
        self.paused = self.halted = False

    def update_risk(self):
        self.peak = max(self.peak, self.base, self.equity)
        drawdown = 1 - self.equity / self.peak
        self.max_dd = max(self.max_dd, drawdown)
        self.paused |= self.equity <= self.base * (1 - CONFIG["daily_loss"])
        self.halted |= drawdown + 1e-12 >= CONFIG["stop_dd"]
        self.factor = (
            0 if self.paused or self.halted else 0.5 if drawdown + 1e-12 >= CONFIG["halve_dd"] else 1.0
        )

    def check_limits(self):
        """费率变化或回报后重新核算。存量超限停止增仓，新成交突破预算触发减险。"""
        margin = risk = 0.0
        chains = Counter()
        blocked = False
        for position in self.positions.values():
            spec = position.spec
            used = _margin(spec, position.direction, position.mark) * position.qty
            loss = _risk(spec, position.direction, position.mark, position.stop) * position.qty
            margin += used
            risk += loss
            chains[spec.chain] += loss
            blocked |= (
                used > self.equity * CONFIG["product_margin"]
                or loss > self.equity * CONFIG["product_risk"]
            )
        if (
            blocked
            or max(self.margin, margin) > self.equity * CONFIG["portfolio_margin"]
            or risk > self.equity * CONFIG["portfolio_risk"]
            or any(loss > self.equity * CONFIG["chain_risk"] for loss in chains.values())
        ):
            self.factor = 0
            self.stats["存量超限"] += 1
            for code in self.new_fills:
                if code in self.positions:
                    self.positions[code].exit("RF")
        self.new_fills.clear()

    def budget(self, spec):
        margin = risk = chain = reserve = 0.0
        for code, position in self.positions.items():
            margin += _margin(position.spec, position.direction, position.mark) * position.qty
            if code != spec.code:
                loss = (
                    _risk(position.spec, position.direction, position.mark, position.stop) * position.qty
                )
                risk += loss
                if spec.chain == position.spec.chain:
                    chain += loss
        for request in self.pending.values():
            if request.opening:
                pending_spec = request.spec
                position = self.positions.get(pending_spec.code)
                stop = (
                    position.stop
                    if position
                    else _stop(pending_spec, request.direction, request.price, request.atr)
                )
                reserve += _margin(pending_spec, request.direction, request.price) * (
                    request.qty - request.done
                )
                loss = _risk(pending_spec, request.direction, request.price, stop) * (
                    request.qty - request.done
                )
                risk += loss
                if spec.chain == pending_spec.chain:
                    chain += loss
        return Budget(
            self.equity,
            self.available - reserve,
            max(margin, self.margin) + reserve,
            risk,
            chain,
            self.factor,
        )

    def fill(self, request, qty, price, fee, stamp):
        spec, direction = request.spec, request.direction
        position = self.positions.get(spec.code)
        if not 0 < qty <= request.qty - request.done or not 0 < price < 1e12:
            raise ValueError("无效成交 " + request.ref)
        prior_stop = position.stop if position else None
        pnl = -fee
        if request.opening:
            self.new_fills.add(spec.code)
            if not position:
                position = self.positions[spec.code] = Position(spec, direction, price, request.atr)
                position.round_id = request.ref
                if request.layer or request.done or request.cancel_at:
                    position.exit("EX")
                    position.batches = [0] * request.layer
            position.increase(request.layer, qty, price, request.atr)
            if request.layer and (
                direction * (position.stop - position.avg) * spec.mult < _cost(spec) or position.frozen
            ):
                position.exit("RF")
        else:
            if not position or position.direction != direction or qty > position.qty:
                raise ValueError("平仓成交不匹配 " + request.ref)
            pnl += direction * (price - position.avg) * qty * spec.mult
            position.qty -= qty
            if not position.qty:
                del self.positions[spec.code]
                self.cooldown[spec.product] = stamp
            elif position.qty == position.target:
                position.reduced, position.target = True, None
        self.attribution.fill(request, qty, price, fee)
        self.cash += pnl
        self.fees += fee
        self.fills[request.reason, request.layer, direction] += qty
        request.done += qty
        print(
            "[F1成交]",
            stamp,
            request.ref,
            spec.code,
            qty,
            price,
            "费用",
            fee,
            "余仓",
            position.qty,
            "成本",
            position.avg,
            "保护价",
            prior_stop,
            "->",
            position.stop,
            "原因",
            request.reason,
            "信号时间",
            request.time,
            "持仓轮次",
            position.round_id,
        )

    def request(self, spec, direction, qty, price, reason, layer, atr, now):
        self.seq += 1
        request = Request(spec, direction, qty, price, reason, layer, atr, now, self.seq)
        self.pending[request.ref] = request
        return request


@dataclass
class ReportRow:
    net: float = 0
    peak: float = 0
    drawdown: float = 0
    fees: float = 0
    giveback: float = 0
    entries: int = 0
    signals: int = 0

    def mark(self, pnl):
        self.net = pnl
        self.peak = max(self.peak, pnl)
        self.drawdown = max(self.drawdown, self.peak - pnl)


class Attribution:
    """按实际开仓分批归因。战术减仓先消最后一批，组合权益仍按持仓加权成本核算。"""

    def __init__(self):
        self.lots = {}
        self.realized = Counter()
        self.rows = {}
        self.windows = {}
        self.baseline = {}
        self.period = "样本内"

    @staticmethod
    def key(spec, direction, kind, layer):
        return (spec.product, "多" if direction > 0 else "空", kind, layer)

    def signal(self, spec, signal, layer):
        key = self.key(spec, signal.direction, signal.kind, layer)
        self.rows.setdefault(key, ReportRow()).signals += 1

    def fill(self, order, qty, price, fee):
        code = order.spec.code
        if order.opening:
            key = self.key(order.spec, order.direction, order.reason, order.layer)
            row = self.rows.setdefault(key, ReportRow())
            row.entries += int(order.done == 0)
            row.fees += fee
            self.realized[key] -= fee
            self.lots.setdefault(code, []).append([key, price, qty, 0.0])
            return
        remaining = qty
        while remaining:
            lot = self.lots[code][-1]
            key, cost, count, best = lot
            closed = min(remaining, count)
            profit = order.direction * (price - cost) * order.spec.mult
            part_fee = fee * closed / qty
            self.realized[key] += profit * closed - part_fee
            self.rows[key].fees += part_fee
            self.rows[key].giveback += max(0, best - profit) * closed
            lot[2] -= closed
            remaining -= closed
            if not lot[2]:
                self.lots[code].pop()

    def update_excursion(self, code, position):
        for lot in self.lots.get(code, []):
            profit = position.direction * (position.mark - lot[1]) * position.spec.mult
            lot[3] = max(lot[3], profit)

    def mark(self, book, trading_day):
        floating = Counter()
        for code, position in book.positions.items():
            for lot in self.lots.get(code, []):
                profit = position.direction * (position.mark - lot[1]) * position.spec.mult
                lot[3] = max(lot[3], profit)
                floating[lot[0]] += profit * lot[2]
        for key, row in self.rows.items():
            row.mark(self.realized[key] + floating[key])
        period = "样本外" if trading_day >= OUT_OF_SAMPLE.replace("-", "") else "样本内"
        if period != self.period:
            self.baseline[period] = CONFIG["capital"] + self.windows.get(self.period, ReportRow()).net
            self.period = period
        self.windows.setdefault(period, ReportRow()).mark(
            book.equity - self.baseline.get(period, CONFIG["capital"])
        )

    def show(self):
        for key, row in sorted(self.rows.items()):
            print(
                "[F1分组]",
                *key,
                "分层实成次数/信号",
                row.entries,
                "/",
                row.signals,
                "净损益/最大回撤/已平浮盈回吐/手续费(元)",
                *(round(value, 2) for value in (row.net, row.drawdown, row.giveback, row.fees)),
            )
        for period, row in self.windows.items():
            print("[F1分段]", period, "净损益/最大回撤(元)", round(row.net, 2), round(row.drawdown, 2))


# 五、行情适配。每个 Tick 的 volume 是交易日累计量，不能直接相加。
def contracts():
    return {
        product + month: product for product, settings in PRODUCTS.items() for month in settings.months
    }


def contract_spec(code, day, low, high):
    product = code[:-4]
    settings = PRODUCTS[product]
    delivery = datetime.strptime("20" + code[-4:] + "01", "%Y%m%d")
    deadline = delivery - timedelta(days=CONFIG["exit_days"])
    default = (CONFIG["margin"], CONFIG["margin"], CONFIG["fee"], "99991231", CONFIG["max_lots"])
    long_rate, short_rate, fee, broker_day, maximum = TERMS.get((day, code), default)
    deadline = min(deadline, datetime.strptime(broker_day, "%Y%m%d"))
    if not (
        0 < min(long_rate, short_rate) <= max(long_rate, short_rate) <= 1
        and fee >= 0
        and maximum > 0
        and settings.multiplier > 0
        and settings.tick_size > 0
    ):
        raise ValueError(f"{code} {day} 合约参数无效")
    return Spec(
        code,
        product,
        settings.chain,
        settings.multiplier,
        settings.tick_size,
        long_rate,
        short_rate,
        fee,
        low,
        high,
        deadline,
        maximum,
    )


@dataclass
class Snapshot:
    oi: float
    turnover: float
    volume: int
    stamp: datetime


def previous_leaders(snapshots, day):
    """当天的任何 Tick 都不能参与选主力。只比较上一交易日收盘附近仍有数据的候选。"""
    leaders = {}
    for code, snap in snapshots.items():
        spec = contract_spec(code, day, 0, 0)
        if (
            day >= spec.deadline.strftime("%Y%m%d")
            or not (895 <= snap.stamp.hour * 60 + snap.stamp.minute <= 900)
            or snap.oi < CONFIG["min_oi"]
            or snap.volume < CONFIG["min_volume"]
            or snap.turnover <= 0
        ):
            continue
        rank = (snap.oi, snap.turnover, code)
        leaders[spec.product] = max(leaders.get(spec.product, rank), rank)
    return {product: rank[-1] for product, rank in leaders.items()}


def valid_price(price):
    return price is not None and 0 < price < 1e12 and isfinite(price)


def entry_price(spec, direction, quote):
    """按盘口加容忍跳数设置最差可接受价格。缺盘口或接近停板时不开仓。"""
    bid, ask = quote.bid, quote.ask
    space = CONFIG["limit_ticks"] * spec.tick
    if not (
        valid_price(spec.low)
        and valid_price(spec.high)
        and spec.low + space <= bid <= ask <= spec.high - space
        and ask - bid <= PRODUCTS[spec.product].spread_ticks * spec.tick
    ):
        return None
    price = (ask if direction > 0 else bid) + direction * CONFIG["slip_ticks"] * spec.tick
    return round(price, 10) if spec.low < price < spec.high else None


class Market:
    """保存一个合约的日快照和在建分钟线。新分钟的首个 Tick 不计入前一根。"""

    def __init__(self, settings):
        self.series = Series(settings.night_end, settings.minutes_left)
        self.bar = self.snapshot = self.quote = self.spec = None
        self.cumulative = 0
        self.day = None

    def update(self, tick, day, end):
        code = tick.instrument_id
        if self.day != day:
            self.day, self.cumulative = day, 0
            self.spec = contract_spec(code, day, tick.lower_limit_price, tick.upper_limit_price)
        elif (tick.lower_limit_price, tick.upper_limit_price) != (self.spec.low, self.spec.high):
            self.spec = self.spec._replace(low=tick.lower_limit_price, high=tick.upper_limit_price)

        price = tick.last_price
        self.quote = Quote(price, tick.bid_price1 or 0, tick.ask_price1 or 0)
        volume = max(0, tick.volume - self.cumulative)
        self.cumulative = tick.volume
        self.snapshot = Snapshot(tick.open_interest or 0, tick.turnover or 0, tick.volume, tick.datetime)
        bar = self.bar
        if bar is None:
            self.bar = Bar(end, price, price, price, price, volume, self.snapshot.oi)
        else:
            self.bar = Bar(
                end,
                bar.open,
                max(price, bar.high),
                min(price, bar.low),
                price,
                bar.volume + volume,
                self.snapshot.oi,
            )


# 六、组合决策。所有月份同时封线，先退出，按评分预占开仓预算，再等各自下一笔报价。
class Portfolio:
    def __init__(self):
        self.book = Book()
        self.markets = {code: Market(PRODUCTS[product]) for code, product in contracts().items()}
        self.main = {}
        self.day = ""
        self.reported = set()
        self.activity = Counter()
        self.minute_end = None
        self.now = None
        self.tick_count = 0

    def change_day(self, day):
        previous = {
            code: market.snapshot for code, market in self.markets.items() if market.day == self.day
        }
        self.main = previous_leaders(previous, day)
        if day >= START.replace("-", ""):
            for product in PRODUCTS.keys() - self.main.keys():
                self.book.stats[f"{product}昨日数据或流动性不足天数"] += 1
        self.day = day
        self.book.base = self.book.equity
        self.book.paused = False
        self.reported.clear()
        self.book.update_risk()
        for code, position in self.book.positions.items():
            position.spec = contract_spec(code, day, 0, 0)
            if day >= position.spec.deadline.strftime("%Y%m%d"):
                position.exit("RC")
        self.revalue()
        print("[F1交易日]", day, "昨日选月", self.main, "期初权益", round(self.book.base, 2))

    def revalue(self):
        book = self.book
        book.margin = 0.0
        book.equity = book.cash
        for position in book.positions.values():
            spec = position.spec
            book.margin += _margin(spec, position.direction, position.mark) * position.qty
            book.equity += position.direction * (position.mark - position.avg) * position.qty * spec.mult
        book.available = book.equity - book.margin
        book.update_risk()
        book.check_limits()

    def close_minute(self):
        book = self.book
        signals = []
        active = START.replace("-", "") <= self.day < END.replace("-", "")
        for code, market in self.markets.items():
            bar, market.bar = market.bar, None
            if not bar:
                continue
            series = market.series
            series.append(bar, self.day)
            spec = market.spec
            position = book.positions.get(code)
            if position:
                position.review(series.hour, list(series.minutes))
                if series.hour:
                    position.trail(bar.close, series.hour.atr)
            if not active or code != self.main.get(spec.product):
                continue
            if not series.valid or not series.hour or not bar.oi:
                book.stats["预热或缺分钟"] += 1
                continue
            if code not in self.reported:
                self.reported.add(code)
                self.measure(spec, bar, series.hour.atr)
            signal = series.signal(code)
            if signal:
                signals.append(signal)
            elif position:
                book.stats["持仓无新信号分钟"] += 1
        self.revalue()
        if active:
            book.attribution.mark(book, self.day)
        for signal in sorted(signals, key=lambda item: (-item.score, item.code)):
            self.reserve(signal)

    def measure(self, spec, bar, atr):
        capital = CONFIG["capital"]
        budget = Budget(capital, capital, 0, 0, 0, 1)
        for direction in DIRECTIONS:
            stop = _stop(spec, direction, bar.close, atr)
            lots, reason = order_size(spec, direction, bar.close, atr, budget)
            group = str(lots) if lots < 3 else "3+"
            self.activity[spec.product, direction, group] += 1
            print(
                "[F1测算]",
                self.day,
                spec.code,
                direction,
                "乘数/跳价/跳盈亏",
                spec.mult,
                spec.tick,
                spec.tick * spec.mult,
                "单手保证金/ATR/单手风险",
                round(_margin(spec, direction, bar.close), 2),
                round(atr, 3),
                round(_risk(spec, direction, bar.close, stop), 2),
                "首仓",
                lots,
                reason,
            )

    def reserve(self, signal):
        book = self.book
        market = self.markets[signal.code]
        spec, quote = market.spec, market.quote
        position = book.positions.get(spec.code)
        direction = signal.direction
        layer = len(position.batches) if position else 0
        book.stats["信号"] += 1
        hhmm = signal.time.hour * 100 + signal.time.minute
        if any(start <= hhmm < end for start, end in PRODUCTS[spec.product].blocked_windows):
            book.stats["时段限制"] += 1
            return
        if (
            any(
                position.spec.product == spec.product and position.spec.code != spec.code
                for position in book.positions.values()
            )
            or any(request.spec.product == spec.product for request in book.pending.values())
            or market.series.hour.time <= book.cooldown.get(spec.product, datetime.min)
        ):
            book.stats["冷却或旧仓或在途"] += 1
            return
        if position and (
            position.direction != direction
            or layer > 2
            or position.frozen
            or position.target is not None
        ):
            book.stats["禁止加仓"] += 1
            return
        book.attribution.signal(spec, signal, layer)
        price = entry_price(spec, direction, quote)
        if (
            price is None
            or (signal.time - market.snapshot.stamp).total_seconds() > CONFIG["quote_seconds"]
        ):
            book.stats["盘口或行情过期"] += 1
            return
        if position and not self.profitable(position, quote.last):
            book.stats["浮盈或间距"] += 1
            return
        qty, reason = order_size(spec, direction, price, signal.atr, book.budget(spec), position)
        if not qty:
            book.stats[reason] += 1
            return
        order = book.request(spec, direction, qty, price, signal.kind, layer, signal.atr, signal.time)
        order.score = signal.score
        print("[F1信号]", signal, order.ref, "预占", qty)

    @staticmethod
    def profitable(position, last):
        return (
            position.direction * (last - position.avg) * position.spec.mult > _cost(position.spec)
            and position.direction * (last - position.last_price)
            >= CONFIG["add_atr"] * position.last_atr
        )

    def ingest(self, tick):
        """只在跨分钟时扫描组合，平时仅处理本合约行情。返回需要检查委托的合约。"""
        code, now = tick.instrument_id, tick.datetime
        if code not in self.markets or not valid_price(tick.last_price):
            return ()
        day = str(tick.trading_day).replace("-", "")
        if not (len(day) == 8 and day.isdigit()):
            raise ValueError(f"{code} 缺少有效交易日")
        if day < self.day or (day == self.day and self.now and now < self.now):
            self.book.stats["乱序Tick"] += 1
            return ()
        minute = now.replace(second=0, microsecond=0)
        end = minute + MINUTE
        market = self.markets[code]
        # 开盘集合竞价和休市不造线。收盘整点最后一个切片归入刚结束的一分钟。
        if not _slot(end, market.series.night):
            if now.second or not _slot(minute, market.series.night):
                return ()
            end = minute
        boundary = self.minute_end != end or self.day != day
        if boundary and self.minute_end:
            self.close_minute()
        if day != self.day:
            self.change_day(day)
        self.minute_end = end
        self.now = now
        self.tick_count += 1
        market.update(tick, day, end)
        position = self.book.positions.get(code)
        if position:
            position.spec = market.spec
            hour = market.series.hour
            position.trail(tick.last_price, hour.atr if hour else position.last_atr)
            self.book.attribution.update_excursion(code, position)
            self.revalue()
        if boundary:
            return {code} | {order.spec.code for order in self.book.pending.values()}
        return (code,)

    def summary(self):
        book = self.book
        self.revalue()
        book.attribution.mark(book, self.day)
        book.attribution.show()
        print("[F1测算分布] 品种/方向/首仓手数组的交易日数", dict(self.activity))
        print("[F1统计]", dict(book.stats), "成交手数", dict(book.fills))
        print(
            "[F1汇总]",
            START,
            END,
            "Tick",
            self.tick_count,
            "权益",
            round(book.equity, 2),
            "净损益",
            round(book.equity - CONFIG["capital"], 2),
            "最大回撤",
            f"{book.max_dd:.2%}",
            "手续费",
            round(book.fees, 2),
            "未平",
            {k: position.qty for k, position in book.positions.items()},
            "在途",
            list(book.pending),
        )
        if self.day:
            missing = [code for code, market in self.markets.items() if not market.day]
            if missing:
                print("[F1警告] 全程未收到 Tick", missing)
        if not self.activity:
            print("[F1警告] 无有效测算。检查数据覆盖、交易日、候选月份和小时线预热。")


# 七、PythonGO v2 适配。只从 main 创建的 PythonLAB 实例接收报单权限。
class Params(BaseParams):
    exchange: str = Field(default="", title="交易所代码")
    instrument_id: str = Field(default="", title="实际月份合约")


class F1(BaseStrategy):
    """F1 商品期货双向波段（PythonLAB 历史回测专用）"""

    def __init__(self):
        super().__init__()
        self.params_map = Params()
        self.state_map = BaseState()
        self.portfolio = Portfolio()
        self.backtest_enabled = False
        self.started = self.reported = False
        self.by_id = {}
        self.seen_trades = set()
        self.submitting = None

    def on_start(self):
        if not self.backtest_enabled or self.started:
            raise RuntimeError("F1 仅允许从 PythonLAB 启动全新回测，禁止接管账户或中途重启。")
        self.started = True
        super().on_start()

    def on_stop(self):
        self.finish()
        super().on_stop()

    def finish(self):
        if not self.reported:
            self.reported = True
            self.portfolio.summary()

    def on_tick(self, tick):
        if not self.backtest_enabled or self.reported:
            return
        super().on_tick(tick)
        codes = self.portfolio.ingest(tick)
        for code in codes:
            self.manage(code, code == tick.instrument_id)

    def manage(self, code, fresh):
        """撤销失效增仓意图。保护性平仓可以抢占同分钟的增仓和未完成减仓。"""
        portfolio = self.portfolio
        book, now = portfolio.book, portfolio.now
        market = portfolio.markets[code]
        position = book.positions.get(code)
        if not book.pending and (not position or position.target is None):
            return
        for order in list(book.pending.values()):
            if order.spec.code != code:
                continue
            age = (now - order.time).total_seconds()
            stale = age >= CONFIG["order_seconds"] or age < 0
            if order.opening:
                series = market.series
                stale |= (
                    not book.factor
                    or not series.valid
                    or not series.hour
                    or order.direction not in series.hour.kinds
                    or market.day != portfolio.day
                    or portfolio.main.get(order.spec.product) != code
                    or (position is not None and (position.frozen or position.target is not None))
                )
                if not order.sent:
                    stale |= age > CONFIG["quote_seconds"]
            elif position and position.target == 0 and order.reason == "RED":
                stale = True
            if stale:
                self.cancel_request(order)
            elif fresh and not order.sent:
                self.send_reserved(order, market, position)

        if not fresh or not position or position.target is None:
            return
        closing = sum(
            request.qty - request.done
            for request in book.pending.values()
            if request.spec.code == code and not request.opening
        )
        qty = min(position.qty - position.target - closing, position.spec.maximum)
        if qty <= 0:
            return
        spec, quote = position.spec, market.quote
        opposite = quote.bid if position.direction > 0 else quote.ask
        if not valid_price(opposite):
            book.stats["停板或无对手盘"] += 1
            return
        price = opposite - position.direction * CONFIG["slip_ticks"] * spec.tick
        if valid_price(spec.low) and valid_price(spec.high):
            price = min(spec.high, max(spec.low, price))
        if PRODUCTS[spec.product].exchange in ("SHFE", "INE"):
            # 同一指令跨今昨仓可能产生两个编号。每次仅平一类，余量下个 Tick 再核对。
            actual = self.get_position(instrument_id=code)
            if actual is None:
                book.stats["持仓待核对"] += 1
                return
            side = actual.long if position.direction > 0 else actual.short
            qty = min(qty, side.td_close_available or side.yd_close_available)
            if qty <= 0:
                return
        request = book.request(
            spec,
            position.direction,
            qty,
            round(price, 10),
            position.reason,
            None,
            market.series.hour.atr if market.series.hour else position.last_atr,
            now,
        )
        self.submit(request)

    def send_reserved(self, order, market, position):
        """用新报价复核只减不增。暂时移除本意图，避免自身预算被计算两次。"""
        book = self.portfolio.book
        book.pending.pop(order.ref)
        quote = market.quote
        price = entry_price(market.spec, order.direction, quote)
        if (
            price is None
            or order.direction * (price - order.price) > 0
            or (position and not self.portfolio.profitable(position, quote.last))
        ):
            book.stats["下一报价失效"] += 1
            return
        lots, reason = order_size(
            market.spec, order.direction, price, order.atr, book.budget(market.spec), position
        )
        if not lots:
            book.stats[reason] += 1
            return
        order.qty = min(order.qty, lots)
        order.price = price
        book.pending[order.ref] = order
        self.submit(order)

    def submit(self, order):
        if not self.backtest_enabled:
            raise RuntimeError("禁止在历史回测以外报单")
        side = order.direction if order.opening else -order.direction
        method = self.send_order if order.opening else self.auto_close_position
        spec = order.spec
        position = self.portfolio.book.positions.get(spec.code)
        stop = position.stop if position else _stop(spec, order.direction, order.price, order.atr)
        print(
            "[F1委托]",
            self.portfolio.now,
            order.ref,
            spec.code,
            order.qty,
            order.price,
            "评分/ATR/保护价/每手风险",
            order.score,
            order.atr,
            stop,
            _risk(spec, order.direction, order.price, stop),
        )
        order.sent = True
        self.submitting = order  # 部分引擎在报单函数返回前同步触发回报
        try:
            order_id = method(
                exchange=PRODUCTS[spec.product].exchange,
                instrument_id=spec.code,
                volume=order.qty,
                price=order.price,
                order_direction="buy" if side > 0 else "sell",
                memo=order.ref,
            )
        finally:
            self.submitting = None
        if order.ref not in self.portfolio.book.pending:
            return
        if order_id is None or order_id == -1:
            self.portfolio.book.stats["报单失败"] += 1
            self.complete(order, order.done)
        else:
            order.order_id = order_id
            self.by_id[order_id] = order

    def cancel_request(self, order):
        book = self.portfolio.book
        if not order.sent:
            book.pending.pop(order.ref, None)
            book.stats["意图失效"] += 1
        elif order.cancel_at is None and order.expected is None and order.order_id is not None:
            order.cancel_at = self.portfolio.now
            if self.cancel_order(order_id=order.order_id) == -1:
                order.cancel_at = None
                book.stats["撤单待核对"] += 1

    def lookup(self, event):
        memo = getattr(event, "memo", None)
        order = self.portfolio.book.pending.get(memo) or self.by_id.get(event.order_id)
        if (
            order is None
            and not memo
            and self.submitting
            and event.instrument_id == self.submitting.spec.code
        ):
            order = self.submitting
        if order and order.spec.code == event.instrument_id:
            return order
        return None

    def complete(self, order, expected):
        """撤单和成交可乱序。累计实成对齐前不释放冻结量。"""
        if not order.done <= expected <= order.qty:
            raise RuntimeError(f"{order.ref} 委托与成交不一致")
        order.expected = expected
        if order.done == expected:
            self.portfolio.book.pending.pop(order.ref, None)
            self.by_id.pop(order.order_id, None)

    def on_order(self, order):
        super().on_order(order)
        request = self.lookup(order)
        if request and order.status in ("全部成交", "部成部撤", "已撤销", "投资经理驳回", "交易员驳回"):
            self.complete(request, order.traded_volume)

    def on_cancel(self, order):
        super().on_cancel(order)
        request = self.lookup(order)
        if request:
            self.complete(request, request.qty - order.cancel_volume)
            self.portfolio.book.stats["已撤"] += 1

    def on_trade(self, trade, log=False):
        super().on_trade(trade, log)
        request = self.lookup(trade)
        identity = (trade.instrument_id, trade.order_id, trade.trade_id)
        if trade.trade_id and identity in self.seen_trades:
            return
        if not request:
            raise RuntimeError(f"无法关联回测成交 {trade.instrument_id} {trade.order_id}")
        if trade.trade_id:
            self.seen_trades.add(identity)
        fee = request.spec.fee * trade.volume / 2
        self.portfolio.book.fill(request, trade.volume, trade.price, fee, self.portfolio.now)
        self.portfolio.revalue()
        if request.done == request.qty or request.expected is not None:
            self.complete(request, request.qty if request.expected is None else request.expected)

    def on_error(self, error):
        print("[F1错误]", error)
        if "orderID" not in error:
            raise RuntimeError(error.get("errMsg", "PythonLAB 运行错误"))
        request = self.by_id.get(int(error["orderID"])) or self.submitting
        if request:
            if str(error.get("errCode")) == "0004":
                request.cancel_at = None
            else:
                self.complete(request, request.done)
        self.portfolio.book.stats["报撤单错误"] += 1


# 对照组每次用全新的回测进程，避免沿用上一轮引擎的资金、订单和数据状态。
SCENARIOS = {
    "base": {},
    "no_add": {"max_adds": 0},
    "margin30": {"portfolio_margin": 0.30},
    "stress": {"margin": 0.20, "fee": 8.0, "slip_ticks": 2},
}


def main():
    from pythongo.backtesting.engine import run
    from pythongo.backtesting.models import Config

    scenario = os.getenv("F1_CASE", "base")
    if scenario not in SCENARIOS:
        raise ValueError(f"F1_CASE 请选择 {list(SCENARIOS)}")
    CONFIG.update(SCENARIOS[scenario])
    print(
        "[F1方案]",
        scenario,
        "加仓次数/组合保证金上限/保证金率/双边费",
        CONFIG["max_adds"],
        CONFIG["portfolio_margin"],
        CONFIG["margin"],
        CONFIG["fee"],
    )
    dates = [date.fromisoformat(value) for value in (REPLAY_FROM, START, OUT_OF_SAMPLE, END)]
    if not dates[0] <= dates[1] < dates[2] < dates[3]:
        raise ValueError("请检查预热、回测、样本外和结束日期的顺序")
    universe = contracts()
    if not universe or len(universe) != sum(len(position.months) for position in PRODUCTS.values()):
        raise ValueError("候选月份为空或重复")
    for code in universe:
        contract_spec(code, START.replace("-", ""), 0, 0)
    params = Params(
        exchange=";".join(PRODUCTS[position].exchange for position in universe.values()),
        instrument_id=";".join(universe),
    )
    print("[F1启动]", REPLAY_FROM, "预热，交易区间", START, END, "不含结束日", params.instrument_id)
    access_key = os.getenv("QUANTFAIR_ACCESS_KEY") or getpass("QuantFair AccessKey: ")
    secret = os.getenv("QUANTFAIR_ACCESS_SECRET") or getpass("QuantFair AccessSecret: ")
    if not access_key.strip() or not secret.strip():
        raise ValueError("需要 QuantFair 回测密钥")
    config = Config(
        access_key=access_key.strip(),
        access_secret=secret.strip(),
        margin_rate=CONFIG["margin"],
        fee_rate=0.0,
        fee_extra=CONFIG["fee"] / 2,
        save_order_details=False,
        show_progress=False,
    )
    strategy = F1()
    strategy.backtest_enabled = True
    run(
        config=config,
        strategy_cls=strategy,
        strategy_params=params,
        start_date=REPLAY_FROM,
        end_date=END,
        initial_capital=CONFIG["capital"],
    )
    strategy.finish()


if __name__ == "__main__":
    main()
