# V1 · 无限易商品期货双向波段

主文件为 [20261221_futures_v1.py](strategies/futures/20261221_futures_v1.py)，UTF-8 单文件，类名为 `V1`。同一份源码支持两种使用方式。先看 [Windows 虚拟机安装与加载步骤](docs/V1-setup.md)。

| 需求 | 复制到无限易工作目录的位置 | 启动方式 |
| --- | --- | --- |
| 跑六个月历史，检查委托、成交和风险 | `pyStrategy/20261221_futures_v1.py` | 在该目录执行 `python 20261221_futures_v1.py`，由 PythonLAB 模拟撮合 |
| 在客户端查看行情、账户和持仓 | `pyStrategy/self_strategy/V1.py` | PythonGO 策略管理中加载 V1，只读观察，不提交交易指令 |

客户端不接管账户，不会自动止损。回测只用模拟账本，不读当前交易账户。默认初始权益 100,000 元，评估 2026-06-22 至 2026-12-21 共六个月。尚无真实行情回测结论。

## 在 Windows 上运行

1. 按[官方指南](https://infinitrader.quantdo.com.cn/pythongo_v2/python_install)安装新版无限易、匹配位数的 Python 3.12 或以上版本和配套依赖。打开无限易的「量化 → PythonGO → 策略管理 → 文件夹」，从 `self_strategy` 返回上一级目录 `pyStrategy`，用 VS Code 打开这个目录。
2. 使用 [QuantFair 模拟账户](https://quantfair.quantdo.com.cn/)在[个人中心](https://quantfair.quantdo.com.cn/user/dashboard)申请 AccessKey、AccessSecret，并在[积分兑换](https://quantfair.quantdo.com.cn/user/dashboard#points-redemption)开通回测数据。请在本机使用密钥，勿提交到 Git。
3. 在 **`pyStrategy/20261221_futures_v1.py`** 新建 UTF-8 文件，粘贴策略全文并保存。确认同级有无限易自带的 `pythongo` 目录。回测由脚本启动，无需在客户端创建策略实例。
4. 在 VS Code 中选择已安装依赖的解释器，打开终端执行下面的命令。依次输入两项密钥，输入时终端不显示字符。也可预先设置进程环境变量 `QUANTFAIR_ACCESS_KEY` 和 `QUANTFAIR_ACCESS_SECRET`。

```powershell
python 20261221_futures_v1.py
```

5. 核对控制台的 `[V1启动]`、`[V1交易日]`、`[首仓测算]`。结束后查看 `[V1统计]`、`[V1分组]`、`[V1分段]` 和 `[V1汇总]`。无交易时先排查选月、预热、停板、价差和一手预算。**不要把缺数据时的零成交当成有效回测。**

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
    $env:V1_CASE = $case
    python 20261221_futures_v1.py
}
Remove-Item Env:V1_CASE
```

`CONFIG["log_detail"]` 开启后会输出多空分数、斜率、ATR、ADX 与 ER。`holdings_throttle_min` 控制客户端持仓输出间隔，默认 5 分钟。

查看各组净损益、最大回撤和实际加仓次数。没有发生加仓的样本无法检验加仓效果。详见[计算口径和接入边界](docs/V1-backtest.md)。

## 开发与验证

旧版 [F1.py](strategies/futures/F1.py) 保留供对照。后续只改 V 系列主文件，同一版本部署在两处时需同步复制，客户端还要重载。

- [设计交接稿](docs/20261221-F1-commodity-futures.md)保留原文。[接口索引](docs/pythongo-v2.md)记录与本策略有关的手册章节。
- [QMT 参考版](archive/qmt/)用于核对变更，不参与 V1 的导入、运行及测试。
- 用 VS Code 打开仓库，选择 Python 3.12。下列本地测试仅用标准库和模拟的 PythonGO 回调，无需账户或真实数据。

```bash
python -m unittest discover -s tests -v
```

Git 远端为 `git@github.com:luoxinran28/infinitrader-futures.git`。策略版本遵循 V1、V1.1、V1.2、V2、V3，详见 [AGENTS.md](AGENTS.md)。
