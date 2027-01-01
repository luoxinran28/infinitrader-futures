"""PythonLAB 回测入口和离线交互报告。在 pyStrategy 运行 python reports_v2.py。"""

import json
import os
from collections import Counter
from datetime import date, datetime
from getpass import GetPassWarning, getpass
from importlib import import_module
from pathlib import Path
from statistics import mean, stdev
from warnings import catch_warnings, simplefilter

from configs_v2 import (
    CONFIG,
    END,
    OUT_OF_SAMPLE,
    PRODUCT_NAMES,
    PRODUCTS,
    REASONS,
    REPLAY_FROM,
    START,
    VERSION,
    side,
)
from fetch_data_v2 import DownloadAccount, local_first


# 日终截取账本，回放结束后只写一份自包含报告。
class BacktestReport:
    def __init__(self):
        self.previous = {}
        self.leaders = set()
        self.bias = {}
        self.hours = []
        self.turns = []
        self.days = []
        self.fills = []
        self.groups = []
        self.activity = []
        self.stats = {}
        self.max_dd = 0
        self.max_dd_day = None
        self.max_loss = 0
        self.max_loss_day = None
        self.risk_minutes = {}
        self.last_hour = {}
        self.received = set()
        self.download_warnings = []
        self.fees = 0

    def begin_day(self, portfolio):
        self.leaders = set(portfolio.main.values())
        self.previous = {code: portfolio.markets[code].quote.last for code in self.leaders}
        # 退出候选主力后重置，重新入选时不能把换月视为方向反转。
        self.bias = {code: d for code, d in self.bias.items() if code in self.leaders}

    def record_hour(self, day, code, bar, hour):
        """同合约小时收盘价。方向只看入选主力的小时资格，不依赖分钟确认或成交。"""
        if self.last_hour.get(code) == bar.time:
            return
        self.last_hour[code] = bar.time
        stamp = bar.time.isoformat(" ", timespec="seconds")
        self.hours.append([day, stamp, code, bar.close])
        if code not in self.leaders or not hour or hour.time != bar.time:
            return
        direction = next(iter(hour.kinds), 0)
        # 每小时保留状态，按月筛选时也能看到上月延续的观望。
        state = side(direction) if direction else "观望"
        self.hours[-1].extend((state, hour.direction_score, hour.scores.get(1), hour.scores.get(-1)))
        self.record_direction(day, stamp, code, state, hour, bar.close)

    def record_direction(self, day, stamp, code, state, hour, price):
        """只在首次判断和状态变化时标点。"""
        prior = self.bias.get(code)
        if state == prior:
            return
        self.bias[code] = state
        self.turns.append(
            {
                "day": day,
                "time": stamp,
                "code": code,
                "price": price,
                "side": state,
                "prior": prior,
                "direction_score": hour.direction_score,
                "long": hour.scores.get(1),
                "short": hour.scores.get(-1),
            }
        )

    def record(self, portfolio):
        book, day = portfolio.book, portfolio.day
        self.received.update(code for code, market in portfolio.markets.items() if market.day == day)
        net = Counter({product + side(d): value for (product, d), value in book.realized.items()})
        holdings = []
        for code, pos in book.positions.items():
            floating = pos.direction * (pos.mark - pos.avg) * pos.qty * pos.spec.mult
            net[pos.spec.product + side(pos.direction)] += floating
            holdings.append(
                {
                    "code": code,
                    "side": side(pos.direction),
                    "qty": pos.qty,
                    "floating": floating,
                    "initial": pos.initial,
                    "first_protected": pos.first_protected,
                    "trailing": pos.trailing,
                    "stop": pos.stop,
                }
            )

        market_returns = {}
        for product, code in portfolio.main.items():
            market = portfolio.markets[code]
            if market.day != day or code not in self.previous:
                continue
            stamp = market.snapshot.stamp
            if 895 <= stamp.hour * 60 + stamp.minute <= 900:
                market_returns[product] = market.quote.last / self.previous[code] - 1
        self.days.append(
            {
                "day": day,
                "equity": book.equity,
                "margin": book.margin,
                "net": dict(net),
                "market": market_returns,
                "leaders": dict(portfolio.main),
                "holdings": holdings,
                "pending": list(book.pending),
            }
        )
        self.fills.extend(dict(event, day=day) for event in book.executions)
        # 平台可能继续送入 END 当日的行情，统计冻结在最后一个有效交易日。
        if book.max_dd > self.max_dd:
            self.max_dd, self.max_dd_day = book.max_dd, day
        if book.max_loss > self.max_loss:
            self.max_loss, self.max_loss_day = book.max_loss, day
        self.fees = book.fees
        self.risk_minutes = dict(book.risk_minutes)
        self.groups = [
            dict(product=p, side=d, kind=REASONS[k], layer=layer, **vars(row))
            for (p, d, k, layer), row in sorted(book.attribution.rows.items())
        ]
        self.activity = [[p, side(d), lots, n] for (p, d, lots), n in portfolio.activity.items()]
        self.stats = dict(book.stats)

    def trades(self):
        """从第一笔实成到余仓归零为一轮。迟到成交重新开仓，即使委托号相同也单列。"""
        active, trades = {}, []
        for event in self.fills:
            code = event["code"]
            if code not in active:
                active[code] = {
                    "product": event["product"],
                    "code": code,
                    "side": event["side"],
                    "kind": event["reason"],
                    "fills": [],
                    "net": 0,
                    "fees": 0,
                }
                trades.append(active[code])
            trade = active[code]
            trade["fills"].append(event)
            trade["net"] += event["net"]
            trade["fees"] += event["fee"]
            if not event["left"]:
                del active[code]
        return trades

    def data(self):
        capital = CONFIG["capital"]
        peak = previous = capital
        returns = []
        days = []
        warnings = []
        if self.download_warnings:
            warnings.append("部分行情未取得，仅按可用数据回放。主力选择、收益和风险统计可能受影响。")
            warnings.extend(self.download_warnings)
        for row in self.days:
            equity = row["equity"]
            peak = max(peak, equity)
            days.append(dict(row, pnl=equity - previous, drawdown=equity / peak - 1))
            if previous > 0:
                returns.append(equity / previous - 1)
            previous = equity
        if not days:
            raise ValueError("评估区间内没有有效交易日")
        missing = [
            p + month
            for p, item in PRODUCTS.items()
            for month in item.months
            if p + month not in self.received
        ]
        if missing:
            warnings.append(
                "评估期内以下合约未收到有效 Tick，请核对挂牌、到期和数据覆盖。" + "、".join(missing)
            )
        absent = [p for p in PRODUCTS if not any(code[:-4] == p for code in self.received)]
        if absent:
            warnings.append("缺少以下品种行情，不能作为完整组合结果。" + "、".join(absent))
        if not self.activity:
            warnings.append("无有效首仓测算，请核对行情覆盖和预热。")
        if not self.fills:
            warnings.append("没有成交，请检查数据和预算，不能据此判断策略表现。")
        if days[-1]["holdings"] or days[-1]["pending"]:
            warnings.append("期末仍有持仓或在途委托。权益按最后可见价格计算，胜率仅统计完整交易。")
        if any(abs(sum(d["net"].values()) + capital - d["equity"]) > 0.01 for d in days):
            warnings.append("品种贡献与组合权益未对平，请核查成交记录。")
        valid = len(returns) == len(days) and previous > 0
        annual = (previous / capital) ** (252 / len(days)) - 1 if valid else None
        sigma = stdev(returns) if valid and len(returns) > 1 else 0
        return {
            "version": VERSION,
            "capital": capital,
            "days": days,
            "trades": self.trades(),
            "hours": self.hours,
            "turns": self.turns,
            "products": {p: PRODUCT_NAMES.get(p, p) for p in PRODUCTS},
            "absent": absent,
            "start": START,
            "end": END,
            "split": OUT_OF_SAMPLE.replace("-", ""),
            "fees": self.fees,
            "maxDD": self.max_dd,
            "maxDDDay": self.max_dd_day,
            "maxLoss": self.max_loss,
            "maxLossDay": self.max_loss_day,
            "riskMinutes": self.risk_minutes,
            "annual": annual,
            "sharpe": mean(returns) * 252**0.5 / sigma if sigma else None,
            "groups": self.groups,
            "activity": self.activity,
            "stats": self.stats,
            "warnings": warnings,
            "settings": {
                k: CONFIG[k]
                for k in (
                    "max_adds",
                    "max_lots",
                    "initial_margin",
                    "product_margin",
                    "portfolio_margin",
                    "cash_reserve",
                    "product_risk",
                    "chain_risk",
                    "portfolio_risk",
                    "daily_loss",
                    "add_atr",
                    "stop_atr",
                    "first_price_atr",
                    "trail_start_atr",
                    "trail_atr",
                    "preclose_minutes",
                    "preclose_loss_atr",
                    "margin",
                    "fee",
                    "slip_ticks",
                    "min_score",
                )
            },
        }


def report_html(data):
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return REPORT_HTML.replace("__REPORT_DATA__", payload.replace("<", r"\u003c"))


def save_report(portfolio):
    import webbrowser

    if not portfolio.report.days:
        print("[V2报告] 评估期无有效行情，未生成报告。")
        return
    data = portfolio.report.data()
    folder = Path(__file__).resolve().parent / "backtest_reports"
    folder.mkdir(exist_ok=True)
    products = "_".join(data["products"])
    path = folder / f"{VERSION}_{products}_{datetime.now():%Y%m%d_%H%M%S_%f}.html"
    path.write_text(report_html(data), encoding="utf-8")
    print("[V2报告]", path)
    if os.getenv("V2_OPEN_REPORT", "1") != "0":
        try:
            if not webbrowser.open(path.as_uri()):
                print("[V2报告] 请用浏览器打开上述文件。")
        except (webbrowser.Error, OSError) as exc:
            print(f"[V2报告] 浏览器启动失败，请手动打开。{exc}")
    return path


REPORT_HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>V2 · 商品期货回测复盘</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f3f6f9;color:#142e45;font:14px/1.55 system-ui,"Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums}
main{width:min(1220px,94%);margin:0 auto 60px}header,.row,nav,.readings,.control{display:flex;align-items:center;flex-wrap:wrap;gap:12px}
header{padding:27px 0 22px}h1,h2,p{margin:0}h1{font-size:23px;letter-spacing:1px}h2{font-size:16px;margin:0 0 13px}
.mark{color:white;background:#143750;padding:9px;border-radius:9px;font-size:18px;font-weight:700}
small,.muted,footer{color:#566e81;font-size:12px}button,select{font:inherit;background:white;color:inherit;border:1px solid #d0dbe3;border-radius:6px;padding:6px 12px;cursor:pointer}
button:hover,select:hover{background:#e5eff8}nav{border-bottom:1px solid #cedae4;gap:24px;margin-bottom:18px}
nav button{border:none;border-radius:0;border-bottom:3px solid transparent;padding:10px 3px;background:none;font-weight:550;color:#536a7d}
nav button[aria-pressed=true]{color:#0966bc;border-color:#0966bc}
section,.metrics{background:white;border-radius:10px;border:1px solid #dde6ec;padding:20px 22px;margin-bottom:15px;min-width:0}
.metrics{display:grid;grid-template-columns:repeat(6,1fr);padding:20px 10px;row-gap:18px}
.metric{padding:0 15px;border-left:1px solid #e6edf1}.metric:first-child{border:0}
.metric strong{display:block;font-size:clamp(18px,2vw,26px);letter-spacing:-.5px;margin:3px 0}
.up{color:#007963}.down{color:#bd4331}.right{margin-left:auto}.row{justify-content:space-between}
.duo{display:grid;grid-template-columns:1fr 1fr;gap:15px}
.scroll{overflow:auto}table{width:100%;border-collapse:collapse;text-align:right;white-space:nowrap;font-size:13px}
td,th{padding:9px 10px;border-bottom:1px solid #e7edf2}td:first-child,th:first-child{text-align:left}
th{font-weight:500;color:#53697c;background:#f5f8fa}tr:hover{background:#f4f9ff}
.note{border-left:3px solid #ce8734;padding:8px 14px;background:#fff7e9;margin-bottom:12px;color:#804912;font-size:13px}
.readings{gap:7px 18px;font-size:13px;margin-bottom:4px}.readings b{display:inline-block;min-width:68px}
i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px}
svg{width:100%;display:block;overflow:visible;cursor:crosshair;touch-action:pan-y}svg text{font-size:11px;fill:#5a7184}
.control{font-size:13px;color:#456479;gap:8px;margin-top:5px}.control input{flex:1;min-width:70px;accent-color:#146abe}
.bar{height:9px;position:relative;background:linear-gradient(to right,transparent 49.7%,#a6b9c8 49.7% 50.3%,transparent 50.3%);min-width:72px}
.bar span{position:absolute;height:100%;border-radius:2px}
summary{cursor:pointer;color:#166bb0}details{padding:6px 0}footer{line-height:1.9}footer p,section>p{margin-top:10px}
#filters{margin:0 0 14px}#filters:empty{display:none}#filters label{display:flex;gap:6px;align-items:center}
@media(max-width:970px){.metrics{grid-template-columns:repeat(3,1fr)}.duo{display:block}nav{gap:14px}}
@media(max-width:620px){.metrics{grid-template-columns:repeat(2,1fr)}.metric{padding:0 8px}section{padding:14px 10px}nav{gap:3px 15px}header{padding-top:15px}h1{font-size:19px}.right{margin-left:0}header button{display:none}}
@media print{body{background:white}main{width:100%}nav button[aria-pressed=false],header button,.control{display:none}button{border:none;padding:0}svg{max-width:100%}section,.metrics,tr{break-inside:avoid}.scroll{overflow:visible}td,th{font-size:10px;padding:5px}.duo{display:block}}
#eventRead{font-size:13px;font-weight:550}#eventPlot g[data-point]{cursor:pointer}
button:disabled{opacity:.45;cursor:default}
@media print{#beforeEvent,#afterEvent{display:none}}
</style></head><body><main>
<header><div class="mark" id="version"></div><div><h1>商品期货回测复盘</h1><div id="period" class="muted"></div></div>
<button class="right" onclick="window.print()">打印当前页 / 存为 PDF</button></header>
<nav aria-label="复盘视图"></nav>
<div id="warnings"></div><div id="filters" class="row"></div><div id="view"></div>
<footer id="method"></footer></main>
<script type="application/json" id="report-data">__REPORT_DATA__</script>
<script>
"use strict";
const $ = (id) => document.getElementById(id),
  D = JSON.parse($("report-data").textContent);
const days = D.days,
  last = days.at(-1),
  n = days.length,
  capital = D.capital,
  covered = Object.fromEntries(Object.entries(D.products).filter(([p]) => !D.absent?.includes(p))),
  products = Object.keys(covered);
const esc = (s) =>
  String(s)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
const num = (x, k = 2) =>
  Number.isFinite(x)
    ? x.toLocaleString("zh-CN", { minimumFractionDigits: k, maximumFractionDigits: k })
    : "—";
const signed = (x, k = 2) => (x > 0 ? "+" : "") + num(x, k),
  pct = (x, k = 2) => (Number.isFinite(x) ? num(x * 100, k) + "%" : "—");
const color = (x) => (x > 0 ? "up" : x < 0 ? "down" : ""),
  amount = (x) => `<b class="${color(x)}">${signed(x)}</b>`;
const date = (d) => d.slice(0, 4) + "-" + d.slice(4, 6) + "-" + d.slice(6),
  sum = (a) => a.reduce((x, y) => x + y, 0);
const name = (p) => esc(D.products[p]),
  closed = D.trades.filter((t) => !t.fills.at(-1).left);
const win = (a) => a.filter((t) => t.net > 0).length,
  rate = (a) => (a.length ? pct(win(a) / a.length) : "—");
const money = (a) => sum(a.map((t) => t.net)),
  net = (d, p, s) => d.net[p + s] ?? 0,
  total = (d, p) => net(d, p, "多") + net(d, p, "空");
const titles = ["回测总览", "资金曲线", "品种对比", "多空分析", "信号分析", "交易明细", "买卖与转向"];
const palette = ["#136ac2", "#ce7326", "#008473", "#8c50b1", "#a73753", "#526177"];
const split = days.findIndex((d) => d.day >= D.split);
let page = D.legacy ? 6 : 0,
  product = products[0],
  chosen = n - 1,
  filters = {},
  charts = [];
$("version").textContent = D.version;
$("period").textContent =
  `${date(days[0].day)} 至 ${date(last.day)}　·　${n} 个交易日　·　人民币元`;
$("warnings").innerHTML = D.warnings.map((w) => `<div class="note">${esc(w)}</div>`).join("");
const settings = D.settings;
const firstProtection = (p) => p.first_protected == null ? "" : `首价保护${p.first_protected ? "已触发" : "未触发"}，`;
const preclose = settings?.preclose_minutes == null ? "" :
  `<br>长休市前降险　日盘及各品种夜盘收市前 ${settings.preclose_minutes} 分钟检查一次，未启动跟踪且无平减仓任务时，收盘价较首价逆向达到 ${settings.preclose_loss_atr} 倍首笔 ATR 请求全平`;
$("method").innerHTML =
  `评估区间 [${esc(D.start)}, ${esc(D.end)})　·　按交易日归属夜盘，阴影标记 ${date(D.split)} 起的末段。分段复盘沿用同一账户与持仓。<br>
年化按 252 个交易日复利折算，夏普采用日收益率样本标准差、无风险利率为零。日终回撤以历史日终权益高点为准，盘中回撤以历次估值高点为准，两者均含初始资金。<br>
${settings ? `本次参数　方向分门槛 ±${settings.min_score}　·　保证金率 ${pct(settings.margin)}　·　双边费 ${settings.fee} 元/手　·　每边预留 ${settings.slip_ticks} 跳　·　单笔最多 ${settings.max_lots} 手<br>
保证金占权益上限　首仓 ${pct(settings.initial_margin)}　·　单品种累计 ${pct(settings.product_margin)}　·　组合 ${pct(settings.portfolio_margin)}　·　至少留存现金 ${pct(settings.cash_reserve)}<br>
止损风险占权益上限　单品种 ${pct(settings.product_risk)}　·　产业链 ${pct(settings.chain_risk)}　·　组合 ${pct(settings.portfolio_risk)}<br>
账户控制　日亏达到 ${pct(settings.daily_loss)} 当天暂停开加仓　·　保证金或止损风险超限时暂停开加仓　·　权益回撤仅供复盘<br>
持仓保护　初始 ${settings.stop_atr} ATR　·　${settings.first_price_atr == null ? "" : `顺向 ${settings.first_price_atr} 倍首笔 ATR 保护首价　·　`}启动跟踪 ${settings.trail_start_atr} 倍首笔 ATR　·　跟踪距离 ${settings.trail_atr} 倍最新有效小时 ATR　·　加仓间距 ${settings.add_atr} ATR　·　最多加仓 ${settings.max_adds} 次${preclose}` : "历史日志复盘，参数以原始回测为准。"}`;
function panel(title, body, note = "") {
  return `<section><h2>${title}</h2>${body}${note ? `<p class="muted">${note}</p>` : ""}</section>`;
}
function table(head, rows) {
  return rows.length
    ? `<div class="scroll"><table><thead><tr>${head.map((h) => `<th>${h}</th>`).join("")}</tr></thead><tbody>${rows.map((r) => `<tr>${r.map((v) => `<td>${v}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`
    : '<p class="muted">暂无记录</p>';
}
function metrics(rows) {
  return `<div class="metrics">${rows.map(([title, v, note, sign]) => `<div class="metric"><small>${title}</small><strong class="${color(sign)}">${v}</strong><small>${note}</small></div>`).join("")}</div>`;
}
function bar(v, limit) {
  const width = limit ? (Math.abs(v) / limit) * 50 : 0;
  return `<div class="bar"><span style="left:${v > 0 ? 50 : 50 - width}%;width:${width}%;background:${v > 0 ? "#0e8975" : "#d56750"}"></span></div>`;
}
function series(label, fn, index = 0) {
  return { label, values: days.map(fn), ink: palette[index % palette.length] };
}
function plot(title, lines, format = num, mode = "line", height = 230) {
  const id = "plot" + charts.length;
  charts.push({ id, lines, format, mode, height });
  return `<h2>${title}</h2><div class="readings" id="${id}read"></div><svg role="img" aria-label="${title}" id="${id}" height="${height}"></svg>`;
}
function slider() {
  return `<div class="control"><span>${date(days[0].day)}</span><input type="range" id="cursor" aria-label="选择复盘交易日" min="0" max="${n - 1}" value="${chosen}"><span>${date(last.day)}</span></div>`;
}
function draw(c) {
  if (c.events) return drawEvents(c);
  const svg = $(c.id),
    w = svg.clientWidth,
    h = c.height,
    l = 75,
    r = w - 21,
    bottom = h - 27;
  const vals = c.lines.flatMap((s) => s.values).filter(Number.isFinite);
  if (c.mode !== "equity" || !vals.length) vals.push(0);
  let min = Math.min(...vals),
    max = Math.max(...vals);
  if (min === max) {
    const step = c.format === pct ? 0.001 : 1;
    min -= step;
    max += step;
  }
  const pad = (max - min) * 0.06;
  const x = (i) => l + (r - l) * (n === 1 ? 0.5 : i / (n - 1)),
    y = (v) => bottom - ((bottom - 12) * (v - min + pad)) / (max - min + 2 * pad);
  let html =
    split < 0
      ? ""
      : `<rect x="${x(split)}" y="3" width="${r - x(split)}" height="${bottom - 3}" fill="#eaf2fa"/>`;
  if (split >= 0) html += `<path d="M${x(split)} 3V${bottom}" stroke="#95b3d0" stroke-dasharray="4 3"/>`;
  for (let i = 0; i <= 4; i++) {
    const v = min + ((max - min) * i) / 4;
    html += `<path d="M${l} ${y(v)}H${r}" stroke="#dfe7ee"/><text x="${l - 8}" y="${y(v) + 4}" text-anchor="end">${c.format === pct ? pct(v, 2) : num(v, max - min < 10 ? 2 : 0)}</text>`;
  }
  const ticks = Math.min(n, Math.max(2, Math.floor((r - l) / 85) + 1));
  for (let i = 0; i < ticks; i++) {
    const j = Math.round((i * (n - 1)) / Math.max(1, ticks - 1));
    html += `<text x="${x(j)}" y="${h - 5}" text-anchor="middle">${date(days[j].day).slice(5)}</text>`;
  }
  if (min <= 0 && max >= 0) html += `<path d="M${l} ${y(0)}H${r}" stroke="#aabcc9"/>`;
  c.lines.forEach((s, k) => {
    let path = "";
    s.values.forEach((v, i) => {
      if (!Number.isFinite(v)) return;
      if (c.mode === "bars") {
        const width = Math.min(20, ((r - l) / n) * 0.7);
        html += `<rect x="${x(i) - width / 2}" y="${y(Math.max(v, 0))}" width="${width}" height="${Math.abs(y(v) - y(0))}" fill="${v > 0 ? "#0e8975" : "#d56750"}"/>`;
      } else {
        const start = !Number.isFinite(s.values[i - 1]);
        path += `${start ? "M" : "L"}${x(i)} ${y(v)} `;
        if (start && !Number.isFinite(s.values[i + 1]))
          html += `<circle cx="${x(i)}" cy="${y(v)}" r="3" fill="${s.ink}"/>`;
      }
    });
    if (path) {
      if (c.mode === "area")
        html += `<path d="${path} L${x(n - 1)} ${y(0)} L${x(0)} ${y(0)} Z" fill="${s.ink}" opacity=".09"/>`;
      html += `<path d="${path}" fill="none" stroke="${s.ink}" stroke-width="2.3" stroke-linejoin="round" stroke-dasharray="${k === 1 ? "6 3" : "none"}"/>`;
    }
  });
  svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
  svg.innerHTML = html + `<g id="${c.id}tip"></g>`;
  c.indicate = (i) => {
    $(c.id + "read").innerHTML =
      `<b>${date(days[i].day)}</b>` +
      c.lines
        .map(
          (s) =>
            `<span><i style="background:${s.ink}"></i>${s.label}　<b>${c.format(s.values[i])}</b></span>`,
        )
        .join("");
    $(c.id + "tip").innerHTML =
      `<path d="M${x(i)} 5V${bottom}" stroke="#7891a6" stroke-dasharray="3 3"/>` +
      c.lines
        .map((s) =>
          Number.isFinite(s.values[i])
            ? `<circle cx="${x(i)}" cy="${y(s.values[i])}" r="4" fill="${s.ink}" stroke="white"/>`
            : "",
        )
        .join("");
  };
  svg.onpointermove = svg.onpointerdown = (e) =>
    select(
      Math.max(
        0,
        Math.min(n - 1, Math.round(((e.clientX - svg.getBoundingClientRect().left - l) * (n - 1)) / (r - l))),
      ),
    );
  c.indicate(chosen);
}
function select(i) {
  chosen = i;
  if ($("cursor")) $("cursor").value = i;
  charts.forEach((c) => c.indicate(i));
  if ($("detail")) {
    const d = days[i];
    $("detail").textContent =
      `${date(d.day)}　权益 ${num(d.equity)}　当日 ${signed(d.pnl)}　日终回撤 ${pct(d.drawdown)}　保证金 ${num(d.margin)}　持仓 ${d.holdings.map((p) =>
        p.code + p.side + p.qty + "手" + (p.floating == null ? "" : " 浮盈亏 " + signed(p.floating)) +
        (p.stop == null ? "" : `（初始 ${p.initial}，${firstProtection(p)}移动${p.trailing ? "已启动" : "未启动"}，保护价 ${p.stop}）`)
      ).join("、") || "无"}　待处理委托 ${d.pending.length} 笔`;
  }
  if ($("leader")) $("leader").textContent = "当日候选主力　" + (days[i].leaders[product] || "—");
}
function directionSummary(hours) {
  if (D.legacy) return "";
  const valid = hours.filter((h) => h[4]);
  if (!valid.length) return "暂无有效主力小时线";
  const count = (state) => valid.filter((h) => h[4] === state).length;
  return `主力有效小时线 ${valid.length} 根 · 看多 ${count("多")} · 看空 ${count("空")} · 观望 ${count("观望")}（${pct(count("观望") / valid.length)}）`;
}
function overview() {
  const profit = last.equity - capital,
    wins = closed.filter((t) => t.net > 0),
    losses = closed.filter((t) => t.net < 0);
  const ratio =
    wins.length && losses.length ? -money(wins) / wins.length / (money(losses) / losses.length) : null;
  const metricsTop = metrics([
    ["累计收益率", pct(profit / capital, 3), signed(profit) + " 元", profit],
    ["期末权益", num(last.equity), "初始 " + num(capital, 0)],
    ["盘中最大回撤", pct(D.maxDD), "日终最大回撤 " + pct(-Math.min(...days.map((d) => d.drawdown)))],
    ["年化收益率", pct(D.annual), "夏普 " + num(D.sharpe)],
    ["完整交易胜率", rate(closed), `盈利 ${wins.length} / ${closed.length} 轮`],
    ["平均盈亏比", num(ratio), "手续费 " + num(D.fees)],
  ]);
  const periods = [
    ["前段", days.filter((d) => d.day < D.split)],
    ["末段", days.filter((d) => d.day >= D.split)],
  ].filter((a) => a[1].length);
  const segments = periods.map(([key, list]) => {
    const trades = closed.filter((t) => t.fills.at(-1).day < D.split === (key === "前段"));
    let peak = list[0].equity - list[0].pnl,
      dd = 0;
    for (const d of list) {
      peak = Math.max(peak, d.equity);
      dd = Math.max(dd, 1 - d.equity / peak);
    }
    return [key, list.length, amount(sum(list.map((d) => d.pnl))), pct(dd), trades.length, rate(trades)];
  });
  const parts = products.flatMap((p) =>
    ["多", "空"].map((s) => [
      name(p) + " · 做" + s,
      net(last, p, s),
      closed.filter((t) => t.product === p && t.side === s),
    ]),
  );
  const limit = Math.max(...parts.map((a) => Math.abs(a[1])));
  const minutes = D.riskMinutes || {}, count = sum(Object.values(minutes));
  const risk = ["允许评估开加", "保证金或风险超限", "当日亏损暂停开加"];
  const ddDay = D.maxDDDay ? `盘中最大回撤出现在 ${date(D.maxDDDay)} 交易日。` : "";
  const lossDay = D.maxLossDay ? `（${date(D.maxLossDay)} 交易日）` : "";
  return (
    metricsTop + `<p class="muted">${directionSummary(D.hours)}</p>` +
    `<section>${plot("组合累计净盈亏 · 元", [series("累计净盈亏", (d) => d.equity - capital)], signed, "area", 255)}${slider()}<p class="muted" id="detail"></p></section>` +
    '<div class="duo">' +
    panel(
      "品种与方向贡献",
      table(
        ["策略", "净贡献", "金额", "完整交易", "胜率"],
        parts.map(([key, v, a]) => [key, bar(v, limit), amount(v), a.length, rate(a)]),
      ),
      D.legacy ? "品种贡献仅计已平仓。" : "贡献含浮盈亏和已付费用。",
    ) +
    panel(
      "分段表现",
      table(["阶段", "天数", "净损益", "日终回撤", "平仓轮次", "胜率"], segments),
      "净损益按日终权益变化分段，回撤从各段期初重算。胜率按最终平仓交易日归属。",
    ) +
    "</div>" +
    (count ? panel(
      "组合风控 · " + num(count, 0) + " 次分钟复核",
      table(["状态", "分钟数", "占比"], risk.map((k) => [k, num(minutes[k] || 0, 0), pct((minutes[k] || 0) / count)])),
      `${ddDay}盘中最大回吐 ${num(D.maxLoss)} 元${lossDay}。每分钟按日亏暂停、保证金或风险超限、允许评估的顺序只记一项。`,
    ) : "")
  );
}
function funds() {
  let base = capital;
  const monthly = [...new Set(days.map((d) => d.day.slice(0, 6)))].map((m) => {
    const a = days.filter((d) => d.day.startsWith(m)),
      end = a.at(-1).equity;
    const row = [
      m.slice(0, 4) + "-" + m.slice(4),
      a.length,
      num(base),
      num(end),
      amount(end - base),
      base > 0 ? pct(end / base - 1) : "—",
    ];
    base = end;
    return row;
  });
  return (
    `<section>${plot("日终权益 · 元", [series("权益", (d) => d.equity)], num, "equity", 205)}
    ${plot("累计收益率", [series("相对期初", (d) => d.equity / capital - 1)], pct, "area", 155)}
    ${plot("当日盈亏 · 元", [series("当日变动", (d) => d.pnl)], signed, "bars", 160)}
    ${plot("日终回撤", [series("距权益高点", (d) => d.drawdown, 1)], pct, "area", 150)}
    ${slider()}<p id="detail" class="muted"></p></section>` +
    panel("月度损益", table(["月份", "交易日", "月初权益", "月末权益", "净损益", "收益率"], monthly))
  );
}
function compare() {
  if (!products.length) return panel("品种对比", "评估期内没有可用行情。");
  const title = D.legacy ? "累计已平仓净收益 · 元" : "累计净收益贡献 · 元";
  const lines = products.map((p, k) => series(name(p), (d) => total(d, p), k));
  const summary = products.map((p) => {
    const a = closed.filter((t) => t.product === p),
      v = total(last, p);
    return [
      name(p),
      amount(v),
      pct(v / capital, 3),
      a.length,
      rate(a),
      amount(money(a)),
      amount(v - money(a)),
    ];
  });
  return (
    `<section>${plot(title, lines, signed, "line", 305)}${slider()}</section>` +
    panel(
      "分品种核算",
      table(["品种", "净贡献", "占期初本金", "完成轮次", "胜率", "完整交易净额", "未完轮次贡献"], summary),
      D.legacy
        ? "旧日志中品种曲线于平仓日确认整轮盈亏。"
        : "按实际持仓盯市，含未完轮次的已实现盈亏、浮盈亏和已付费用。各品种共用组合本金。",
    ) +
    panel(
      "首仓容量 · 测算交易日数",
      table(
        ["品种", "方向", "0 手", "1 手", "2 手", "3 手以上"],
        products.flatMap((p) =>
          ["多", "空"].map((s) => [
            name(p),
            s,
            ...["0", "1", "2", "3+"].map(
              (g) => D.activity.find((a) => a[0] === p && a[1] === s && a[2] === g)?.[3] ?? 0,
            ),
          ]),
        ),
      ),
      "按期初本金空仓测算，实际报单按动态权益和可用预算计算。",
    )
  );
}
function directions() {
  if (!products.length) return panel("多空分析", "评估期内没有可用行情。");
  const p = product;
  let level = 1,
    missing = 0;
  const benchmark = series(
    "行情基准",
    (d) => {
      if (!Number.isFinite(d.market[p])) {
        missing++;
        return null;
      }
      level *= 1 + d.market[p];
      return level - 1;
    },
    2,
  );
  const lines = ["多", "空"].map((s, i) => series("做" + s + "贡献", (d) => net(d, p, s) / capital, i));
  const tableRows = ["多", "空"].map((s) => {
    const a = closed.filter((t) => t.product === p && t.side === s),
      v = net(last, p, s);
    return [
      "做" + s,
      amount(v),
      pct(v / capital, 3),
      win(a) + " / " + a.length,
      rate(a),
      a.length ? amount(money(a) / a.length) : "—",
    ];
  });
  return (
    `<section>${plot(name(p) + " · 多空对组合收益的贡献", lines, pct, "line", 220)}
    ${missing === n ? '<p class="note">没有可用的同合约前收与当日收盘数据，无法绘制行情基准。</p>' : plot("候选主力行情 · 无杠杆", [benchmark], pct, "line", 178)}
    ${slider()}<p class="muted" id="leader"></p></section>` +
    panel(
      "方向归因",
      table(["方向", "净贡献", "占期初本金", "盈利 / 完成", "胜率", "每轮平均净额"], tableRows),
      `多空贡献以组合初始资金为分母。${D.legacy ? "仅计已平仓。" : "行情逐日使用所选合约自身前收与当日收盘附近最新价连乘，换月不拼价格，未扣交易成本。缺失 " + missing + " 天，缺口不连线，后续只累计有效日。"}`,
    )
  );
}
function signals() {
  const groups = D.groups
    .filter((g) => !filters.product || g.product === filters.product)
    .filter((g) => !filters.side || g.side === filters.side);
  const a = filtered().filter((t) => !t.fills.at(-1).left);
  function by(key) {
    return table(
      ["原因", "轮次", "胜率", "净盈亏", "平均"],
      [...new Set(a.map(key))].map((k) => {
        const group = a.filter((t) => key(t) === k);
        return [esc(k), group.length, rate(group), amount(money(group)), amount(money(group) / group.length)];
      }),
    );
  }
  const adds = sum(groups.filter((g) => g.layer > 0).map((g) => g.entries));
  return (
    '<div class="duo">' +
    panel(
      "首仓信号 · 完整交易",
      by((t) => t.kind),
    ) +
    panel(
      "最终退出原因 · 完整交易",
      by((t) => t.fills.at(-1).reason),
    ) +
    "</div>" +
    panel(
      "信号与分批成交　·　加仓实成 " + adds + " 次",
      table(
        ["品种", "方向", "信号", "批次", "实成 / 信号", "净损益", "最大回撤额", "浮盈回吐", "手续费"],
        groups.map((g) => [
          name(g.product),
          esc(g.side),
          esc(g.kind),
          g.layer ? "加仓 " + g.layer : "首仓",
          g.entries + " / " + g.signals,
          amount(g.net),
          num(g.drawdown),
          num(g.giveback),
          num(g.fees),
        ]),
      ),
      "上方按整轮交易归类。下方按实际批次后进先出，含浮盈亏，信号数为进入预算检查的次数，回撤按分钟计。",
    ) +
    panel(
      "全组合运行计数",
      table(
        ["事件", "次数"],
        Object.entries(D.stats).map(([k, v]) => [esc(k), v]),
      ),
      "不同事件的计数口径不同，不能相加作为信号总数。",
    )
  );
}
function filtered() {
  return D.trades.filter((t) => Object.entries(filters).every(([k, v]) => !v || t[k] === v));
}
function trades() {
  const a = filtered(),
    done = a.filter((t) => !t.fills.at(-1).left);
  const rows = a.map((t, i) => {
    const first = t.fills[0],
      end = t.fills.at(-1),
      open = end.left > 0;
    const minutes = Math.floor(
      (Date.parse(end.time.replace(" ", "T") + "Z") - Date.parse(first.time.replace(" ", "T") + "Z")) / 60000,
    );
    const stamp = (e) => esc(e.time.slice(5)) + "<br><small>交易日 " + date(e.day) + "</small>";
    return [
      `<button data-trade="${i}">${esc(t.code)} · ${esc(t.side)}</button>`,
      esc(t.kind),
      first.score ?? "—",
      stamp(first),
      first.price,
      pct(first.dd_before),
      open ? "未平 " + end.left + " 手" : stamp(end),
      open ? "—" : end.price,
      open ? "—" : Math.floor(minutes / 60) + "时" + (minutes % 60) + "分",
      open ? "—" : esc(end.reason),
      num(t.fees),
      open ? "—" : amount(t.net),
    ];
  });
  return panel(
    `交易 ${a.length} 轮　·　已完成 ${done.length} 轮　·　净额 ${amount(money(done))}`,
    '<div id="fills"></div>' +
      table(
        [
          "查看成交",
          "首仓",
          "首仓排序分",
          "首次成交",
          "首价",
          "首仓前回撤",
          "最后平仓",
          "末价",
          "持仓时长",
          "退出",
          "费用",
          "净盈亏",
        ],
        rows,
      ),
    "点击合约查看分批成交明细。首仓前回撤取该轮首笔成交前最近一次组合估值相对盘中权益高点的降幅。时间为回放北京时间，持仓时长含休市。交易从首次建仓到余仓归零，期末未平轮次单列。",
  );
}
function showFills(i) {
  const t = filtered()[i], first = t.fills[0];
  const protection = first.initial == null ? "" :
    `<p class="muted">首笔实成价 ${first.first_price}　首笔 ATR ${num(first.first_atr, 4)}　初始保护 ${first.initial}　·　保护价与有利极值按每次成交时记录</p>`;
  $("fills").innerHTML =
    `<h2>${esc(t.code)} · ${esc(t.side)}　成交明细</h2>` + protection +
    table(
      ["编号", "时间 / 交易日", "操作", "原因", "手数", "成交价", "成交前回撤", "费用", "余仓", "首价保护", "移动止损", "保护价", "有利极值", "方向分", "排序分", "委托 ATR", "手数限制"],
      t.fills.map((e) => [
        esc(e.ref),
        esc(e.time.slice(5)) + "<br><small>" + date(e.day) + "</small>",
        esc(e.action),
        esc(e.reason),
        e.qty,
        e.price,
        pct(e.dd_before),
        num(e.fee),
        e.left,
        e.first_protected == null ? "—" : e.first_protected ? "已触发" : "未触发",
        e.trailing == null ? "—" : e.trailing ? "已启动" : "未启动",
        e.stop ?? "—",
        e.extreme ?? "—",
        e.direction_score == null ? "—" : signed(e.direction_score),
        e.score ?? "—",
        num(e.atr),
        esc(e.limit_note || "—"),
      ]),
    ) +
    "<br>";
  $("fills").scrollIntoView({ block: "nearest" });
}
// 实际合约独立展示。夜盘自然日与交易日可能不同，横轴以交易日为组。
const executions = D.trades.flatMap((t) => t.fills);
const codes = [
  ...new Set([...executions.map((e) => e.code), ...D.turns.map((e) => e.code), ...D.hours.map((h) => h[2])]),
].sort();
let contract = executions[0]?.code || codes[0],
  month = "",
  eventIndex = 0;
const buyColor = "#007e69",
  sellColor = "#bd4830",
  bullColor = "#1760be",
  bearColor = "#9047b0";
const states = {
  多: { name: "看多", y: 18, color: bullColor },
  观望: { name: "观望", y: 40, color: "#526579" },
  空: { name: "看空", y: 62, color: bearColor },
};
function eventName(e) {
  if (e.order_side) return e.order_side + " · " + e.action.replace("仓", e.side);
  return (e.prior ? states[e.prior].name + " → " : "首次") + states[e.side].name;
}
function eventInfo(e) {
  if (e.order_side) return `${e.qty} 手 · ${esc(e.reason)} · ${esc(e.ref)}`
    + (e.direction_score == null ? "" : ` · 方向分 ${signed(e.direction_score)}`)
    + (e.score == null ? "" : ` · 排序分 ${e.score}`)
    + (e.stop == null ? "" : ` · 初始保护 ${e.initial} · ${firstProtection(e)}移动${e.trailing ? "已启动" : "未启动"} · 保护价 ${e.stop}`);
  if (D.legacy) return "日志中观察到的方向";
  const note = e.side === "观望" ? " · 暂停开仓和加仓" : "";
  return `方向分 ${signed(e.direction_score)} · 多头 ${e.long ?? "—"} 分 · 空头 ${e.short ?? "—"} 分${note}`;
}
function eventColor(e) {
  return e.order_side
    ? e.order_side === "买入"
      ? buyColor
      : sellColor
    : states[e.side].color;
}
function eventPage() {
  if (!contract) return panel("买卖与转向", "暂无完整小时线或成交记录。");
  const all = [...D.turns, ...executions]
    .filter((e) => e.code === contract)
    .sort((a, b) => a.time.localeCompare(b.time));
  const prices = D.hours.filter((h) => h[2] === contract);
  const dates = [...new Set([...all.map((e) => e.day), ...prices.map((h) => h[0])])].sort();
  const months = [...new Set(dates.map((d) => d.slice(0, 6)))];
  const options = (values, v) =>
    values
      .map((x) => `<option value="${esc(x)}" ${v === x ? "selected" : ""}>${esc(x || "全部月份")}</option>`)
      .join("");
  $("filters").innerHTML =
    `<div class="row"><label>实际合约<select data-filter="contract">${options(codes, contract)}</select></label><label>交易月<select data-filter="month">${options(["", ...months], month)}</select></label></div>`;
  const visible = (d) => d.startsWith(month);
  const events = all.filter((e) => visible(e.day)),
    hours = prices.filter((h) => visible(h[0]));
  const span = days
    .filter((d) => visible(d.day) && d.day >= dates[0] && d.day <= dates.at(-1))
    .map((d) => d.day);
  const legend = `<div class="readings"><b style="color:${buyColor}">▲ 买入</b><b style="color:${sellColor}">▼ 卖出</b><b style="color:${bullColor}">◆ 看多</b><b style="color:${states.观望.color}">◆ 观望</b><b style="color:${bearColor}">◆ 看空</b><span>◇ 首次状态</span>${hours.length ? "<span>━ 小时收盘价</span>" : ""}</div>`;
  const count = events.filter((e) => e.order_side).length;
  const controls = events.length || hours.some((h) => h[4])
    ? `<div class="row"><button id="beforeEvent">上一点</button><strong id="eventRead" aria-live="polite"></strong><button id="afterEvent">下一点</button></div>`
    : "本段没有成交或方向变化。";
  const rows = events.map((e, i) => [
    `<button data-point="${i}" style="color:${eventColor(e)}">${esc(eventName(e))}</button>`,
    date(e.day),
    esc(e.time),
    num(e.price),
    eventInfo(e),
  ]);
  charts.push({ events, hours, span });
  const rule = settings ? `方向分高于 +${settings.min_score} 看多，低于 −${settings.min_score} 看空，含边界观望。` : "";
  const hint = D.legacy
    ? "旧日志没有连续小时价格。三角形为成交价，菱形是首次观察到该方向的日志时间，可能晚于实际转向或漏记。"
    : `${directionSummary(hours)}。${rule}小点表示每小时判断，菱形标出首次判断和状态变化。悬停查看当时的收盘价和评分。开加仓还需分钟确认、报价和风控通过，按单侧分排序。退出独立判断。`;
  return (
    panel(
      `${esc(contract)} · 成交 ${count} 笔　状态切换 ${events.filter((e) => e.prior).length} 次${D.legacy ? "（日志可见）" : ""}`,
      legend +
        '<svg id="eventPlot" role="img" aria-label="合约价格、买卖与方向切换" height="354"></svg>' +
        controls,
      hint + " 横轴按交易日排列，日内压缩休市时段。可点图中符号或下表逐条定位。",
    ) + panel("事件明细", table(["定位事件", "交易日", "回放时间", "价格", "说明"], rows))
  );
}
function drawEvents(c) {
  const { events, hours, span } = c,
    svg = $("eventPlot"),
    w = svg.clientWidth,
    l = 60,
    r = w - 19,
    top = 89,
    bottom = 310;
  const order = new Map(span.map((d, i) => [d, i]));
  const x = (day, time) => {
    const minutes =
      Number(time.slice(11, 13)) * 60 + Number(time.slice(14, 16)) + Number(time.slice(17, 19)) / 60;
    const offset =
      minutes >= 1260 || minutes < 480 ? ((minutes + 180) % 1440) / 900 : 0.4 + (minutes - 540) / 600;
    return l + ((r - l) * (order.get(day) + offset)) / span.length;
  };
  const values = [...hours.map((h) => h[3]), ...events.map((e) => e.price)].filter(Number.isFinite);
  const low = Math.min(...values),
    high = Math.max(...values);
  const y = (v) => (low === high ? (bottom + top) / 2 : bottom - ((v - low) / (high - low)) * (bottom - top));
  let html = `<rect x="${l}" y="6" width="${r - l}" height="70" rx="6" fill="#f1f5fa"/>`;
  for (const {name: label, y: pos} of Object.values(states)) {
    html += `<text x="${l - 10}" y="${pos + 4}" text-anchor="end">${label}</text><path d="M${l} ${pos}H${r}" stroke="#d4e0ed"/>`;
  }
  if (values.length) {
    for (let i = 0; i <= (high === low ? 0 : 4); i++) {
      const v = low + ((high - low) * i) / 4;
      html += `<path d="M${l} ${y(v)}H${r}" stroke="#e1e8ef"/><text x="${l - 9}" y="${y(v) + 3}" text-anchor="end">${num(v, Number.isInteger(v) ? 0 : 2)}</text>`;
    }
  } else html += `<text x="${(l + r) / 2}" y="190" text-anchor="middle">此段无可用价格</text>`;
  const ticks = Math.min(span.length, Math.max(2, Math.floor((r - l) / 78)));
  for (let i = 0; i < ticks; i++) {
    const j = Math.round((i * (span.length - 1)) / Math.max(ticks - 1, 1)),
      at = l + ((j + 0.5) * (r - l)) / span.length;
    html += `<text x="${at}" y="344" text-anchor="middle">${date(span[j]).slice(5)}</text>`;
  }
  const dots = [];
  if (hours.length) {
    let line = "",
      prior = -2;
    for (const [i, [d, t, , v, state, score, long, short]] of hours.entries()) {
      if (state) {
        const {y: pos, color} = states[state];
        dots.push({time: t, side: state, price: v, direction_score: score, long, short, cx: x(d,t), cy: pos});
        html += `<circle cx="${x(d,t)}" cy="${pos}" r="2" fill="${color}" opacity=".65"/>`;
      }
      const start = order.get(d) > prior + 1;
      if (start && (!hours[i+1] || order.get(hours[i+1][0]) > order.get(d)+1)) {
        html += `<circle cx="${x(d,t)}" cy="${y(v)}" r="3" fill="#587692"/>`;
      }
      line += `${start ? "M" : "L"}${x(d, t)} ${y(v)} `;
      prior = order.get(d);
    }
    html += `<path d="${line}" stroke="#587692" stroke-width="1.6" stroke-linejoin="round" fill="none"/>`;
  }
  const points = events.map((e, i) => {
    const cx = x(e.day, e.time),
      cy = e.order_side ? y(e.price) : states[e.side].y,
      ink = eventColor(e);
    const mark = e.order_side
      ? e.order_side === "买入"
        ? "M0 0L-7 13H7Z"
        : "M0 0L-7 -13H7Z"
      : "M0 -6L6 0L0 6L-6 0Z";
    const title = esc(e.time + "　" + eventName(e) + (e.price != null ? " @ " + e.price : ""));
    html += `<g data-point="${i}" transform="translate(${cx} ${cy})"><title>${title}</title><path d="${mark}" fill="${e.order_side || e.prior ? ink : "white"}" stroke="${e.order_side ? "white" : ink}" stroke-width="1.6"/><circle r="8" fill="transparent"/></g>`;
    return [cx, cy];
  });
  svg.setAttribute("viewBox", `0 0 ${w} 354`);
  svg.innerHTML = html + '<g id="eventTip" pointer-events="none"></g>';
  if (!events.length && !dots.length) return;
  let selected;
  function showPoint(e, cx, cy, label, name, prev, next) {
    if (selected === e) return;
    selected = e;
    const price = e.price == null ? "" : "　@ " + num(e.price);
    $("eventRead").innerHTML =
      `${label}　${esc(e.time)}　<span style="color:${eventColor(e)}">${esc(name)}</span>${price}　<small>${eventInfo(e)}</small>`;
    $("eventTip").innerHTML =
      `<path d="M${cx} 5V${bottom + 10}" stroke="${eventColor(e)}" stroke-dasharray="3 3"/><circle cx="${cx}" cy="${cy}" r="10" stroke="${eventColor(e)}" stroke-width="1.6" fill="none"/>` +
      (!e.order_side && Number.isFinite(e.price)
        ? `<circle cx="${cx}" cy="${y(e.price)}" r="4" fill="${eventColor(e)}"/>`
        : "");
    $("beforeEvent").disabled = prev < 0;
    $("afterEvent").disabled = next >= events.length;
    $("beforeEvent").onclick = () => focusPoint(prev);
    $("afterEvent").onclick = () => focusPoint(next);
  }
  function focusPoint(i) {
    eventIndex = Math.min(events.length - 1, i);
    const e = events[eventIndex];
    showPoint(e, ...points[eventIndex], `${eventIndex + 1}/${events.length}`, eventName(e), eventIndex - 1, eventIndex + 1);
  }
  function focusHour(i) {
    const e = dots[i];
    const next = events.findLastIndex((v) => v.time <= e.time) + 1;
    showPoint(e, e.cx, e.cy, `小时 ${i + 1}/${dots.length}`, "持续" + states[e.side].name,
      next - 1, next);
  }
  c.focus = focusPoint;
  svg.onpointermove = (event) => {
    // 同一行的相邻小时可能只差几个像素，按距离选最近的点。
    const {x, y} = new DOMPoint(event.clientX, event.clientY).matrixTransform(svg.getScreenCTM().inverse());
    if (y <= 74 && dots.length) {
      let nearest = -1, distance = 9;
      dots.forEach((dot, i) => {
        const delta = Math.hypot(dot.cx - x, dot.cy - y);
        if (delta < distance) {
          nearest = i;
          distance = delta;
        }
      });
      if (nearest >= 0) {
        const turn = events.findIndex((e) => !e.order_side && e.time === dots[nearest].time);
        return turn < 0 ? focusHour(nearest) : focusPoint(turn);
      }
    }
    const g = event.target.closest("[data-point]");
    if (g) focusPoint(+g.dataset.point);
  };
  if (events.length) focusPoint(eventIndex);
  else focusHour(0);
}

function render() {
  charts = [];
  document.querySelector("nav").innerHTML = titles
    .map((v, i) => `<button aria-pressed="${page === i}" data-page="${i}">${v}</button>`)
    .join("");
  $("filters").innerHTML = "";
  if (page >= 3 && page <= 5) {
    const choose = (label, key, opts, current) =>
      `<label>${label}<select data-filter="${key}">${Object.entries(opts)
        .map(([k, v]) => `<option value="${esc(k)}" ${k === current ? "selected" : ""}>${esc(v)}</option>`)
        .join("")}</select></label>`;
    $("filters").innerHTML =
      "<div class='row'>" +
      (page === 3
        ? choose("品种", "single", covered, product)
        : choose("品种", "product", { "": "全部", ...covered }, filters.product) +
          choose("方向", "side", { "": "全部", 多: "做多", 空: "做空" }, filters.side) +
          (page === 5
            ? choose("首仓", "kind", { "": "全部", 突破: "突破", 回调恢复: "回调恢复" }, filters.kind)
            : "")) +
      "</div>";
  }
  $("view").innerHTML = [overview, funds, compare, directions, signals, trades, eventPage][page]();
  charts.forEach(draw);
  if ($("cursor")) $("cursor").oninput = (e) => select(+e.target.value);
  if (page !== 6) select(chosen);
}
document.querySelector("nav").onclick = (e) => {
  if (e.target.dataset.page == null) return;
  page = +e.target.dataset.page;
  filters = {};
  render();
};
$("filters").onchange = (e) => {
  const k = e.target.dataset.filter;
  if (k === "contract" || k === "month") {
    if (k === "contract") {
      contract = e.target.value;
      month = "";
    } else month = e.target.value;
    eventIndex = 0;
  } else if (k === "single") product = e.target.value;
  else filters[k] = e.target.value;
  render();
};
$("view").onclick = (e) => {
  const point = e.target.closest("[data-point]");
  if (point) {
    charts[0].focus(+point.dataset.point);
    if (point.tagName === "BUTTON") $("eventPlot").scrollIntoView({block:"center"});
  }
  if (e.target.dataset.trade != null) showFills(+e.target.dataset.trade);
};
window.addEventListener("resize", () => charts.forEach(draw));
render();
</script></body></html>"""


def hidden_input(label):
    """终端不能隐藏输入时，禁止 getpass 回退到明文回显。"""
    try:
        with catch_warnings():
            simplefilter("error", GetPassWarning)
            return getpass(label).strip()
    except (EOFError, OSError, GetPassWarning):
        return ""


def prompt_account():
    """已有账号轮完后可补一组，空输入或无法隐藏输入时直接跳过。"""
    print("[V2取数] 已尝试全部行情账号，可临时补充一组密钥，仅本次运行有效。")
    key = hidden_input("QuantFair AccessKey（回车跳过）: ")
    if not key:
        return None
    secret = hidden_input("QuantFair AccessSecret（回车跳过）: ")
    return DownloadAccount(key, secret) if secret else None


def load_accounts():
    """只在启动 PythonLAB 时读取同目录的本地配置。ID 仅供自己辨认。"""
    path = Path(__file__).with_name("accounts_v2.json")
    try:
        settings = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        settings = {"accounts": []}
    except (OSError, ValueError):
        raise ValueError("无法读取 accounts_v2.json，请检查文件权限、UTF-8 编码和 JSON 格式") from None
    if not isinstance(settings, dict) or not isinstance(settings.get("accounts"), list):
        raise ValueError("accounts_v2.json 需要 accounts 数组，请参考 accounts_v2.example.json")
    accounts = []
    seen = set()
    for index, row in enumerate(settings["accounts"], 1):
        if not isinstance(row, dict):
            raise ValueError(f"accounts_v2.json 第 {index} 项应为账号对象")
        key, secret = row.get("AccessKey"), row.get("AccessSecret")
        if not isinstance(key, str) or not isinstance(secret, str):
            raise ValueError(f"accounts_v2.json 第 {index} 项需要字符串 AccessKey 和 AccessSecret")
        key, secret = key.strip(), secret.strip()
        if not key and not secret:
            continue
        if not key or not secret:
            raise ValueError(f"accounts_v2.json 第 {index} 项密钥未填完整")
        if key not in seen:
            account_id = row.get("ID")
            suffix = str(account_id).strip()[-4:] if account_id is not None else ""
            accounts.append(DownloadAccount(key, secret, suffix))
            seen.add(key)
    if accounts:
        return accounts

    # 未配置多账号时，沿用原来的单账号启动方式。
    key = os.getenv("QUANTFAIR_ACCESS_KEY", "").strip() or hidden_input("QuantFair AccessKey: ")
    secret = os.getenv("QUANTFAIR_ACCESS_SECRET", "").strip()
    if key and not secret:
        secret = hidden_input("QuantFair AccessSecret: ")
    if not key or not secret:
        raise ValueError("PythonLAB 启动需要一组 QuantFair 回测密钥，请检查 accounts_v2.json 或环境变量")
    return [DownloadAccount(key, secret)]


def run_backtest(module):
    """接收策略模块，创建一次回测。初读时先看文件末尾如何传入 module。"""
    module.validate_protection()
    engine = import_module("pythongo.backtesting.engine")
    from pythongo.backtesting.models import Config

    print(
        f"[V2参数] 初始权益{CONFIG['capital']}元 方向分门槛±{CONFIG['min_score']} "
        f"保证金率{CONFIG['margin']:.2%} 双边费{CONFIG['fee']}元/手 每边预留{CONFIG['slip_ticks']}跳 "
        f"初始保护{CONFIG['stop_atr']} ATR 首价保护{CONFIG['first_price_atr']} ATR "
        f"启动跟踪{CONFIG['trail_start_atr']} ATR 跟踪距离{CONFIG['trail_atr']} ATR "
        f"长休市前{CONFIG['preclose_minutes']}分钟逆向{CONFIG['preclose_loss_atr']} ATR降险"
    )
    dates = [date.fromisoformat(value) for value in (REPLAY_FROM, START, OUT_OF_SAMPLE, END)]
    if not dates[0] <= dates[1] < dates[2] < dates[3]:
        raise ValueError("请检查预热、回测、末段和结束日期的顺序")
    universe = module.contracts()
    if not universe or len(universe) != sum(len(position.months) for position in PRODUCTS.values()):
        raise ValueError("候选月份为空或重复")
    for code in universe:
        module.contract_spec(code, START.replace("-", ""), 0, 0)
    # Params 对应客户端参数栏。回测从候选合约自动构造两列，按位置一一对应。
    params = module.Params(
        exchange=";".join(PRODUCTS[position].exchange for position in universe.values()),
        instrument_id=";".join(universe),
    )
    print("[V2启动]", REPLAY_FROM, "预热，交易区间", START, END, "不含结束日", params.instrument_id)
    print(
        f"[仓位限制] 首仓{CONFIG['initial_margin']:.1%} 单品种{CONFIG['product_margin']:.1%} "
        f"组合{CONFIG['portfolio_margin']:.1%} 现金留存{CONFIG['cash_reserve']:.1%} "
        f"单笔最多{CONFIG['max_lots']}手 加仓间距{CONFIG['add_atr']} ATR 最多加仓{CONFIG['max_adds']}次"
    )
    print(
        f"[止损预算] 单品种{CONFIG['product_risk']:.2%} 产业链{CONFIG['chain_risk']:.2%} "
        f"组合{CONFIG['portfolio_risk']:.2%} | 日亏暂停{CONFIG['daily_loss']:.2%} | 权益回撤仅供复盘"
    )
    accounts = load_accounts()
    print(f"[V2取数] 已配置 {len(accounts)} 个行情账号")
    config = Config(
        access_key=accounts[0].access_key,
        access_secret=accounts[0].access_secret,
        margin_rate=CONFIG["margin"],
        fee_rate=0.0,
        fee_extra=CONFIG["fee"] / 2,
        save_order_details=False,
        show_progress=False,
    )
    # module 是导入的文件模块，module.V2 是类，加括号才创建本轮策略实例。
    strategy = module.V2()
    # 只有回测才绑定记录器并打开模拟交易分支，策略模块无需反向导入报告。
    strategy.portfolio.report = BacktestReport()
    strategy.backtest_enabled = True
    # 这里的 strategy_cls 接收上面创建的实例。回放期间由引擎调用 on_start、on_tick 等。
    with local_first(engine, accounts, strategy.portfolio.report.download_warnings, prompt_account):
        engine.run(
            config=config,
            strategy_cls=strategy,
            strategy_params=params,
            start_date=REPLAY_FROM,
            end_date=END,
            initial_capital=CONFIG["capital"],
        )
    # 如果 on_stop 已做过汇总，finish 会跳过重复工作。生成 HTML 要等 run 返回。
    strategy.finish()
    try:
        save_report(strategy.portfolio)
    except (OSError, TypeError, ValueError, ArithmeticError) as exc:
        print(f"[V2报告] 生成失败，请检查目录权限和数据。终端汇总仍可用。{exc}")


if __name__ == "__main__":
    # 从 pyStrategy 运行 python reports_v2.py 时进入这里。仅 import 本文件不会启动回测。

    # 点号表示模块层级，对应 self_strategy/V2.py。下一步读上面的 run_backtest。
    run_backtest(import_module("self_strategy.V2"))
