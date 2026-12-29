"""V2 商品期货双向波段。部署为 pyStrategy/self_strategy/V2.py。

PythonGO 只读观察。PythonLAB 通过 pyStrategy/reports_v2.py 加载同一策略。
单独跑回测时也可将四个源文件放在 pyStrategy 根目录，直接运行 strategies_v2.py。
"""

import itertools
from collections import Counter, deque, namedtuple
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from math import ceil, floor, isfinite, ulp

from configs_v2 import (
    CONFIG,
    END,
    MAX_HISTORY_DAYS_PER_QUERY,
    OUT_OF_SAMPLE,
    PRODUCTS,
    REASONS,
    START,
    TERMS,
    VERSION,
    side,
)
from pythongo.base import BaseParams, BaseState, BaseStrategy, Field

Bar = namedtuple("Bar", "time open high low close volume oi")
Trend = namedtuple("Trend", "time close slow atr s5 s10 adx er scores kinds turns direction_score")
Spec = namedtuple("Spec", "code product chain mult tick long short fee low high deadline maximum")
Quote = namedtuple("Quote", "last bid ask")
Budget = namedtuple("Budget", "equity available margin risk chain factor")
Signal = namedtuple("Signal", "score code direction kind atr time")

DIRECTIONS = (1, -1)
# MA10、MA5、排列、收盘位置、涨跌、结构、持仓量。量能与波动的公共分相减抵消。
DIRECTION_MAX = 15 + 10 + 10 + 10 + 5 + 10 + 15
MINUTE = timedelta(minutes=1)
DAY_SESSIONS = ((540, 615), (630, 690), (810, 900))  # 北京时间，自午夜起的分钟数


def validate_protection():
    """两个入口共用。PythonLAB 在读取密钥、请求行情前先检查保护参数。"""
    for key in ("stop_atr", "first_price_atr", "trail_atr", "preclose_loss_atr"):
        value = CONFIG[key]
        if type(value) not in (float, int) or not isfinite(value) or value <= 0:
            raise ValueError(f"{key} 必须为正的有限 ATR 倍数")
    value = CONFIG["trail_start_atr"]
    if type(value) not in (float, int) or not isfinite(value) or value < 0:
        raise ValueError("trail_start_atr 必须为非负的有限 ATR 倍数")
    minutes = CONFIG["preclose_minutes"]
    start, end = DAY_SESSIONS[-1]
    if type(minutes) is not int or not 0 < minutes < end - start:
        raise ValueError("preclose_minutes 必须为正整数，且复核时点须落在下午交易时段内")


def action(reason, layer):
    if layer is None:
        return "减仓" if reason == "RED" else "平仓"
    return f"加仓{layer}" if layer else "开仓"


def number(value):
    """缺失、非数与行情接口的无效极大值统一显示为 --，避免把未知当成零。"""
    return f"{value:.2f}" if isinstance(value, (int, float)) and abs(value) < 1e20 else "--"


def score_line(hour):
    return (
        f"60m {hour.time:%m-%d %H:%M} | 方向分{hour.direction_score:+.2f} "
        f"多{hour.scores[1]} 空{hour.scores[-1]} | "
        f"快斜率{hour.s5:+.2f} 慢斜率{hour.s10:+.2f} ATR{hour.atr:.2f} "
        f"ADX{hour.adx:.2f} ER{hour.er:.2f}"
    )


def waiting_reason(series):
    """只读解释。这里不能再次调用 signal，否则会消费突破或回调事件。"""
    if not series.hour or not series.valid:
        return f"60m预热或数据不足，已收{len(series.history)}根"
    last = series.minutes[-1]
    _, remaining, tail = _slot(last.time, series.night)
    if tail or remaining < series.minutes_left:
        return "尾段或剩余交易时间不足"
    if not series.hour.kinds:
        return f"观望，方向分{series.hour.direction_score:+.2f}"
    return "等待1m确认" + "、".join(side(d) + REASONS[k] for d, k in series.hour.kinds.items())


def _price(value, tick, up):
    units = value / tick
    return round((ceil(units - 1e-9) if up else floor(units + 1e-9)) * tick, 10)


def _stop(spec, direction, extreme, atr):
    return _price(extreme - direction * CONFIG["stop_atr"] * atr, spec.tick, direction < 0)


def _reached(direction, price, base, distance):
    # 报价和计算出的门槛可能相差一个浮点末位，例如 900.08 + 0.08。不能提前一跳启动。
    start = base + direction * distance
    return direction * (price - start) >= -ulp(start)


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


def _score_direction(score):
    limit = CONFIG["min_score"]
    return 1 if score > limit else -1 if score < -limit else 0


def trend(rows):
    """已收小时线的方向分决定候选，单侧分供开加仓排序。回调恢复优先于突破。"""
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
    path = sum(abs(previous - bar) for previous, bar in zip(closes[-11:-1], closes[-10:]))
    er = abs(closes[-1] - closes[-11]) / path if path else 0
    base = sum(bar.volume for bar in rows[-6:-1]) / 5.0
    if not base:
        return None
    volume_ratio = rows[-1].volume / base
    hist = sorted(ratios[-41:-1])
    common_score = (
        15 if volume_ratio >= 1.5 else 10 if volume_ratio >= 1 else 5 if volume_ratio >= 0.7 else 0
    )
    common_score += 10 * (_percentile(hist, 0.15) <= ratios[-1] <= _percentile(hist, 0.80))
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
            common_score
            + 15 * qualifies
            + 10 * (direction * s5 > 0)
            + 10 * (aligned and width >= CONFIG["width"])
        )
        score += 10 * (direction * (closes[-1] - fast) > 0) + 5 * moving + 10 * (broke or pull)
        if moving:
            score += 15 if rows[-1].oi > rows[-2].oi else 5
        scores[direction] = score

    direction_score = (scores[1] - scores[-1]) * 100 / DIRECTION_MAX
    direction = _score_direction(direction_score)
    if direction:
        # 没有同向回调恢复时，仍须等完整的分钟突破。
        kinds[direction] = "P" if direction in turns else "B"
    return Trend(
        rows[-1].time, closes[-1], slow, atr, s5, s10, adx, er, scores, kinds, turns, direction_score
    )


def _hm(value):
    return int(value[:2]) * 60 + int(value[2:])


def _preclose(stamp, night):
    """只在日盘、夜盘各自收市前的指定分钟收线时复核。"""
    end = (stamp.hour * 60 + stamp.minute + CONFIG["preclose_minutes"]) % 1440
    return end == DAY_SESSIONS[-1][1] or (bool(night) and end == _hm(night))


def _slot(t, night):
    """收线标签。日盘累计交易分钟，夜盘单独锚定 21:00。返回序号、剩余连续时间、尾段。"""
    m = t.hour * 60 + t.minute
    offset = 0
    for start, end in DAY_SESSIONS:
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
        # 客户端补线不提供交易日，跨午夜的夜盘统一归到 21:00 所在的自然日。
        session_date = bar.time.date() - timedelta(days=1) if bar.time.hour < 8 else bar.time.date()
        key = (trading_day or session_date, night_session, (i - 1) // 60)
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
        """只在收线时调用一次。突破参考区间排除当前分钟，回调按小时转向时间去重。"""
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
        # 首笔实成确定整轮启动门槛。后续分笔只更新加仓间距的基准。
        self.first_price, self.first_atr = price, atr
        self.extreme = self.mark = price
        self.initial = self.stop = _stop(spec, direction, price, atr)
        self.first_protected = False
        self.trailing = False
        self.current_atr = atr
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
        # 迟到的成交沿用最近有效小时 ATR，不能用旧委托的 ATR 覆盖它。
        self.trail(price, self.current_atr)

    def protection(self):
        first = "已触发" if self.first_protected else "未触发"
        state = "已启动" if self.trailing else "未启动"
        return f"初始保护{self.initial} 极值{self.extreme} 首价保护{first} 移动{state} 保护价{self.stop}"

    def status(self, main):
        if self.target is not None:
            return f"{REASONS[self.reason]}，目标{self.target}手"
        if self.reduced:
            return "已减仓，余仓保护中"
        if self.frozen:
            return "转弱后禁止加仓"
        if main.get(self.spec.product) != self.spec.code:
            return "旧合约，仅保护原仓"
        return "未触发退出条件"

    def exit(self, reason):
        if self.target != 0:
            self.target, self.reason = 0, reason

    def stop_reason(self):
        """按实际触线价归因。跟踪启动后，生效的保护价仍可能是首价。"""
        if self.stop == self.initial:
            return "SL"
        if self.first_protected and self.stop == self.first_price:
            return "FP"
        return "TS"

    def trail(self, price, atr):
        """先查旧线。首价保护和移动跟踪可同笔生效，均只收紧，随后再查触线。"""
        direction = self.direction
        self.mark = price
        if direction * (price - self.stop) <= 0:
            self.exit(self.stop_reason())
            return
        if direction * (price - self.extreme) > 0:
            self.extreme = price
        if atr and atr > 0 and isfinite(atr):
            self.current_atr = atr
        if not self.first_protected and self.target != 0:
            distance = CONFIG["first_price_atr"] * self.first_atr
            if _reached(direction, self.extreme, self.first_price, distance):
                self.first_protected = True
                if direction * (self.first_price - self.stop) > 0:
                    self.stop = self.first_price
        if not self.trailing:
            distance = CONFIG["trail_start_atr"] * self.first_atr
            self.trailing = _reached(direction, self.extreme, self.first_price, distance)
        if self.trailing:
            line = _price(
                self.extreme - direction * CONFIG["trail_atr"] * self.current_atr,
                self.spec.tick,
                direction < 0,
            )
            if direction * (line - self.stop) > 0:
                self.stop = line
        if direction * (price - self.stop) <= 0:
            self.exit(self.stop_reason())

    def review(self, hour, bars):
        """先看反向和转弱，已有平减仓目标则跳过长休市前降险。"""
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
        # 先处理原有退出和转弱减仓。这里只设置目标，等本合约新报价再报单。
        if self.target is None and not self.trailing and bars:
            bar = bars[-1]
            if _preclose(bar.time, PRODUCTS[self.spec.product].night_end) and _reached(
                -direction, bar.close, self.first_price, CONFIG["preclose_loss_atr"] * self.first_atr
            ):
                self.exit("GB")
                print(
                    f"[长休市前降险] {bar.time} {self.spec.code} {side(direction)} "
                    f"首价{self.first_price} 首笔ATR{self.first_atr:.4f} 收盘{bar.close} 目标0手"
                )


def order_size(spec, direction, price, atr, budget, position=None, limits=None):
    """budget.margin 含旧仓和挂单，risk/chain 排除待重算的本仓。"""
    equity = budget.equity
    if not budget.factor or equity <= 0:
        return 0, "暂停"
    held = 0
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
        if direction * (price - position.avg) * spec.mult <= _cost(spec) or not _reached(
            direction, price, position.last_price, CONFIG["add_atr"] * position.last_atr
        ):
            return 0, "浮盈或间距"
        decreasing = min(position.batches[0] * (3 - layer) // 3, position.batches[-1] - 1)
        maximum = min(maximum, decreasing)
        held = position.qty
    if maximum < 1:
        return 0, "递减取整"
    unit = _margin(spec, direction, price)
    margins = {
        "品种保证金": equity * CONFIG["product_margin"] - held * unit,
        "组合保证金": equity * CONFIG["portfolio_margin"] - budget.margin,
        "现金留存": budget.available - equity * CONFIG["cash_reserve"],
    }
    if not position:
        margins["首仓保证金"] = equity * CONFIG["initial_margin"]
    margin_lots = {key: floor(value / unit) for key, value in margins.items()}
    # 复盘沿用同一次计算的各项上限，不为打印重新测算或再次消费信号。
    if limits is not None:
        limits["单笔上限"] = spec.maximum
        if position:
            limits["递减取整"] = decreasing
        limits.update(margin_lots)
    maximum = min(maximum, min(margin_lots.values()))
    if maximum < 1:
        return 0, "保证金"
    stop = position.stop if position else _stop(spec, direction, price, atr)
    risks = {
        "品种风险": equity * CONFIG["product_risk"],
        "组合风险": equity * CONFIG["portfolio_risk"] - budget.risk,
        "产业链风险": equity * CONFIG["chain_risk"] - budget.chain,
    }
    risk_per_lot = _risk(spec, direction, price, stop)
    if stop <= 0 or direction * (price - stop) <= 0:
        return 0, "止损"
    # 浮盈不能抵扣市价到保护价的风险。扣除原有持仓风险后，按剩余额度算手数。
    existing_risk = held * risk_per_lot
    risk_lots = {key: floor((value - existing_risk) / risk_per_lot) for key, value in risks.items()}
    if limits is not None:
        limits.update(risk_lots)
    maximum = min(maximum, min(risk_lots.values()))
    if maximum < 1:
        return 0, "止损风险预算"
    for qty in range(maximum, 0, -1):
        if position:
            # 在保护价一次性平清后，整轮持仓至少净保本。
            net = direction * ((stop - position.avg) * held + (stop - price) * qty) * spec.mult - (
                held + qty
            ) * _cost(spec)
            if net < 0:
                continue
            if limits is not None and qty < maximum:
                limits["止损保本"] = qty
        return qty, "OK"
    return 0, "未保本"


def size_note(limits, lots, reason):
    names = "、".join(key for key, value in limits.items() if max(0, value) == lots)
    return names or reason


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
        self.direction_score = None
        self.limit_note = ""
        self.done = 0
        self.cancel_at = None
        self.order_id = None


class Book:
    def __init__(self):
        self.positions, self.pending, self.cooldown = {}, {}, {}
        self.new_fills = set()
        self.stats, self.fills = Counter(), Counter()
        self.executions = []
        self.realized = Counter()
        self.cash = self.equity = self.base = CONFIG["capital"]
        self.peak = self.equity
        self.drawdown = self.max_dd = self.max_loss = 0.0
        self.fees = self.margin = 0.0
        self.risk_minutes = Counter()
        self.available = self.cash
        self.seq = 0
        self.attribution = Attribution()
        self.paused = self.over_limit = False

    @property
    def factor(self):
        """开加仓只在日亏暂停或存量超限时关闭，允许时使用全部剩余预算。"""
        return 0 if self.paused or self.over_limit else 1

    def risk_note(self):
        if self.paused:
            return "当日亏损暂停开加"
        if self.over_limit:
            return "保证金或风险超限"
        return "允许评估开加"

    def update_risk(self):
        self.paused |= self.equity <= self.base * (1 - CONFIG["daily_loss"])
        # 权益高点、回撤比例和回吐金额只用于统计，不参与交易决策。
        self.peak = max(self.peak, self.base, self.equity)
        self.drawdown = 1 - self.equity / self.peak
        self.max_dd = max(self.max_dd, self.drawdown)
        self.max_loss = max(self.max_loss, self.peak - self.equity)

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
        self.over_limit = (
            blocked
            or max(self.margin, margin) > self.equity * CONFIG["portfolio_margin"]
            or risk > self.equity * CONFIG["portfolio_risk"]
            or any(loss > self.equity * CONFIG["chain_risk"] for loss in chains.values())
        )
        if self.over_limit:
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
        expected = request.qty if request.expected is None else request.expected
        if not 0 < qty <= expected - request.done or not 0 < price < 1e12:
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
        self.realized[spec.product, direction] += pnl
        self.executions.append(
            {
                "time": stamp.isoformat(" ", timespec="seconds"),
                "code": spec.code,
                "product": spec.product,
                "side": side(direction),
                "action": action(request.reason, request.layer),
                "order_side": "买入" if (direction > 0) == request.opening else "卖出",
                "reason": REASONS[request.reason],
                "qty": qty,
                "price": price,
                "fee": fee,
                # 本笔回报入账前最近一次估值，不含本笔成交和手续费的影响。
                "dd_before": self.drawdown,
                "net": pnl,
                "left": position.qty,
                "ref": request.ref,
                "score": request.score,
                "direction_score": request.direction_score,
                "atr": request.atr,
                "limit_note": request.limit_note,
                "first_price": position.first_price,
                "first_atr": position.first_atr,
                "initial": position.initial,
                "first_protected": position.first_protected,
                "trailing": position.trailing,
                "extreme": position.extreme,
                "stop": position.stop,
            }
        )
        print(
            f"【{action(request.reason, request.layer)}成交】{stamp:%Y%m%d %H:%M:%S} "
            f"{spec.code} {side(direction)} {qty}手@{price} 费用{fee:.2f} | "
            f"已成{request.done}/{request.qty}手 余仓{position.qty}手 成本{position.avg:.2f} "
            f"原保护价{number(prior_stop)} → {position.protection()} | {REASONS[request.reason]} "
            f"{request.ref} 信号{request.time:%m-%d %H:%M} 持仓轮次{position.round_id}"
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
        self.period = "前段"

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
        period = "末段" if trading_day >= OUT_OF_SAMPLE.replace("-", "") else "前段"
        if period != self.period:
            self.baseline[period] = CONFIG["capital"] + self.windows.get(self.period, ReportRow()).net
            self.period = period
        self.windows.setdefault(period, ReportRow()).mark(
            book.equity - self.baseline.get(period, CONFIG["capital"])
        )

    def show(self):
        for key, row in sorted(self.rows.items()):
            print(
                "[V2分组]",
                *key,
                "分层实成次数/信号",
                row.entries,
                "/",
                row.signals,
                "净损益/最大回撤/已平浮盈回吐/手续费(元)",
                *(round(value, 2) for value in (row.net, row.drawdown, row.giveback, row.fees)),
            )
        for period, row in self.windows.items():
            print("[V2分段]", period, "净损益/最大回撤(元)", round(row.net, 2), round(row.drawdown, 2))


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

    def rank(self, code):
        # 成交量相同才比较持仓量、成交额和代码，避免结果依赖到达顺序。
        return self.volume, self.oi, self.turnover, code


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
        rank = snap.rank(code)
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
        self.entry_notes = {}
        self.last_pool = None
        self.last_summary_day = None
        self.report = None  # 仅 PythonLAB 入口注入报告，客户端不导入画图模块。

    def change_day(self, day):
        previous = {
            code: market.snapshot for code, market in self.markets.items() if market.day == self.day
        }
        if self.day and self.day >= START.replace("-", ""):
            self.daily_summary()
        self.main = previous_leaders(previous, day)
        # 当日主力的自身前收。换月时不能用旧主力价格作分母。
        if self.report is not None:
            self.report.begin_day(self)
        self.entry_notes.clear()
        print(
            f"[选品结果] {day} | 上一交易日{self.day or '无'} | 白名单{len(PRODUCTS)}个，入池{len(self.main)}个"
        )
        for product, settings in PRODUCTS.items():
            code = self.main.get(product)
            if not code:
                print(f"  {product} 无可用月份，检查昨日收盘数据、交割期限与流动性")
                continue
            snap = previous[code]
            count = sum(c[:-4] == product for c in previous)
            print(
                f"  [合约信息] {code} | 收到{count}/{len(settings.months)}个月份 "
                f"昨日成交量{snap.volume:.0f} 持仓量{snap.oi:.0f} | 乘数{settings.multiplier} 最小价位{settings.tick_size}"
            )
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
        print(f"[V2交易日] {day} 期初权益{self.book.base:.2f}")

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

    def daily_summary(self):
        """每日打印一次账户概况，累计数据在最终汇总中展开。"""
        if not self.day or self.last_summary_day == self.day:
            return
        self.last_summary_day = self.day
        book = self.book
        if self.report is not None and START.replace("-", "") <= self.day < END.replace("-", ""):
            self.report.record(self)
        book.executions.clear()
        print(
            f"[交易日汇总] {self.day} 权益{book.equity:.2f} 可用{book.available:.2f} "
            f"当日变动{book.equity - book.base:+.2f} 保证金{book.margin:.2f} | "
            f"持仓{len(book.positions)}笔 在途{len(book.pending)}笔 | {book.risk_note()}"
        )
        for code, position in sorted(book.positions.items()):
            batches = "+".join(map(str, position.batches))
            print(
                f"  {code} {side(position.direction)}{position.qty}手 分批{batches} "
                f"成本{position.avg:.2f} {position.protection()} | {position.status(self.main)}"
            )
        for order in book.pending.values():
            print(
                f"  在途 {order.ref} {order.spec.code} 已成{order.done}/{order.qty}手 "
                f"{'待撤' if order.cancel_at else '待确认'}"
            )

    def pool_status(self):
        """状态变化时解释为什么在等。明细开关只影响输出，不影响信号逻辑。"""
        rows = []
        book = self.book
        for product, code in sorted(self.main.items()):
            hour = self.markets[code].series.hour
            position = book.positions.get(code)
            note = self.entry_notes.get(code, "缺已收1m线")
            if any(r.spec.product == product for r in book.pending.values()):
                note = "委托未完成"
            elif any(p.spec.product == product and p.spec.code != code for p in book.positions.values()):
                note = "旧合约尚未清仓"
            elif position and (position.frozen or position.target is not None):
                note = position.status(self.main)
            elif not book.factor:
                note = book.risk_note()
            rows.append((code, note, hour.time if hour else None))
        signature = (self.day, tuple(rows), book.factor)
        if signature == self.last_pool:
            return
        self.last_pool = signature
        print(f"[合约池状况] {self.minute_end} 可用{book.available:.2f} | {book.risk_note()}")
        for code, note, _ in rows:
            print(f"  {code} | {note}")
            hour = self.markets[code].series.hour
            if CONFIG["log_detail"] and hour:
                print("   ", score_line(hour))

    def close_minute(self):
        book = self.book
        signals = []
        self.entry_notes.clear()
        active = START.replace("-", "") <= self.day < END.replace("-", "")
        for code, market in self.markets.items():
            bar, market.bar = market.bar, None
            if not bar:
                continue
            series = market.series
            series.append(bar, self.day)
            if (
                active
                and self.report is not None
                and (code == self.main.get(market.spec.product) or code in book.positions)
                and series.history
                and series.history[-1].time == bar.time
            ):
                # 仅读取刚收完的小时线，决不为画图额外调用会消费事件的 signal()。
                self.report.record_hour(self.day, code, series.history[-1], series.hour)
            spec = market.spec
            position = book.positions.get(code)
            if position:
                position.review(series.hour, list(series.minutes))
                position.trail(bar.close, series.hour.atr if series.hour else position.current_atr)
                if series.hour and series.hour.time == bar.time:
                    print(
                        f"[持仓复核] {bar.time} {code} {side(position.direction)}{position.qty}手 "
                        f"成本{position.avg:.2f} {position.protection()} | {position.status(self.main)}"
                    )
            if not active or code != self.main.get(spec.product):
                continue
            self.entry_notes[code] = waiting_reason(series) if bar.oi else "缺持仓量"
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
            # 每次组合分钟复核只记一个主因，日亏暂停优先于存量超限。
            book.risk_minutes[book.risk_note()] += 1
            book.attribution.mark(book, self.day)
        for signal in sorted(signals, key=lambda item: (-item.score, item.code)):
            self.reserve(signal)
        if active:
            self.pool_status()

    def measure(self, spec, bar, atr):
        capital = CONFIG["capital"]
        budget = Budget(capital, capital, 0, 0, 0, 1)
        for direction in DIRECTIONS:
            stop = _stop(spec, direction, bar.close, atr)
            limits = {}
            lots, reason = order_size(spec, direction, bar.close, atr, budget, limits=limits)
            group = str(lots) if lots < 3 else "3+"
            self.activity[spec.product, direction, group] += 1
            print(
                f"[首仓测算] {self.day} {spec.code} {side(direction)} | 每跳{spec.tick * spec.mult:.2f} "
                f"单手保证金{_margin(spec, direction, bar.close):.2f} ATR{atr:.2f} "
                f"初始保护{stop} 单手风险{_risk(spec, direction, bar.close, stop):.2f} | "
                f"上限{lots}手 {size_note(limits, lots, reason)}"
            )

    def reject(self, code, reason):
        self.book.stats[reason] += 1
        self.entry_notes[code] = reason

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
            self.reject(spec.code, "时段限制")
            return
        if (
            any(
                position.spec.product == spec.product and position.spec.code != spec.code
                for position in book.positions.values()
            )
            or any(request.spec.product == spec.product for request in book.pending.values())
            or market.series.hour.time <= book.cooldown.get(spec.product, datetime.min)
        ):
            self.reject(spec.code, "冷却或旧仓或在途")
            return
        if position and (
            position.direction != direction
            or layer > 2
            or position.frozen
            or position.target is not None
        ):
            self.reject(spec.code, "禁止加仓")
            return
        book.attribution.signal(spec, signal, layer)
        price = entry_price(spec, direction, quote)
        if (
            price is None
            or (signal.time - market.snapshot.stamp).total_seconds() > CONFIG["quote_seconds"]
        ):
            self.reject(spec.code, "盘口或行情过期")
            return
        if position and not self.profitable(position, quote.last):
            self.reject(spec.code, "浮盈或间距")
            return
        limits = {}
        qty, reason = order_size(spec, direction, price, signal.atr, book.budget(spec), position, limits)
        if not qty:
            self.reject(spec.code, reason)
            self.entry_notes[spec.code] = size_note(limits, qty, reason)
            return
        order = book.request(spec, direction, qty, price, signal.kind, layer, signal.atr, signal.time)
        order.score = signal.score
        order.direction_score = market.series.hour.direction_score
        order.limit_note = size_note(limits, qty, reason)
        self.entry_notes[spec.code] = "已预占，等待下一笔报价"
        print(
            f"[交易信号] {signal.time} {spec.code} {side(direction)} | {REASONS[signal.kind]} "
            f"方向分{market.series.hour.direction_score:+.2f} 排序分{signal.score} ATR{signal.atr:.2f} | "
            f"{action(signal.kind, layer)}{qty}手 受{order.limit_note}限制 {order.ref}"
        )

    @staticmethod
    def profitable(position, last):
        return position.direction * (last - position.avg) * position.spec.mult > _cost(
            position.spec
        ) and _reached(
            position.direction, last, position.last_price, CONFIG["add_atr"] * position.last_atr
        )

    def ingest(self, tick):
        """只在跨分钟时扫描组合，平时仅处理本合约行情。返回需要检查委托的合约。"""
        code, now = tick.instrument_id, tick.datetime
        if code not in self.markets or not valid_price(tick.last_price):
            return ()
        day = str(tick.trading_day).replace("-", "")
        if not (len(day) == 8 and day.isdigit()):
            raise ValueError(f"{code} 缺少有效交易日")
        if day >= END.replace("-", ""):
            # 最后一个自然日的夜盘可能已属 END。只封前一交易日最后一分钟，不再盯市。
            if self.minute_end:
                self.close_minute()
                self.minute_end = None
            return ()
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
            position.trail(tick.last_price, hour.atr if hour else position.current_atr)
            self.book.attribution.update_excursion(code, position)
            self.revalue()
        if boundary:
            return {code} | {order.spec.code for order in self.book.pending.values()}
        return (code,)

    def summary(self):
        book = self.book
        self.revalue()
        book.attribution.mark(book, self.day)
        self.daily_summary()
        book.attribution.show()
        for (reason, layer, direction), qty in sorted(book.fills.items()):
            print(f"  {side(direction)} {action(reason, layer)} {REASONS[reason]} | 成交{qty}手")
        for (product, direction), pnl in sorted(book.realized.items()):
            print(f"  {product} {side(direction)} | 已实现含费用{pnl:+.2f}")
        print("[V2测算分布] 品种/方向/首仓手数组的交易日数", dict(self.activity))
        print("[V2统计]", dict(book.stats))
        print("[V2风控分钟]", dict(book.risk_minutes))
        print(
            "[V2汇总]",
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
            "最大回吐(元)",
            round(book.max_loss, 2),
            "手续费",
            round(book.fees, 2),
            "期末浮盈亏",
            round(book.equity - book.cash, 2),
            "未平",
            {k: position.qty for k, position in book.positions.items()},
            "在途",
            list(book.pending),
        )
        missing = [
            code
            for code, market in self.markets.items()
            if not market.day or market.day < START.replace("-", "")
        ]
        if missing:
            print("[V2警告] 评估期未收到有效 Tick", missing)
        if not self.activity:
            print("[V2警告] 无有效测算。检查数据覆盖、交易日、候选月份和小时线预热。")


# 七、客户端只读监测。独立于回测账本，既不接管已有持仓，不使用电脑当前时间推进回测。
def beijing_now():
    return datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)


def closed_minute(stamp):
    return stamp.replace(second=0, microsecond=0)


def session_start(stamp, night):
    """收线标签对应的连续时段。上午休息、午休和夜盘分别计算覆盖率。"""
    if not _slot(stamp, night):
        return None
    minute = stamp.hour * 60 + stamp.minute
    for start, end in DAY_SESSIONS:
        if start < minute <= end:
            return stamp - (minute - start) * MINUTE
    return stamp - ((minute - 1260) % 1440) * MINUTE


class Observation:
    """每个界面订阅的合约各自预热。回补的历史 K 线不计入实时到达率。"""

    def __init__(self, settings):
        self.series = Series(settings.night_end, settings.minutes_left)
        self.latest_tick = None
        self.received = set()
        self.last_status = None
        self.generator = None

    def append(self, kline, now, history):
        stamp = kline.datetime
        if (
            stamp > closed_minute(now)
            or not valid_price(kline.close)
            or not _slot(stamp, self.series.night)
        ):
            return
        if self.series.minutes and stamp <= self.series.minutes[-1].time:
            return
        bar = Bar(
            stamp, kline.open, kline.high, kline.low, kline.close, kline.volume, kline.open_interest
        )
        self.series.append(bar)
        if not history:
            # 迟到的历史补线不能消除已经记录的实时缺口。
            cutoff = closed_minute(now) - CONFIG["holdings_throttle_min"] * MINUTE
            self.received = {t for t in self.received if t > cutoff}
            if stamp == closed_minute(now) and bar.volume > 0:
                self.received.add(stamp)

    def display_price(self, now):
        """已收1m、带时间的快照、完整5m依次降级。返回值只供展示。"""
        stamp = closed_minute(now)
        bars = list(self.series.minutes)
        if bars and bars[-1].time == stamp and bars[-1].volume > 0:
            return bars[-1].close, f"1m {stamp:%H:%M}"
        if self.latest_tick:
            seen, price = self.latest_tick
            if stamp <= seen <= now and (now - seen).total_seconds() <= CONFIG["quote_seconds"]:
                return price, f"快照 {seen:%H:%M:%S}"
        end = stamp - (stamp.minute % 5) * MINUTE
        recent = {bar.time: bar for bar in bars if bar.volume > 0}
        if all(end - i * MINUTE in recent for i in range(5)):
            return recent[end].close, f"5m {end:%H:%M}（仅供参考）"
        return None, "行情缺失或过期"


class ClientMonitor:
    """客户端只读观察。账户由用户选择，未指定时读取平台的第一个登录账户。"""

    def __init__(self, strategy):
        self.strategy = strategy
        self.write = strategy.output
        self.interval = CONFIG["holdings_throttle_min"]
        self.start_time = closed_minute(beijing_now())
        self.observations = {}
        self.volume_leaders = {}
        self.minute_leaders = {}
        self.investor = strategy.params_map.investor_id.strip()
        self.scheduler = None
        self.loading = True
        self.stopped = False
        self.last_print = self.last_check = self.signature = None

    def prepare(self):
        from pythongo.utils import KLineGenerator

        exchanges = self.strategy.params_map.exchange.split(";")
        codes = self.strategy.params_map.instrument_id.split(";")
        if len(exchanges) != len(codes) or len(set(codes)) != len(codes):
            raise ValueError("交易所与合约须用英文分号逐项对应，合约不可重复")
        days = CONFIG["monitor_history_days"]
        if days > 0:
            self.write(f"[V2预热] 每合约回溯{days}个交易日，每批最多{MAX_HISTORY_DAYS_PER_QUERY}天")
        else:
            self.write("[V2预热] 已关闭额外历史查询，仅使用平台缓存和新行情")
        for exchange, code in zip(exchanges, codes):
            settings = PRODUCTS.get(code[:-4])
            if (
                not settings
                or exchange != settings.exchange
                or not code[-4:].isdigit()
                or not 1 <= int(code[-2:]) <= 12
            ):
                raise ValueError(
                    f"请填写白名单内实际月份合约，例如 DCE 和 p2705，收到 {exchange} {code}"
                )
            item = self.observations[code] = Observation(settings)
            # 在父类订阅实时行情前预热。回调只更新指标，不回放历史交易指令。
            item.generator = KLineGenerator(
                exchange=exchange, instrument_id=code, callback=partial(self.on_bar, code)
            )
            self.warmup(item, exchange, code)
            try:
                item.generator.push_history_data()  # 与额外预热重叠的时间由 Observation 去重。
            except Exception as exc:  # noqa: BLE001 - 平台历史接口可能直接抛出 Exception
                self.write(f"[预热提示] {code} 平台历史加载失败，请核对后续实时分钟线。{exc}")
            self.write(
                f"[只读预热] {code} 已获得{len(item.series.history)}根完整60m，至少需{CONFIG['warmup']}根"
            )
        self.loading = False

    def warmup(self, item, exchange, code):
        """仅启动时向前分批取 M1。先合并再按时间正序喂入，保留失败前已取到的批次。"""
        days = CONFIG["monitor_history_days"]
        if days <= 0:
            return
        bars = {}
        try:
            from pythongo.classdef import KLineData
            from pythongo.core import MarketCenter

            center = MarketCenter()
            origin = None
            beijing = timezone(timedelta(hours=8))
            while days > 0:
                count = min(days, MAX_HISTORY_DAYS_PER_QUERY)
                rows = center.get_kline_data_by_day(
                    exchange=exchange,
                    instrument_id=code,
                    day_count=-count,
                    origin=origin,
                    style="M1",
                    simply=False,
                )
                if not rows:
                    break
                page = [KLineData(row) for row in rows]
                first = min(bar.datetime for bar in page)
                # PythonGO 时间为北京时间，origin 为毫秒，不能依赖系统时区。
                before = int(first.replace(tzinfo=beijing).timestamp() * 1000) - 1
                if origin is not None and before >= origin:
                    self.write(f"[预热提示] {code} 未取得更早的分钟线，停止向前查询。")
                    break
                for bar in page:
                    bars.setdefault(bar.datetime, bar)
                origin = before
                days -= count
        except Exception as exc:  # noqa: BLE001 - MarketCenter 的 HTTP 错误为普通 Exception
            self.write(f"[预热提示] {code} 历史查询中断，保留已有数据并继续预热。{exc}")
        now = beijing_now()
        try:
            for stamp in sorted(bars):
                item.append(bars[stamp], now, history=True)
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            self.write(f"[预热提示] {code} 历史分钟线解析失败，继续用平台缓存和新行情预热。{exc}")

    def start(self):
        self.write("[V2只读] 仅观察指定合约和账户，未启用下单、撤单或自动止损。")
        self.sample(force=True)
        try:
            from pythongo.utils import Scheduler

            self.scheduler = Scheduler()
            self.scheduler.add_job(func=self.sample, trigger="interval", seconds=60, id="V2_watch")
            self.scheduler.start()
        except (ImportError, RuntimeError, OSError, ValueError, TypeError) as exc:
            self.scheduler = None
            self.write(f"[行情警报] 独立定时器不可用，改由 Tick 刷新，完全断流时无法报警。{exc}")

    def stop(self):
        self.stopped = True
        if self.scheduler:
            self.scheduler.stop()

    def on_tick(self, tick):
        item = self.observations.get(tick.instrument_id)
        if not item or self.stopped:
            return
        if valid_price(tick.last_price) and tick.volume > 0:
            code = tick.instrument_id
            product = code[:-4]
            day = str(tick.trading_day).replace("-", "")
            if not (len(day) == 8 and day.isdigit()):
                return
            # Tick.volume 是交易日累计值。夜盘按交易日重置，跨自然日不重置。
            snap = Snapshot(tick.open_interest or 0, tick.turnover or 0, tick.volume, tick.datetime)
            leader = self.volume_leaders.get(product)
            if leader and day < leader[0]:
                return
            candidate = (day, snap.rank(code))
            if not leader or candidate > leader:
                self.volume_leaders[product] = candidate
            item.latest_tick = (tick.datetime, tick.last_price)
        item.generator.tick_to_kline(tick)
        if not self.scheduler and closed_minute(tick.datetime) != self.last_check:
            self.sample()

    def on_bar(self, code, kline):
        if self.stopped:
            return
        item = self.observations[code]
        now = beijing_now()
        if item.series.minutes and kline.datetime <= item.series.minutes[-1].time:
            return
        item.append(kline, now, self.loading)
        if self.loading or kline.datetime != closed_minute(now) or kline.datetime not in item.received:
            return
        # 各月份收线回调可能交错。同一分钟首次收线时固定一个合约。
        product = code[:-4]
        leader = self.volume_leaders.get(product)
        if not leader:
            return
        choice = self.minute_leaders.get(product)
        if not choice or choice[0] != kline.datetime:
            winner = leader[1][-1]
            if not choice or choice[1] != winner:
                self.observations[winner].last_status = None
            self.minute_leaders[product] = (kline.datetime, winner)
        if code != self.minute_leaders[product][1]:
            return
        series = item.series
        signal = series.signal(code)
        note = waiting_reason(series)
        if signal:
            note = f"出现{side(signal.direction)}{REASONS[signal.kind]}，排序分{signal.score}，仅观察"
        status = (note, series.hour.time if series.hour else None)
        if status != item.last_status or signal:
            item.last_status = status
            self.write(f"[观察池] {kline.datetime:%H:%M} {code} | {note}")
            if CONFIG["log_detail"] and series.hour:
                self.write(score_line(series.hour))

    def coverage(self, stamp):
        for code, item in self.observations.items():
            start = session_start(stamp, item.series.night)
            if not start or start.weekday() >= 5:
                continue
            first = max(start, self.start_time, stamp - self.interval * MINUTE)
            expected = [first + i * MINUTE for i in range(1, (stamp - first) // MINUTE + 1)]
            if not expected:
                continue
            missing = [t.strftime("%H:%M") for t in expected if t not in item.received]
            leader = self.volume_leaders.get(code[:-4])
            if not missing and leader and leader[1][-1] != code:
                continue
            label = "行情警报" if missing else "行情监测"
            message = f"[{label}] {code} 1m有效 {len(expected) - len(missing)}/{len(expected)}"
            if missing:
                message += " 缺失 " + ",".join(missing) + "（请核对休市安排及连接）"
            self.write(message)

    def account(self):
        """保留各投保标志的持仓，防止不同类型的可平数或成本相互覆盖。"""
        if not self.investor:
            self.investor = self.strategy.get_investor_data(index=1).investor_id
        if not self.investor:
            raise ValueError("登录账户尚未就绪")
        funds = self.strategy.get_account_fund_data(investor=self.investor)
        positions = self.strategy.get_all_position(simple=False)
        if funds is None or positions is None or self.investor not in (funds.investor, funds.account):
            raise ValueError("资金或持仓未返回")
        holdings = []
        for code, flags in positions.get(self.investor, {}).items():
            for flag, pair in flags.items():
                for direction, row in ((1, pair.long), (-1, pair.short)):
                    if row.position > 0:
                        holdings.append(
                            (
                                code,
                                direction,
                                flag,
                                row.position,
                                row.close_available,
                                row.open_avg_price,
                            )
                        )
        return funds, sorted(holdings)

    def sample(self, force=False):
        """独立定时器只读查询，不能合成补单。未返回账户时不推断为空仓。"""
        if self.stopped:
            return
        now = beijing_now()
        stamp = closed_minute(now)
        if not force and stamp == self.last_check:
            return
        self.last_check = stamp
        starts = [session_start(stamp, item.series.night) for item in self.observations.values()]
        active = [start for start in starts if start and start.weekday() < 5]
        if not force and not active:
            return
        due = (
            self.last_print is None
            or stamp - self.last_print >= self.interval * MINUTE
            or any(start >= self.last_print for start in active)
        )
        due |= any(
            slot and slot[1] == 0
            for slot in (_slot(stamp, item.series.night) for item in self.observations.values())
        )
        try:
            funds, holdings = self.account()
            signature = (holdings, funds.frozen_margin, bool(funds.margin))
            if not (force or due or signature != self.signature):
                return
            first_snapshot = self.signature is None or self.signature == "failed"
            self.signature = signature
            if first_snapshot and funds.dynamic_rights > 0 and funds.pre_balance > 0:
                self.write(
                    f"[资金对账] 动态权益与上次结算准备金相差{funds.dynamic_rights - funds.pre_balance:+.2f}（未扣入出金）"
                )
            self.write(
                f"[账户信息] {stamp:%Y%m%d %H:%M} 尾号{self.investor[-4:]} | "
                f"可用{number(funds.available)} 动态权益{number(funds.dynamic_rights)} "
                f"上次结算准备金{number(funds.pre_balance)} 保证金{number(funds.margin)} "
                f"冻结{number(funds.frozen_margin)} 持仓盈亏{number(funds.position_profit)}"
            )
            if not holdings and funds.margin:
                self.write("[持仓警报] 资金有保证金占用，未查询到对应持仓，请核对账户")
            else:
                self.write(f"[持仓对账] 账户返回{len(holdings)}笔，V2管理0笔，全部仅展示")
            for code, direction, flag, qty, free, cost in holdings:
                item = self.observations.get(code)
                price, source = item.display_price(now) if item else (None, "未订阅该合约")
                change = (
                    f"{direction * (price / cost - 1):+.2%}" if price and valid_price(cost) else "--"
                )
                self.write(
                    f"  {code} {side(direction)}{qty}手 投保{flag} 可平{free}手 "
                    f"成本{number(cost)} 现价{number(price)} 浮盈比例{change} | {source}"
                )
        except (
            RuntimeError,
            OSError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            IndexError,
        ) as exc:
            if not (force or due or self.signature != "failed"):
                return
            self.signature = "failed"
            self.write(f"[持仓警报] 账户未核实，将重试。{exc}")
        self.last_print = stamp
        self.coverage(stamp)


# 八、同一份代码提供两个入口。只有 run_backtest() 内创建的 PythonLAB 实例允许模拟报单。
class Params(BaseParams):
    exchange: str = Field(default="", title="交易所代码")
    instrument_id: str = Field(default="", title="实际月份合约")
    investor_id: str = Field(default="", title="只读账号（空取第一个）")


# PythonGO 加载 self_strategy/V2.py 时按文件名查找 V2 类。创建实例后，平台负责调用回调。
class V2(BaseStrategy):
    """V2 商品期货双向波段。客户端只读，历史回测请在 pyStrategy 运行脚本。"""

    def __init__(self):
        super().__init__()
        self.params_map = Params()
        self.state_map = BaseState()
        self.portfolio = Portfolio()
        # 两端创建实例时都从只读开始。仅回测入口在交给引擎前把这个实例切到模拟模式。
        self.backtest_enabled = False
        self.started = self.reported = False
        self.monitor = None
        self.by_id = {}
        self.seen_trades = set()
        self.submitting = None

    def on_start(self):
        if not 0 <= CONFIG["min_score"] <= 100:
            raise ValueError("方向分门槛必须在 0 到 100 之间")
        validate_protection()
        if type(CONFIG["holdings_throttle_min"]) is not int or CONFIG["holdings_throttle_min"] <= 0:
            raise ValueError("持仓刷新间隔必须为正整数分钟")
        if self.started:
            raise RuntimeError("不能重复启动同一个回测或正在运行的实例")
        if not self.backtest_enabled:
            self.monitor = ClientMonitor(self)
            # 先用历史分钟线预热，再让父类启动实时订阅。预热阶段不输出实时信号。
            self.monitor.prepare()
        super().on_start()
        self.started = True
        if self.monitor:
            self.trading = False
            self.monitor.start()
        else:
            book = self.portfolio.book
            print(f"[账户信息] 回测启动权益{book.equity:.2f} 可用{book.available:.2f}")

    def on_stop(self):
        if self.monitor:
            self.monitor.stop()
            self.started = False
        else:
            self.finish()
        super().on_stop()

    def finish(self):
        if self.backtest_enabled and not self.reported:
            self.reported = True
            self.portfolio.summary()

    def on_tick(self, tick):
        if self.reported:
            return
        super().on_tick(tick)
        # 第一条路径看 ClientMonitor.on_bar，输出观察提示后结束，不进入下方模拟委托流程。
        if not self.backtest_enabled:
            if self.monitor:
                self.monitor.on_tick(tick)
            return
        # 第二条路径看 Portfolio.ingest。跨分钟时先结算上一分钟，再用新报价检查委托。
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
        limits = {
            "扣除在途平单后余量" if closing else "目标平仓量": position.qty - position.target - closing,
            "单笔上限": position.spec.maximum,
        }
        qty = min(limits.values())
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
            if side.td_close_available:
                limits["今仓可平"] = side.td_close_available
            else:
                limits["昨仓可平"] = side.yd_close_available
            qty = min(limits.values())
            if qty <= 0:
                return
        request = book.request(
            spec,
            position.direction,
            qty,
            round(price, 10),
            position.reason,
            None,
            market.series.hour.atr if market.series.hour else position.current_atr,
            now,
        )
        request.limit_note = size_note(limits, qty, "")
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
            self.portfolio.reject(order.spec.code, "下一报价失效")
            print(f"[未报单] {order.ref} 下一报价失效")
            return
        limits = {}
        lots, reason = order_size(
            market.spec, order.direction, price, order.atr, book.budget(market.spec), position, limits
        )
        if not lots:
            self.portfolio.reject(order.spec.code, reason)
            print(f"[未报单] {order.ref} {size_note(limits, lots, reason)}")
            return
        if lots <= order.qty:
            order.limit_note = size_note(limits, lots, reason)
        else:
            order.limit_note = "预占手数（" + order.limit_note + "）"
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
        protection = position.protection() if position else f"预计初始保护{stop}"
        print(
            f"【触发{action(order.reason, order.layer)}】{self.portfolio.now} {spec.code} "
            f"{'多' if order.direction > 0 else '空'} {order.qty}手 报价{order.price} "
            f"排序分{order.score if order.score is not None else '--'} ATR{order.atr:.2f} {protection} "
            f"手数限制{order.limit_note or '--'} "
            f"单手风险{_risk(spec, order.direction, order.price, stop):.2f} | {REASONS[order.reason]} {order.ref}"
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
        if not self.backtest_enabled:
            raise RuntimeError("禁止在历史回测以外撤单")
        book = self.portfolio.book
        if not order.sent:
            book.pending.pop(order.ref, None)
            self.portfolio.reject(order.spec.code, "意图失效")
            print(f"[未报单] {order.ref} 超时或条件已失效")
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
            and self.submitting.ref in self.portfolio.book.pending
            and event.instrument_id == self.submitting.spec.code
        ):
            order = self.submitting
        if order and order.spec.code == event.instrument_id:
            return order
        return None

    def complete(self, order, expected):
        """撤单和成交可乱序。累计实成对齐前不释放冻结量。"""
        if not order.done <= expected <= order.qty or (
            order.expected is not None and order.expected != expected
        ):
            raise RuntimeError(f"{order.ref} 委托与成交不一致")
        order.expected = expected
        if order.done == expected:
            if expected < order.qty:
                print(f"[撤余或拒单] {order.spec.code} 实成{expected}/{order.qty}手 | {order.ref}")
            self.portfolio.book.pending.pop(order.ref, None)
            self.by_id.pop(order.order_id, None)

    def on_order(self, order):
        super().on_order(order)
        if not self.backtest_enabled:
            if self.monitor:
                self.monitor.sample(force=True)
            return
        request = self.lookup(order)
        if request and order.status in ("全部成交", "部成部撤", "已撤销", "投资经理驳回", "交易员驳回"):
            self.complete(request, order.traded_volume)

    def on_cancel(self, order):
        super().on_cancel(order)
        if not self.backtest_enabled:
            if self.monitor:
                self.monitor.sample(force=True)
            return
        request = self.lookup(order)
        if request:
            self.complete(request, request.qty - order.cancel_volume)
            self.portfolio.book.stats["已撤"] += 1

    def on_trade(self, trade, log=False):
        super().on_trade(trade, log)
        if not self.backtest_enabled:
            if self.monitor:
                self.monitor.sample(force=True)
            return
        request = self.lookup(trade)
        trade_id = getattr(trade, "trade_id", None)
        identity = (trade.instrument_id, trade.order_id, trade_id)
        # 部分模拟回报没有成交编号。同一委托仍在途时允许同价同量分笔，结清后忽略重复通知。
        if identity in self.seen_trades and (trade_id or not request):
            return
        if not request:
            raise RuntimeError(f"无法关联回测成交 {trade.instrument_id} {trade.order_id}")
        fee = request.spec.fee * trade.volume / 2
        # 委托可能只成交一部分。按本次去重后的成交量记账，报告里的买卖点也取自这里。
        self.portfolio.book.fill(request, trade.volume, trade.price, fee, self.portfolio.now)
        self.seen_trades.add(identity)
        self.portfolio.revalue()
        if request.done == request.qty or request.expected is not None:
            self.complete(request, request.qty if request.expected is None else request.expected)

    def on_error(self, error):
        if not self.backtest_enabled:
            self.output(f"[V2只读警报] {error}")
            return
        print("[V2错误]", error)
        if "orderID" not in error:
            raise RuntimeError(error.get("errMsg", "PythonLAB 运行错误"))
        request = self.by_id.get(int(error["orderID"])) or self.submitting
        if request:
            if str(error.get("errCode")) == "0004":
                request.cancel_at = None
            else:
                self.complete(request, request.done)
        self.portfolio.book.stats["报撤单错误"] += 1


if __name__ == "__main__":
    # 仅供四个源文件同级、直接运行 strategies_v2.py 的回测布局。
    # PythonGO 和 reports_v2.py 都以模块方式加载策略，所以都会跳过这段。
    import sys

    from reports_v2 import run_backtest

    run_backtest(sys.modules[__name__])
