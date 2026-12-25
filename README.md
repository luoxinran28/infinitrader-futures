# V1 · 无限易商品期货双向波段

V1 采用三个 UTF-8 文件，PythonGO 与 PythonLAB 共用同一份策略和参数。首次部署见 [Windows 安装与加载步骤](docs/V1-setup.md)。

只看交易规则，先读 [V1 策略说明（基金经理版）](docs/V1-strategy-guide.md)：用一页说清多空判断、开平仓、退出原因和调参方向。开发时想从源码理解程序如何运行，再看 [V1 开发者参考](docs/V1-code-guide.md)，从两个入口跟踪一笔行情怎样变成观察提示或模拟成交。

| 仓库文件 | Windows 部署位置 | 用途 |
| --- | --- | --- |
| [configs_v1.py](strategies/futures/20261221_v1/configs_v1.py) | `pyStrategy/configs_v1.py` | 共用品种、日期、信号、预算及回测方案 |
| [strategies_v1.py](strategies/futures/20261221_v1/strategies_v1.py) | `pyStrategy/self_strategy/V1.py` | 共享策略类、指标、模拟账本和只读观察 |
| [reports_v1.py](strategies/futures/20261221_v1/reports_v1.py) | `pyStrategy/reports_v1.py` | 仅 PythonLAB 需要，负责启动回测、采集复盘数据和绘图 |

客户端不接管账户，不会自动止损。回测只用模拟账本，不读当前交易账户。默认初始权益 1,000,000 元，评估 2026-06-22 至 2026-12-21 共六个月。PythonLAB 回测结束后自动生成离线交互报告。

## 在 Windows 上运行

1. 按[官方指南](https://infinitrader.quantdo.com.cn/pythongo_v2/python_install)安装新版无限易、匹配位数的 Python 3.12 或以上版本和配套依赖。打开无限易的「量化 → PythonGO → 策略管理 → 文件夹」，从 `self_strategy` 返回上一级目录 `pyStrategy`，用 VS Code 打开这个目录。
2. 使用 [QuantFair 模拟账户](https://quantfair.quantdo.com.cn/)在[个人中心](https://quantfair.quantdo.com.cn/user/dashboard)申请 AccessKey、AccessSecret，并在[积分兑换](https://quantfair.quantdo.com.cn/user/dashboard#points-redemption)开通回测数据。请在本机使用密钥，勿提交到 Git。
3. 按上表放置三个文件，保留无限易自带的 `pythongo` 目录。仅用 PythonGO 时只需前两个文件，在策略管理中加载 V1。回测无需创建客户端实例。
4. 在 VS Code 中选择已安装依赖的解释器，打开终端执行下面的命令。依次输入两项密钥，输入时终端不显示字符。也可预先设置进程环境变量 `QUANTFAIR_ACCESS_KEY` 和 `QUANTFAIR_ACCESS_SECRET`。

```powershell
python reports_v1.py
```

5. 先看 `[V1缓存目录]`、`[V1缓存]` 和 `[V1查询]`。本地已有的非空 Tick CSV 直接复用，只有缺文件的日期段才查询 Tick 清单。详见[缓存和下载日志](docs/V1-code-guide.md#pythonlab-怎样复用-tick-文件)。
6. 看到 `[V1逐日回放]` 后，程序每次只加载一个自然日的候选合约行情，跨日连续保留账户和指标。详见[逐日回放](docs/V1-code-guide.md#为什么按自然日加载按交易日结算)。核对控制台的 `[V1启动]`、`[V1交易日]`、`[首仓测算]`。结束后查看 `[V1统计]`、`[V1分组]`、`[V1分段]` 和 `[V1汇总]`。无交易时先排查选月、预热、停板、价差和一手预算。**不要把缺数据时的零成交当成有效回测。**
7. 默认浏览器会打开 `[V1报告]` 后的文件。每次回测独立保存到 `pyStrategy/backtest_reports/`，文件名含版本、方案和时间。报告可离线查看，直接复制 HTML 即可分享。报告包含模拟成交和参数，请自行决定分享范围。只读客户端不生成报告。

[官方回测教程](https://infinitrader.quantdo.com.cn/pythongo_v2/backtesting/usage)要求入口与 `pythongo` 同级，使用实际月份的 Tick。默认按下表配置 24 个实际月份，回测在符合交割和流动性要求的月份中，每品种只选上一交易日累计成交量最大的合约。其他月份仍需读取行情，用于比较成交量、独立预热和管理旧仓。按[数据额度说明](https://infinitrader.quantdo.com.cn/pythongo_v2/backtesting/data)，请在启动前核对 QuantFair 剩余额度。含预热按 24 个合约、约 156 个工作日粗估约 3,750 合约日，实际取决于交易日、挂牌时间及已缓存数据。

| 品种 | 交易所 | 回测候选月份 | 夜盘结束 | 每手每跳（元） |
| --- | --- | --- | --- | --- |
| 黄金 au | SHFE | 2608、2610、2612、2702、2704 | 次日 02:30 | 20 |
| 天然橡胶 ru | SHFE | 2609、2701、2705 | 23:00 | 50 |
| 铜 cu | SHFE | 2608 至 2702 逐月 | 次日 01:00 | 50 |
| 铁矿石 i | DCE | 2609、2701、2705 | 23:00 | 50 |
| 豆粕 m | DCE | 2609、2701、2705 | 23:00 | 10 |
| 鸡蛋 jd | DCE | 2609、2701、2705 | 无夜盘 | 10 |

合约规格和交易时段参考[东亚期货品种基础](https://www.eafutures.com/pzjc)。候选月份是研究配置，不能保证每月都有可用数据。初始资金 100 万元，首仓保证金上限 5 万元，单品种风险预算 3,000 元。保证金率统一假设 15%，黄金、铜可能因一手超预算而无成交。检查「首仓测算」和报告「品种对比」中的容量分布。PythonGO 读取所选账户的实际资金，配置不会改变账户余额。

## 研究参数与对照

「买卖与转向」可按实际合约和交易月查看买入、卖出、小时方向和多空评分。报告的「资金曲线」可拖动日期联查权益、收益、当日盈亏与回撤。「品种对比」和「多空分析」按组合本金拆分贡献，并提供同一品种的换月行情基准。「信号分析」可筛选品种和方向，「交易明细」点击合约即可查看每笔成交。详见[复盘口径](docs/V1-backtest.md#离线交互报告)。

批量跑对照组时可先在 PowerShell 中设置 `$env:V1_OPEN_REPORT = '0'`，保留报告并关闭自动打开。恢复默认使用 `Remove-Item Env:V1_OPEN_REPORT`。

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
    python reports_v1.py
}
Remove-Item Env:V1_CASE
```

`CONFIG["log_detail"]` 开启后会输出多空分数、斜率、ATR、ADX 与 ER。`holdings_throttle_min` 控制客户端持仓输出间隔，默认 5 分钟。

查看各组净损益、最大回撤和实际加仓次数。没有发生加仓的样本无法检验加仓效果。详见[计算口径和接入边界](docs/V1-backtest.md)。

## 开发与验证

旧版 [F1.py](strategies/futures/20261221_v1/F1.py) 保留供对照。只改策略时，替换 `self_strategy/V1.py` 一处即可。PythonGO 暂停后重载，PythonLAB 下次启动读取同一文件。只改报告时无需重载客户端。

- [设计交接稿](docs/20261221-F1-commodity-futures.md)保留原文。[接口索引](docs/pythongo-v2.md)记录与本策略有关的手册章节。
- [QMT 参考版](archive/qmt/)用于核对变更，不参与 V1 的导入、运行及测试。
- 用 VS Code 打开仓库，选择 Python 3.12。下列本地测试仅用标准库和模拟的 PythonGO 回调，无需账户或真实数据。

```bash
python -m unittest discover -s tests -v
```

Git 远端为 `git@github.com:luoxinran28/infinitrader-futures.git`。策略版本遵循 V1、V1.1、V1.2、V2、V3，详见 [AGENTS.md](AGENTS.md)。
