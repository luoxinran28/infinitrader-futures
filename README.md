# F1 · 无限易商品期货回测

复制 [F1.py](strategies/futures/F1.py) 全文即可。文件内包含策略、参数和 PythonLAB 启动入口，仅适用于历史回测。账户初始权益 100,000 元，默认评估 2026-06-22 至 2026-12-21 共六个月。尚无真实行情回测结论。

## 在 Windows 上运行

1. 按[官方指南](https://infinitrader.quantdo.com.cn/pythongo_v2/python_install)安装新版无限易、匹配位数的 Python 3.12 或以上版本和配套依赖。打开无限易的「量化 → PythonGO → 策略管理 → 文件夹」，从 `self_strategy` 返回上一级目录 `pyStrategy`，用 VS Code 打开这个目录。
2. 使用 [QuantFair 模拟账户](https://quantfair.quantdo.com.cn/)在[个人中心](https://quantfair.quantdo.com.cn/user/dashboard)申请 AccessKey、AccessSecret，并在[积分兑换](https://quantfair.quantdo.com.cn/user/dashboard#points-redemption)开通回测数据。请在本机使用密钥，勿提交到 Git。
3. 在 **`pyStrategy/F1.py`** 新建 UTF-8 文件，粘贴策略全文并保存。确认同级有无限易自带的 `pythongo` 目录。回测由脚本启动，无需在客户端创建策略实例。
4. 在 VS Code 中选择已安装依赖的解释器，打开终端执行下面的命令。依次输入两项密钥，输入时终端不显示字符。也可预先设置进程环境变量 `QUANTFAIR_ACCESS_KEY` 和 `QUANTFAIR_ACCESS_SECRET`。

```powershell
python F1.py
```

5. 核对控制台的 `[F1启动]`、`[F1交易日]`、`[F1测算]`。结束后查看 `[F1统计]`、`[F1分组]`、`[F1分段]` 和 `[F1汇总]`。无交易时先排查选月、预热、停板、价差和一手预算。**不要把缺数据时的零成交当成有效回测。**

[官方回测教程](https://infinitrader.quantdo.com.cn/pythongo_v2/backtesting/usage)要求入口与 `pythongo` 同级，使用实际月份的 Tick。默认六个合约为大商所玉米、豆粕各 2609、2701、2705，另可在 `PRODUCTS` 打开螺纹钢。按[数据额度说明](https://infinitrader.quantdo.com.cn/pythongo_v2/backtesting/data)，每合约每交易日计一次，首次免费额度为 1,000 次，已获取的同合约同交易日可复用。含预热的六个合约按每周五个工作日粗估约 940 次，实际以平台计数和账户余额为准。扩展到九个合约可能超过免费额度。

## 研究参数与对照

| 设置 | 默认行为 |
| --- | --- |
| `REPLAY_FROM` | 2026-05-18 开始送入数据，交易开始前只预热。平台整体统计可能包含这段空仓期 |
| `START`、`END` | 按 Tick 的交易日过滤，含 2026-06-22，不含 2026-12-22。改区间时同步修改预热日期、样本分界和候选月份 |
| `OUT_OF_SAMPLE` | 2026-11-22 起单列末月表现，保留跨段持仓，不重新分配本金 |
| `CONFIG` | 15% 保证金、双边每手 4 元手续费、每边 1 跳风险预留，均为研究假设 |
| `TERMS` | 可按交易日和实际合约覆盖多空保证金、手续费、退出日与单笔上限，示例见代码注释 |

基准为递减加仓与组合保证金上限 25%。要分别跑不加仓、30% 组合上限、成本压力和基准四组，在同一目录的 PowerShell 终端运行下列命令。每次会启动独立进程。压力组将保证金率调至 20%、双边费调至 8 元、每边容忍度调至 2 跳。

```powershell
foreach ($case in 'no_add', 'margin30', 'stress', 'base') {
    $env:F1_CASE = $case
    python F1.py
}
Remove-Item Env:F1_CASE
```

查看各组净损益、最大回撤和实际加仓次数。没有发生加仓的样本无法检验加仓效果。详见[计算口径和接入边界](docs/F1-backtest.md)。

## 开发与验证

- [设计交接稿](docs/20261221-F1-commodity-futures.md)保留原文。[接口索引](docs/pythongo-v2.md)记录与本策略有关的手册章节。
- [旧 QMT 版](archive/qmt/)仅供历史对照，不参与 F1 的导入、运行及测试。
- 用 VS Code 打开仓库，选择 Python 3.12。下列本地测试仅用标准库和模拟的 PythonGO 回调，无需账户或真实数据。

```bash
python -m unittest discover -s tests -v
```

Git 远端为 `git@github.com:luoxinran28/infinitrader-futures.git`。策略版本遵循 F1、F1.1、F1.2、F2、F3，详见 [AGENTS.md](AGENTS.md)。
