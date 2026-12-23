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
        print('[F1成交]', stamp, r.ref, s.code, qty, price, '费用', fee, '余仓', p.qty,
              '成本', p.avg, '保护价', p.stop)

    def request(self, s, d, qty, price, reason, layer, atr, now):
        self.seq += 1
        r = Request(s, d, qty, price, reason, layer, atr, now, self.seq)
        self.pending[r.ref] = r
        print('[F1委托]', now, r.ref, s.code, qty, price, 'ATR', atr)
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
            return
        # 四键平昨优先，由 QMT 按今昨仓拆分，不使用可反手的两键指令。
        op = (0 if r.d > 0 else 3) if r.opening else (7 if r.d > 0 else 9)
        self.known.add(r.ref)
        try:
            passorder(op, 1101, self.acct, r.spec.code, 11, r.price, r.qty,
                      'F1', 1, r.ref, self.context)
        except Exception as exc:
            print('[F1] 委托结果未知，保留占用', r.ref, exc)

    def cancel(self, r, now):
        if r.cancel_at and (now-r.cancel_at).total_seconds() < 5:
            return
        r.cancel_at = now
        for row in r.order or []:
            if row.m_nOrderStatus in (50, 55) and row.m_strOrderSysID:
                try:
                    cancel(row.m_strOrderSysID, self.acct, 'FUTURE', self.context)
                except Exception as exc:
                    print('[F1] 撤单结果未知', r.ref, exc)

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
                print('[F1] 无法完整恢复历史状态，禁止开加，未识别的仓位和挂单请人工核对')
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
                    print('[F1] 撤余或拒单', ref, '实成', r.done)
                del b.pending[ref]
        expected = Counter()
        for code, p in b.positions.items():
            k = code, p.d
            expected[k] = p.qty
            if p.qty == held[k] and code not in foreign:
                self.free[code] = min(p.qty, free[k])
        self.ready = not foreign and held == expected and (bool(held) or not b.margin)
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
        print('[F1]', msg)
        G.warnings.add(key)


def _market(C, codes, end, count, daily=False):
    if not codes:
        return {}
    fields = ['open', 'high', 'low', 'close', 'volume', 'openInterest']
    if daily:
        fields += ['amount', 'settle']
    period = '1d' if daily else '1m'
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
        _warn(period, '行情查询失败 %s' % exc)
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
                _warn(code, '合约不可用 %s %s' % (code, exc))
                continue
            G.specs[code] = s
            if code in book.positions:
                book.positions[code].spec = s
            if (code == main and now < s.deadline and oi >= CONFIG['min_oi']
                    and volume >= CONFIG['min_volume']):
                G.main[product] = code
            elif code == main:
                book.stats['交割或流动性'] += 1
    G.series = {k: v for k, v in G.series.items() if k in book.positions or k in G.main.values()}
    G.prev, G.calendar = prev, end
    book.base, book.paused = book.equity, False
    print('[F1] 上一交易日', prev.date(), '候选', G.main)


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
            continue
        series, s = G.series[code], G.specs[code]
        h, q = series.hour, quotes[code]
        if not h or not series.valid:
            b.stats['预热'] += 1
            continue
        if code not in G.reported:
            G.reported.add(code)
            for d in DIRECTIONS:
                stop = _stop(s, d, q.last, h.atr)
                qty, why = size(s, d, q.last, h.atr, b.budget(s))
                print('[F1测算]', now, code, d, '乘数/跳价/跳盈亏', s.mult, s.tick, s.mult*s.tick,
                      '单手保证金', _margin(s, d, q.last), 'ATR', h.atr,
                      '单手风险', _risk(s, d, q.last, stop), '首仓上限', qty, why)
        sig = series.signal(code)
        if not sig:
            continue
        b.stats['信号'] += 1
        if (now >= s.deadline or any(p.spec.product == product and k != code for k, p in b.positions.items())
                or any(r.spec.product == product for r in b.pending.values())
                or h.time <= b.cooldown.get(product, datetime.min)):
            b.stats['冷却或锁定'] += 1
            continue
        if not (0 < q.bid <= q.ask and q.ask-q.bid <= CONFIG['spread_ticks']*s.tick
                and s.low+CONFIG['limit_ticks']*s.tick <= q.bid <= q.ask <= s.high-CONFIG['limit_ticks']*s.tick):
            b.stats['盘口'] += 1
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
            continue
        if p and (d*(q.last-p.avg)*s.mult <= _cost(s) or
                  d*(q.last-p.last_price) < CONFIG['add_atr']*p.last_atr):
            b.stats['浮盈或间距'] += 1
            continue
        qty, reason = size(s, d, limit, sig.atr, b.budget(s), p)
        if not qty:
            b.stats[reason] += 1
            continue
        layer = len(p.batches) if p else 0
        print('[F1信号]', sig, '层级', layer)
        G.broker.submit(b.request(s, d, qty, limit, sig.kind, layer, sig.atr, now))


class State:
    pass


G = State()


def init(ContextInfo):
    cfg = CONFIG['backtest']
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
    if G.live:
        acct = str(globals().get('account') or CONFIG['account_id']).strip()
        if not acct or str(globals().get('accountType', 'FUTURE')).upper() != 'FUTURE':
            raise ValueError('请在模型交易界面选择期货账号')
        ContextInfo.accountid = acct
        G.broker = Live(G.book, ContextInfo, acct)
        print('[F1] 实盘/模拟，须核实账户费率、历史高水位和交易权限')
    else:
        G.broker = Replay(G.book)
        print('[F1] 内存回测', start, end, '权益', CONFIG['capital'], '假设保证金率',
              CONFIG['bt_margin'], '双边费用', CONFIG['bt_fee'], '每边滑点', CONFIG['slip_ticks'])


def handlebar(ContextInfo):
    C = ContextInfo
    if G.live and not C.is_last_bar():
        return
    stamp = _time(C.get_bar_timetag(C.barpos)).replace(second=0, microsecond=0)
    now = stamp
    if G.live:
        now = G.broker.clock().replace(microsecond=0)
        minute = now.replace(second=0)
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
        return
    b.update_risk()
    b.check_limits()
    if not calendar_ok:
        b.factor = 0
    _manage(now, quotes)
    if fresh:
        G.last = stamp
        if (calendar_ok and G.broker.trusted() and all(
                k in quotes and k in G.specs and p.target is None for k, p in b.positions.items())):
            _enter(now, bars, quotes)
        if stamp.hour == 15 and stamp.minute == 0:
            _summary()


def _summary():
    b = G.book
    print('[F1汇总]', G.last, '权益', round(b.equity, 2), '最大回撤', round(b.max_dd, 5),
          '费用', b.fees, '未平', {k: p.d*p.qty for k, p in b.positions.items()},
          '在途', list(b.pending), '成交手数', dict(b.fills), '已实现含费用', dict(b.pnl),
          '统计', dict(b.stats))


def stop(ContextInfo):
    _summary()

