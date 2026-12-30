# V2 · 无限易商品期货双向波段

当前版本在 [strategies/20261229_v2/](strategies/20261229_v2/)。当前分组回测先跑黄金、天然橡胶（8 个合约），再跑鸡蛋、棕榈油（6 个合约）。在 `configs_v2.py` 中切换两行 `ACTIVE_PRODUCTS` 的注释，每次只启用一行，每组共用 **300 万元模拟本金**。日常回测使用本地 `replay_v2.py`，需要平台复核时使用 PythonLAB。PythonGO 只读观察，不接管手工仓，不发单、撤单或自动止损。

- [策略说明](strategies/20261229_v2/docs/strategy_guide_v2.md)沿用 V1 章节。B 方案的首价保护、移动止损和长休市前降险见 2.3 节，多空算例及仓位预算见 2.4 节和第 5 节。
- [开发与部署说明](strategies/20261229_v2/docs/code_guide_v2.md)介绍 Windows 安装、模块调用、缓存补缺、事件顺序、日志、复盘和排错。
- [研究背景与验收结果](strategies/20261229_v2/docs/background_v2.md)列出同口径对照、逐笔核对、数据缺口和证据边界。

## 导出基金路演 PDF

从仓库根目录运行，替换为指定的 V2 回测 HTML。已脱敏的报告保存在 `reports/pdf/`，同名文件自动编号。[工具和使用说明](reports/roadshow/README.md)在 `reports/roadshow/`。

```bash
python3 -m reports.roadshow reports/V2_au_ru_20261229_220455_923821.html
```

## 当前规则

用上一交易日快照选主力。已收小时线方向分严格高于 +75 看多，低于 −75 看空，含边界观望。开加仓还需一分钟回调恢复或突破，同分钟按单侧分排序，先预占再用新报价复核。

**V2 方案 B** 对两组品种使用相同的退出规则。首价指本轮第一笔实际成交价，首笔 ATR 取该笔委托使用的已收小时 ATR。

- 首笔成交即设 2 倍首笔 ATR 的初始止损。顺向达到 **1.25 倍首笔 ATR**，保护价至少收紧至首价。达到 **2 倍首笔 ATR** 后再从有利极值按最新有效小时 ATR 的 2.5 倍跟踪，全程只收紧。实际成交可能有跳空和费用，首价保护不能保证整轮保本。
- 日盘和本品种夜盘收市前 **5 分钟**各检查一次。若尚未启动跟踪、没有平减仓目标，且该分钟收盘价相对首价逆向达到 **0.75 倍首笔 ATR**，请求全平。日盘 14:55，黄金夜盘次日 02:25，天然橡胶和棕榈油夜盘 22:55，鸡蛋仅日盘。小节休息和午休不查。

首仓、单品种合计、组合的保证金上限分别为当前权益的 20%、30%、60%，现金至少留 10%。品种、产业链、组合止损风险预算分别为 1.5%、2%、4%。存量超限暂停全组合新增风险，复核合规后解除。相对交易日期初权益亏损达到 1.5%，当天暂停开仓、加仓。已有仓位仍按退出规则管理。

**账户回撤只供基金经理评估。** 相对历史高点的回撤不改变交易手数，不暂停交易，也不触发撤单或平仓。报告的「回测总览」列出盘中最大回撤、最大回吐及各自的交易日。「资金曲线」展示日终回撤。「交易明细」可查每轮首仓及逐笔成交前的回撤。

[配置](strategies/20261229_v2/configs_v2.py)从 2026-05-18 预热，评估交易日为 2026-06-22 至 2026-12-21，2026-11-22 起单列末段，跨段持仓和资金延续。改区间须一起核对候选月份、预热、合约规格和逐日条款。

## 在仓库离线验证

使用 Python 3.12，在仓库根目录执行。合成测试只用标准库，无需账户、行情或 SDK。

```bash
python -m unittest discover -s tests -v
ruff check strategies tests
ruff format --check strategies tests
```

安装 Ruff 后再运行后两条。

## 日常历史回测

**V2 方案 B 已确认。** 在仓库根目录使用 [tests/replay_v2.py](tests/replay_v2.py)，只读本地 `ticks/`，不登录、不补下载。按当前分组运行一个常规撮合账户。

```bash
python tests/replay_v2.py --v2-only --cpu-limit 60 --save
```

- `--v2-only` 和 `--cpu-limit 60` 已是默认值，可简写为 `python tests/replay_v2.py --save`。行情只读一遍，保留逐笔核对。使用 `--save` 在 `backtest_reports/validation_v2_*/` 生成 `v2_normal.json` 和 `v2_normal.html`。
- `--cpu-limit` 取 1 至 100 的整数，控制每个回放进程平均占用一个核心的百分比。希望进一步降温可用 `40`，`100` 关闭限速。查看 `[回放耗时]` 核对 Tick 条数、实际用时和平均单核占用。瞬时占用可能高于目标。
- `--ticks` 可指定另一个 Tick 根目录。`--four` 合并四品种，`--three` 只看黄金、天然橡胶和鸡蛋。若某个候选合约全程没有文件，或某个品种在评估期没有有效行情，脚本会报出代码并停止。
- 仅需重新对照时用 `--compare` 替换 `--v2-only`，运行三种方案各两种撮合。研究背景中的旧结果需用当时版本复核。详见[回测与排错](strategies/20261229_v2/docs/code_guide_v2.md#7-测试与排错)。

不提交行情缓存、密钥、账户快照或本地报告。

## Windows 部署

按[环境安装指南](https://infinitrader.quantdo.com.cn/pythongo_v2/python_install)准备与客户端位数匹配的 Python 3.12 和配套依赖。在无限易「量化 → PythonGO → 策略管理 → 文件夹」打开 `self_strategy`，上一级即 `pyStrategy`。保留自带 `pythongo`，按下表复制 UTF-8 源文件。

| 仓库文件 | 部署位置 | 用途 |
| --- | --- | --- |
| [configs_v2.py](strategies/20261229_v2/configs_v2.py) | `pyStrategy/configs_v2.py` | 共用品种、区间、费用和预算 |
| [strategies_v2.py](strategies/20261229_v2/strategies_v2.py) | `pyStrategy/self_strategy/V2.py` | 同名策略类 V2，两个入口共用 |
| [fetch_data_v2.py](strategies/20261229_v2/fetch_data_v2.py) | `pyStrategy/fetch_data_v2.py` | PythonLAB 缓存、补缺和逐日回放 |
| [reports_v2.py](strategies/20261229_v2/reports_v2.py) | `pyStrategy/reports_v2.py` | PythonLAB 启动、统计及离线 HTML |
| [accounts_v2.example.json](strategies/20261229_v2/accounts_v2.example.json) | `pyStrategy/accounts_v2.json` | 可选的本地行情账号配置，复制后改名并填写 |

已部署方案 B 的虚拟机只需同步替换 `fetch_data_v2.py` 和 `reports_v2.py`，将自行填写的 `accounts_v2.json` 放在这两个文件旁边。更早的 V2 还需同步配置和策略。保留自己选用的品种分组和本地账号文件，重启 PythonLAB 后从头回放。

**PythonGO 只读观察**只需前两份文件。加载 V2，使用仍在交易的实际月份，核对 `[V2只读]`。无需运行报告脚本。

**PythonLAB 历史模拟**使用四个 Python 文件。确认 [QuantFair](https://quantfair.quantdo.com.cn/user/dashboard) 密钥、数据权限和额度后，在 `pyStrategy` 运行下列命令。它会使用平台服务登录、查合约信息及补行情缺口，纯离线验收请用上面的本地脚本。

```powershell
python reports_v2.py
```

多账号按 `accounts_v2.json` 的 `accounts` 数组顺序填写 `AccessKey` 和 `AccessSecret`，`ID` 仅供辨认。仓库已忽略本地账号文件，示例始终留空。文件不存在或所有密钥栏均为空时，沿用 `QUANTFAIR_ACCESS_KEY`、`QUANTFAIR_ACCESS_SECRET` 或终端隐藏输入。[部署说明](strategies/20261229_v2/docs/code_guide_v2.md#pythonlab-模拟回测)列出了配置和切换规则。

优先复用本地 Tick。某段补缺失败会轮换账号，只重试尚未补齐的日期。轮完仍有缺口时可临时输入一组密钥，**直接回车即跳过，本轮不再询问**。回放继续使用可用行情，查看 `[V2缺口]` 和报告顶部的提示。报告保存在 `pyStrategy/backtest_reports/`。设置 `$env:V2_OPEN_REPORT = '0'` 可关闭自动打开。

## 版本与参考

[V1 源码与当时文档](strategies/20261221_v1/)、[旧 F1.py](strategies/20261221_v1/F1.py) 和 [QMT 对照](archive/qmt/) 均保留原样。历史资料中的安装路径和参数仅供追溯。另见 [PythonGO v2 接口索引](strategies/20261221_v1/docs/pythongo-v2.md)和[仓库维护约定](AGENTS.md)。
