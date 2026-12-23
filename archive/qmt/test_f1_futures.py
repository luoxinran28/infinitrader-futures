"""在仓库根目录运行 .venv/bin/python strategies/futures/test_f1_futures.py。"""
import contextlib
import io
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pandas as pd


PATH = Path(__file__).with_name('20261221_f1_futures.py')
PROGRAM = compile(PATH.read_text(encoding='utf-8').encode('gbk'), str(PATH), 'exec')
T = datetime(2026, 12, 21, 10)
M = timedelta(minutes=1)
CODE = 'c2705.DF'


def frame(rows, daily=False):
    names = 'time open high low close volume openInterest'
    if daily:
        names += ' amount settle'
    return pd.DataFrame(rows, columns=names.split()).set_index('time')


class Terminal:
    period = '1m'
    barpos = 0
    do_back_test = False  # 与日期相反，特意检查不依赖终端标志

    def __init__(self):
        self.stamp = T
        self.prev = '20261218'
        self.main = CODE
        self.calls = []
        self.minutes = []

    def get_bar_timetag(self, pos):
        return self.stamp

    def get_trading_dates(self, code, start, end, count, period):
        return [self.prev]

    def get_market_data_ex(self, fields, codes, **kw):
        self.calls.append((codes, kw))
        if kw['period'] == '1d':
            return {k: frame([(self.prev, 2000, 2100, 1900, 2000, 50000, 50000, amount, 2000)], True)
                    for k, amount in ((self.main, 30000), ('c2709.DF', 20000)) if k in codes}
        return {k: frame(self.minutes[-kw['count']:]) for k in codes}


class F1(unittest.TestCase):
    def setUp(self):
        self.enter_output()
        ns = {}
        exec(PROGRAM, ns)
        self.ns = ns
        self.f = f = SimpleNamespace(**ns)
        f.CONFIG['backtest'].update(start_date='20261221', end_date='20261222')
        self.c = Terminal()
        f.init(self.c)
        self.s = f.Spec(CODE, 'c.DF', 'grain', 10, 1, .16, .16, 4, 50, 150, T+10000*M, 50)
        self.b = f.G.book
        self.b.update_risk()

    def enter_output(self):
        ctx = contextlib.redirect_stdout(io.StringIO())
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)

    def position(self, d=1, layers=(3,), price=100):
        p = self.f.Position(self.s, d, price, 4)
        for i, q in enumerate(layers):
            p.increase(i, q, price, 4)
        return p

    def test_mode_and_history(self):
        f, c = self.f, self.c
        self.assertFalse(f.G.live)
        c.stamp = T-timedelta(days=2)
        f.handlebar(c)
        self.assertFalse(c.calls)
        for start, end in [('20261221', ''), ('', '20261221'), ('20261223', '20261221'),
                           ('20260230', '20261221'), ('2026121', '20261221')]:
            f.CONFIG['backtest'].update(start_date=start, end_date=end)
            with self.assertRaises(ValueError):
                f.init(c)
        f.CONFIG['backtest'].update(start_date='', end_date='')
        c.do_back_test = True
        self.ns.update(accountType='STOCK', account='123')
        with self.assertRaises(ValueError):
            f.init(c)
        self.ns.update(accountType='FUTURE')
        f.init(c)
        self.assertTrue(f.G.live)
        c.is_last_bar = lambda: False
        f.handlebar(c)
        self.assertFalse(c.calls)

    def test_budget_and_pyramid(self):
        f = self.f
        f.CONFIG['slip_ticks'] = 0
        for d in (1, -1):
            price = 1000
            p = self.position(d, price=price)
            b = self.b.budget(self.s)
            self.assertEqual(f.size(self.s, d, price, 4, b), (3, 'OK'))
            self.assertEqual(f.size(self.s, d, price, 11, b)[0], 1)
            self.assertEqual(f.size(self.s, d, price, 20, b)[0], 0)
            px = price+10*d
            p.stop = px-8*d
            self.assertEqual(f.size(self.s, d, px, 4, b, p), (0, '回撤预算'))
            p.stop = price+5*d
            self.assertEqual(f.size(self.s, d, px, 4, b, p)[0], 2)
            p.increase(1, 2, px, 4)
            self.assertEqual(f.size(self.s, d, px+3*d, 4, b, p)[0], 0)
            p.stop = px
            self.assertEqual(f.size(self.s, d, px+3*d, 4, b, p)[0], 1)
            p.increase(2, 1, px+3*d, 4)
            self.assertEqual(f.size(self.s, d, px+6*d, 4, b, p)[0], 0)
            p = self.position(d, price=price)
            p.stop = price-d
            self.assertEqual(f.size(self.s, d, price+3*d, 4, b, p)[1], '未保本')
            self.assertEqual(f.size(self.s._replace(long=.6, short=.6), d, price, 4, b)[1], '保证金')
            self.assertEqual(f.size(self.s, d, price, 4, b._replace(chain=990))[0], 0)

    def test_partial_and_reserve(self):
        b, s = self.b, self.s
        r = b.request(s, 1, 6, 100, 'B', 0, 4, T)
        self.assertEqual(b.budget(s).margin, 960)
        b.fill(r, 1, 100, 1, T)
        b.fill(r, 2, 100, 2, T)
        del b.pending[r.ref]
        p = b.positions[CODE]
        self.assertEqual(p.batches, [3])
        p.stop = 108
        r = b.request(s, 1, 2, 110, 'P', 1, 4, T)
        b.fill(r, 1, 110, 1, T)
        del b.pending[r.ref]
        self.assertEqual(p.batches, [3, 1])
        self.assertEqual(self.f.size(s, 1, 115, 4, b.budget(s), p)[1], '递减取整')

    def test_exit_once_and_cooldown(self):
        b, f = self.b, self.f
        for d in (1, -1):
            p = b.positions[CODE] = self.position(d, (3, 2, 1))
            h = f.Trend(T, 100, 100, 4, -d, d, 20, 0, {}, {}, {})
            bars = [f.Bar(T, 100, 101, 99, 100, 1, 1)]*5 + [f.Bar(T, 100, 102, 98, 100-2*d, 1, 1)]
            p.review(h, bars)
            self.assertEqual((p.reason, p.target), ('RED', 5))
            quotes = {CODE: f.Quote(100, 100, 100)}
            f._manage(T, quotes)
            r, = b.pending.values()
            b.fill(r, 1, 100, 0, T)
            del b.pending[r.ref]
            p.review(h, bars)
            self.assertTrue(p.reduced and p.frozen)
            self.assertIsNone(p.target)
            p.review(h._replace(time=T+60*M, close=100-d), bars)
            self.assertEqual((p.reason, p.target), ('TF', 0))
            f._manage(T+60*M, quotes)
            r, = b.pending.values()
            self.assertEqual(r.qty, 5)
            b.fill(r, 5, 100, 0, T+61*M)
            del b.pending[r.ref]
            self.assertEqual(b.cooldown['c.DF'], T+61*M)
            p = self.position(d)
            p.review(h, bars)
            self.assertIsNone(p.target)
            p.review(h._replace(s10=-d, close=100-d), bars)
            self.assertEqual(p.reason, 'REV')

    def test_trail_hard_exit_during_add_and_limit(self):
        f, b = self.f, self.b
        p = b.positions[CODE] = self.position()
        p.trail(120, 4)
        p.trail(119, 10)
        self.assertEqual(p.stop, 112)
        b.request(self.s, 1, 2, 120, 'B', 1, 4, T)
        p.trail(112, 4)
        f._manage(T, {CODE: f.Quote(112, 111, 113)})
        r, = b.pending.values()
        self.assertEqual((r.qty, r.reason), (3, 'TS'))
        f.G.broker.sync(T+M, {CODE: f.Bar(T+M, 50, 50, 50, 50, 100, 1)})
        self.assertEqual(p.qty, 3)
        self.assertEqual(p.target, 0)
        f._manage(T+M, {CODE: f.Quote(80, 80, 80)})
        f.G.broker.sync(T+2*M, {CODE: f.Bar(T+2*M, 80, 82, 78, 80, 100, 1)})
        self.assertFalse(b.positions)
        self.assertEqual(b.cash, 100000-21*30-6)

    def test_daily_loss_and_drawdown(self):
        b = self.b
        b.equity = 98500
        b.update_risk()
        self.assertEqual(b.factor, 0)
        b.equity = 99999
        b.update_risk()
        self.assertEqual(b.factor, 0)
        b.base = b.equity = 95000
        b.paused = False
        b.update_risk()
        self.assertEqual(b.factor, .5)
        b.equity = 91999
        b.update_risk()
        b.equity, b.paused = 100000, False
        b.update_risk()
        self.assertEqual(b.factor, 0)

    def test_hour_mirror_and_dedup(self):
        f = self.f
        for d in (1, -1):
            def bar(i, price):
                return f.Bar(T+i*M, price, price+1, price-1, price, 100, i+2)
            h = f.trend([bar(i, 100+d*i) for i in range(60)])
            self.assertEqual(h.scores[d], 75)
            self.assertEqual(h.kinds, {d: 'B'})
            self.assertAlmostEqual(h.adx, 100)
            flat = f.trend([bar(i, 100) for i in range(60)])
            self.assertFalse(flat.kinds)
            x = f.Series('2300')
            for i in range(15):
                x.append(bar(i+1, 100))
            for i in range(20):
                x.append(bar(i+31, 100))
            x.hour, x.valid = h, True
            x.append(bar(51, 100+2*d))
            self.assertEqual(x.signal(CODE).direction, d)
            self.assertIsNone(x.signal(CODE))
            x.append(bar(52, 100+4*d))
            self.assertIsNone(x.signal(CODE))
            x.hour = h._replace(kinds={d: 'P'}, turns={d: T})
            self.assertEqual(x.signal(CODE).kind, 'P')
            self.assertIsNone(x.signal(CODE))

    def test_calendar_and_roll(self):
        f, c = self.f, self.c
        night = datetime(2026, 12, 18, 22)
        f._select(c, night)
        self.assertEqual(f.G.main, {'c.DF': CODE})
        self.assertEqual(c.calls[-1][1]['end_time'], '20261218150000')
        self.b.paused = True
        f._select(c, night+150*M)
        f._select(c, T)
        self.assertTrue(self.b.paused)
        self.assertEqual(f._slot(night+150*M, '0230'), (210, 120, False))
        self.assertEqual(f._slot(T+255*M, '2300'), (180, 45, False))
        self.assertTrue(f._slot(T+256*M, '2300')[2])
        self.assertIsNone(f._slot(T+20*M, '2300'))
        c.prev, c.main = '20261221', 'c2707.DF'
        self.b.positions[CODE] = self.position()
        f._select(c, T+12*60*M)
        self.assertEqual(f.G.main['c.DF'], c.main)
        self.assertNotIn(c.main, f.G.series)
        self.assertIn(CODE, self.b.positions)
        self.assertFalse(self.b.paused)

    def test_qmt_replay(self):
        f, c = self.f, self.c
        for day in pd.bdate_range(end=T.date(), periods=21):
            for j in range(60):
                for k in (9, 21, 22):
                    t = day.to_pydatetime().replace(hour=k)+M*(j+1)
                    if t <= T:
                        c.minutes.append((t,))
        for i, (t,) in enumerate(sorted(c.minutes)):
            px = 1940+i//60
            c.minutes[i] = (t, px, px+1, px-1, px, 100, i+100)
        c.minutes[-1] = (T, 2000, 2004, 2000, 2004, 100, 9999)
        f.handlebar(c)
        r, = self.b.pending.values()
        self.assertFalse(self.b.positions)
        self.assertEqual(r.time, T)
        c.stamp = T+M
        c.minutes.append((T+M, 2004, 2006, 2003, 2005, 100, 9999))
        f.handlebar(c)
        self.assertEqual(self.b.positions[CODE].avg, 2005)
        f.handlebar(c)
        self.assertEqual(self.b.positions[CODE].batches, [1])


    def live(self):
        f = self.f
        self.data = dict(account=[SimpleNamespace(m_dBalance=100000, m_dCurrMargin=0,
                                                  m_dAvailable=90000, m_dPreBalance=100000)],
                         position=[], deal=[], order=[])
        self.sent, self.canceled = [], []
        self.ns.update(get_trade_detail_data=lambda acct, kind, table: self.data[table],
                       passorder=lambda *a: self.sent.append(a), cancel=lambda *a: self.canceled.append(a))
        f.CONFIG['live_peak'] = 100000
        f.G.live = True
        f.G.broker = f.Live(self.b, self.c, 'test')
        f.G.broker.clock = lambda: T
        f.G.broker.quote_time[CODE] = T
        return f.G.broker

    def test_expired_before_submission(self):
        live = self.live()
        live.clock = lambda: T+M
        live.submit(self.b.request(self.s, 1, 1, 100, 'B', 0, 4, T))
        self.assertFalse(self.sent)
        self.assertFalse(self.b.pending)
        self.assertEqual(self.b.stats['报单前报价过期'], 1)

    def test_live_metadata(self):
        self.live()
        f, c = self.f, self.c
        today = '20261218'
        f.CONFIG['live_terms'][today, CODE] = (.16, .17, 6, '20270301', 10)
        details = dict(IsTrading=True, InstrumentStatus=0, ProductType=1, VolumeMultiple=10,
                       DownStopPrice=1800, UpStopPrice=2200, PriceTick=1, LongMarginRatio=.18,
                       ShortMarginRatio=.14, ExpireDate=20270515, MaxLimitOrderVolume=5)
        c.get_instrument_detail = lambda code, complete: details
        f._select(c, T)
        s = f.G.specs[CODE]
        self.assertEqual((s.long, s.short, s.mult, s.tick, s.maximum), (.18, .17, 10, 1, 5))
        self.assertEqual(s.deadline, datetime(2027, 3, 1))
        c.get_full_tick = lambda codes: {CODE: dict(timetag=T, lastPrice=2000,
                                                   askPrice=[2001], bidPrice=[2000])}
        self.assertEqual(f._quotes(c, T, {})[CODE].ask, 2001)
        self.assertFalse(f._quotes(c, T+M, {}))

    def test_live_partial_cancel_hard_exit(self):
        f, b = self.f, self.b
        live = self.live()
        live.sync(T, {})
        self.assertTrue(live.trusted())
        r = b.request(self.s, -1, 3, 100, 'B', 0, 4, T)
        live.submit(r)
        self.assertEqual(self.sent[0][:7], (3, 1101, 'test', CODE, 11, 100, 3))
        common = dict(m_strInstrumentID='c2705', m_strExchangeID='DF', m_strRemark=r.ref,
                      m_strOrderSysID='12')
        self.data['order'] = [SimpleNamespace(**common, m_nOrderStatus=55, m_nVolumeTraded=2,
                                              m_nVolumeTotalOriginal=3)]
        self.data['deal'] = [SimpleNamespace(**common, m_strTradeID='11', m_nVolume=2, m_dPrice=100,
                                             m_dCommission=4, m_nDirection=49, m_nOffsetFlag=48)]
        self.data['position'] = [SimpleNamespace(**common, m_nDirection=49, m_nVolume=2, m_nCanUseVolume=2)]
        live.sync(T, {})
        live.sync(T, {})
        p = b.positions[CODE]
        self.assertEqual(p.batches, [2])
        p.trail(111, 4)
        quotes = {CODE: f.Quote(111, 110, 111)}
        f._manage(T, quotes)
        f._manage(T, quotes)
        self.assertEqual(len(self.canceled), 1)
        self.assertEqual(self.canceled[0][:3], ('12', 'test', 'FUTURE'))
        self.assertEqual(len(self.sent), 2)
        self.assertEqual((self.sent[1][0], self.sent[1][6]), (9, 2))
        self.data['position'] = []
        self.data['order'][0].m_nOrderStatus = 53
        live.sync(T+M, {})
        self.assertFalse(live.trusted())
        self.assertEqual(p.qty, 2)
        self.assertNotIn(r.ref, b.pending)
        self.assertEqual(live.closable(p), 0)

    def test_restart_and_unknown_order(self):
        b = self.b
        live = self.live()
        self.data['position'] = [SimpleNamespace(m_strInstrumentID='c2705', m_strExchangeID='DF',
                                                 m_nDirection=48, m_nVolume=3, m_nCanUseVolume=3)]
        live.sync(T, {})
        self.assertTrue(b.halted)
        self.assertFalse(b.positions)
        self.assertFalse(live.trusted())
        self.assertFalse(self.sent)
        self.data['position'] = []
        live.sync(T+M, {})
        b.update_risk()
        self.assertEqual(b.factor, 0)
        self.assertFalse(self.sent)

    def test_missing_minute_and_rearm(self):
        f = self.f
        x = f.Series('2300')
        for j in range(1, 16):
            x.append(f.Bar(T+j*M, 100, 100, 100, 100, 10, 10))
        for j in range(31, 50):
            x.append(f.Bar(T+j*M, 100, 100, 100, 100, 10, 10))
        x.valid = True
        x.hour = f.Trend(T, 100, 99, 4, .2, .2, 30, 1, {1: 90}, {1: 'B'}, {})
        for j in range(50, 58):
            px = 51+j
            x.append(f.Bar(T+j*M, px, px, px, px, 10, 10))
            self.assertEqual(bool(x.signal(CODE)), j == 50)
        x.append(f.Bar(T+59*M, 110, 110, 110, 110, 10, 10))
        self.assertFalse(x.valid)
        self.assertIsNone(x.signal(CODE))

    def test_margin_hike_keeps_exit_active(self):
        b, f = self.b, self.f
        p = b.positions[CODE] = self.position(price=1000)
        p.spec = self.s._replace(long=.95)
        b.check_limits()
        self.assertEqual(b.factor, 0)
        self.assertIsNone(p.target)
        p.trail(990, 4)
        f._manage(T, {CODE: f.Quote(990, 989, 990)})
        r, = b.pending.values()
        self.assertEqual((r.reason, r.qty), ('SL', 3))

    def test_hard_exit_during_reduction(self):
        b, f = self.b, self.f
        p = b.positions[CODE] = self.position(layers=(6, 4, 2))
        p.target, p.reason = 10, 'RED'
        q = {CODE: f.Quote(100, 100, 100)}
        f._manage(T, q)
        r, = b.pending.values()
        b.fill(r, 1, 100, 2, T)
        p.exit('SL')
        f._manage(T, q)
        self.assertEqual(sum(x.qty-x.done for x in b.pending.values()), p.qty)
        self.assertEqual([x.qty for x in b.pending.values()], [2, 10])

    def test_no_orders_on_zero_fill(self):
        b, f = self.b, self.f
        b.request(self.s, 1, 3, 100, 'B', 0, 4, T)
        f.G.broker.sync(T+M, {CODE: f.Bar(T+M, 110, 112, 109, 110, 100, 1)})
        self.assertFalse(b.pending)
        self.assertFalse(b.positions)
        self.assertEqual(b.cash, 100000)

    def test_pullback_expires(self):
        f = self.f
        # 先缓升，再局部回落，快斜率转正时慢线仍然向上。
        prices = list(range(100, 160)) + [158, 157, 156, 155, 154, 159, 162, 165, 166, 167, 168]
        for d in (1, -1):
            rows = []
            events = []
            for i, px in enumerate(prices):
                price = 200 + d*(px-100)
                rows.append(f.Bar(T+i*M, price, price+1, price-1, price, 100, i+1))
                h = f.trend(rows)
                if h and h.kinds.get(d) == 'P':
                    events.append(h.turns[d])
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0], events[1])
            self.assertEqual(h.kinds.get(d), 'B')


if __name__ == '__main__':
    unittest.main()
