"""V1 共用参数。部署在 pyStrategy 根目录，配置文件不保存账号和密钥。"""

from dataclasses import dataclass

# 这里定义参数，不启动引擎。策略和报告按同一模块名 configs_v1 导入它。
# 在一次回测进程中，两边引用同一个 CONFIG 字典。另开的客户端有自己的内存。
# 一、回测设置。交易日区间左闭右开，回放提前开始，只预热不交易。
REPLAY_FROM = "2026-05-18"
START = "2026-06-22"
OUT_OF_SAMPLE = "2026-11-22"
END = "2026-12-22"
VERSION = "V1"
MAX_HISTORY_DAYS_PER_QUERY = 5  # PythonGO 按交易日查分钟线的单次上限。


@dataclass(frozen=True)
class Product:
    exchange: str
    chain: str
    night_end: str
    multiplier: int
    tick_size: float
    months: tuple
    spread_ticks: int = 2
    minutes_left: int = 5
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
    "capital": 1_000_000,
    "holdings_throttle_min": 5,  # 客户端定时输出间隔。收到持仓或委托变化时立即刷新。
    "log_detail": False,  # True 时额外输出每次小时更新的多空分数、斜率、ATR、ADX、ER。
    # 研究假设。fee 为每手双边费用，slip_ticks 为每边风险预留和限价容忍度。
    "margin": 0.15,
    "fee": 4.0,
    "slip_ticks": 1,
    "max_lots": 50,
    "min_oi": 10_000,
    "min_volume": 5_000,
    "exit_days": 35,
    "limit_ticks": 3,
    "quote_seconds": 10,
    "order_seconds": 20,
    # 趋势资格和评分。斜率、快慢线间距均以小时 ATR 为单位。
    "warmup": 60,
    "monitor_history_days": 25,  # 客户端每合约启动时分批查询的总交易日数，0 关闭额外查询。
    "period": 14,
    "slope": 0.15,
    "adx": 20,
    "width": 0.10,
    "flat_fast": 0.10,
    "min_score": 65,
    "min_gap": 15,
    "pull_hours": 2,
    "breakout": 20,
    "reset": 5,
    "weak": 5,
    "stop_atr": 2.0,
    "add_atr": 0.5,
    "max_adds": 2,
    # 以下均为当前权益占比。在途开仓同样占用预算。
    "initial_margin": 0.05,
    "product_margin": 0.30,
    "portfolio_margin": 0.25,
    "cash_reserve": 0.10,
    "product_risk": 0.003,
    "chain_risk": 0.01,
    "portfolio_risk": 0.02,
    "daily_loss": 0.015,
    "halve_dd": 0.05,
    "stop_dd": 0.08,
}

# 可用带日期的历史快照覆盖研究假设。键为 (交易日, 合约)，值为
# (多保证金率, 空保证金率, 双边费用上界, 最迟退出日 YYYYMMDD, 单笔上限)。
TERMS = {}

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
