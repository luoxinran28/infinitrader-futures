"""在仓库根目录执行 python3 -m reports.roadshow reports/文件名.html。"""

import argparse
import os
import sys
from importlib.util import find_spec
from itertools import count
from pathlib import Path

from .data import ReportError, load_report

PDF_DIR = Path(__file__).resolve().parents[1] / "pdf"


def write_pdf(blob, target, *, auto_number):
    """同一组合和区间可能有多次回测，默认顺延编号，显式指定文件时拒绝覆盖。"""
    if target.suffix.lower() != ".pdf":
        raise ReportError("输出文件名需要以 .pdf 结尾。")
    target.parent.mkdir(parents=True, exist_ok=True)
    for i in count(1):
        name = target if i == 1 else target.with_name(f"{target.stem}_{i}.pdf")
        try:
            handle = name.open("xb")
        except FileExistsError:
            if auto_number:
                continue
            raise ReportError("输出文件已存在，请用 -o 指定另一个文件名。") from None
        try:
            with handle:
                handle.write(blob)
        except OSError:
            name.unlink(missing_ok=True)
            raise
        return name


def main():
    parser = argparse.ArgumentParser(
        prog="python3 -m reports.roadshow", description="从指定 V2 历史回测 HTML 离线导出脱敏路演 PDF。"
    )
    parser.add_argument("html", type=Path, help="本地 HTML 文件")
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "-o", "--output", type=Path, help="指定新的 PDF 路径，默认在 reports/pdf/ 自动命名"
    )
    group.add_argument("--check", action="store_true", help="仅在内存中排版和核验，不写文件")
    parser.add_argument(
        "--font-dir", type=Path, help="含 NotoSansSC-Regular.ttf、NotoSansSC-Bold.ttf 的目录"
    )
    args = parser.parse_args()
    if not all(find_spec(name) for name in ("reportlab", "pypdf")):
        # macOS 的系统 Python 常无 PDF 依赖。允许使用已安装的 Codex Python，全程离线。
        bundled = (
            Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/python/bin/python"
        )
        if bundled.is_file() and not bundled.samefile(sys.executable):
            os.execv(str(bundled), [str(bundled), "-m", "reports.roadshow", *sys.argv[1:]])
        parser.error("请先安装 reports/roadshow/requirements.txt 中的依赖。")
    from .pages import render

    try:
        report = load_report(args.html)
        blob = render(report, args.font_dir)
        if args.check:
            print("通过：数据核对、排版、字体、文字和脱敏检查，未写文件。")
        else:
            target = args.output or PDF_DIR / report.filename
            print(write_pdf(blob, target, auto_number=args.output is None))
    except (ReportError, OSError) as exc:
        parser.exit(1, f"未导出：{exc}\n")


if __name__ == "__main__":
    main()
