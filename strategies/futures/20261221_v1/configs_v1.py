"""V1 共用参数。部署在 pyStrategy 根目录，配置文件不保存账号和密钥。"""

from dataclasses import dataclass

# 这里定义参数，不启动引擎。策略和报告按同一模块名 configs_v1 导入它。
# 在一次回测进程中，两边引用同一个 CONFIG 字典。另开的客户端有自己的内存。
# 一、回测设置。交易日区间左闭右开，回放提前开始，只预热不交易。
REPLAY_FROM = "2026-05-18"  # 从这天起积累指标，START 前不交易。
START = "2026-06-22"  # 首个允许交易的交易日。
OUT_OF_SAMPLE = "2026-11-22"  # 从这天起单列样本外表现，持仓和资金延续。
END = "2026-12-22"  # 不含当天。改区间时一并核对预热、样本分界和候选月份。
VERSION = "V1"
MAX_HISTORY_DAYS_PER_QUERY = 5  # PythonGO 按交易日查分钟线的单次上限。


@dataclass(frozen=True)
class Product:
    exchange: str
    chain: str  # 同一产业链共用风险预算。
    night_end: str  # 夜盘结束时间，空字符串表示无夜盘。
    multiplier: int  # 报价每变动 1 元，一手盈亏多少元。
    tick_size: float  # 最小报价变动，一跳盈亏为它乘以 multiplier。
    months: tuple  # 候选合约月份，按年份后两位和月份填写。
    spread_ticks: int = 2  # 买卖价差最多允许几跳，超过就不开仓或加仓。
    minutes_left: int = 5  # 连续交易时段剩余分钟数低于此值时不开仓或加仓。
    # 可按品种限制开加仓的收线时段，例如 ((2100, 2130), (900, 915))。退出不受影响。
    blocked_windows: tuple = ()


# 按日历事先列出候选月份，不能把期末主力回填到过去。增删行会改变数据额度。
PRODUCT_NAMES = {"au": "黄金", "ru": "天然橡胶", "cu": "铜", "i": "铁矿石", "m": "豆粕", "jd": "鸡蛋"}
# 对应本期回测的候选月份。铜按月、黄金按双月，其余品种取 9、1、5 月。
SEASONAL_MONTHS = ("2609", "2701", "2705")
PRODUCTS = {
    "au": Product("SHFE", "precious", "0230", 1000, 0.02, ("2608", "2610", "2612", "2702", "2704")),
    "ru": Product("SHFE", "rubber", "2300", 10, 5, SEASONAL_MONTHS),
    "cu": Product(
        "SHFE", "nonferrous", "0100", 5, 10, ("2608", "2609", "2610", "2611", "2612", "2701", "2702")
    ),
    "i": Product("DCE", "steel", "2300", 100, 0.5, SEASONAL_MONTHS),
    "m": Product("DCE", "oilseed", "2300", 10, 1, SEASONAL_MONTHS),
    # 鸡蛋每手 5 吨，按每 500 千克报价，价格每变动 1 元每手损益为 10 元。
    "jd": Product("DCE", "eggs", "", 10, 1, SEASONAL_MONTHS),
}

# CONFIG 是策略参数字典。reports_v1.py 还会从中选取费率等字段构造引擎的 Config 对象。
CONFIG = {
    "capital": 1_000_000,  # 回测初始本金（元），不影响客户端账户。
    "holdings_throttle_min": 5,  # 客户端定时输出间隔。收到持仓或委托变化时立即刷新。
    "log_detail": False,  # True 时额外输出每次小时更新的多空分数、斜率、ATR、ADX、ER。
    # 交易成本、选月和报单限制。
    "margin": 0.15,  # 保证金率假设，0.15 表示合约价值的 15%。
    "fee": 4.0,  # 每手开平合计费用（元）。
    "slip_ticks": 1,  # 每边预留几跳，用于限价和风险估算。
    "max_lots": 50,  # 默认单笔手数上限，实际手数还受预算限制。
    "min_oi": 10_000,  # 候选合约最低持仓量（手）。
    "min_volume": 5_000,  # 候选合约最低日成交量（手）。
    "exit_days": 35,  # RC 距交割月首日提前多少个自然日退出，越大越早。
    "limit_ticks": 3,  # 买一、卖一与对应跌停、涨停价至少相隔几跳。
    "quote_seconds": 10,  # 报价允许的最大延迟（秒）。
    "order_seconds": 20,  # 委托等待多少秒后请求撤单。
    # 趋势资格和评分。斜率、快慢线间距均以小时 ATR 为单位。
    "warmup": 60,  # 至少积累多少根完整小时线，指标也有最低要求。
    "monitor_history_days": 25,  # 客户端每合约启动时分批查询的总交易日数，0 关闭额外查询。
    "period": 14,  # ATR（波动幅度）和 ADX（趋势强度）的小时周期。
    "slope": 0.15,  # 慢线相对 3 根小时前的最小顺向变化，也用于 REV 反向确认。
    "adx": 20,  # 趋势强度下限，调高会过滤更多弱趋势。
    "width": 0.10,  # 快慢线间距达到此值才有排列加分。
    "flat_fast": 0.10,  # 线距小于 width 且快线变化幅度低于此值，视为横盘。
    "min_score": 65,  # 本方向最低分，调高会减少入选机会。
    "min_gap": 15,  # 本方向至少领先反方向多少分。
    "pull_hours": 2,  # P 快线恢复顺向后，允许确认的小时线根数。
    "breakout": 20,  # B 比较此前多少根分钟线的最高价或最低价。
    "reset": 5,  # B 未回到原突破位时，再次突破前所需的整理分钟数。
    "weak": 5,  # 首次转弱比较此前多少根分钟线的低点或高点。
    "stop_atr": 2.0,  # SL 和 TS 共用的 ATR 倍数，调大使保护价更远。
    "add_atr": 0.5,  # 比上次成交价至少顺向走多少倍当时的 ATR 才考虑加仓。
    "max_adds": 2,  # 允许加仓次数，0 关闭加仓，策略最多支持 2 次。
    # 保证金、现金和止损预算按当前权益计算。在途开仓同样占用预算。
    "initial_margin": 0.05,  # 首仓保证金上限。
    "product_margin": 0.30,  # 单品种含加仓的保证金上限，同时受组合上限约束。
    "portfolio_margin": 0.25,  # 全组合保证金上限。
    "cash_reserve": 0.10,  # 开仓和加仓后至少保留的现金比例。
    "product_risk": 0.003,  # 单品种合计止损风险预算，0.003 即 0.3%。
    "chain_risk": 0.01,  # 同一产业链合计止损风险预算。
    "portfolio_risk": 0.02,  # 全组合合计止损风险预算。
    # 亏损和回撤限制只控制新增风险，已有仓位仍按退出规则管理。
    "daily_loss": 0.015,  # 相对当日初始权益亏损达到此值，当天停止开仓和加仓。
    "halve_dd": 0.05,  # 从权益高点回撤达到此值，新增风险预算减半。
    "stop_dd": 0.08,  # 回撤达到此值，本轮回测不再开仓或加仓。
}

# 可用带日期的历史快照覆盖研究假设。键为 (交易日, 合约)，值为
# (多保证金率, 空保证金率, 双边费用上界, 最迟退出日 YYYYMMDD, 单笔上限)。
TERMS = {}

# 下列文字用于展示，触发条件见 docs/V1-strategy-guide.md。
REASONS = {
    "B": "突破",
    "P": "回调恢复",
    "SL": "初始止损",
    "TS": "移动止损",
    "RED": "转弱减仓",
    "TF": "继续转弱",
    "REV": "反向确认",
    "RC": "合约期限",
    "RF": "风险超限",
    "EX": "异常退出",
}


def side(direction):
    return "多" if direction > 0 else "空"


# 对照组每次用全新的回测进程，避免沿用上一轮引擎的资金、订单和数据状态。
SCENARIOS = {
    "base": {},
    "no_add": {"max_adds": 0},
    "margin30": {"portfolio_margin": 0.30},
    "stress": {"margin": 0.20, "fee": 8.0, "slip_ticks": 2},
}
