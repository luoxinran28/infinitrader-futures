# 将 V1 加入无限易

## 先选环境

推荐在 Mac 上维护代码，在 Windows 虚拟机里安装无限易 PythonGO Beta x64 和 Windows x64 版 Python 3.12。所有操作均在模拟通道验证。若只做历史回测，可直接使用 PythonLAB，无需创建交易实例。

- [官方模拟版下载页](https://infinitrader.quantdo.com.cn/download)提供 macOS 客户端。[旧版手册的下载页](https://infinitrader.quantdo.com.cn/docs/usage/a1_download.html)仍写没有 Mac 版，两处资料存在差异。本机的「无限易模拟」使用 Wine 环境，随附的 PythonGO 核心与 PythonLAB 行情扩展为 Windows x64 二进制，macOS 原生 Python 不能直接加载。没有在 Wine 内验证完整 Python 环境。
- [PythonGO 客户端说明](https://infinitrader.quantdo.com.cn/pythongo_v2/client)列出模拟版、实盘稳定版和 Beta。Beta 更新较快，兼有模拟和实盘通道。x64 表示体系架构，与使用哪个账户无关。若只用模拟，Windows 64 位模拟版也是选项。
- Apple 芯片的 Mac 若运行 Windows 11 ARM，可使用[微软的 x64 应用仿真](https://learn.microsoft.com/en-us/windows/arm/apps-on-arm-x86-emulation)。选择 x64 客户端和 x64 Python，避免混装 ARM64 Python。仿真支持不保证每个插件都兼容，先做下方导入检查。
- [无限易规则变更说明](https://infinitrader.quantdo.com.cn/docs/rules.html)涉及程序化客户端权限。实盘权限向期货公司核实。V1 只提供历史模拟撮合和客户端只读观察。

## 一次性准备

1. 在 Windows 中按[环境安装指南](https://infinitrader.quantdo.com.cn/pythongo_v2/python_install)安装官方 x64 Python 3.12 环境及其配套依赖。使用 Windows 里的 Python 和无限易自带的 `pythongo` 目录。
2. 登录模拟通道，点「量化 → PythonGO」，打开策略引擎开关。在设置中选择同一个 Python 解释器，切换后重启无限易。将 Windows 时区设为北京时间并检查系统时间。
3. 在「策略管理 → 文件夹」打开 `self_strategy`，返回上一级 `pyStrategy`。用 Windows 资源管理器地址栏输入 `powershell` 并回车，确认终端就在该目录。详见[官方工作目录示例](https://infinitrader.quantdo.com.cn/pythongo_v2/tutorial/first_strategy)。
4. 执行下面的检查。第一条应显示选用的 Windows Python 路径及包含 `AMD64` 的版本信息，第二条应输出 `PythonLAB OK`。如果失败，先核对目录、解释器、位数和依赖。不要从网上安装同名第三方包。

```powershell
python -c "import sys; print(sys.executable, sys.version)"
python -c "from pythongo.base import BaseStrategy; from pythongo.backtesting.engine import run; print('PythonLAB OK')"
```

## 部署文件

只想了解交易规则，请看 [V1 策略说明（基金经理版）](V1-strategy-guide.md)。想了解为什么策略文件要改名、两个入口如何读取同一份配置，请看 [V1 开发者参考](V1-code-guide.md)。

将仓库 `strategies/futures/20261221_v1/` 下的三个文件按以下布局放置，仅将 `strategies_v1.py` 另存为 `V1.py`。请先备份 Windows 中自行修改过的参数。之前的单文件部署需要一次性更新，不能把新策略和旧配置混用。

```text
pyStrategy/
├── pythongo/                  无限易自带
├── configs_v1.py               共用配置
├── self_strategy/
│   └── V1.py                  两端共用的策略
└── reports_v1.py               PythonLAB 入口和图表
```

只用客户端可省略 `reports_v1.py`。配置、报告都放在 `self_strategy` 的上一级。若提示找不到 `configs_v1`，确认放入当前客户端使用的 `pyStrategy`，并核对 Windows 未隐藏额外的 `.txt` 后缀。

## 更新已有的 PythonLAB 部署

1. 等当前回测结束，备份本地改过的配置。本次请按上图一起替换三个文件，确认策略文件已改名为 `self_strategy/V1.py`。无需替换 `pythongo`、行情缓存或复制 Markdown 文档。
2. 如需保留自定义参数，请将相应数值填入新版 `configs_v1.py`。以后只调整参数时，保存配置并重新运行报告即可。
3. 在 `pyStrategy` 目录的 PowerShell 窗口执行下列命令。启动时核对 `[V1参数]`，默认方向分门槛为 75。

```powershell
python .\reports_v1.py
```

打开本次生成的 HTML，在「买卖与转向」核对方向分高于 +75 看多、低于 −75 看空、含边界观望。旧 HTML 保留生成时的参数，不会自动更新。仅使用 PythonLAB 时重新运行脚本即可。若 PythonGO 也在使用同一份配置，暂停观察实例，重启客户端后重新加载 V1。

## A · 跑六个月历史

按[官方回测教程](https://infinitrader.quantdo.com.cn/pythongo_v2/backtesting/usage)准备 QuantFair 密钥和数据权限。在 `pyStrategy` 终端执行下列命令。脚本直接导入 `self_strategy/V1.py`，不需要在客户端创建实例。

```powershell
python .\reports_v1.py
```

若仅使用 PythonLAB，也可把三份仓库源文件按原名放在 `pyStrategy` 根目录，执行 `python .\strategies_v1.py`。两端共用时请采用上面的目录布局，避免同时维护两份策略。

看到「V1启动」后会加载历史 Tick。默认从 2026-05-18 预热，2026-06-22 开始允许下单，2026-12-22 为排除的结束日。初始模拟本金 100 万元，黄金、天然橡胶、铜、铁矿石、豆粕和鸡蛋共 24 个实际月份。详见[品种及月份](../README.md#在-windows-上运行)。请先看[数据额度](https://infinitrader.quantdo.com.cn/pythongo_v2/backtesting/data)。结果看终端的「交易日汇总」「V1分组」「V1分段」「V1汇总」。详见[口径说明](V1-backtest.md)。

回测正常返回且评估期有数据时，脚本在同级 `backtest_reports` 目录保存独立 HTML，并尝试用默认浏览器打开。未自动打开时，按终端 `[V1报告]` 输出的路径用 Edge 或 Chrome 打开。报告可断网查看，右上角支持打印当前页或另存为 PDF。脚本无需额外的绘图库。若目录不可写，终端保留原汇总并提示失败原因。

## B · 在窗口中加载只读 V1

[PythonGO 加载器按文件名查找同名类](https://infinitrader.quantdo.com.cn/pythongo_v2/tutorial/how_it_works)。仓库源文件名为 `strategies_v1.py`，策略类名仍为 `V1`。部署到客户端时使用 `V1.py`，内容与仓库完全一致。只加载 `V1`，无需单独加载配置和报告。

1. 按[官方操作入门](https://infinitrader.quantdo.com.cn/pythongo_v2/tutorial/quick_start)打开「策略管理」，双击 V1。显示「加载成功」后再次双击，创建名为 `V1观察` 的实例。
2. 在「实时行情」复制仍在交易的合约代码，严格区分大小写。下面是示例，启动前请确认各合约仍在交易。原观察实例若保存了玉米合约，必须同步修改交易所和合约两栏。

| 参数 | 单合约 | 六品种 |
| --- | --- | --- |
| 交易所代码 | `DCE` | `SHFE;SHFE;SHFE;DCE;DCE;DCE` |
| 实际月份合约 | `m2705` | `au2704;ru2705;cu2702;i2705;m2705;jd2705` |
| 只读账号 | 留空取第一个登录账户 | 多账户时填写要观察的投资者账号 |

3. 点击「修改」保存，再点运行。确认日志出现「V1只读」「只读预热」「账户信息」或具体的连接提示。每个订阅合约独立预热，不把客户端持仓归为策略持仓。客户端不会开仓、平仓、撤单或替你止损。
4. 改代码后先暂停，更新 `self_strategy/V1.py`，选中策略点「重载」，再启动实例。只改参数时替换 `configs_v1.py`。Python 模块可能已缓存，改配置后建议重启客户端再加载。更新 `reports_v1.py` 只影响下一次回测。

## 如何看监测结果

- 默认启动时先打印 `[V1预热] 每合约回溯25个交易日，每批最多5天`。如果仍报“超过的允许的最大天数[5]”且没有这行日志，请核对报错路径中的 `self_strategy/V1.py`，再到「策略管理」单击 V1，点「重载」后重新运行。仅暂停再运行可能仍使用旧代码。
- 遇到空数据、重复批次或查询异常时，V1 停止向前查询该合约，保留已取得的分钟线并按时间去重。若看到「预热提示」后仍有「V1只读」和「账户信息」，说明观察已启动。将 `CONFIG` 中的 `monitor_history_days` 设为 `0` 可关闭额外查询，仅用平台缓存和新行情。
- 查看每个合约的「只读预热」根数。不足 60 根完整小时线时可以观察账户，技术信号继续等待。历史补线不计作实时到达。同品种可填写多个月份，例如交易所填 `DCE;DCE`，合约填 `m2701;m2705`。每分钟首次有效收线时，观察池只对该品种已收到行情的订阅合约中当日累计成交量最大的一个判断信号。夜盘按交易日重置。回测按昨日成交量固定一天，两端选出的月份可能不同。
- 每分钟检查一次账户，默认每 5 分钟输出一次，持仓变化、冻结保证金变化或收到委托和成交回调时额外刷新。只展示账户返回的持仓及其可平数。未订阅的合约不显示现价。快照或完整 5 分钟线仅供显示，缺失或过期会标记。独立定时器在预计交易时段报告缺口，遇节假日或取消夜盘须对照实际开市日历。
- 修改 `holdings_throttle_min` 可调整间隔，`log_detail=True` 展开评分细节。监测依赖客户端持续运行，不支持关机托管。
