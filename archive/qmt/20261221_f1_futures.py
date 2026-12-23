#coding:gbk
"""F1 商品期货。仓库为 UTF-8，整段粘贴进 QMT 内置 Python，主图用 1 分钟。
日期都填为内存回放，都空走期货账户。研究参数和接入条件见同目录 README。
"""
from collections import Counter, deque, namedtuple
from datetime import datetime, timedelta, timezone
from math import ceil, floor, isfinite


CONFIG = {
    'backtest': {'start_date': '', 'end_date': ''},  # YYYYMMDD，按主图自然日期截取
    'account_id': '',  # 优先使用 QMT 模型交易界面所选 account
    'holdings_throttle_min': 5,  # 实盘持仓刷新间隔，持仓或委托状态变化立即打印
    'log_detail': False,        # 展开合约池多空评分和趋势指标
    'capital': 100000.,
    'products': {  # 产业链、夜盘结束 HHMM、回测乘数、最小价位
        'c.DF': ('grain', '2300', 10, 1),
        'm.DF': ('oilseed', '2300', 10, 1),
        'rb.SF': ('steel', '2300', 10, 1),
    },
    'months': 12, 'min_oi': 10000, 'min_volume': 5000,
    'exit_days': 35, 'spread_ticks': 2, 'limit_ticks': 3, 'minutes_left': 5,
    'quote_seconds': 10, 'order_seconds': 20,
    # 仅供历史研究的假设，不能代替东海实际参数
    'bt_margin': 0.15, 'bt_fee': 4., 'bt_limit': 0.06, 'slip_ticks': 1,
    'bt_participation': 0.05, 'max_lots': 50,
    # 实盘按上一交易日更新。缺少经核实的高水位或合约参数时不增仓
    'live_peak': 0., 'live_terms': {},  # (上一交易日, 月份合约) -> (多保证金率, 空保证金率, 双边费用, 退出日, 手数上限)
    'warmup': 60, 'period': 14, 'slope': 0.15, 'adx': 20, 'width': 0.10,
    'flat_fast': 0.10, 'min_score': 65, 'min_gap': 15, 'pull_hours': 2,
    'breakout': 20, 'reset': 5, 'weak': 5,
    'stop_atr': 2., 'add_atr': 0.5, 'max_adds': 2,
    'initial_margin': 0.05, 'product_margin': 0.30, 'portfolio_margin': 0.25,
    'cash_reserve': 0.10, 'product_risk': 0.003, 'chain_risk': 0.01,
    'portfolio_risk': 0.02, 'daily_loss': 0.015, 'halve_dd': 0.05, 'stop_dd': 0.08,
}

BJ = timezone(timedelta(hours=8))
Bar = namedtuple('Bar', 'time open high low close volume oi')
Trend = namedtuple('Trend', 'time close slow atr s5 s10 adx er scores kinds turns')
Spec = namedtuple('Spec', 'code product chain mult tick long short fee low high deadline maximum')
Quote = namedtuple('Quote', 'last bid ask')
Budget = namedtuple('Budget', 'equity available margin risk chain factor')
Signal = namedtuple('Signal', 'score code direction kind atr time')
TERMINAL = (53, 54, 56, 57)
DIRECTIONS = (1, -1)
MINUTE = timedelta(minutes=1)
REASONS = {'B': '突破', 'P': '回调恢复', 'SL': '初始止损', 'TS': '移动止损',
           'RED': '转弱减仓', 'TF': '继续转弱', 'REV': '反向确认', 'RC': '合约期限',
           'RF': '风险超限', 'EX': '异常退出'}


def _side(d):
    return '多' if d > 0 else '空'


def _action(reason, layer):
    if layer is None:
        return '减仓' if reason == 'RED' else '平仓'
    return '加仓%d' % layer if layer else '开仓'


def _stamp(t):
    return t.strftime('%Y%m%d %H:%M') if t else '--'


def _fmt(value):
    try:
        return '%.2f' % _number(value)
    except (ValueError, TypeError, OverflowError):
        return '--'


def _price(x, tick, up):
    units = x / tick
    return round((ceil(units - 1e-9) if up else floor(units + 1e-9)) * tick, 10)


def _stop(spec, direction, extreme, atr):
    return _price(extreme - direction * CONFIG['stop_atr'] * atr, spec.tick, direction < 0)


def _extreme(rows, direction):
    return max(b.high for b in rows) if direction > 0 else min(b.low for b in rows)


def _percentile(values, fraction):
    i = (len(values)-1) * fraction
    return values[int(i)] + (values[ceil(i)]-values[int(i)]) * (i-int(i))


def _wilder(rows, n):
    """首个 TR 使用前收，前 n 个 DX 的均值为 ADX 初值。"""
    tr = plus = minus = adx = 0.
    ratios = []
    for i, (a, b) in enumerate(zip(rows, rows[1:]), 1):
        up, down = b.high-a.high, a.low-b.low
        decay = 1. if i <= n else 1.-1./n
        tr = tr*decay + max(b.high, a.close) - min(b.low, a.close)
        plus = plus*decay + (up if up > max(0, down) else 0)
        minus = minus*decay + (down if down > max(0, up) else 0)
        if i >= n:
            dx = 100*abs(plus-minus)/(plus+minus) if plus+minus else 0.
            adx = adx*(1 if i < 2*n else decay) + dx/n
            ratios.append(tr/n/b.close)
    return tr/n, adx, ratios


def trend(rows):
    n, keep = CONFIG['period'], CONFIG['pull_hours']
    if len(rows) < max(CONFIG['warmup'], n+41, 2*n, keep+13):
        return None
    atr, adx, ratios = _wilder(rows, n)
    if atr <= 0:
        return None
    c = [b.close for b in rows]
    def ma(k, ago):
        end = len(c)-ago
        return sum(c[end-k:end])/k
    fast, slow = ma(5, 0), ma(10, 0)
    slope = [(ma(5, j)-ma(5, j+3))/atr for j in range(keep+1)]
    s5, s10 = slope[0], (slow-ma(10, 3))/atr
    width = abs(fast-slow)/atr
    flat = width < CONFIG['width'] and abs(s5) < CONFIG['flat_fast']
    path = sum(abs(a-b) for a, b in zip(c[-11:-1], c[-10:]))
    er = abs(c[-1]-c[-11])/path if path else 0
    base = sum(b.volume for b in rows[-6:-1])/5.
    if not base:
        return None
    vr = rows[-1].volume/base
    hist = sorted(ratios[-41:-1])
    vol_score = 15 if vr >= 1.5 else 10 if vr >= 1 else 5 if vr >= 0.7 else 0
    vol_score += 10 * (_percentile(hist, .15) <= ratios[-1] <= _percentile(hist, .80))
    scores, kinds, turns = {}, {}, {}
    for d in DIRECTIONS:
        aligned = d*(fast-slow) > 0 and d*s5 > 0
        qualifies = d*s10 >= CONFIG['slope']
        turn = next((j for j in range(keep) if d*slope[j+1] <= 0), None)
        pull = (turn is not None and d*s5 > 0 and qualifies and
                all(d*(ma(10, j)-ma(10, j+3)) > 0 for j in range(1, turn+2)))
        if pull:
            turns[d] = rows[-1-turn].time
        moving = d*(c[-1]-c[-2]) > 0
        broke = d*(c[-1]-_extreme(rows[-4:-1], d)) > 0
        score = vol_score + 15*qualifies + 10*(d*s5 > 0) + 10*(aligned and width >= CONFIG['width'])
        score += 10*(d*(c[-1]-fast) > 0) + 5*moving + 10*(broke or pull)
        if moving:
            score += 15 if rows[-1].oi > rows[-2].oi else 5
        scores[d] = score
        if qualifies and adx >= CONFIG['adx'] and not flat and (pull or aligned):
            kinds[d] = 'P' if pull else 'B'
    for d in list(kinds):
        if scores[d] < CONFIG['min_score'] or scores[d]-scores[-d] < CONFIG['min_gap']:
            del kinds[d]
    return Trend(rows[-1].time, c[-1], slow, atr, s5, s10, adx, er, scores, kinds, turns)


def _hm(value):
    return int(value[:2])*60+int(value[2:])


def _slot(t, night):
    """收线标签。日盘累计交易分钟，夜盘单独锚定 21:00。返回序号、剩余连续时间、尾段。"""
    m = t.hour*60+t.minute
    offset = 0
    for start, end in ((540, 615), (630, 690), (810, 900)):
        if start < m <= end:
            i = offset+m-start
            return i, end-m, i > 180
        offset += end-start
    if night:
        length = (_hm(night)-1260) % 1440
        i = (m-1260) % 1440
        if 0 < i <= length:
            return i, length-i, i > length//60*60
    return None


class Series:
    def __init__(self, night):
        self.night = night
        self.history = deque(maxlen=max(160, CONFIG['warmup']))
        self.minutes = deque(maxlen=max(CONFIG['breakout'], CONFIG['weak'])+1)
        self.bucket = []
        self.hour = None
        self.levels, self.consumed = {}, {}
        self.index = 0
        self.valid = False

    def append(self, b):
        slot = _slot(b.time, self.night)
        if not slot or (self.minutes and b.time <= self.minutes[-1].time):
            return
        i, left, tail = slot
        self.minutes.append(b)
        self.index += 1
        if i % 60 == 1:
            if i > 1 and len(self.bucket) != 60:
                self.valid = False
            self.bucket = []
        self.bucket.append(b)
        if len(self.bucket) != (i-1) % 60+1:
            self.valid = False
        if i % 60 == 0:
            self.valid = len(self.bucket) == 60
            if self.valid:
                a = self.bucket
                self.history.append(Bar(b.time, a[0].open, _extreme(a, 1), _extreme(a, -1),
                                        b.close, sum(x.volume for x in a), b.oi))
                self.hour = trend(list(self.history))
        for d, (level, _) in list(self.levels.items()):
            if d*(b.close-level) <= 0:
                del self.levels[d]

    def signal(self, code):
        h, bars = self.hour, list(self.minutes)
        n = CONFIG['breakout']
        if not h or not self.valid or len(bars) <= n or not h.kinds:
            return
        b = bars[-1]
        _, left, tail = _slot(b.time, self.night)
        if tail or left < CONFIG['minutes_left']:
            return
        for d, kind in h.kinds.items():
            level = _extreme(bars[-n-1:-1] if kind == 'B' else bars[-2:-1], d)
            if d*(b.close-level) <= 0:
                continue
            if kind == 'P':
                if self.consumed.get(d) == h.turns[d]:
                    continue
                self.consumed[d] = h.turns[d]
            else:
                if d in self.levels:
                    old, idx = self.levels[d]
                    if self.index-idx <= CONFIG['reset'] or d*(level-old) <= 0:
                        continue
                    # 前高/低之后须有完整整理区，连续单边创新高/低不算新事件。
                    if d*(_extreme(bars[-CONFIG['reset']-1:-1], d)-level) >= 0:
                        continue
                self.levels[d] = (level, self.index)
            return Signal(h.scores[d], code, d, kind, h.atr, b.time)


def _margin(s, d, price):
    return s.mult*price*(s.long if d > 0 else s.short)


def _cost(s):
    return s.fee + 2*CONFIG['slip_ticks']*s.tick*s.mult


def _risk(s, d, price, stop):
    return max(0., d*(price-stop))*s.mult + _cost(s)


class Position:
    def __init__(self, spec, d, price, atr):
        self.spec, self.d = spec, d
        self.qty, self.avg, self.batches = 0, 0., []
        self.extreme = self.mark = price
        self.initial = self.stop = _stop(spec, d, price, atr)
        self.last_price, self.last_atr = price, atr
        self.weak = self.target = None
        self.frozen = self.reduced = False
        self.reason = ''

    def increase(self, layer, qty, price, atr):
        if len(self.batches) == layer:
            self.batches.append(0)
        self.batches[layer] += qty
        self.avg = (self.avg*self.qty+price*qty)/(self.qty+qty)
        self.qty += qty
        self.last_price, self.last_atr = price, atr
        self.trail(price, atr)

    def exit(self, reason):
        if self.target != 0:
            self.target, self.reason = 0, reason

    def trail(self, price, atr):
        d = self.d
        self.mark = price
        if d*(price-self.stop) <= 0:
            self.exit('SL' if self.stop == self.initial else 'TS')
            return
        if d*(price-self.extreme) > 0:
            self.extreme = price
        line = _stop(self.spec, d, self.extreme, atr)
        if d*(line-self.stop) > 0:
            self.stop = line
        if d*(price-self.stop) <= 0:
            self.exit('TS')

    def review(self, h, bars):
        if not h or self.target == 0:
            return
        d = self.d
        bad = d*(h.close-h.slow) < 0
        if d*h.s10 <= -CONFIG['slope'] and bad:
            self.exit('REV')
        elif self.weak:
            if h.time > self.weak and d*h.s5 < 0 and bad:
                self.exit('TF')
            elif d*h.s5 > 0 and d*h.s10 > 0 and d*(h.close-h.slow) > 0:
                self.weak = None
        elif d*h.s5 < 0 and d*h.s10 > -CONFIG['slope']:
            n = CONFIG['weak']
            if len(bars) > n and d*(bars[-1].close-_extreme(bars[-n-1:-1], -d)) < 0:
                self.weak = h.time
                if not self.frozen and len(self.batches) > 1:
                    self.target, self.reason = self.qty-self.batches[-1], 'RED'
                self.frozen = True


def size(s, d, price, atr, budget, pos=None):
    """budget.margin 含旧仓和挂单，risk/chain 排除待重算的本仓。"""
    e = budget.equity
    if not budget.factor or e <= 0:
        return 0, '暂停'
    held, cap = 0, CONFIG['initial_margin']
    maximum = s.maximum
    if pos:
        layer = len(pos.batches)
        if pos.d != d or pos.frozen or pos.target is not None or layer > min(2, CONFIG['max_adds']):
            return 0, '禁止加仓'
        if (d*(price-pos.avg)*s.mult <= _cost(s) or
                d*(price-pos.last_price) < CONFIG['add_atr']*pos.last_atr):
            return 0, '浮盈或间距'
        maximum = min(maximum, pos.batches[0]*(3-layer)//3, pos.batches[-1]-1)
        held, cap = pos.qty, CONFIG['product_margin']
    if maximum < 1:
        return 0, '递减取整'
    unit = _margin(s, d, price)
    money = min(e*min(cap, CONFIG['product_margin'])-held*unit,
                e*CONFIG['portfolio_margin']-budget.margin,
                budget.available-e*CONFIG['cash_reserve'])
    maximum = min(maximum, floor(money/unit))
    if maximum < 1:
        return 0, '保证金'
    stop = pos.stop if pos else _stop(s, d, price, atr)
    limit = min(e*CONFIG['product_risk'], e*CONFIG['portfolio_risk']-budget.risk,
                e*CONFIG['chain_risk']-budget.chain)
    per = _risk(s, d, price, stop)
    if stop <= 0 or d*(price-stop) <= 0:
        return 0, '止损'
    old = held*per
    maximum = min(maximum, floor((limit-old)*budget.factor/per))
    if maximum < 1:
        return 0, '回撤预算'
    for qty in range(maximum, 0, -1):
        if pos:
            net = d*((stop-pos.avg)*held+(stop-price)*qty)*s.mult - (held+qty)*_cost(s)
            if net < 0:
                continue
        return qty, 'OK'
    return 0, '未保本'


class Request:
    def __init__(self, spec, d, qty, price, reason, layer, atr, stamp, seq):
        self.spec, self.d, self.qty, self.price = spec, d, qty, price
        self.reason, self.layer, self.atr, self.time = reason, layer, atr, stamp
        self.opening = layer is not None
        self.ref = 'F1-%s%s%s-%s-%d' % ('L' if d > 0 else 'S', reason,
                                        layer if self.opening else '', stamp.strftime('%y%m%d%H%M%S'), seq)
        self.done = 0
        self.cancel_at = None
        self.order = None


class Book:
    def __init__(self):
        self.positions, self.pending, self.cooldown = {}, {}, {}
        self.new_fills = set()
        self.stats, self.pnl, self.fills = Counter(), Counter(), Counter()
        self.cash = self.equity = self.base = CONFIG['capital']
        self.peak = self.equity
        self.max_dd = self.fees = self.margin = 0.
        self.available = self.cash
        self.seq = 0
        self.paused = self.halted = False

    def update_risk(self):
        self.peak = max(self.peak, self.base, self.equity)
        dd = 1-self.equity/self.peak
        self.max_dd = max(self.max_dd, dd)
        self.paused |= self.equity <= self.base*(1-CONFIG['daily_loss'])
        self.halted |= dd >= CONFIG['stop_dd']
        self.factor = 0 if self.paused or self.halted else 0.5 if dd >= CONFIG['halve_dd'] else 1.

    def check_limits(self):
        """费率变化或回报后重新核算。存量超限停止增仓，新成交突破预算触发减险。"""
        margin = risk = 0.
        chains = Counter()
        blocked = False
        for p in self.positions.values():
            s = p.spec
            used = _margin(s, p.d, p.mark)*p.qty
            loss = _risk(s, p.d, p.mark, p.stop)*p.qty
            margin += used
            risk += loss
            chains[s.chain] += loss
            blocked |= (used > self.equity*CONFIG['product_margin']
                        or loss > self.equity*CONFIG['product_risk'])
        if (blocked or max(self.margin, margin) > self.equity*CONFIG['portfolio_margin']
                or risk > self.equity*CONFIG['portfolio_risk']
                or any(loss > self.equity*CONFIG['chain_risk'] for loss in chains.values())):
            self.factor = 0
            _warn('over', '保证金或保护风险超限，暂停开加并核对持仓')
            for code in self.new_fills:
                if code in self.positions:
                    self.positions[code].exit('RF')
        self.new_fills.clear()

    def budget(self, s):
        margin = risk = chain = reserve = 0.
        for code, p in self.positions.items():
            margin += _margin(p.spec, p.d, p.mark)*p.qty
            if code != s.code:
                loss = _risk(p.spec, p.d, p.mark, p.stop)*p.qty
                risk += loss
                if s.chain == p.spec.chain:
                    chain += loss
        for r in self.pending.values():
            if r.opening:
                x = r.spec
                p = self.positions.get(x.code)
                stop = p.stop if p else _stop(x, r.d, r.price, r.atr)
                reserve += _margin(x, r.d, r.price)*(r.qty-r.done)
                loss = _risk(x, r.d, r.price, stop)*(r.qty-r.done)
                risk += loss
                if s.chain == x.chain:
                    chain += loss
        return Budget(self.equity, self.available-reserve, max(margin, self.margin)+reserve,
                      risk, chain, self.factor)

    def fill(self, r, qty, price, fee, stamp):
        s, d = r.spec, r.d
        p = self.positions.get(s.code)
        if not 0 < qty <= r.qty-r.done or not 0 < price < 1e12:
            raise ValueError('无效成交 ' + r.ref)
        pnl = -fee
        if r.opening:
            self.new_fills.add(s.code)
            if not p:
                p = self.positions[s.code] = Position(s, d, price, r.atr)
                if r.layer or r.done or r.cancel_at:
                    p.exit('EX')
                    p.batches = [0]*r.layer
            p.increase(r.layer, qty, price, r.atr)
            if r.layer and (d*(p.stop-p.avg)*s.mult < _cost(s) or p.frozen):
                p.exit('RF')
        else:
            if not p or p.d != d or qty > p.qty:
                raise ValueError('平仓成交不匹配 ' + r.ref)
            pnl += d*(price-p.avg)*qty*s.mult
            p.qty -= qty
            if not p.qty:
                del self.positions[s.code]
                self.cooldown[s.product] = stamp
            elif p.qty == p.target:
                p.reduced, p.target = True, None
        self.cash += pnl
        self.fees += fee
        self.pnl[s.product, d] += pnl
        self.fills[r.reason, r.layer, d] += qty
        r.done += qty
        print('  【%s成交】%s %s %s | %d手@%s 费用%.2f | 已成%d/%d手 余仓%d手 '
              '成本%s 保护价%s | %s %s' %
              (_action(r.reason, r.layer), _stamp(stamp), s.code, _side(d), qty, price, fee,
               r.done, r.qty, p.qty, _fmt(p.avg), p.stop, REASONS.get(r.reason, r.reason), r.ref))

    def request(self, s, d, qty, price, reason, layer, atr, now):
        self.seq += 1
        r = Request(s, d, qty, price, reason, layer, atr, now, self.seq)
        self.pending[r.ref] = r
        print('  【触发%s】%s %s %s | %d手 报价%s ATR%.2f | %s %s' %
              (_action(reason, layer), _stamp(now), s.code, _side(d), qty, price, atr,
               REASONS.get(reason, reason), r.ref))
        return r


# ---- 成交适配。回放与实盘共用 Book.fill，委托提交本身不改变持仓。 ----
class Replay:
    def __init__(self, book):
        self.book = book

    def submit(self, r):
        pass

    def cancel(self, r, now):
        self.book.pending.pop(r.ref, None)

    def sync(self, now, bars):
        b = self.book
        for ref, r in list(b.pending.items()):
            s = r.spec
            bar = bars.get(s.code)
            if not bar or bar.time <= r.time:
                continue
            side = r.d if r.opening else -r.d
            qty = min(r.qty-r.done, int(bar.volume*CONFIG['bt_participation']))
            px = bar.open + side*s.tick*CONFIG['slip_ticks']
            # 下根开盘加不利滑点。开单只尝试相邻一分钟，不假定穿越封板能成交。
            if ((side > 0 and bar.low >= s.high) or (side < 0 and bar.high <= s.low)
                    or bar.high == bar.low and bar.open in (s.low, s.high)):
                b.stats['停板'] += 1
            elif qty and (not r.opening or (now-r.time == MINUTE and side*(px-r.price) <= 0)):
                b.fill(r, qty, px, s.fee*qty/2, now)
            if r.qty > r.done:
                print('  [回测撤余] %s %s | 未成交%d手 | %s' %
                      (_stamp(now), s.code, r.qty-r.done, ref))
            del b.pending[ref]
        b.margin = unrealized = 0.
        for code, p in b.positions.items():
            if code in bars:
                p.mark = bars[code].close
            b.margin += _margin(p.spec, p.d, p.mark)*p.qty
            unrealized += (p.mark-p.avg)*p.d*p.qty*p.spec.mult
        b.equity = b.cash + unrealized
        b.available = b.equity-b.margin

    def closable(self, p):
        return p.qty

    def trusted(self):
        return True


def _code(row):
    return row.m_strInstrumentID+'.'+row.m_strExchangeID


def _number(value):
    x = float(value)
    if not isfinite(x) or abs(x) >= 1e20:
        raise ValueError('无效数值')
    return x


class Live:
    def __init__(self, book, context, acct):
        self.book, self.context, self.acct = book, context, acct
        self.seen, self.known = set(), set()
        self.free = {}
        self.ready = False
        self.new = True
        self.book.peak = CONFIG['live_peak']
        self.quote_time = {}
        self.rows = []
        self.account = None
        self.deal_count = 0

    def clock(self):
        return datetime.now(BJ).replace(tzinfo=None)

    def submit(self, r):
        sent = self.clock()
        stamp = self.quote_time.get(r.spec.code)
        if (not stamp or not -1 <= (sent-stamp).total_seconds() <= CONFIG['quote_seconds']
                or (r.opening and sent.replace(second=0, microsecond=0) != r.time.replace(second=0, microsecond=0))):
            # 未调用柜台，立即释放本次预占。退出目标仍然保留。
            self.book.pending.pop(r.ref)
            self.book.stats['报单前报价过期'] += 1
            print('  [未报单] %s 报价过期 | %s' % (r.spec.code, r.ref))
            return
        # 四键平昨优先，由 QMT 按今昨仓拆分，不使用可反手的两键指令。
        op = (0 if r.d > 0 else 3) if r.opening else (7 if r.d > 0 else 9)
        self.known.add(r.ref)
        try:
            passorder(op, 1101, self.acct, r.spec.code, 11, r.price, r.qty,
                      'F1', 1, r.ref, self.context)
        except Exception as exc:
            print('  [委托警报] 委托结果未知，保留占用', r.ref, exc)

    def cancel(self, r, now):
        if r.cancel_at and (now-r.cancel_at).total_seconds() < 5:
            return
        r.cancel_at = now
        for row in r.order or []:
            if row.m_nOrderStatus in (50, 55) and row.m_strOrderSysID:
                try:
                    cancel(row.m_strOrderSysID, self.acct, 'FUTURE', self.context)
                except Exception as exc:
                    print('  [委托警报] 撤单结果未知', r.ref, exc)

    def sync(self, now, bars):
        self.ready = False
        self.free.clear()
        b = self.book
        def query(kind):
            rows = get_trade_detail_data(self.acct, 'FUTURE', kind)
            if rows is None:
                raise ValueError('查询失败 '+kind)
            return rows
        a, = query('account')
        b.equity, b.available = _number(a.m_dBalance), _number(a.m_dAvailable)
        b.margin, b.base = _number(a.m_dCurrMargin), _number(a.m_dPreBalance)
        if min(b.base, b.equity) <= 0 or b.margin < 0:
            raise ValueError('资金数据无效')
        orders, deals, positions = query('order'), query('deal'), query('position')
        held, free = Counter(), Counter()
        for row in positions:
            if row.m_nVolume > 0:
                k = (_code(row), {48: 1, 49: -1}[row.m_nDirection])
                held[k] += row.m_nVolume
                free[k] += max(0, row.m_nCanUseVolume)
        if self.new:
            # 冷启动没有可信的历史高水位、开仓批次或今日交易事件，禁止猜测。
            if b.peak <= 0 or held or deals or orders or b.margin:
                b.halted = True
                print('  [持仓保护] 无法完整恢复历史状态，禁止开加，未识别的仓位和挂单请人工核对')
            self.new = False
        by_ref = {}
        foreign = set()
        for row in orders:
            ref = row.m_strRemark
            if ref in b.pending and _code(row) == b.pending[ref].spec.code:
                by_ref.setdefault(ref, []).append(row)
            elif row.m_nOrderStatus not in TERMINAL:
                foreign.add(_code(row))
        for row in deals:
            ref = row.m_strRemark
            if ref not in self.known:
                b.halted = True
                foreign.add(_code(row))
                continue
            key = (ref, row.m_strOrderSysID, row.m_strTradeID)
            if key in self.seen:
                continue
            r = b.pending.get(ref)
            if not r or _code(row) != r.spec.code or not row.m_strTradeID:
                raise ValueError('无法关联成交 '+ref)
            side = r.d if r.opening else -r.d
            if (row.m_nDirection != (48 if side > 0 else 49)
                    or row.m_nOffsetFlag not in ((48,) if r.opening else (49, 51, 52))):
                raise ValueError('成交方向或开平不符 '+ref)
            fee = next((getattr(row, key) for key in ('m_dCommission', 'm_dComission', 'm_dComssion')
                        if hasattr(row, key)), None)
            b.fill(r, int(row.m_nVolume), _number(row.m_dPrice), _number(fee), now)
            self.seen.add(key)
        for ref, rows in by_ref.items():
            r = b.pending[ref]
            r.order = rows
            if (all(x.m_nOrderStatus in TERMINAL for x in rows)
                    and sum(x.m_nVolumeTotalOriginal for x in rows) == r.qty
                    and sum(x.m_nVolumeTraded for x in rows) == r.done):
                if r.done != r.qty:
                    print('  [撤余或拒单] %s %s | 实成%d/%d手 | %s' %
                          (_stamp(now), r.spec.code, r.done, r.qty, ref))
                del b.pending[ref]
        expected = Counter()
        for code, p in b.positions.items():
            k = code, p.d
            expected[k] = p.qty
            if p.qty == held[k] and code not in foreign:
                self.free[code] = min(p.qty, free[k])
        self.ready = not foreign and held == expected and (bool(held) or not b.margin)
        self.account, self.rows = a, positions
        self.deal_count = len(deals)
        if not self.ready:
            _warn('sync', '持仓或委托不匹配，暂停增仓并保留原账本')

    def closable(self, p):
        return self.free.get(p.spec.code, 0)

    def trusted(self):
        return self.ready


# ---- QMT 行情与合约适配 ----
def _time(value):
    if isinstance(value, datetime):
        return value.astimezone(BJ).replace(tzinfo=None) if value.tzinfo else value
    raw = str(value).split('.')[0]
    if raw.isdigit() and len(raw) in (10, 13):
        return datetime.fromtimestamp(int(raw)/(1000 if len(raw) == 13 else 1), BJ).replace(tzinfo=None)
    raw = ''.join(x for x in raw if x.isdigit())
    if len(raw) not in (8, 12, 14):
        raise ValueError('无效时间 '+raw)
    return datetime.strptime(raw.ljust(14, '0'), '%Y%m%d%H%M%S')


def _warn(key, msg):
    if key not in G.warnings:
        print('  [提示]', msg)
        G.warnings.add(key)


def _market(C, codes, end, count, daily=False, period='1m'):
    if not codes:
        return {}
    fields = ['open', 'high', 'low', 'close', 'volume', 'openInterest']
    if daily:
        fields += ['amount', 'settle']
        period = '1d'
    try:
        frames = C.get_market_data_ex(['time']+fields, list(codes), period=period,
                                      end_time=end.strftime('%Y%m%d%H%M%S'), count=count,
                                      dividend_type='none', fill_data=False, subscribe=G.live and not daily)
    except Exception as exc:
        if daily and len(codes) > 1:
            # 部分终端整批拒绝含有未挂牌月份的请求。
            single = {}
            for code in codes:
                single.update(_market(C, [code], end, count, True))
            return single
        _warn(period, '%s 行情查询失败 %s' % (period, exc))
        return {}
    result = {}
    for code, frame in (frames or {}).items():
        if code not in codes or frame is None or not len(frame):
            continue
        rows = {}
        try:
            cols = ['time']+fields if 'time' in frame.columns else fields
            for raw in frame[cols].itertuples(index=True, name=None):
                try:
                    t = _time(raw[1] if cols[0] == 'time' else raw[0])
                    if t > end or (daily and t.date() != end.date()) or t.second:
                        continue
                    v = [_number(x) for x in raw[-len(fields):]]
                    o, h, l, c, volume, oi = v[:6]
                    if not (0 < l <= min(o, c) <= max(o, c) <= h and volume > 0 and oi > 0):
                        continue
                    rows[t] = (oi, v[6], volume, v[7] or c) if daily else Bar(t, *v)
                except (ValueError, TypeError, OverflowError):
                    continue
        except Exception as exc:
            _warn(('frame', code), '字段缺失 %s %s' % (code, exc))
        if rows:
            result[code] = [rows[t] for t in sorted(rows)]
    return result


def _months(product, prev):
    symbol, exchange = product.split('.')
    for i in range(CONFIG['months']+1):
        year, month = divmod(prev.year*12+prev.month-1+i, 12)
        delivery = datetime(year, month+1, 1)
        code = symbol+delivery.strftime('%y%m')[1 if exchange == 'ZF' else 0:]+'.'+exchange
        yield code, delivery


def _spec(C, product, code, delivery, settle, prev):
    chain, _, mult, tick = CONFIG['products'][product]
    deadline = delivery-timedelta(days=CONFIG['exit_days'])
    maximum = CONFIG['max_lots']
    if G.live:
        detail = getattr(C, 'get_instrument_detail', None)
        data = detail(code, True) if detail else C.get_instrumentdetail(code)
        if not data or not data['IsTrading'] or data['InstrumentStatus'] > 0 or data.get('ProductType', 1) != 1:
            raise ValueError('不可交易')
        mult, tick = _number(data['VolumeMultiple']), _number(data['PriceTick'])
        low, high = _number(data['DownStopPrice']), _number(data['UpStopPrice'])
        long, short, fee, cutoff, lots = CONFIG['live_terms'][prev.strftime('%Y%m%d'), code]
        deadline = min(deadline, _time(cutoff), _time(data['ExpireDate']))
        maximum = min(maximum, lots, data.get('MaxLimitOrderVolume', lots))
        if data.get('MinLimitOrderVolume', 1) > 1:
            raise ValueError('暂不支持最小下单量大于一手')
        long = max(long, _number(data['LongMarginRatio']))
        short = max(short, _number(data['ShortMarginRatio']))
    else:
        long = short = CONFIG['bt_margin']
        fee = CONFIG['bt_fee']
        low = _price(settle*(1-CONFIG['bt_limit']), tick, True)
        high = _price(settle*(1+CONFIG['bt_limit']), tick, False)
    if not (0 < low < high and 0 < long <= 1 and 0 < short <= 1 and mult > 0
            and tick > 0 and fee >= 0 and maximum >= 1):
        raise ValueError('合约参数不完整')
    return Spec(code, product, chain, mult, tick, long, short, fee, low, high, deadline, int(maximum))


def _select(C, now):
    # 用上一交易日作唯一键。周五夜盘、周六凌晨、周一日盘共享周五键。
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = day if now.hour >= 21 else day-timedelta(days=1)
    if G.calendar == end:
        return
    products = CONFIG['products']
    symbol, market = next(iter(products)).split('.')
    dates = C.get_trading_dates(symbol+'00.'+market, '', end.strftime('%Y%m%d'), 5, '1d')
    prev = max(t for t in map(_time, dates) if t.date() <= end.date())
    prev = prev.replace(hour=0, minute=0, second=0)
    if now.hour >= 21 and prev != day:
        raise ValueError('夜盘前交易日数据未就绪')
    if G.prev == prev:
        G.calendar = end
        return
    book = G.book
    G.main, G.specs, G.warnings, G.reported = {}, {}, set(), set()
    print('获取商品期货主力合约... 上一交易日 %s，按持仓量、成交额排序' % prev.date())
    for product in products:
        months = dict(_months(product, prev))
        daily = _market(C, months, prev.replace(hour=15), 1, True)
        if not daily:
            _warn(product, '缺上一交易日数据 '+product)
            continue
        main = max(daily, key=lambda x: daily[x][-1][:2])
        required = {main} | {code for code in book.positions if code in months}
        for code in sorted(required):
            try:
                oi, _, volume, settle = daily[code][-1]
                s = _spec(C, product, code, months[code], settle, prev)
            except Exception as exc:
                missing_terms = isinstance(exc, KeyError) and exc.args and isinstance(exc.args[0], tuple)
                why = '未配置当期 live_terms' if missing_terms else str(exc)
                _warn(code, '合约不可用 %s %s' % (code, why))
                continue
            G.specs[code] = s
            if code in book.positions:
                book.positions[code].spec = s
            if (code == main and now < s.deadline and oi >= CONFIG['min_oi']
                    and volume >= CONFIG['min_volume']):
                G.main[product] = code
            elif code == main:
                book.stats['交割或流动性'] += 1
            if code == main:
                print('  [合约信息] %s | 有日线%d/%d个月份 持仓量%.0f 成交量%.0f | 乘数%s 最小价位%s | %s' %
                      (code, len(daily), len(months), oi, volume, s.mult, s.tick,
                       '入池' if product in G.main else '临近交割或流动性不足'))
    G.series = {k: v for k, v in G.series.items() if k in book.positions or k in G.main.values()}
    G.prev, G.calendar = prev, end
    book.base, book.paused = book.equity, False
    print('  [选品结果] %s | 白名单%d个 入池%d个 | %s' %
          (_stamp(now), len(products), len(G.main), '、'.join(sorted(G.main.values())) or '空'))


def _bars(C, stamp):
    codes = set(G.main.values()) | set(G.book.positions) | {r.spec.code for r in G.book.pending.values()}
    warm = codes-set(G.series)
    frames = _market(C, warm, stamp, (CONFIG['warmup']+24)*90)
    frames.update(_market(C, codes-warm, stamp, 2))
    result = {}
    for code, rows in frames.items():
        if code not in G.series:
            s = G.specs.get(code) or (G.book.positions[code].spec if code in G.book.positions else None)
            if not s:
                continue
            G.series[code] = Series(CONFIG['products'][s.product][1])
        series = G.series[code]
        for row in rows:
            if row.time < stamp:
                series.append(row)
        if rows[-1].time == stamp and _slot(stamp, series.night):
            result[code] = rows[-1]
    return result


def _quotes(C, now, bars):
    if not G.live:
        return {code: Quote(b.close, b.close, b.close) for code, b in bars.items()}
    G.broker.quote_time.clear()
    codes = set(G.book.positions) | set(G.main.values())
    result = {}
    if not codes:
        return result
    ticks = C.get_full_tick(list(codes))
    for code, tick in (ticks or {}).items():
        try:
            stamp = _time(tick.get('time') or tick['timetag'])
            age = (now-stamp).total_seconds()
            last = _number(tick['lastPrice'])
            if -1 <= age <= CONFIG['quote_seconds'] and last > 0:
                G.broker.quote_time[code] = stamp
                result[code] = Quote(last, 0, 0)
                result[code] = Quote(last, _number(tick['bidPrice'][0]), _number(tick['askPrice'][0]))
        except (KeyError, ValueError, TypeError, IndexError, OverflowError):
            continue
    return result


def _protect(p, now, bar, q, series):
    if now >= p.spec.deadline:
        p.exit('RC')
    h = series.hour if series else None
    atr = h.atr if h else p.last_atr
    if not G.live and bar:
        # 分钟内路径未知，先判原止损，再检查同线新保护价是否也可能触发。
        adverse, good = (bar.low, bar.high) if p.d > 0 else (bar.high, bar.low)
        p.trail(adverse, atr)
        p.trail(good, atr)
        if p.target != 0 and p.d*(adverse-p.stop) <= 0:
            G.book.stats['分钟内路径未知'] += 1
            p.exit('TS')
        p.mark = bar.close
    if q:
        p.trail(q.last, atr)
    if bar and series:
        p.review(h, list(series.minutes))
        if h and h.time == bar.time:
            print('  [持仓复核] %s %s %s %d手 | 成本%s 极值%s 保护价%s | %s' %
                  (_stamp(now), p.spec.code, _side(p.d), p.qty, _fmt(p.avg), p.extreme, p.stop, _holding_note(p)))
            if CONFIG['log_detail']:
                _score_line(h)


def _manage(now, quotes):
    b, broker = G.book, G.broker
    for r in list(b.pending.values()):
        p = b.positions.get(r.spec.code)
        stale = (now-r.time).total_seconds() >= CONFIG['order_seconds']
        if r.opening:
            series = G.series.get(r.spec.code)
            stale |= (not b.factor or not broker.trusted() or r.spec.code not in quotes
                      or not series or not series.valid
                      or not series.hour or r.d not in series.hour.kinds
                      or G.main.get(r.spec.product) != r.spec.code or now >= r.spec.deadline
                      or (p is not None and (p.frozen or p.target is not None)))
        if stale:
            broker.cancel(r, now)
    for code, p in b.positions.items():
        if p.target is None or code not in quotes:
            continue
        pending = sum(r.qty-r.done for r in b.pending.values() if r.spec.code == code and not r.opening)
        qty = min(broker.closable(p), p.qty-p.target-pending, p.spec.maximum)
        if qty <= 0:
            continue
        q = quotes[code]
        price = q.bid if p.d > 0 else q.ask
        if price <= 0:
            price = q.last
        price -= p.d*p.spec.tick*CONFIG['slip_ticks']
        if code in G.specs:
            price = min(p.spec.high, max(p.spec.low, price))
        broker.submit(b.request(p.spec, p.d, qty, round(price, 10), p.reason, None, p.last_atr, now))


def _candidates(now, bars, quotes):
    b = G.book
    signals = []
    for product, code in G.main.items():
        if code not in bars or code not in quotes:
            b.stats['缺行情'] += 1
            G.entry_notes[code] = '缺已收1m线' if code not in bars else '缺有效快照'
            continue
        series, s = G.series[code], G.specs[code]
        h, q = series.hour, quotes[code]
        if not h or not series.valid:
            b.stats['预热'] += 1
            G.entry_notes[code] = '60m预热或数据不足'
            continue
        if code not in G.reported:
            G.reported.add(code)
            for d in DIRECTIONS:
                stop = _stop(s, d, q.last, h.atr)
                qty, why = size(s, d, q.last, h.atr, b.budget(s))
                print('  [首仓测算] %s %s %s | 每跳%.2f 单手保证金%.2f ATR%.2f 单手风险%.2f | 上限%d手 %s' %
                      (_stamp(now), code, _side(d), s.mult*s.tick, _margin(s, d, q.last), h.atr,
                       _risk(s, d, q.last, stop), qty, why))
            if CONFIG['log_detail'] and not G.live:
                _score_line(h)
        sig = series.signal(code)
        if not sig:
            slot = _slot(now, series.night)
            if slot and (slot[2] or slot[1] < CONFIG['minutes_left']):
                G.entry_notes[code] = '尾段或剩余交易时间不足'
            elif not h.kinds:
                G.entry_notes[code] = '趋势或评分未达标'
            else:
                G.entry_notes[code] = '等待1m确认' + '、'.join(_side(d)+REASONS[k] for d, k in h.kinds.items())
            continue
        b.stats['信号'] += 1
        if (now >= s.deadline or any(p.spec.product == product and k != code for k, p in b.positions.items())
                or any(r.spec.product == product for r in b.pending.values())
                or h.time <= b.cooldown.get(product, datetime.min)):
            b.stats['冷却或锁定'] += 1
            G.entry_notes[code] = '冷却或锁定'
            continue
        if not (0 < q.bid <= q.ask and q.ask-q.bid <= CONFIG['spread_ticks']*s.tick
                and s.low+CONFIG['limit_ticks']*s.tick <= q.bid <= q.ask <= s.high-CONFIG['limit_ticks']*s.tick):
            b.stats['盘口'] += 1
            G.entry_notes[code] = '价差或涨跌停限制'
            continue
        signals.append(sig)
    return sorted(signals, key=lambda x: (-x.score, x.code))


def _enter(now, bars, quotes):
    b = G.book
    for sig in _candidates(now, bars, quotes):
        code, d = sig.code, sig.direction
        s, q = G.specs[code], quotes[code]
        p = b.positions.get(code)
        limit = round((q.ask if d > 0 else q.bid) + d*CONFIG['slip_ticks']*s.tick, 10)
        if not s.low < limit < s.high:
            b.stats['盘口'] += 1
            G.entry_notes[code] = '委托价超限'
            continue
        if p and (d*(q.last-p.avg)*s.mult <= _cost(s) or
                  d*(q.last-p.last_price) < CONFIG['add_atr']*p.last_atr):
            b.stats['浮盈或间距'] += 1
            G.entry_notes[code] = '浮盈或加仓间距不足'
            continue
        qty, reason = size(s, d, limit, sig.atr, b.budget(s), p)
        if not qty:
            b.stats[reason] += 1
            G.entry_notes[code] = reason
            continue
        layer = len(p.batches) if p else 0
        print('  [交易信号] %s %s %s | %s 评分%d ATR%.2f | %s%d手' %
              (_stamp(sig.time), code, _side(d), REASONS[sig.kind], sig.score, sig.atr,
               _action(sig.kind, layer), qty))
        G.broker.submit(b.request(s, d, qty, limit, sig.kind, layer, sig.atr, now))


# ---- 实盘只读监测。独立保存当分钟看到的行情，不补写交易缓存、成交或归属。 ----
def _positive(row, *names):
    for name in names:
        try:
            x = _number(getattr(row, name, None))
            if x > 0:
                return x
        except (TypeError, ValueError, OverflowError):
            continue


def _account_snapshot(a):
    print('  [账户信息] 实盘/模拟账户启动资金快照(%s)' % G.broker.acct)
    for label, field in [('可用金额', 'm_dAvailable'), ('动态权益', 'm_dBalance'),
                         ('期初权益', 'm_dPreBalance'), ('占用保证金', 'm_dCurrMargin'),
                         ('冻结保证金', 'm_dFrozenMargin'), ('持仓盈亏', 'm_dPositionProfit')]:
        print('    %s: %s' % (label, _fmt(getattr(a, field, None))))
    equity = _positive(a, 'm_dBalance')
    base = _positive(a, 'm_dPreBalance')
    if equity and base:
        print('  [资金对账] 动态权益%.2f vs 期初权益%.2f（差异%+.2f）' % (equity, base, equity-base))
    G.watch.snapshot = bool(equity and base)


def _holdings(rows):
    # 同一合约可能分今昨仓、多空方向返回。按合约和方向汇总，缺成本时不猜。
    groups = {}
    for row in rows:
        if row.m_nVolume > 0:
            key = (_code(row), {48: 1, 49: -1}[row.m_nDirection])
            groups.setdefault(key, []).append(row)
    result = {}
    for key, items in groups.items():
        qty = sum(r.m_nVolume for r in items)
        free = sum(max(0, r.m_nCanUseVolume) for r in items)
        costs = [_positive(r, 'm_dOpenPrice', 'm_dAvgOpenPrice') for r in items]
        avg = sum(r.m_nVolume*x for r, x in zip(items, costs))/qty if all(costs) else None
        result[key] = (qty, free, avg, items[0])
    return result


def _holding_line(key, item, px, source, pos=None, note='仅展示，不自动平仓'):
    code, d = key
    qty, free, cost, row = item
    extra = ''
    if pos:
        cost = pos.avg
        extra = ' 分批%s手 极值%s 保护价%s' % ('+'.join(map(str, pos.batches)), pos.extreme, pos.stop)
    ret = '%+.2f%%' % (d*(px/cost-1)*100) if cost and px else '--'
    print('    持 %s %s %s | %d手 可平%d手 成本%s 现%s 浮盈%s%s | %s | %s' %
          (code, getattr(row, 'm_strInstrumentName', '') or '', _side(d), qty, free, _fmt(cost),
           _fmt(px), ret, extra, source, note))


def _startup_account():
    try:
        accounts = get_trade_detail_data(G.broker.acct, 'FUTURE', 'account')
        if accounts:
            _account_snapshot(accounts[0])
        else:
            print('  [账户信息] 账户未就绪，盘中重试')
        held = _holdings(get_trade_detail_data(G.broker.acct, 'FUTURE', 'position'))
        print('  [持仓对账] 账户返回%d笔持仓（按合约及方向汇总），首根有效分钟线核对归属' % len(held))
        for key, item in sorted(held.items()):
            _holding_line(key, item, _positive(item[3], 'm_dLastPrice'), '账户快照，时间未核实', note='待核对')
    except Exception as exc:
        print('  [账户信息] 启动查询未就绪，盘中重试（%s）' % exc)


def _watch_prices(C, now, codes, latest):
    """只显示当分钟有效收盘、有时间的快照或最近已结束的 5m。"""
    stamp = now.replace(second=0, microsecond=0)
    prices = {k: (b.close, '1m '+stamp.strftime('%H:%M'))
              for k, b in latest.items() if b.time == stamp}
    missing = sorted(codes-set(prices))
    if not missing:
        return prices
    try:
        ticks = C.get_full_tick(missing) or {}
    except Exception:
        ticks = {}
    for code in missing:
        try:
            tick = ticks[code]
            t = _time(tick.get('time') or tick['timetag'])
            px = _number(tick['lastPrice'])
            if (stamp <= t <= now and (now-t).total_seconds() <= CONFIG['quote_seconds']
                    and px > 0 and _number(tick.get('volume', 0)) > 0):
                prices[code] = (px, '1m缺失，快照 '+t.strftime('%H:%M:%S'))
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError):
            continue
    missing = sorted(codes-set(prices))
    backup = _market(C, missing, stamp, 3, period='5m')
    for code in missing:
        five = backup.get(code)
        if five and stamp-five[-1].time < 5*MINUTE:
            bar = five[-1]
            prices[code] = (bar.close, '1m缺失，5m %s（落后%d分钟）' %
                            (bar.time.strftime('%H:%M'), (stamp-bar.time)//MINUTE))
        elif code in latest:
            t = latest[code].time
            prices[code] = (None, '行情过期，末根1m %s（落后%d分钟）' %
                            (t.strftime('%H:%M'), (stamp-t)//MINUTE))
        else:
            prices[code] = (None, '无有效行情（缺失、无量或过期）')
    return prices


def _session(stamp, night):
    """按连续交易时段计数。夜盘跨午夜仍以开盘当天为锚点。"""
    if not _slot(stamp, night):
        return None
    m = stamp.hour*60+stamp.minute
    for start, end in ((540, 615), (630, 690), (810, 900)):
        if start < m <= end:
            return stamp-(m-start)*MINUTE
    return stamp-((m-1260) % 1440)*MINUTE


def _holding_note(p):
    if p.target is not None:
        return '%s，目标%d手' % (REASONS.get(p.reason, p.reason), p.target)
    if p.reduced:
        return '已减仓，余仓保护中'
    if p.frozen:
        return '转弱后禁止加仓'
    if G.main.get(p.spec.product) != p.spec.code:
        return '非当前候选，仅保护旧仓'
    return '未触发退出条件'


class Monitor:
    def __init__(self):
        self.interval = CONFIG['holdings_throttle_min']
        self.start = G.broker.clock().replace(second=0, microsecond=0)
        self.night = max((x[1] for x in CONFIG['products'].values() if x[1]),
                         key=lambda n: (_hm(n)-1260) % 1440, default=None)
        self.receipts, self.latest = {}, {}
        self.main_tag = self.last_print = self.last_callback = self.signature = None
        self.pool = None
        self.snapshot = self.stopped = False

    def active(self, code, stamp):
        symbol, exchange = code.split('.')
        product = symbol.rstrip('0123456789')+'.'+exchange
        params = CONFIG['products'].get(product)
        return _slot(stamp, params[1] if params else self.night)

    def sample(self, C, now, bars, synced=True, timer=False):
        stamp = now.replace(second=0, microsecond=0)
        start = _session(stamp, self.night)
        if start is None:
            return
        broker, b = G.broker, G.book
        due = not self.last_print or self.last_print <= start or stamp-self.last_print >= self.interval*MINUTE
        if not timer:
            self.last_callback = stamp
            self.receipts = {t: r for t, r in self.receipts.items() if stamp-t < self.interval*MINUTE}
            if not synced:
                self.receipts[stamp] = None
                if not due and self.signature == 'failed':
                    return
                self.signature = 'failed'
                print('  [行情警报] %s | handlebar 已收到，账户查询失败，持仓未核实' % _stamp(stamp))
            elif not self.snapshot:
                _account_snapshot(broker.account)
        readonly = timer or not synced
        if readonly:
            self.last_print = stamp
            raw = get_trade_detail_data(broker.acct, 'FUTURE', 'position')
            if raw is None:
                raise ValueError('持仓查询未就绪')
        else:
            raw = broker.rows
        held = _holdings(raw)
        codes = {k[0] for k in held if self.active(k[0], stamp)}
        previous = self.receipts.get(stamp) or {}
        latest = {} if readonly else {k: self.latest[k] for k in codes if k in previous and k in self.latest}
        latest.update({k: bars[k] for k in codes if k in bars})
        missing = codes-set(latest)-(set() if readonly else set(previous))
        if missing:
            latest.update({k: v[-1] for k, v in _market(C, sorted(missing), stamp, 3).items()})
        managed, notes = {}, {}
        if not readonly:
            self.latest = latest
            # 记录当时实收，后到的历史线不会抹掉此前的缺口。
            self.receipts[stamp] = {k: k in latest and latest[k].time == stamp for k in codes}
            for key, item in held.items():
                code, d = key
                p = b.positions.get(code)
                if p and p.d == d and p.qty == item[0] and code in broker.free:
                    managed[key] = p
                    notes[key] = 'F1管理，'+_holding_note(p)
                else:
                    notes[key] = '未核实为 F1 持仓，仅展示，不自动平仓'
            pending = tuple(sorted((r.ref, r.done, bool(r.cancel_at)) for r in b.pending.values()))
            signature = (sorted((k, v[:2], notes[k]) for k, v in held.items()), pending,
                         b.factor, broker.ready, broker.deal_count)
            changed = signature != self.signature
            if changed:
                print('  [持仓对账] 账户%d笔持仓 | F1管理%d笔 仅展示%d笔 | 在途%d笔 账户返回成交%d笔' %
                      (len(held), len(managed), len(held)-len(managed), len(pending), broker.deal_count))
            session_end = _slot(stamp, self.night)[1] == 0 and self.last_print != stamp
            if not (changed or due or session_end):
                return
            self.signature = signature
            print('  ── 持仓状况 %s | 账户持仓%d笔 可用:%s 权益:%s 保证金:%s | %s ──' %
                  (_stamp(stamp), len(held), _fmt(b.available), _fmt(b.equity), _fmt(b.margin), _risk_note()))
            for r in b.pending.values():
                print('    在途 %s %s %s | 已成%d/%d手 %s | %s' %
                      (r.spec.code, _side(r.d), _action(r.reason, r.layer), r.done, r.qty,
                       '待撤' if r.cancel_at else '待确认', r.ref))
        self.last_print = stamp
        window = [stamp-i*MINUTE for i in reversed(range(self.interval))
                  if stamp-i*MINUTE > start and stamp-i*MINUTE >= self.start]
        missed = [t.strftime('%H:%M') for t in window if t not in self.receipts]
        failed = [t.strftime('%H:%M') for t in window if t in self.receipts and self.receipts[t] is None]
        print('  [行情监测] 北京时间 %s | 最近主图标签 %s | handlebar 已处理分钟 %d/%d%s%s' %
              (now.strftime('%H:%M:%S'), _stamp(self.main_tag), len(window)-len(missed), len(window),
               ' | 未处理 '+','.join(missed) if missed else '',
               ' | 账户查询失败 '+','.join(failed) if failed else ''))
        prices = _watch_prices(C, now, codes, latest)
        for key, item in sorted(held.items()):
            code = key[0]
            px, source = prices.get(code, (None, '非该品种交易时段'))
            samples = [t for t in window if code in (self.receipts.get(t) or {})]
            if samples:
                gaps = [t.strftime('%H:%M') for t in samples if not self.receipts[t][code]]
                source += ' | 1m有效 %d/%d' % (len(samples)-len(gaps), len(samples))
                if gaps:
                    source += ' 缺失 '+','.join(gaps)
            _holding_line(key, item, px, source, managed.get(key), notes.get(key, '只读检查'))
        for code, p in sorted(b.positions.items()):
            if (code, p.d) not in held:
                print('    [持仓警报] 账户未返回 %s %s，F1账本仍有%d手，待核对' % (code, _side(p.d), p.qty))
        if not held and not b.positions and not b.margin:
            print('    持仓: 空')
        elif not held and b.margin:
            print('    [持仓警报] 未查到持仓，账面仍有保证金占用，待核对')


def _watch_timer(ContextInfo):
    """只读。无回调时独立检查，不能补跑交易逻辑或改写实盘报价时间。"""
    if not G.live or G.watch.stopped:
        return
    w = G.watch
    now = G.broker.clock()
    stamp = now.replace(second=0, microsecond=0)
    first = _session(stamp, w.night)
    if first is None or first.weekday() >= 5:
        return
    if stamp-max(first, w.start, w.last_print or first) < w.interval*MINUTE:
        return
    if w.last_callback and stamp-w.last_callback < 2*MINUTE:
        return
    try:
        if not w.last_callback or w.last_callback <= first:
            symbol, exchange = next(iter(CONFIG['products'])).split('.')
            dates = ContextInfo.get_trading_dates(symbol+'00.'+exchange, '', first.strftime('%Y%m%d'), 2, '1d')
            if not any(_time(t).date() == first.date() for t in dates):
                return
        print('  [行情警报] %s | handlebar 未及时处理，最后有效分钟 %s | 定时器只读检查' %
              (_stamp(stamp), _stamp(G.last)))
        w.sample(ContextInfo, now, {}, timer=True)
    except Exception as exc:
        w.last_print = stamp
        print('  [行情警报] 只读监测查询失败（%s）' % exc)


def _risk_note():
    if not G.broker.trusted():
        return '持仓或委托未核实，暂停开加'
    if G.book.halted or G.book.paused or not G.book.factor:
        return '风控暂停开加'
    return '新增风险减半' if G.book.factor < 1 else '允许评估开加'


def _pool_status(stamp):
    b = G.book
    rows = []
    for product, code in sorted(G.main.items()):
        series = G.series.get(code)
        h = series.hour if series else None
        why = G.entry_notes.get(code, '等待分钟信号')
        if not _slot(stamp, CONFIG['products'][product][1]):
            why = '非交易时段'
        elif any(r.spec.product == product for r in b.pending.values()):
            why = '委托未完成'
        elif any(p.spec.product == product and k != code for k, p in b.positions.items()):
            why = '旧合约尚未清仓'
        elif code in b.positions and b.positions[code].target is not None:
            why = '退出处理中'
        elif not b.factor or not G.broker.trusted():
            why = _risk_note()
        elif code in b.positions and b.positions[code].frozen:
            why = '已持仓，冻结加仓'
        elif code in b.positions:
            why = '已持仓，'+why
        rows.append((code, why, h))
    key = (G.prev, tuple((code, why, h.time if h else None) for code, why, h in rows))
    if key == G.watch.pool:
        return
    G.watch.pool = key
    print('  ── 合约池状况 %s | 池%d个 可用:%s | %s ──' %
          (_stamp(stamp), len(rows), _fmt(b.available), _risk_note()))
    if not rows:
        print('    原始池: 空，请核对选品结果及合约参数')
    for code, why, h in rows:
        print('    原始池 %s | %s' % (code, why))
        if CONFIG['log_detail'] and h:
            _score_line(h)


def _score_line(h):
    print('      60m %s | 多%d 空%d | 快斜率%+.2f 慢斜率%+.2f ATR%.2f ADX%.2f ER%.2f' %
          (_stamp(h.time), h.scores[1], h.scores[-1], h.s5, h.s10, h.atr, h.adx, h.er))


def _status(C, now, bars, synced):
    try:
        G.watch.sample(C, now, bars, synced)
        if synced:
            _pool_status(now.replace(second=0, microsecond=0))
    except Exception as exc:
        _warn('status', '只读状态打印异常（%s）' % exc)


class State:
    pass


G = State()


def init(ContextInfo):
    cfg = CONFIG['backtest']
    if type(CONFIG['holdings_throttle_min']) is not int or CONFIG['holdings_throttle_min'] <= 0:
        raise ValueError('持仓刷新间隔必须为正整数分钟')
    start, end = cfg['start_date'], cfg['end_date']
    if bool(start) != bool(end):
        raise ValueError('回测起止日期必须成对填写')
    if start and (any(len(x) != 8 or not x.isdigit() for x in (start, end)) or _time(start) > _time(end)):
        raise ValueError('回测日期须为 YYYYMMDD，开始不晚于结束')
    if getattr(ContextInfo, 'period', '1m') != '1m':
        raise ValueError('F1 主图须为 1 分钟')
    if CONFIG['warmup'] < 60 or not CONFIG['products']:
        raise ValueError('请配置商品及至少 60 根预热')
    for product in CONFIG['products']:
        name, exchange = product.split('.')
        if not name.isalpha() or exchange not in ('SF', 'DF', 'ZF', 'INE', 'GF'):
            raise ValueError('只支持商品期货品种 '+product)
    G.__dict__.clear()
    G.live = not start
    G.calendar = G.prev = G.last = None
    G.series, G.specs, G.main, G.reported, G.warnings = {}, {}, {}, set(), set()
    G.book = Book()
    G.entry_notes = {}
    print('=' * 50)
    print('商品期货双向波段 F1 — 60分钟趋势 + 1分钟突破与回调恢复')
    print('=' * 50)
    print('  [运行模式] %s | 1分钟主图 | 预热%d根60m线 | 白名单 %s' %
          ('实盘/模拟' if G.live else '内存回测 '+start+' 至 '+end,
           CONFIG['warmup'], '、'.join(CONFIG['products'])))
    print('  [仓位限制] 首仓%.1f%% 单品种%.1f%% 组合%.1f%% | 最多加仓%d次' %
          (100*CONFIG['initial_margin'], 100*CONFIG['product_margin'],
           100*CONFIG['portfolio_margin'], CONFIG['max_adds']))
    if G.live:
        acct = str(globals().get('account') or CONFIG['account_id']).strip()
        if not acct or str(globals().get('accountType', 'FUTURE')).upper() != 'FUTURE':
            raise ValueError('请在模型交易界面选择期货账号')
        ContextInfo.accountid = acct
        G.broker = Live(G.book, ContextInfo, acct)
        G.watch = Monitor()
        _startup_account()
        print('  [持仓保护] 仅管理成交归属与账户数量均核实的 F1 仓位，须核实费率、高水位和交易权限')
        print('  [行情监测] 每%d分钟打印持仓和数据覆盖情况' % G.watch.interval)
        try:
            try:
                ContextInfo.run_time('_watch_timer', '60nSecond', '2026-01-01 09:00:00')
            except TypeError:
                market = next(iter(CONFIG['products'])).split('.')[1]
                ContextInfo.run_time('_watch_timer', '60nSecond', '2026-01-01 09:00:00', market)
            print('  [行情监测] 已注册独立定时检查，仅用于发现分钟回调中断')
        except Exception as exc:
            print('  [行情监测] 定时检查不可用，仅在 handlebar 中打印（%s）' % exc)
    else:
        G.broker = Replay(G.book)
        print('  [账户信息] 回测账户启动资金快照 | 期初权益%.2f 可用金额%.2f' % (G.book.equity, G.book.available))
        print('  [回测假设] 保证金率%.2f%% 双边费用%.2f 每边滑点%s跳' %
              (100*CONFIG['bt_margin'], CONFIG['bt_fee'], CONFIG['slip_ticks']))


def handlebar(ContextInfo):
    C = ContextInfo
    if G.live and not C.is_last_bar():
        return
    stamp = _time(C.get_bar_timetag(C.barpos)).replace(second=0, microsecond=0)
    now = stamp
    if G.live:
        now = G.broker.clock().replace(microsecond=0)
        minute = now.replace(second=0)
        G.watch.main_tag = stamp
        if stamp not in (minute, minute+MINUTE):
            return
        stamp = minute
    else:
        cfg = CONFIG['backtest']
        if not cfg['start_date'] <= stamp.strftime('%Y%m%d') <= cfg['end_date']:
            return
    fresh = G.last is None or stamp > G.last
    if not fresh and not G.live:
        return
    b = G.book
    calendar_ok = True
    try:
        _select(C, now)
    except Exception as exc:
        calendar_ok = False
        _warn('calendar', '日历或选品失败，停止增仓 %s' % exc)
    bars = _bars(C, stamp) if fresh else {}
    synced = True
    try:
        G.broker.sync(now, bars)
    except Exception as exc:
        _warn('sync_error', '账户查询异常，保留仓位 %s' % exc)
        synced = False
    try:
        quotes = _quotes(C, now, bars)
    except Exception as exc:
        _warn('tick', '实时行情查询失败 %s' % exc)
        quotes = {}
    for code, bar in bars.items():
        G.series[code].append(bar)
    for code, p in b.positions.items():
        _protect(p, now, bars.get(code), quotes.get(code), G.series.get(code))
    if not synced:
        # 查询失败仍记录止损触发，恢复后按可平数执行。
        for r in list(b.pending.values()):
            if r.opening:
                G.broker.cancel(r, now)
        if G.live:
            _status(C, now, bars, False)
        return
    b.update_risk()
    b.check_limits()
    if not calendar_ok:
        b.factor = 0
    _manage(now, quotes)
    if fresh:
        G.last = stamp
        G.entry_notes = {}
        if (calendar_ok and G.broker.trusted() and all(
                k in quotes and k in G.specs and p.target is None for k, p in b.positions.items())):
            _enter(now, bars, quotes)
        elif G.live:
            G.entry_notes = {k: '持仓行情、合约参数或退出状态待核对' for k in G.main.values()}
        if stamp.hour == 15 and stamp.minute == 0:
            _summary()
    if G.live:
        _status(C, now, bars, True)


def _summary():
    b = G.book
    print('=' * 50)
    print('  [交易汇总] %s | 权益%.2f 可用%.2f 最大回撤%.2f%% 费用%.2f | F1持仓%d 在途%d' %
          (_stamp(G.last), b.equity, b.available, 100*b.max_dd, b.fees, len(b.positions), len(b.pending)))
    for code, p in sorted(b.positions.items()):
        print('    未平 %s %s%d手 | 成本%s 保护价%s' % (code, _side(p.d), p.qty, _fmt(p.avg), p.stop))
    for ref in b.pending:
        print('    在途 '+ref)
    for (reason, layer, d), qty in sorted(b.fills.items()):
        print('    %s %s %s | 成交%d手' %
              (_side(d), _action(reason, layer), REASONS.get(reason, reason), qty))
    for (product, d), pnl in sorted(b.pnl.items()):
        print('    %s %s | 已实现含费用%+.2f' % (product, _side(d), pnl))
    if b.stats:
        print('    统计 | '+' '.join('%s%d' % item for item in sorted(b.stats.items())))


def stop(ContextInfo):
    if G.live:
        G.watch.stopped = True
    _summary()

