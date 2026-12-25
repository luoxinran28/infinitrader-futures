# V1 代码导读 · 从启动到一笔成交

打开 [reports_v1.py 的最后几行](../strategies/futures/20261221_v1/reports_v1.py#L1173) 和 [策略类 V1](../strategies/futures/20261221_v1/strategies_v1.py#L1514)，左右并排看。第一次阅读可以跳过报告中间的 HTML 和 JavaScript，先回答两个问题。谁创建了策略实例？谁把行情交给它？

| 运行方式 | 谁先执行 | 谁创建实例 | 谁送入行情 | 结果 |
| --- | --- | --- | --- | --- |
| PythonLAB | 你在终端执行 `python reports_v1.py` | `run_backtest` 调用 `module.V1()` | 回测引擎回放历史 Tick | 模拟账本、终端汇总、HTML 报告 |
| PythonGO | 你在策略管理中加载 V1 并创建实例 | 客户端使用同名类 `V1` | 客户端推送订阅合约的 Tick | 行情和账户观察提示 |

两次运行共用硬盘上的代码，各自维护内存里的实例。客户端暂停时仍可单独跑回测。回测的模拟持仓不会传给观察实例。

## 1. 先认清文件、模块、类和实例

以下是两端共用的 Windows 布局。仓库里的 `strategies_v1.py` 部署时复制成 `V1.py`，内容相同。

```text
pyStrategy/
├── configs_v1.py
├── reports_v1.py
├── self_strategy/
│   └── V1.py
└── pythongo/             无限易提供的框架
```

下面把报告入口的一行拆开读。代码用于解释调用顺序，无需粘贴到策略中。

```python
from importlib import import_module

module = import_module("self_strategy.V1")  # 找到 self_strategy/V1.py，得到模块
strategy_class = module.V1                  # 取模块内定义的 class V1
strategy = strategy_class()                 # 创建一个实例，执行 V1.__init__
```

文件是硬盘上的源码，模块是 Python 加载文件后得到的对象。类定义了策略具备哪些行为，实例持有本次运行的状态。方法里的 `self` 指当前实例。例如 `self.portfolio.book` 是该实例的模拟账本。你给客户端实例取名 `v1_test`，不会改变文件名或类名。

## 2. 配置怎么到达策略和报告

[configs_v1.py](../strategies/futures/20261221_v1/configs_v1.py) 顶层定义了日期、品种、参数字典和对照方案。两个模块都写了 `from configs_v1 import ...`。Python 在模块搜索路径里查找这个名称。按上面的布局运行报告时，脚本所在的 `pyStrategy` 就在搜索路径里。

| 名字 | 在哪里产生 | 谁使用 | 举例 |
| --- | --- | --- | --- |
| `PRODUCTS` | 共用配置文件 | 回测展开候选月份，客户端校验品种与交易所 | `PRODUCTS["m"].months` |
| `CONFIG` | 共用配置文件中的字典 | 策略和报告 | `CONFIG["capital"]` 为回测初始本金，`CONFIG["warmup"]` 为小时线预热数 |
| [`Params`](../strategies/futures/20261221_v1/strategies_v1.py#L1507) | 策略定义的参数模型 | 客户端从界面填入，回测从候选合约生成 | 交易所、合约、只读账号 |
| `Config` | PythonLAB 提供的引擎配置类 | `run_backtest` 创建对象交给 `run` | 数据密钥、保证金率、手续费 |

同一进程内，Python 通常从 `sys.modules` 重用已导入的同名模块。报告和策略拿到的是同一个 `CONFIG` 字典。例如当 `V1_CASE=no_add` 时，报告先调用 `CONFIG.update(...)`，把字典里的 `max_adds` 改成 0。随后策略计算加仓手数时就会读到 0。若只在报告里写 `CONFIG = {...}`，就会让报告的变量指向另一个字典，策略仍引用原字典。

这个更新只发生在回测进程内，不改磁盘文件。每个对照方案应重新执行一次脚本。改了配置文件后，已启动的客户端可能仍缓存旧模块，建议重启客户端再加载。

## 3. PythonLAB 如何开始和结束

直接运行某个 Python 文件时，它的 `__name__` 等于 `"__main__"`。普通导入时，这个值是模块名。利用这个差别，文件可以同时提供函数和启动代码。

```python
# reports_v1.py 末尾
if __name__ == "__main__":
    from importlib import import_module

    run_backtest(import_module("self_strategy.V1"))
```

这里先执行括号内的导入，再把模块传给 [run_backtest(module)](../strategies/futures/20261221_v1/reports_v1.py#L1100)。`reports_v1.py` 这个名字是项目约定。你执行了它，它才是本次程序的起点。

1. 读取方案，校验日期。调用策略模块的 `contracts()` 展开候选月份，构造交易所和合约一一对应的 `Params`。
2. 创建引擎的 `Config`。用 `strategy = module.V1()` 创建策略，此时默认仍为只读。
3. 将 `BacktestReport()` 放入 `strategy.portfolio.report`，让组合在收线和日终时记录数据。再将该实例的 `backtest_enabled` 设为 `True`。
4. 调用 `run(...)`。虽然参数名叫 `strategy_cls`，本项目传进去的是刚才准备好的实例 `strategy`。回放期间引擎按事件调用策略方法，这些由框架在适当时机调用的方法叫作**回调**。
5. 引擎返回后调用 `strategy.finish()`。如果 `on_stop()` 已经汇总过，`reported` 会防止重复汇总。然后 [save_report](../strategies/futures/20261221_v1/reports_v1.py#L200) 在有有效评估日时写入 HTML。

**为什么策略文件末尾也有一段启动代码？** [另一种入口](../strategies/futures/20261221_v1/strategies_v1.py#L1805) 供仅使用 PythonLAB、三个仓库文件同级时直接运行 `python strategies_v1.py`。这时 `sys.modules[__name__]` 就是当前策略模块，传给同一个 `run_backtest`。在共用布局中，策略由报告或客户端导入，条件为假，所以不会再启动一轮回测。

## 4. PythonGO 从哪里接手

加载 V1 时，客户端导入文件并按文件名查找 `class V1(BaseStrategy)`。导入时会执行顶层的配置导入和类定义。创建实例、点击运行、收到行情是三个不同的时刻。

| 何时 | 阅读位置 | 发生什么 |
| --- | --- | --- |
| 创建实例 | [V1.__init__](../strategies/futures/20261221_v1/strategies_v1.py#L1514) | 创建参数、组合和账本，默认 `backtest_enabled = False`，没有报告记录器 |
| 点击运行 | [V1.on_start](../strategies/futures/20261221_v1/strategies_v1.py#L1530) | 创建 `ClientMonitor`，先预热，再调用父类启动方法，保持只读并启动账户采样 |
| 收到行情 | [V1.on_tick](../strategies/futures/20261221_v1/strategies_v1.py#L1561) | 转交给观察器后立即 `return`，不进入组合报单流程 |
| 分钟收线 | [ClientMonitor.on_bar](../strategies/futures/20261221_v1/strategies_v1.py#L1371) | 更新指标。仅对符合条件的新实时分钟判断并打印观察提示 |
| 点击暂停 | [V1.on_stop](../strategies/futures/20261221_v1/strategies_v1.py#L1548) | 停止观察器及定时器，调用父类停止方法 |

所以客户端只需加载配置和策略。即使磁盘上没有 `reports_v1.py`，只读流程也能运行。客户端显示的资金来自登录账户。修改 `CONFIG["capital"]` 只影响模拟本金，不会修改账户余额。

## 5. 沿着一笔豆粕行情看两条路径

假设 `m2705` 已经预热，10:00 收完的小时线满足看多条件，10:04 收完的分钟线又满足突破条件。这是教学例子，未使用历史成交数据。

```text
                       V1.on_tick(tick)
                              │
                   backtest_enabled 的值
                    ┌─────────┴─────────┐
                  False               True
                    │                   │
             ClientMonitor          Portfolio.ingest
                    │                   │
             平台合成分钟线          跨分钟先完成旧线
                    │                   │
                 on_bar             close_minute
                    │                   │
             更新指标、检查信号      更新指标、筛选主力、检查信号
                    │                   │
              输出观察提示            预占预算、复核报价
                    │                   │
                  返回             模拟委托 → 成交回报 → 记账
```

- **10:00 看多。** [Series.append](../strategies/futures/20261221_v1/strategies_v1.py#L199) 收齐小时线后调用 [trend](../strategies/futures/20261221_v1/strategies_v1.py#L110)。`hour.kinds` 表示通过资格和评分的方向。若这是入选主力后的首次明确方向，报告画空心菱形。与上次明确方向相反才画实心菱形。
- **10:04 突破。** [Series.signal](../strategies/futures/20261221_v1/strategies_v1.py#L251) 检查分钟确认条件。客户端可打印「出现多突破」。回测还要检查评估区间、主力资格、持仓、可用资金和风险预算，因此同一提示未必产生委托。
- **获得新报价。** 回测在 [close_minute](../strategies/futures/20261221_v1/strategies_v1.py#L967) 按评分排列信号，由 `reserve` 预占预算。[manage](../strategies/futures/20261221_v1/strategies_v1.py#L1575) 在本合约有新报价时复核，再由 `submit` 提交模拟委托。触发收线的首笔新 Tick 就可能提供这份报价。
- **收到模拟成交。** [on_trade](../strategies/futures/20261221_v1/strategies_v1.py#L1768) 去重并关联委托，[Book.fill](../strategies/futures/20261221_v1/strategies_v1.py#L555) 按实成量修改持仓、资金和费用。此时才有买卖三角形。未成交的信号没有三角形。

调试时不要为了打印再调用一次 `series.signal(code)`。它会更新突破和回调的去重状态。可以在原调用之后查看已计算的 `signal`、`series.hour.scores` 和 `series.hour.kinds`。

## 6. 不连接账户也能跟读

在仓库根目录运行以下命令。测试用模拟的 PythonGO 接口和合成行情，不需要密钥。

```bash
python -m unittest discover -s tests -v
```

建议在 [tests/test_v1.py](../tests/test_v1.py) 搜索以下测试名，用 VS Code 的「调试测试」逐行观察。

1. `test_shared_windows_layout_without_report_in_client` 先模拟客户端只加载两个文件，再补入报告入口，验证两端使用同一个策略类。
2. `test_full_warmup_to_next_tick_fill_both_directions` 从预热走到多空模拟成交。分别在 `V1.on_tick`、`Portfolio.reserve`、`V1.on_trade` 设断点，观察 `self.portfolio.book.pending` 和 `positions` 的变化。
3. `test_report_main_writes_once_no_credentials_or_warmup` 检查回测结束后只生成一份报告，预热日和密钥不写入报告。

继续阅读 [Windows 部署说明](V1-setup.md)、[信号和回测口径](V1-backtest.md)、[PythonGO 加载原理](https://infinitrader.quantdo.com.cn/pythongo_v2/tutorial/how_it_works) 和 [PythonLAB 回测教程](https://infinitrader.quantdo.com.cn/pythongo_v2/backtesting/usage)。

## PythonLAB 怎样复用 Tick 文件

[LocalFirstMarket](../strategies/futures/20261221_v1/reports_v1.py#L956) 在本轮回测中接管 Tick 清单查询。原版引擎先请求整段清单，再检查文件。V1 先按自然日查找当前 Windows 用户目录下的文件，例如 `%APPDATA%\PythonGO\ticks\SHFE\2026\05\cu2609_20260528.csv`。跨午夜可能出现周六文件，不能只看工作日。

假设 28、30 日已有文件，29 日缺失。程序按顺序交给引擎 28 日的本地记录、29 日的远程结果、30 日的本地记录。请求区间包含 29 日，不含 30 日。引擎继续负责解压、解析 CSV 和撮合。全部命中时不查询 Tick 清单，仍需密钥查询合约资料。

- `[V1缓存目录]` 显示实际目录。只有交易所、年月、合约名和日期都匹配的非空文件才复用。零字节文件会停止回测，非空文件的内容由 SDK 解析，程序无法保证文件完整。
- `[V1查询]` 列出缺文件的连续日期段。休市或未挂牌日期可能一直没有文件，重复运行仍可能查询这些空档。区间数不等于扣次。只使用有权使用的数据。
- `[V1下载]` 表示准备下载缺失的文件。若缺失日期返回无下载链接的错误（如 NO_AVAILABLE_ORDER），本轮停止，不生成缺失该段的报告。
- 适配依赖当前 PythonLAB 内部的 Engine.handle_tick_file、BacktestingFrame.tick、load_ticks 和 market_center.get_tick_data。升级 SDK 后先检查缓存路径与查询日志。临时替换的引擎类在退出时恢复，同一进程内不要并发启动多个回测。

## 为什么按自然日加载、按交易日结算

原引擎在启动时把所有候选合约的全部 Tick 保存在 play_ticks，再合并排序。此时策略还没收到第一笔行情，提前释放指标无法解决这里的内存峰值。

1. [local_first](../strategies/futures/20261221_v1/reports_v1.py#L1014) 在本次运行中临时替换引擎和回放循环。订阅时检查缓存、补下载、按自然日登记文件路径。
2. 看到 `[V1逐日回放] 1/150` 表示开始处理第一个有文件的自然日，分母为本次有文件的日期数。daily_ticks 只解析当天各合约的文件，按时间稳定排序。相同时间保留订阅和文件顺序。
3. DailyFrame.tick 依次更新最新报价、运行定时任务并推送行情。只有交易日变化时才结算前一交易日，最后补结算一次。夜盘跨午夜保留持仓、委托、资金和指标，不重新预热。
4. ticks.clear() 在加载下一天前释放当天列表对 Tick 的引用。各合约最新报价、文件索引、策略状态和报告记录继续保留。运行时可能保留已分配内存供复用，任务管理器里的进程占用不一定每天回落。

单日峰值仍取决于最繁忙一天所有候选合约的 Tick 总量和解析、排序开销。若内存仍不足，记录最后一条逐日回放日志，核对该日期的 CSV 大小和 Python 进程位数。
