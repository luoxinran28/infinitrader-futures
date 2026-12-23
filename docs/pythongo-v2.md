# PythonGO v2 接口索引

核对日期为 2026-12-23。开发机缓存位于仓库根目录的 `.reference/pythongo-v2/`，同名 `.txt` 可直接检索，`.html` 保留原页。缓存不推送到 GitHub。新工作区按下表定位官方页面。

| 手册 | 缓存名 | V1 用法 |
| --- | --- | --- |
| [框架简介](https://infinitrader.quantdo.com.cn/pythongo_v2/modules/introduction) · [第一个策略](https://infinitrader.quantdo.com.cn/pythongo_v2/tutorial/first_strategy) | introduction、first_strategy | 模型、父类、工作目录 |
| [回测教程](https://infinitrader.quantdo.com.cn/pythongo_v2/backtesting/usage) · [额度](https://infinitrader.quantdo.com.cn/pythongo_v2/backtesting/data) | usage、data | QuantFair 准入与实际月份 Tick |
| [engine](https://infinitrader.quantdo.com.cn/pythongo_v2/backtesting/pythongo_backtesting/engine) · [models](https://infinitrader.quantdo.com.cn/pythongo_v2/backtesting/pythongo_backtesting/models) | engine、models | run 使用策略实例，结束日期排除，Config 使用统一费率 |
| [BaseStrategy](https://infinitrader.quantdo.com.cn/pythongo_v2/modules/pythongo_base) | pythongo_base | 参数按英文分号一一对应，开仓、自动平仓、撤单和回调 |
| [TickData](https://infinitrader.quantdo.com.cn/pythongo_v2/modules/pythongo_classdef/tick) · [合约](https://infinitrader.quantdo.com.cn/pythongo_v2/modules/pythongo_classdef/instrument) | tick、instrument | 时间、交易日、盘口、成交量、持仓量和合约字段 |
| [委托](https://infinitrader.quantdo.com.cn/pythongo_v2/modules/pythongo_classdef/order) · [成交](https://infinitrader.quantdo.com.cn/pythongo_v2/modules/pythongo_classdef/trade) · [持仓](https://infinitrader.quantdo.com.cn/pythongo_v2/modules/pythongo_classdef/position) · [状态映射](https://infinitrader.quantdo.com.cn/pythongo_v2/faq/mapping) | order、trade、position、mapping | memo、order_id、trade_id、状态及今昨可平量 |
| [更新日志](https://infinitrader.quantdo.com.cn/pythongo_v2/changelog) | changelog | 升级时重点核对回测撮合、权益和回报变化 |
| [资金](https://infinitrader.quantdo.com.cn/pythongo_v2/modules/pythongo_classdef/account) · [投资者](https://infinitrader.quantdo.com.cn/pythongo_v2/modules/pythongo_classdef/investor) | 在线 | investor_id 与 dynamic_rights，资金和持仓只读核对 |
| [工具类](https://infinitrader.quantdo.com.cn/pythongo_v2/modules/pythongo_utils) · [数据中心](https://infinitrader.quantdo.com.cn/pythongo_v2/modules/pythongo_core) | pythongo_utils、pythongo_core | Scheduler、KLineGenerator、启动时按交易日预热 |
