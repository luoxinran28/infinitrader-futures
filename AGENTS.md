# 仓库维护

- 使用中文说明和必要的中文注释。先读 README.md，按问题打开 docs/V1-backtest.md、原始需求或 docs/pythongo-v2.md 中的对应章节。开发机可直接检索 .reference/pythongo-v2 下单个 txt 文件。
- 当前策略为 `strategies/20261229_v2/strategies_v2.py`，V2 方案 B 已确认。使用 UTF-8 编码，按版本维护配置、策略、报告和取数模块，只依赖标准库和无限易 PythonGO v2。保留 V1 与旧 F1.py 原样，archive/qmt 用作需求变更对照，不引入旧终端 API。
- 用户需要历史回测时，默认在仓库根目录运行 `python tests/replay_v2.py --v2-only --cpu-limit 75 --save`。只用本地 Tick，按当前分组、单进程、V2 方案 B 常规撮合回放，单核平均占用目标为 75%。仅在用户明确要求对照时使用 `--compare`，需要平台复核时再使用 PythonLAB。日常代码验证用合成测试，无需自动回放整段历史。
- 后续在 `strategies/futures/YYYYMMDD_v版本/` 下按版本独立保存 `strategies_v版本.py`、`configs_v版本.py` 和 `reports_v版本.py`，日期只写在目录名中。版本后缀小写，点改为下划线，例如 V1.1 使用 `YYYYMMDD_v1_1/strategies_v1_1.py`，V2 使用 `YYYYMMDD_v2/strategies_v2.py`。同步更新模块引用、测试、编辑器路径和部署说明。
- Windows 部署时配置与报告保留文件名，放在 pyStrategy 根目录。策略复制到 self_strategy 并改为与策略类同名的 V1.py（小版本可用 V1_1.py）。PythonLAB 运行根目录的报告入口并导入同一份策略。PythonGO 只加载策略和配置。
- 调整信号、撮合或预算时补多空镜像、边界及回报顺序测试。运行 python -m unittest discover -s tests -v，具备 Ruff 时再运行 ruff check strategies tests 和 ruff format --check strategies tests。
- 区分合成验证和真实历史回测。未经明确授权不连接实盘，不提交密钥、账户快照、行情缓存或本地报告。
- 导出基金路演 PDF 时，在根目录执行 `python3 -m reports.roadshow <指定的HTML路径>`，交付命令返回的 `reports/pdf/` 下的 PDF。工具自动脱敏并核对结果，无需把原 HTML 输入上下文或重写脚本。用法见 `reports/roadshow/README.md`。
