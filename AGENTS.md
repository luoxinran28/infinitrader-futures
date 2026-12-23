# 仓库维护

- 使用中文说明和必要的中文注释。先读 README.md，按问题打开 docs/F1-backtest.md、原始需求或 docs/pythongo-v2.md 中的对应章节。开发机可直接检索 .reference/pythongo-v2 下单个 txt 文件。
- 当前程序为 strategies/futures/F1.py，保持 UTF-8 单文件可粘贴，只依赖标准库和无限易 PythonGO v2。archive/qmt 仅作历史对照，不引入旧终端 API。
- 策略沿用 F1、F1.1、F1.2、F2、F3 等版本名。小版本可用 F1_1.py 与同名类，VERSION 和文档仍写 F1.1。保持策略类名与文件名一致。
- 调整信号、撮合或预算时补多空镜像、边界及回报顺序测试。运行 python -m unittest discover -s tests -v，具备 Ruff 时再运行 ruff check strategies tests 和 ruff format --check strategies tests。
- 区分合成验证和真实历史回测。未经明确授权不连接实盘，不提交密钥、账户快照、行情缓存或本地报告。
