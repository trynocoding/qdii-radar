"""个人场外申购额度的持久化与采集批次管理。"""
from datetime import datetime, timedelta, timezone

from db import get_conn

BJT = timezone(timedelta(hours=8))
VALID_STATUSES = {"开放申购", "限大额", "暂停申购", "暂不销售", "无数据", "未知"}
VALID_PURCHASE_STATUSES = {"purchasable", "suspended", "unknown"}
VALID_SALE_STATUSES = {"on_sale", "not_sold", "unknown"}
VALID_LIMIT_STATES = {"known_amount", "not_stated", "not_applicable", "unknown"}


def now_bjt():
    """返回兼容旧库的北京时间无时区 ISO 字符串。"""
    return datetime.now(BJT).replace(tzinfo=None).isoformat(timespec="seconds")


def source_channel(source):
    if source == "eastmoney":
        return "distributor"
    if source == "yifangda":
        return "direct_online"
    # 广发个人限额接口和博时列表限额字段均未返回具体销售渠道。
    return "official_public"


def start_run(task, source, total):
    """先写 running 批次，确保进程中断也可被健康检查发现。"""
    started = now_bjt()
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO collect_log(task,source,status,total,success,no_data,fail,started_at) "
            "VALUES (?,?, 'running', ?,0,0,0,?)",
            (task, source, total, started),
        )
        return cur.lastrowid, started


def finish_run(run_id, status, success, no_data, fail, message="", total=None):
    with get_conn() as conn:
        conn.execute(
            "UPDATE collect_log SET status=?,success=?,no_data=?,fail=?,finished_at=?,message=?,"
            "total=COALESCE(?,total) "
            "WHERE id=?",
            (status, success, no_data, fail, now_bjt(), message, total, run_id),
        )


def _quality(parsed):
    status = parsed.get("subscribe_status")
    if status in {"无数据", "未知"}:
        return "no_data"
    if status == "限大额" and parsed.get("daily_limit_yuan") is None:
        return "partial"
    return "confirmed"


def _semantic_fields(parsed, channel):
    """把兼容的旧状态转换为申购、渠道和限额三个正交维度。"""
    legacy = parsed.get("subscribe_status")
    purchase_status = parsed.get("purchase_status")
    if purchase_status not in VALID_PURCHASE_STATUSES:
        if legacy in {"开放申购", "限大额"}:
            purchase_status = "purchasable"
        elif legacy == "暂停申购":
            purchase_status = "suspended"
        else:
            purchase_status = "unknown"

    sale_status = parsed.get("sale_status")
    if sale_status not in VALID_SALE_STATUSES:
        if legacy == "暂不销售":
            sale_status = "not_sold"
        elif channel == "direct_online":
            sale_status = "on_sale"
        else:
            sale_status = "unknown"

    limit_state = parsed.get("limit_state")
    if sale_status == "not_sold":
        limit_state = "not_applicable"
    elif limit_state not in VALID_LIMIT_STATES:
        amount = parsed.get("daily_limit_yuan")
        if amount is not None and amount > 0:
            limit_state = "known_amount"
        elif purchase_status == "suspended":
            limit_state = "not_applicable"
        elif legacy == "开放申购":
            limit_state = "not_stated"
        else:
            limit_state = "unknown"
    return purchase_status, sale_status, limit_state


def _anomaly(previous, new_limit):
    if not previous or new_limit is None:
        return 0
    old = previous["daily_limit_yuan"]
    if old is None or old == 0 or new_limit == 0:
        return 0
    ratio = max(old, new_limit) / min(old, new_limit)
    return int(ratio > 50)


def _save_observation_with_conn(
        conn, code, source, parsed, *, run_id=None, observed_at=None,
        channel=None, investor_type="individual", operation="subscription"):
    """使用调用方事务保存一次观测，保持单条与批量路径语义一致。"""
    if not parsed or parsed.get("subscribe_status") not in VALID_STATUSES:
        raise ValueError("无效的额度解析结果")
    channel = channel or source_channel(source)
    quality = _quality(parsed)
    purchase_status, sale_status, limit_state = _semantic_fields(parsed, channel)
    observed_at = observed_at or now_bjt()
    key = (code, source, channel, investor_type, operation)

    previous = conn.execute(
        "SELECT * FROM quota_current WHERE fund_code=? AND source=? AND channel=? "
        "AND investor_type=? AND operation=?",
        key,
    ).fetchone()

    if quality == "no_data":
        return "no_data"
    if (quality == "partial" and previous
            and previous["subscribe_status"] == "限大额"
            and previous["daily_limit_yuan"] is not None):
        # 页面临时省略金额时只刷新失败批次，不把精确额度降级为空。
        return "no_data"

    anomaly = _anomaly(previous, parsed.get("daily_limit_yuan"))
    semantic_changed = (
        previous is None
        or previous["subscribe_status"] != parsed.get("subscribe_status")
        or previous["daily_limit_yuan"] != parsed.get("daily_limit_yuan")
        or previous["daily_limit_raw"] != parsed.get("daily_limit_raw")
        or previous["purchase_status"] != purchase_status
        or previous["sale_status"] != sale_status
        or previous["limit_state"] != limit_state
    )
    values = (
        parsed.get("subscribe_status"), parsed.get("daily_limit_yuan"),
        parsed.get("daily_limit_raw"), parsed.get("raw_text"), observed_at,
        run_id, quality, anomaly, purchase_status, sale_status, limit_state,
    )
    conn.execute(
        "INSERT INTO quota_current "
        "(fund_code,source,channel,investor_type,operation,subscribe_status,"
        "daily_limit_yuan,daily_limit_raw,raw_text,observed_at,run_id,quality,is_anomaly,"
        "purchase_status,sale_status,limit_state) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(fund_code,source,channel,investor_type,operation) DO UPDATE SET "
        "subscribe_status=excluded.subscribe_status,daily_limit_yuan=excluded.daily_limit_yuan,"
        "daily_limit_raw=excluded.daily_limit_raw,raw_text=excluded.raw_text,"
        "observed_at=excluded.observed_at,run_id=excluded.run_id,quality=excluded.quality,"
        "is_anomaly=excluded.is_anomaly,purchase_status=excluded.purchase_status,"
        "sale_status=excluded.sale_status,limit_state=excluded.limit_state",
        key + values,
    )
    if semantic_changed:
        conn.execute(
            "INSERT INTO quota_snapshots "
            "(fund_code,source,subscribe_status,daily_limit_yuan,daily_limit_raw,raw_text,"
            "collected_at,is_anomaly,run_id,channel,investor_type,operation,observed_at,quality,"
            "purchase_status,sale_status,limit_state) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (code, source, parsed.get("subscribe_status"),
             parsed.get("daily_limit_yuan"), parsed.get("daily_limit_raw"),
             parsed.get("raw_text"), observed_at, anomaly, run_id, channel,
             investor_type, operation, observed_at, quality,
             purchase_status, sale_status, limit_state),
        )
    return "no_data" if quality == "partial" else "success"


def save_observation(code, source, parsed, *, run_id=None, channel=None,
                     investor_type="individual",
                     operation="subscription"):
    """保存一次可追溯观测并刷新当前状态。

    返回 ``success`` 或 ``no_data``。无数据/未知不会覆盖最后可信状态；
    “限大额但金额缺失”也不会覆盖已有的精确金额。
    """
    with get_conn() as conn:
        return _save_observation_with_conn(
            conn, code, source, parsed, run_id=run_id,
            channel=channel, investor_type=investor_type,
            operation=operation,
        )


def save_observations_batch(observations, source, *, run_id=None,
                            channel=None, investor_type="individual",
                            operation="subscription"):
    """在一个小事务内保存观测和 manager，返回与输入同序的结果。"""
    outcomes = []
    with get_conn() as conn:
        for item in observations:
            outcome = _save_observation_with_conn(
                conn, item.code, source, item.parsed, run_id=run_id,
                observed_at=item.observed_at, channel=channel,
                investor_type=investor_type, operation=operation,
            )
            if item.manager:
                conn.execute(
                    "UPDATE funds SET manager=? WHERE code=? "
                    "AND (manager IS NULL OR manager != ?)",
                    (item.manager, item.code, item.manager),
                )
            outcomes.append(outcome)
    return outcomes
