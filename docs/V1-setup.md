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

## A · 跑六个月历史

把仓库的 `strategies/futures/20261221_futures_v1.py` 复制到 Windows 的 `pyStrategy`。它和 `pythongo` 文件夹同级。按[官方回测教程](https://infinitrader.quantdo.com.cn/pythongo_v2/backtesting/usage)申请 QuantFair 密钥并兑换数据权限。在上一步打开的终端运行以下命令，提示时输入两项密钥，均不回显。

```powershell
python .\20261221_futures_v1.py
```

看到「V1启动」后会加载历史 Tick。默认从 2026-05-18 预热，2026-06-22 开始允许下单，2026-12-22 为排除的结束日。使用玉米、豆粕各三个实际月份，不使用主连。请先看[数据额度](https://infinitrader.quantdo.com.cn/pythongo_v2/backtesting/data)。结果看终端的「交易日汇总」「V1分组」「V1分段」「V1汇总」。详见[口径说明](V1-backtest.md)。

## B · 在窗口中加载只读 V1

[PythonGO 加载器按文件名查找同名类](https://infinitrader.quantdo.com.cn/pythongo_v2/tutorial/how_it_works)。仓库文件名以数字开头，不能直接作为 Python 类名。部署到客户端时使用 `V1.py`，内容与仓库完全一致。可以手动另存为该名称，或从上面的 `pyStrategy` 目录执行以下命令。

```powershell
Copy-Item .\20261221_futures_v1.py .\self_strategy\V1.py
```

1. 按[官方操作入门](https://infinitrader.quantdo.com.cn/pythongo_v2/tutorial/quick_start)打开「策略管理」，双击 V1。显示「加载成功」后再次双击，创建名为 `V1观察` 的实例。
2. 在「实时行情」复制仍在交易的合约代码，严格区分大小写。若终端有玉米和豆粕 2705 合约，可用下表举例。先用一组也可以。

| 参数 | 单合约 | 两个合约 |
| --- | --- | --- |
| 交易所代码 | `DCE` | `DCE;DCE` |
| 实际月份合约 | `c2705` | `c2705;m2705` |
| 只读账号 | 留空取第一个登录账户 | 多账户时填写要观察的投资者账号 |

3. 点击「修改」保存，再点运行。确认日志出现「V1只读」「只读预热」「账户信息」或具体的连接提示。每个订阅合约独立观察，不把客户端持仓归为策略持仓。客户端不会开仓、平仓、撤单或替你止损。
4. 改代码后先暂停，更新 `self_strategy/V1.py`，选中策略点「重载」，再启动实例。只修改回测目录里的源码不会自动更新客户端的那份。

## 如何看监测结果

- 启动时每个合约默认向前取 25 个交易日的分钟线，每批最多 5 天。遇到空数据、重复批次或查询异常就停止向前查询，已有数据按时间去重。若仍提示“超过的允许的最大天数[5]”，先核对已重载新版 `self_strategy/V1.py`。设置 `monitor_history_days=0` 可关闭额外查询，仅用平台缓存和新行情。
- 查看每个合约的「只读预热」根数。不足 60 根完整小时线时可以观察账户，技术信号继续等待。历史补线不计作实时到达。观察池只提示指定合约的技术信号，不做回测中的昨日主力筛选和账户下单预算。
- 每分钟检查一次账户，默认每 5 分钟输出一次，持仓变化、冻结保证金变化或收到委托和成交回调时额外刷新。只展示账户返回的持仓及其可平数。未订阅的合约不显示现价。快照或完整 5 分钟线仅供显示，缺失或过期会标记。独立定时器在预计交易时段报告缺口，遇节假日或取消夜盘须对照实际开市日历。
- 修改 `holdings_throttle_min` 可调整间隔，`log_detail=True` 展开评分细节。监测依赖客户端持续运行，不支持关机托管。
