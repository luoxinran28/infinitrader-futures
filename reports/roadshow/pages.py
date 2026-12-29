"""基金路演版式。仅使用 data.Report 提供的汇总结果。"""

from __future__ import annotations

import math
from collections import Counter
from decimal import ROUND_HALF_UP, Decimal
from statistics import mean, median

from .data import PRODUCTS, Period, Report
from .layout import (
    CORAL,
    DOWN,
    GRID,
    INK,
    MUT,
    PALE,
    POS,
    RED,
    SERIES,
    STEEL,
    SUB,
    TEAL,
    UP,
    WHITE,
    L,
    Layout,
    Plot,
    R,
    W,
    axis,
    cell,
    name_cell,
    nice_step,
    tick,
    tone,
)


def num(value, places=0, signed=False):
    if value is None:
        return "-"
    v = Decimal(str(value)).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    return ("+" if signed and v > 0 else "") + format(v if v else abs(v), f",.{places}f")


def pct(v, d=2, signed=False):
    return num(v * 100, d, signed) + "%" if v is not None else "-"


def percent_tick(v):
    return tick(v) + "%"


def amount(v):
    return num(v, 0, True)


def signed(v, formatter=amount):
    return cell(formatter(v), tone(v))


def contribution(v):
    return pct(v, 3, True)


def gain(v):
    return pct(v, 2, True)


def won(values):
    return sum(x > 0 for x in values)


def success(values):
    return f"{won(values)} / {len(values)}"


def rate(values):
    return pct(won(values) / len(values)) if values else "-"


def average(values):
    return signed(mean(values), lambda x: num(x, 2, True)) if values else "-"


def chunks(items, limit):
    """平分页面，避免最后一页只留一项。"""
    size = math.ceil(len(items) / math.ceil(len(items) / limit))
    return [items[i : i + size] for i in range(0, len(items), size)]


class Roadshow(Layout):
    def __init__(self, r, font_dir=None):
        self.month_pages = chunks(r.months, 8)
        self.pairs = chunks(r.products, 2)
        self.directions = chunks(r.months, 12)
        self.multi = r.days[0].day.year != r.days[-1].day.year
        self.trades = r.trades()
        self.winners = [x for x in self.trades if x > 0]
        self.losers = [x for x in self.trades if x < 0]
        self.ratio = -mean(self.winners) / mean(self.losers) if self.winners and self.losers else None
        self.styles = dict(zip(r.products, SERIES))
        page_count = 4 + len(self.month_pages) + len(self.pairs) * len(self.directions)
        super().__init__(r, page_count, font_dir)

    def stamp(self, d):
        return d.strftime("%y.%m.%d" if self.multi else "%m.%d") if d else ""

    def month(self, m):
        return m.end.day.strftime("%y.%m") if self.multi else f"{m.end.day.month}月"

    def overview(self):
        r = self.report
        full = r.full
        self.header(r.title)
        self.kpis(
            [
                (
                    "累计收益率",
                    contribution(full.change),
                    "净损益 " + amount(full.pnl) + " 元",
                    tone(full.pnl),
                ),
                ("期末权益（元）", num(full.end.equity), "期初权益 " + num(r.capital) + " 元", INK),
                ("盘中最大回撤", pct(r.max_dd), "日终最大回撤 " + pct(full.max_dd), INK),
                ("年化收益率", pct(r.annual), "夏普比率 " + num(r.sharpe, 2), INK),
                ("已平交易胜率", rate(self.trades), "平均盈亏比 " + num(self.ratio, 2), INK),
            ],
            [L, 264, 483, 691, 882],
            28.6,
        )
        self.line(L, 185, R, 185, GRID, 0.85)
        self.section(L, 211, "累计净损益", "万元")
        values = [(row.equity - r.capital) / 1e4 for row in r.days]
        chart = Plot(self, (89, 242, 1018, 409), axis(values, (-4, 94, [0, 20, 40, 60, 80])))
        split = 0 < r.split < len(r.days)
        if split:
            x = chart.x(r.split - 0.5)
            self.rect(x, chart.t, chart.r - x, chart.b - chart.t, "#F0F5F6")
        chart.grid()
        chart.series(values, TEAL, 2.6, area="#DBF0ED")
        if split:
            self.line(
                x,
                chart.t,
                x,
                chart.y(0) if min(values) > chart.lo * 0.35 else chart.b,
                STEEL,
                0.95,
                (3, 3),
            )
        self.line(chart.l, chart.y(0), chart.r, chart.y(0), STEEL, 0.8)
        chart.times(429)
        peak = values.index(max(values))
        if peak != len(values) - 1 and values[peak] > 0:
            px, py = chart.x(peak), chart.y(values[peak])
            self.dot(px, py, TEAL, 4.2)
            caption = self.stamp(r.days[peak].day) + "  高点  " + num(values[peak], 2, True)
            sign = -1 if px > 300 else 1
            label_y = min(py - 26, chart.t - 8)
            self.line(px + 4 * sign, py - 4, px + 15 * sign, label_y + 2, TEAL, 1)
            self.text(
                px + 20 * sign, label_y, caption, 12.8, "cb", TEAL, "right" if sign < 0 else "left"
            )
        end_y = chart.y(values[-1])
        # 期末波动较大时，文字移到曲线外侧，保留每个交易日的原值。
        tail = [chart.y(v) for i, v in enumerate(values) if chart.x(i) > chart.r - 105]
        caption = "期末  " + num(values[-1], 2, True)
        if not tail or max(tail) - min(tail) > chart.b - chart.t - 55:
            self.right(R, 211, caption, 13, "cb", TEAL)
        else:
            above = max(tail) > chart.b - 36
            cy = min(tail) - 28 if above else max(tail) + 28
            if cy < chart.t + 8:
                self.right(R, 211, caption, 13, "cb", TEAL)
            else:
                direction = -1 if above else 1
                self.line(chart.r, end_y + 5 * direction, chart.r, cy - 12 * direction, TEAL, 1)
                self.right(chart.r - 1, cy, caption, 13, "cb", TEAL)
        if split and chart.r - x > 150 and min(values[r.split :]) > (chart.hi - chart.lo) * 0.20:
            self.text(x + 9, chart.y(0) - 15, self.stamp(r.days[r.split].day) + " 起", 11.4, "cn", SUB)
        self.section(L, 466, "分段表现" if split else "区间表现")
        if split:
            self.right(R, 466, "各段回撤从该段期初权益起算", 11.8, "cn", SUB)
        rows = []
        for part in r.segments:
            trades = r.trades(period=part)
            label = self.stamp(part.days[0].day) + " 至 " + self.stamp(part.end.day)
            rows.append(
                [
                    name_cell("全期" if part.days == r.days else label),
                    len(part.days),
                    signed(part.pnl),
                    signed(part.change, gain),
                    pct(part.max_dd),
                    success(trades),
                    rate(trades),
                ]
            )
        self.table(
            487,
            [
                "交易区间",
                "交易日",
                "净损益（元）",
                "区间收益率",
                "日终最大回撤",
                "盈利 / 已平（轮）",
                "胜率",
            ],
            rows,
            [L + 12, 277, 441, 582, 731, 906, R - 12],
            32,
            29,
            totals=(len(rows) - 1,),
            size=14.2,
            headsize=12.4,
        )
        message = "胜率仅统计已平交易。"
        if r.unfinished:
            message = f"期末有 {r.unfinished} 轮交易未平，权益按最后可见价格计算。" + message
        if r.pending:
            message = "期末存在待处理订单。" + message
        self.note(message, 642, "历史回测结果不代表未来表现。")

    def funds(self):
        r = self.report
        days = r.days
        self.header("资金曲线与回撤")
        self.section(L, 101, "日终权益", "万元")
        self.right(846, 101, "累计收益率", 12.5, "cn", SUB)
        eq = [d.equity / 1e4 for d in days]
        base = r.capital / 1e4
        high = eq.index(max(eq))
        # 同一条曲线的双刻度，左轴为权益，右轴为相对期初收益率。
        lo, hi, ticks = axis([v / base * 100 - 100 for v in eq], (-7 / 3, 92 / 3, [0, 10, 20, 30]))
        b = Plot(
            self,
            (92, 129, 800, 247),
            (
                base * (1 + lo / 100),
                base * (1 + hi / 100),
                [round(base * (1 + z / 100), 8) for z in ticks],
            ),
        )
        b.grid(fmt2=lambda v: percent_tick(round(100 * v / base - 100, 5)))
        b.series(eq, TEAL, 2.15, area=PALE, base=base)
        self.line(b.l, b.y(base), b.r, b.y(base), STEEL, 0.75)
        b.times(260)
        self.dot(b.x(high), b.y(eq[high]), TEAL, 3.8)
        self.line(870, 100, 870, 261, GRID, 0.9)
        self.keynum(
            893, 110, "日终权益峰值（元）", num(days[high].equity), INK, self.stamp(days[high].day)
        )
        self.keynum(893, 195, "期末权益（元）", num(days[-1].equity), INK, self.stamp(days[-1].day))
        self.line(L, 280, R, 280, GRID, 0.75)
        self.section(L, 306, "单日净损益", "万元")
        self.legend([("盈利", UP, "box"), ("亏损", DOWN, "box")], 846, 306)
        pnl = [d.pnl / 1e4 for d in days]
        b = Plot(self, (92, 325, 800, 450), axis(pnl, (-6.45, 18.25, [-5, 0, 5, 10, 15])))
        b.grid()
        w = min(14, round((b.r - b.l) / len(days) * 0.74, 1))
        for i, v in enumerate(pnl):
            if v:
                self.rect(b.x(i) - w / 2, b.y(max(0, v)), w, abs(b.y(v) - b.y(0)), UP if v > 0 else DOWN)
        b.times(465)
        self.line(870, 305, 870, 466, GRID, 0.9)
        for y, val, label, ink in [
            (315, max(pnl), "单日最大盈利（元）", POS),
            (400, min(pnl), "单日最大亏损（元）", RED),
        ]:
            valid = val > 0 if ink == POS else val < 0
            self.keynum(
                893,
                y,
                label,
                amount(val * 1e4) if valid else "-",
                ink,
                self.stamp(days[pnl.index(val)].day) if valid else "",
            )
        self.line(L, 485, R, 485, GRID, 0.75)
        self.section(L, 511, "日终回撤")
        suffix = "（" + self.stamp(r.loss_date) + "）" if r.loss_date else ""
        self.right(
            846,
            511,
            "期末回撤 "
            + pct(days[-1].drawdown)
            + "　　 盘中最大回吐 "
            + num(r.max_loss)
            + " 元"
            + suffix,
            12.5,
            "cn",
            SUB,
        )
        dd = [d.drawdown * 100 for d in days]
        trough = dd.index(min(dd))
        step = nice_step(-min(dd) / 2.5)
        b = Plot(
            self, (92, 540, 800, 622), (-max(-min(dd) * 1.07, 2.5 * step), 0, [0, -step, -2 * step])
        )
        b.grid(percent_tick)
        b.series(dd, RED, 1.95, area=CORAL)
        self.line(b.l, b.y(0), b.r, b.y(0), STEEL, 0.7)
        b.times(644)
        self.dot(b.x(trough), b.y(dd[trough]), RED, 3.8)
        self.line(870, 510, 870, 648, GRID, 0.9)
        self.keynum(
            893,
            516,
            "日终最大回撤",
            pct(-dd[trough] / 100),
            RED,
            self.stamp(days[trough].day) if min(dd) else "",
        )
        self.keynum(893, 592, "盘中最大回撤", pct(r.max_dd), RED, self.stamp(r.dd_date))

    def monthly(self, months):
        products = self.report.products
        self.header("月度损益")
        self.section(L, 102, "月度收益率")
        wins = sum(m.pnl > 0 for m in months)
        losses = sum(m.pnl < 0 for m in months)
        legend = [(f"盈利 {wins} 个月", UP, "box"), (f"亏损 {losses} 个月", DOWN, "box")]
        flat = len(months) - wins - losses
        if flat:
            legend.append((f"持平 {flat} 个月", STEEL, "box"))
        self.legend(legend, R, 102)
        data = [m.change * 100 for m in months]
        lo, hi, ticks = axis(data, (-5.8, 11.35, [-4, 0, 4, 8]), padding=0.8)
        # 柱顶数值和月份标签各留空隙，不让极值贴到上下边界。
        pad = (hi - lo) * 0.12
        b = Plot(
            self, (91, 129, 1026, 304), (min(lo, min(data) - pad), max(hi, max(data) + pad * 0.8), ticks)
        )
        b.grid(percent_tick)
        step = (b.r - b.l) / len(months)
        for i, m in enumerate(months):
            x = b.l + step * (i + 0.5)
            v = data[i]
            if v:
                self.rect(x - 32, min(b.y(v), b.y(0)), 64, abs(b.y(v) - b.y(0)), UP if v > 0 else DOWN)
            y = b.y(v) - (13 if v >= 0 else -13)
            self.rect(x - 29, y - 7.5, 58, 15, WHITE)
            self.mid(x, y, gain(m.change), 14, "b", tone(v), limit=step - 5)
            self.mid(x, 319, self.month(m), 12.6, "cn", SUB)
        self.section(L, 361, "月度权益与品种损益", "元")
        total = Period([d for m in months for d in m.days], months[0].previous)
        rows = []
        for m in [*months, total]:
            title = "全期" if len(self.month_pages) == 1 else "本页合计"
            rows.append(
                [
                    name_cell(title if m is total else self.month(m)),
                    len(m.days),
                    num(m.base),
                    num(m.end.equity),
                    *(signed(m.net(p)) for p in products),
                    signed(m.pnl),
                    signed(m.change, gain),
                ]
            )
        headers = [
            "月份",
            "交易日",
            "期初权益",
            "期末权益",
            *(PRODUCTS[p] for p in products),
            "组合净损益",
            "收益率",
        ]
        cols = (
            [L + 12, 203, 352, 497, 626, 760, 899, R - 12]
            if len(products) == 2
            else [
                L + 12,
                182,
                298,
                414,
                *[414 + 398 * (i + 1) / len(products) for i in range(len(products))],
                926,
                R - 12,
            ]
        )
        self.table(
            382,
            headers,
            rows,
            cols,
            min(39, 216.4 / len(rows)),
            27,
            totals=(len(rows) - 1,),
            size=13.8,
            headsize=12.3,
        )
        first, last = self.report.days[0].day, self.report.days[-1].day
        where = (
            f"{first.month} 月和 {last.month} 月"
            if first.year == last.year and first.month != last.month
            else "首尾月份"
        )
        self.note(where + "仅统计回测区间内的交易日。", 648, "月度收益率按各月期初权益计算。")

    def comparative_graph(self, box, curves, scale, market=False):
        b = Plot(self, box, scale)
        b.grid(percent_tick if market else tick)
        # 曲线相交或期末值过近时，使右侧标签按高低顺序错开。
        ranked = sorted((b.y(v[-1]), p) for p, v in curves.items() if v[-1] is not None)
        gap = min(34, (b.b - b.t - 8) / max(1, len(ranked) - 1))
        prior = b.t - gap
        labels = {}
        for i, (ey, p) in enumerate(ranked):
            desired = ey
            if len(ranked) == 2 and not market and ranked[1][0] - ranked[0][0] < gap:
                desired = max(b.t + 24, ranked[0][0] - gap / 2) + gap * i
            cy = min(b.b - (len(ranked) - i - 1) * gap, max(prior + gap, desired))
            prior = cy
            labels[p] = (ey, cy)
        for p, vs in curves.items():
            c, dash = self.styles[p]
            b.series(vs, c, 2.1 if market else 2.2, dash)
            if p not in labels:
                continue
            ey, cy = labels[p]
            self.path([(b.r + 5, ey), (b.r + 15, cy), (b.r + 23, cy)], c, 1.1)
            self.text(b.r + 30, cy, PRODUCTS[p], 12.6, "cn", SUB)
            self.right(R - 2, cy, num(vs[-1], 2, True) + ("%" if market else ""), 15.2, "b", c, limit=85)
        b.times(b.b + 16 if market else b.b + 15)

    def products(self):
        r = self.report
        self.header("品种贡献与市场表现")
        self.section(L, 102, "累计净损益贡献", "万元")
        self.legend(
            [
                (PRODUCTS[p], c, (6, 3) if i == 0 else dash)
                for i, (p, (c, dash)) in enumerate(self.styles.items())
            ],
            R,
            102,
        )
        extra = max(0, len(r.products) - 2) * 15
        curves = {p: [d.net(p) / 1e4 for d in r.days] for p in r.products}
        values = [x for vs in curves.values() for x in vs]
        self.comparative_graph(
            (91, 127, 853, 267 - extra), curves, axis(values, (-2, 48, [0, 10, 20, 30, 40]))
        )
        markets = {p: r.market_curve(p) for p in r.products}
        values = [x for vs in markets.values() for x in vs]
        self.section(L, 321 - extra, "品种行情累计涨跌幅", "无杠杆")
        if any(x is not None for x in values):
            self.comparative_graph(
                (91, 346 - extra, 853, 463 - extra),
                markets,
                axis(values, (-22, 12, [-20, -10, 0, 10])),
                True,
            )
        else:
            self.mid(538, 400 - extra, "缺少同期行情数据", 13, "cn", SUB)
        rows = []
        for p in [*r.products, ""]:
            trades = r.trades(p)
            v = r.days[-1].net(p)
            rows.append(
                [
                    name_cell(PRODUCTS.get(p, "组合")),
                    signed(v),
                    pct(v / r.full.pnl) if r.full.pnl else "-",
                    signed(v / r.capital, contribution),
                    signed(sum(trades)),
                    signed(v - sum(trades)),
                    success(trades),
                    rate(trades),
                ]
            )

        def swatch(i, cy):
            if i < len(r.products):
                self.rect(L + 9, cy - 5, 4, 10, self.styles[r.products[i]][0])

        self.table(
            506 - extra,
            [
                "品种",
                "净贡献（元）",
                "占净损益",
                "占期初本金",
                "已平净额（元）",
                "未平净额（元）",
                "盈利 / 已平（轮）",
                "胜率",
            ],
            rows,
            [L + 20, 283, 395, 514, 653, 788, 922, R - 12],
            min(30, (90 + extra) / len(rows)),
            28,
            totals=(len(rows) - 1,),
            size=13.7,
            headsize=12,
            custom=swatch,
        )
        note = "行情按各品种合约的日涨跌幅复合计算，未扣交易成本。"
        if None in values:
            note = "行情仅累计有数据的交易日，缺口不连线，未扣交易成本。"
        self.note("净贡献已扣手续费，含期末未平交易损益。", 648, note)

    def directions_page(self, products, months):
        r = self.report
        long_color, short_color = "#21577C", "#79A8BE"
        self.header("多空收益贡献")
        self.section(L, 102, "月末累计贡献", "占组合期初本金")
        self.legend([("多头", long_color, "box"), ("空头", short_color, "box")], R, 102)
        if len(products) > 1:
            self.line(W / 2, 136, W / 2, 352, GRID, 0.85)
        values = [m.end.net(p, s) / r.capital * 100 for p in products for m in months for s in "多空"]
        scale = axis(values, (-2.8, 16.25, [0, 4, 8, 12, 16]))
        for i, p in enumerate(products):
            l, edge = (L, R) if len(products) == 1 else [(L, 514), (565, R)][i]
            self.text(l, 141, PRODUCTS[p], 15, "cb")
            self.right(
                edge, 142, "累计 " + contribution(months[-1].end.net(p) / r.capital), 12.6, "cn", SUB
            )
            b = Plot(self, (l + 39, 171, edge, 327), scale)
            b.grid(percent_tick, size=11.2)
            step = (b.r - b.l) / len(months)
            w = min(17.6, step * 0.35)
            for j, m in enumerate(months):
                x = b.l + step * (j + 0.5)
                for side, off, color in [("多", -1, long_color), ("空", 1, short_color)]:
                    v = m.end.net(p, side) / r.capital * 100
                    if v:
                        self.rect(
                            x + off * (w / 2 + 1.3) - w / 2,
                            min(b.y(v), b.y(0)),
                            w,
                            abs(b.y(v) - b.y(0)),
                            color,
                        )
                self.mid(x, 343, self.month(m), 11.7, "cn", SUB, limit=step - 1)
        self.section(L, 386, "多空损益" if len(self.directions) == 1 else "全期多空损益", "元")
        sections = [(p, s) for p in [*products, ""] for s in "多空"]
        rows = []
        for p, s in sections:
            trades = r.trades(p, s)
            v = r.days[-1].net(p, s)
            rows.append(
                [
                    name_cell(PRODUCTS.get(p, "全组合" if len(r.products) > 2 else "组合")),
                    name_cell(s + "头"),
                    None,
                    signed(v),
                    signed(v / r.capital, contribution),
                    success(trades),
                    rate(trades),
                    average(trades),
                ]
            )
        amounts = [r.days[-1].net(p, s) for p, s in sections]
        maximum = max([0, *amounts])
        minimum = min([0, *amounts])
        # 使用相同的零线。净贡献为负时留足左侧空间。
        zero = 252
        if 0 < maximum and minimum >= -maximum * 0.1:
            unit = 10 ** math.floor(math.log10(maximum) - 1)
            upper = math.ceil(maximum / unit) * unit
            multiplier = 113 / upper
        else:
            multiplier = 142 / max(1, maximum - minimum)
            zero = 223 - minimum * multiplier

        def bars(i, y):
            dx = amounts[i] * multiplier
            self.line(zero, y - 8, zero, y + 8, STEEL, 0.85)
            if dx:
                self.rect(min(zero, zero + dx), y - 4, abs(dx), 8, UP if dx > 0 else DOWN)

        self.table(
            407,
            [
                "品种",
                "方向",
                "",
                "净贡献",
                "占期初本金",
                "盈利 / 已平（轮）",
                "胜率",
                "已平每轮平均净额",
            ],
            rows,
            [L + 13, 168, 247, 456, 590, 752, 859, R - 12],
            31.3,
            28,
            totals=(len(rows) - 2, len(rows) - 1),
            left=(0, 1),
            size=13.9,
            headsize=12.3,
            custom=bars,
            lines=(2, 4),
        )
        end = r.days[-1].day
        self.note(
            "净贡献含未平交易损益，平均净额仅计已平交易。",
            648,
            f"{end.month} 月数据截至 {end.month} 月 {end.day} 日。",
        )

    def distribution(self):
        r = self.report
        self.header("已平交易盈亏分布")
        wins, losses = self.winners, self.losers
        self.kpis(
            [
                ("已平交易（轮）", str(len(self.trades)), "", INK),
                ("胜率", rate(self.trades), "", INK),
                ("平均盈亏比", num(self.ratio, 2), "", INK),
                ("总盈亏比", num(-sum(wins) / sum(losses) if losses else None, 2), "", INK),
                ("组合全期手续费（元）", num(r.fees), "", INK),
            ],
            [L, 249, 443, 645, 872],
            26,
        )
        self.line(L, 169, R, 169, GRID, 0.85)
        self.section(L, 196, "单轮净损益", "万元")
        flat = len(self.trades) - len(wins) - len(losses)
        legend = [(f"亏损 {len(losses)} 轮", DOWN, "box"), (f"盈利 {len(wins)} 轮", UP, "box")]
        if flat:
            legend.append((f"持平 {flat} 轮", STEEL, "box"))
        self.legend(legend, R, 196)
        vals = [*wins, *losses]
        if vals:
            stride = nice_step((max([0, *vals]) - min([0, *vals])) / 14)
            bins = Counter(math.floor(round(v / stride, 10)) for v in vals)
            low, high = min(0, min(bins)), max(0, max(bins) + 1)
            peak = max(bins.values())
            spacing = nice_step(peak / 5)
            scale = (
                (0, 24.3, [0, 5, 10, 15, 20])
                if 17 <= peak <= 22
                else (
                    0,
                    peak * 1.18,
                    [i * spacing for i in range(int(peak / spacing) + 1)]
                    if peak > 4
                    else list(range(peak + 1)),
                )
            )
            b = Plot(self, (83, 223, 1018, 381), scale)
            b.grid()
            self.right(b.l - 10, b.t - 2, "轮", 11.6, "cn", SUB)
            unit = (b.r - b.l) / (high - low)
            for k in range(low, high + 1):
                x = b.l + (k - low) * unit
                self.mid(
                    x,
                    400,
                    tick(k * stride / 1e4),
                    12.25,
                    "m" if k == 0 else "r",
                    INK if k == 0 else MUT,
                    limit=unit - 3,
                )
                self.line(x, b.b, x, b.b + 5, STEEL, 0.7)
                if k == 0:
                    self.line(x, b.t, x, b.b, STEEL, 1, (3, 3))
                if k == high:
                    break
                count = bins[k]
                y = b.y(count)
                if count:
                    self.rect(x + 4.3, y, unit - 8.6, b.b - y, DOWN if k < 0 else UP)
                self.rect(x + unit / 2 - 10.5, y - 19, 21, 14, WHITE)
                self.mid(
                    x + unit / 2,
                    y - 12,
                    str(count),
                    13.2,
                    "b" if count else "r",
                    RED if k < 0 and count else POS if count else MUT,
                )
        else:
            self.mid(W / 2, 300, "暂无非零已平损益", 14, "cn", SUB)
        self.section(L, 442, "已平交易统计", "元")
        rows = []
        for title, values in [("盈利交易", wins), ("亏损交易", losses), ("全部已平", self.trades)]:
            rows.append(
                [
                    name_cell(title),
                    len(values),
                    pct(len(values) / len(self.trades)) if self.trades else "-",
                    signed(sum(values)),
                    average(values),
                    *(signed(fn(values)) if values else "-" for fn in (median, min, max)),
                ]
            )
        self.table(
            463,
            ["分类", "轮次", "占比", "净损益合计", "每轮平均", "中位数", "最小值", "最大值"],
            rows,
            [L + 12, 231, 338, 480, 632, 765, 895, R - 12],
            34,
            29,
            totals=(2,),
            size=14.2,
            headsize=12.3,
        )
        paid = sum(self.trades)
        for title, v, x in [
            ("已平净损益", paid, L),
            ("未平交易贡献", r.full.pnl - paid, 447),
            ("组合净损益", r.full.pnl, 844),
        ]:
            right = self.text(x, 633, title, 13.3, "cn", SUB)
            right = self.text(
                right + 14, 633, amount(v), 17.6, "b", tone(v), limit=min(166, R - right - 34)
            )
            self.text(right + 7, 633, "元", 12, "cn", SUB)
        self.mid(340, 633, "+", 18, "m", SUB)
        self.mid(739, 633, "=", 18, "m", SUB)


def render(report: Report, font_dir=None) -> bytes:
    doc = Roadshow(report, font_dir)
    doc.overview()
    doc.pdf.showPage()
    doc.funds()
    doc.pdf.showPage()
    for months in doc.month_pages:
        doc.monthly(months)
        doc.pdf.showPage()
    doc.products()
    doc.pdf.showPage()
    for pair in doc.pairs:
        for months in doc.directions:
            doc.directions_page(pair, months)
            doc.pdf.showPage()
    doc.distribution()
    doc.pdf.showPage()
    return doc.finish()
