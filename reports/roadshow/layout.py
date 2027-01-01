"""横版 PDF 排版。所有坐标从左上角起算，文字坐标取视觉中心。"""

from __future__ import annotations

import math
import os
import re
from io import BytesIO
from pathlib import Path

from pypdf import PdfReader
from reportlab.lib.colors import HexColor
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFError, TTFont
from reportlab.pdfgen.canvas import Canvas

from .data import ReportError

W, H = 1080, 675
L, R = 46, 1034
INK, SUB, MUT = "#102E42", "#486477", "#536F80"
POS, TEAL, RED = "#00796A", "#087D7A", "#B64A38"
UP, DOWN = "#148776", "#CD6753"
GRID, STEEL, RULE = "#D6E1E5", "#97ACB6", "#BDCFD5"
FILL, SOFT, PALE, CORAL, WHITE = "#F0F5F6", "#E8F3F1", "#E0F2EF", "#FAE8E3", "#FFFFFF"
SERIES = (("#B47825", (5.5, 3.5)), (TEAL, ()), ("#405DAD", (2, 3)), ("#974C7C", (8, 3, 2, 3)))


def register_fonts(font_dir=None):
    """只嵌入所用字形。优先使用与原路演版相同的思源黑体和 Helvetica Neue。"""
    win = Path(os.getenv("WINDIR", "C:/Windows")) / "Fonts"
    mac = Path("/System/Library/Fonts")
    if font_dir:
        dirs = [Path(font_dir)]
    else:
        dirs = [
            Path.home() / "Library/Fonts",
            Path("/Library/Fonts"),
            win,
            Path.home() / ".local/share/fonts",
            Path("/usr/share/fonts/truetype/noto"),
        ]
    candidates = [(p / "NotoSansSC-Regular.ttf", p / "NotoSansSC-Bold.ttf", 0) for p in dirs]
    if not font_dir:
        candidates.extend(
            [
                (win / "msyh.ttc", win / "msyhbd.ttc", 0),
                (mac / "STHeiti Light.ttc", mac / "STHeiti Medium.ttc", 1),
            ]
        )
    for regular, bold, idx in candidates:
        if not regular.is_file() or not bold.is_file():
            continue
        try:
            for key, path in [("cn", regular), ("cb", bold)]:
                pdfmetrics.registerFont(TTFont(key, str(path), subfontIndex=idx))
            break
        except (OSError, TTFError):
            continue
    else:
        raise ReportError(
            "缺少简体中文字体。请用 --font-dir 指定含 NotoSansSC-Regular.ttf 和 NotoSansSC-Bold.ttf 的目录。"
        )
    helvetica = mac / "HelveticaNeue.ttc"
    if helvetica.is_file():
        for key, num in (("r", 0), ("b", 1), ("m", 10)):
            pdfmetrics.registerFont(TTFont(key, str(helvetica), subfontIndex=num))
    else:
        for key, weight in (("r", "cn"), ("m", "cn"), ("b", "cb")):
            pdfmetrics.registerFont(
                TTFont(key, str(bold if weight == "cb" else regular), subfontIndex=idx)
            )


def width(s, fs=13, f="cn"):
    return pdfmetrics.stringWidth(str(s), f, fs)


def tone(v):
    return POS if v > 0 else RED if v < 0 else INK


def cell(s, c=INK, f="m"):
    return str(s), c, f


def name_cell(s):
    return cell(s, INK, "cn")


def nice_step(value):
    if value <= 0:
        return 1
    base = 10 ** math.floor(math.log10(value))
    return next(f * base for f in (1, 2, 2.5, 3, 4, 5, 6, 8, 10) if f * base >= value - 1e-10 * base)


def axis(values, standard, *, padding=0.3):
    """常用区间保持相同刻度。超出范围或振幅过小时按数量级重排。"""
    v = [0] + [x for x in values if x is not None]
    low, high = min(v), max(v)
    lo, hi, ticks = standard
    span = high - low
    if lo <= low and high <= hi and span >= (hi - lo) * 0.42:
        return standard
    step = nice_step(span / 5)
    if not span:
        return -1, 1, [-1, 0, 1]
    bottom = math.floor(low / step + 0.00000001)
    top = math.ceil(high / step - 0.00000001)
    ticks = [j * step for j in range(bottom, top + 1)]
    return ticks[0] - step * padding, ticks[-1] + step * padding, ticks


def tick(value):
    return f"{value:.6f}".rstrip("0").rstrip(".") or "0"


def verify(blob, expected):
    """逐页校对文字，并拒绝附件、交互对象、未嵌入的字体及不应披露的内容。"""
    pdf = PdfReader(BytesIO(blob), strict=True)
    disallowed = {"/OpenAction", "/Names", "/AcroForm", "/AA", "/OCProperties", "/Metadata", "/AF"}
    if (
        len(pdf.pages) != len(expected)
        or len(pdf.outline) != len(expected)
        or disallowed.intersection(pdf.root_object)
        or pdf.is_encrypted
    ):
        raise ReportError("PDF 结构检查未通过。")
    compact = lambda s: re.sub(r"\s+", "", s)
    text = str(pdf.metadata) + "".join(b["/Title"] for b in pdf.outline)
    for i, (page, labels) in enumerate(zip(pdf.pages, expected), 1):
        content = page.extract_text()
        text += content
        if (
            compact(content) != compact("".join(labels))
            or "历史回测" not in content
            or "/Annots" in page
            or "/AA" in page
            or "/XObject" in page["/Resources"]
        ):
            raise ReportError(f"第 {i} 页文字或页面对象检查未通过。")
        for ref in page["/Resources"]["/Font"].values():
            font = ref.get_object()
            if "/ToUnicode" not in font or "/FontFile2" not in font["/FontDescriptor"]:
                raise ReportError("字体嵌入不完整。")
    if re.search(
        r"事件明细|信号|策略|交易明细|成交|买卖|转向|风控|方向分|首仓|首价|加仓|开仓|盘口|排序分|保护价|阈值|"
        r"预算|止损|手数|保证金|分钟|委托|参数|触发|退出原因|主力|预热|method|ATR\b|ADX\b|report-data|"
        r"settings|<script|\.html|/Users/|[a-z]:\\|https?://|(?:au|ag|ru|jd|p)\d{4}",
        compact(text),
        re.IGNORECASE,
    ):
        raise ReportError("PDF 包含不应披露的内容，未写入文件。")


class Layout:
    def __init__(self, report, pages, font_dir):
        register_fonts(font_dir)
        self.report = report
        self.pages = pages
        self.labels = []
        self.buffer = BytesIO()
        self.pdf = Canvas(
            self.buffer,
            pagesize=(W, H),
            pageCompression=1,
            lang="zh-CN",
            initialFontName="cn",
            initialFontSize=11,
            initialLeading=15,
        )
        self.dates = f"{report.days[0].day:%Y.%m.%d}  -  {report.days[-1].day:%Y.%m.%d}"
        self.pdf.setTitle(f"{report.title} | 历史回测 | {self.dates.replace('  -  ', ' - ')}")
        self.pdf.setAuthor("")
        self.pdf.setCreator("组合业绩报告")
        self.pdf.setSubject("组合表现、月度损益与收益贡献")
        self.pdf.setKeywords("")
        self.pdf._doc.info.producer = "PDF"
        self.pdf.setViewerPreference("DisplayDocTitle", "true")

    def finish(self):
        self.pdf.save()
        blob = self.buffer.getvalue()
        verify(blob, self.labels)
        return blob

    def text(self, x, y, s, fs=13, f="cn", ink=INK, align="left", limit=None):
        s = str(s)
        if not s:
            return x
        if any(ord(ch) not in pdfmetrics.getFont(f).face.charWidths for ch in s):
            raise ReportError("所选字体存在缺字，请更换字体。")
        tw = width(s, fs, f)
        if limit and tw > limit:
            fs *= limit / tw
            tw = limit
        x -= {"left": 0, "right": 1, "center": 0.5}[align] * tw
        if x < 0 or x + tw > W or y < fs / 2 or y > H - fs / 2 or fs < 8:
            raise ReportError(f"第 {len(self.labels)} 页内容超出版面，请调整显示范围。")
        for xx, yy, w, h in self.boxes:
            if abs(y - yy) < (fs + h) * 0.44 and min(x + tw, xx + w) > max(x, xx) + 0.1:
                raise ReportError(f"第 {len(self.labels)} 页的文字在 ({x:.0f}, {y:.0f}) 处重叠。")
        self.boxes.append((x, y, tw, fs))
        self.labels[-1].append(s)
        baseline = H - y - fs * (0.373 if f in ("cn", "cb") else 0.351)
        self.pdf.setFillColor(HexColor(ink))
        self.pdf.setFont(f, fs)
        self.pdf.drawString(x, baseline, s)
        return x + tw

    def right(self, x, y, s, fs=13, f="cn", ink=INK, limit=None):
        return self.text(x, y, s, fs, f, ink, "right", limit)

    def mid(self, x, y, s, fs=13, f="cn", ink=INK, limit=None):
        return self.text(x, y, s, fs, f, ink, "center", limit)

    def rect(self, x, y, w, h, c):
        self.pdf.setFillColor(HexColor(c))
        self.pdf.rect(x, H - y - h, w, h, fill=1, stroke=0)

    def line(self, x1, y1, x2, y2, c=GRID, lw=0.7, dash=()):
        self.pdf.saveState()
        self.pdf.setStrokeColor(HexColor(c))
        self.pdf.setLineWidth(lw)
        if dash:
            self.pdf.setDash(dash)
        self.pdf.line(x1, H - y1, x2, H - y2)
        self.pdf.restoreState()

    def path(self, points, c, lw=2, dash=(), fill=False):
        p = self.pdf.beginPath()
        p.moveTo(points[0][0], H - points[0][1])
        for x, y in points[1:]:
            p.lineTo(x, H - y)
        self.pdf.saveState()
        if fill:
            p.close()
            self.pdf.setFillColor(HexColor(c))
            self.pdf.drawPath(p, stroke=0, fill=1)
        else:
            self.pdf.setStrokeColor(HexColor(c))
            self.pdf.setLineJoin(1)
            self.pdf.setLineCap(1)
            self.pdf.setLineWidth(lw)
            if dash:
                self.pdf.setDash(dash)
            self.pdf.drawPath(p, stroke=1, fill=0)
        self.pdf.restoreState()

    def dot(self, x, y, c=TEAL, r=3.9):
        self.pdf.setFillColor(HexColor(c))
        self.pdf.setStrokeColor(HexColor(WHITE))
        self.pdf.setLineWidth(1.3)
        self.pdf.circle(x, H - y, r, stroke=1, fill=1)

    def header(self, title):
        self.labels.append([])
        self.boxes = []
        page = len(self.labels)
        key = f"part{page}"
        self.pdf.bookmarkPage(key)
        self.pdf.addOutlineEntry(title, key, 0, False)
        self.rect(L, 26, 4, 26, TEAL)
        self.text(L + 16, 38, title, 26, "cb", limit=505)
        self.right(R, 39, f"{page:02} / {self.pages:02}", 13, "m", SUB)
        self.line(R - 70, 30, R - 70, 49, RULE, 1)
        self.right(R - 90, 39, self.dates, 13, "m", SUB)
        xr = R - 90 - width(self.dates, 13, "m")
        self.right(xr - 21, 38, "历史回测", 13, "cb", TEAL)
        context = self.report.name if page > 1 else f"{len(self.report.days)} 个交易日"
        self.right(xr - 92, 38, context, 13, "cn", SUB, limit=185)
        self.line(L, 72, R, 72, RULE, 1)

    def note(self, s, y=646, rx=""):
        self.text(L, y, s, 11.7, "cn", SUB, limit=R - L - width(rx, 11.7) - 22)
        if rx:
            self.right(R, y, rx, 11.7, "cn", SUB)

    def section(self, x, y, s, unit=""):
        edge = self.text(x, y, s, 16, "cb")
        if unit:
            self.text(edge + 11, y + 1, unit, 12, "cn", MUT)

    def legend(self, items, edge, y):
        for name, c, typ in reversed(items):
            edge -= width(name, 12.3, "cn")
            self.text(edge, y, name, 12.3, "cn", SUB)
            if typ == "box":
                self.rect(edge - 17, y - 4.7, 9.4, 9.4, c)
                edge -= 17
            else:
                self.line(edge - 32, y, edge - 7, y, c, 2.3, typ)
                edge -= 32
            edge -= 24

    def kpis(self, items, starts, fs):
        top = 91
        for i, ((label, fig, caption, c), x) in enumerate(zip(items, starts)):
            limit = starts[i + 1] - x - 32 if i + 1 < len(starts) else R - x
            if i:
                self.line(x - 23, top + 3, x - 23, top + (70 if caption else 51), GRID, 0.85)
            self.text(x, top + 7, label, 13, "cn", SUB, limit=limit)
            self.text(x, top + 37, fig, fs, "b", c, limit=limit)
            if caption:
                self.text(x, top + 66, caption, 12, "cn", SUB, limit=limit)

    def keynum(self, x, y, label, value, c=INK, detail=""):
        self.text(x, y, label, 12.4, "cn", SUB, limit=R - x)
        self.text(x, y + 25, value, 20.7, "b", c, limit=R - x)
        if detail:
            self.text(x, y + 48, detail, 11.9, "cn", MUT)

    def table(
        self,
        top,
        headers,
        rows,
        xs,
        rowh,
        hh,
        totals=(),
        left=(0,),
        size=13.8,
        headsize=12,
        custom=None,
        lines=(),
    ):
        self.rect(L, top, R - L, hh, FILL)

        def draw(j, cy, s, fs, f, c):
            prior = xs[j - 1] if j and j - 1 not in left else L
            limit = (xs[j] - prior - 10) if j not in left else None
            self.text(xs[j], cy, s, fs, f, c, "left" if j in left else "right", limit)

        for j, h in enumerate(headers):
            draw(j, top + hh / 2, h, headsize, "cn", SUB)
        y = top + hh
        for i, row in enumerate(rows):
            if i in totals:
                self.rect(L, y, R - L, rowh, SOFT)
            if i in lines:
                self.line(L, y, R, y, RULE, 0.95)
            for j, z in enumerate(row):
                if z is None:
                    continue
                s, c, f = z if isinstance(z, tuple) else cell(z)
                if i in totals:
                    f = {"m": "b", "cn": "cb", "r": "b"}.get(f, f)
                draw(j, y + rowh / 2, s, size if f not in ("cn", "cb") else size - 0.6, f, c)
            if custom:
                custom(i, y + rowh / 2)
            y += rowh
            if i + 1 not in totals and i + 1 not in lines:
                self.line(L, y, R, y, GRID, 0.65)


class Plot:
    def __init__(self, layout, box, scale):
        self.layout = layout
        self.l, self.t, self.r, self.b = box
        self.lo, self.hi, self.ticks = scale
        self.days = layout.report.days

    def x(self, i):
        return self.l + (self.r - self.l) * (i / (len(self.days) - 1) if len(self.days) > 1 else 0.5)

    def y(self, v):
        return self.b - (self.b - self.t) * (v - self.lo) / (self.hi - self.lo)

    def grid(self, fmt=tick, fmt2=None, size=11.5):
        for z in self.ticks:
            y = self.y(z)
            self.layout.line(self.l, y, self.r, y, STEEL if z == 0 else GRID, 0.9 if z == 0 else 0.65)
            self.layout.right(self.l - 11, y, fmt(z), size, "r", MUT, limit=self.l - 21)
            if fmt2:
                self.layout.text(self.r + 11, y, fmt2(z), size, "r", MUT, limit=52)

    def times(self, y):
        n = len(self.days)
        count = min(n, 8)
        multi = self.days[0].day.year != self.days[-1].day.year
        for k in range(count):
            j = round((n - 1) * k / max(1, count - 1))
            stamp = self.days[j].day.strftime("%y.%m.%d" if multi else "%m.%d")
            self.layout.mid(self.x(j), y, stamp, 11.5, "r", MUT)

    def series(self, values, c=TEAL, lw=2.25, dash=(), area=None, base=0):
        points = []
        for i, v in enumerate([*values, None]):
            if v is not None:
                points.append((self.x(i), self.y(v)))
                continue
            if not points:
                continue
            if area:
                self.layout.path(
                    points + [(points[-1][0], self.y(base)), (points[0][0], self.y(base))],
                    area,
                    fill=True,
                )
            self.layout.path(points, c, lw, dash)
            if len(points) == 1 or i == len(values):
                self.layout.dot(*points[-1], c, 4.1)
            points = []
