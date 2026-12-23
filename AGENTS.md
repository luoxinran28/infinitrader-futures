# 仓库维护

- 使用中文说明和必要的中文注释。先读 README.md，按问题打开 docs/V1-backtest.md、原始需求或 docs/pythongo-v2.md 中的对应章节。开发机可直接检索 .reference/pythongo-v2 下单个 txt 文件。
- 当前程序为 strategies/futures/20261221_futures_v1.py，保持 UTF-8 单文件可粘贴，只依赖标准库和无限易 PythonGO v2。archive/qmt 用作需求变更对照，旧 F1.py 保留原样，不引入旧终端 API。
- 从 V1 起维护，后续以 V1.1、V1.2、V2 等命名。仓库主文件保留日期前缀，PythonGO 客户端部署时复制为与策略类同名的 V1.py，小版本可用 V1_1.py。PythonLAB 使用原文件名运行。
- 调整信号、撮合或预算时补多空镜像、边界及回报顺序测试。运行 python -m unittest discover -s tests -v，具备 Ruff 时再运行 ruff check strategies tests 和 ruff format --check strategies tests。
- 区分合成验证和真实历史回测。未经明确授权不连接实盘，不提交密钥、账户快照、行情缓存或本地报告。
