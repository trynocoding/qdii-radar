"""沪深场内行情的常规时段与采集窗口。"""
import os
from datetime import time
from zoneinfo import ZoneInfo


BJT = ZoneInfo("Asia/Shanghai")


def _etf_quote_times():
    value = os.getenv("QDII_ETF_QUOTE_TIMES", "11:00,14:00")
    try:
        times = {time.fromisoformat(part.strip()) for part in value.split(",")}
        if any(t.tzinfo or t.second or t.microsecond for t in times):
            raise ValueError
    except ValueError:
        raise ValueError("QDII_ETF_QUOTE_TIMES 应为逗号分隔的 HH:MM（北京时间）") from None
    return tuple(sorted(times))


ETF_QUOTE_TIMES = _etf_quote_times()


def _as_bjt(value):
    if value.tzinfo is None:
        return value.replace(tzinfo=BJT)
    return value.astimezone(BJT)


def market_session(value):
    """按北京时间返回常规竞价时段；不把工作日等同于实际开市日。"""
    current = _as_bjt(value)
    if current.weekday() >= 5:
        return "closed"
    clock = (current.hour, current.minute, current.second)
    if (9, 15, 0) <= clock < (9, 25, 0):
        return "opening_auction"
    if (9, 25, 0) <= clock < (9, 30, 0):
        return "pre_open_break"
    if (9, 30, 0) <= clock < (11, 30, 0):
        return "continuous"
    if (11, 30, 0) <= clock < (13, 0, 0):
        return "lunch_break"
    if (13, 0, 0) <= clock < (14, 57, 0):
        return "continuous"
    if (14, 57, 0) <= clock < (15, 0, 0):
        return "closing_auction"
    return "closed"


def quote_collection_allowed(value):
    """常规行情采集窗口，含午间与收盘最终快照所在分钟。"""
    current = _as_bjt(value)
    session = market_session(current)
    if session in {"continuous", "closing_auction"}:
        return True
    return (current.hour, current.minute) in {(11, 30), (15, 0)}
