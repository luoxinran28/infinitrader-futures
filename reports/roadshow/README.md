# 基金路演 PDF

在仓库根目录运行一条命令。把示例路径换成用户指定的 V2 HTML 即可。

```bash
python3 -m reports.roadshow reports/V2_au_ru_20261229_220455_923821.html
```

- 成功时只输出 PDF 路径。默认写入 `reports/pdf/`，同名依次加 `_2`、`_3`。只交付生成的 PDF，保留原 HTML 和已交付版本。
- `-o 路径.pdf` 指定新文件，拒绝覆盖。`--check` 在内存完成全部排版与校验，不落盘。两者二选一。
- AI 复用时不必读取整份 HTML、运行策略、补行情或重写排版。若报数据不一致或告警，先核对原报告，不要删除告警绕过检查。

## 环境

推荐 Python 3.12。优先使用当前 Python。缺少依赖时会尝试本机已安装的 Codex Python。首次独立安装可在单独的虚拟环境中执行 `python -m pip install -r reports/roadshow/requirements.txt`。Windows 将示例的 `python3` 换成 `python`。

中文优先使用 Noto Sans SC，另支持 macOS 黑体和 Windows 微软雅黑。可加 `--font-dir 字体目录` 指向含 `NotoSansSC-Regular.ttf` 和 `NotoSansSC-Bold.ttf` 的文件夹。工具不下载字体、不联网，不需要 PythonGO 或账户。

## 输出约定

- 双品种原版为六页横版矢量图表，含总览、资金曲线与回撤、月度损益、品种表现、多空贡献与已平盈亏分布。四品种和跨期长报告会自动分页。
- 仅提取 `script#report-data` 的 JSON。保留历史回测标识、期末未平提示和分段损益。多空贡献取月末汇总，胜率只计完整交易。跳过事件明细、`footer#method`、信号分析、逐笔成交、买卖点、参数和注释，不嵌入源网页。
- `data.py` 管品种白名单与核账，`pages.py` 定义各页，`layout.py` 负责字体、绘图和导出前检查。版式变更后用 `pdftoppm -scale-to 1350 -png 文件.pdf 临时目录/页` 看图核对，不将 PDF 或预览图提交到仓库。
