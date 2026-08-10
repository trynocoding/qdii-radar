"""QDII 与 ETF 查询读模型的原子发布和版本上下文。"""
import json
from contextlib import contextmanager
from datetime import datetime, timedelta
from functools import wraps
from zoneinfo import ZoneInfo

from config import (
    SOURCE_BOSERA, SOURCE_EASTMONEY, SOURCE_EFUNDS, SOURCE_GUANGFA,
    STALE_THRESHOLD_MINUTES,
)


BJT = ZoneInfo("Asia/Shanghai")
DOMAINS = {"qdii", "etf"}

_COPY_QUERIES = {
    "qdii": (
        (
            "published_qdii_funds",
            "SELECT * FROM funds WHERE is_qdii=1 AND active=1 "
            "AND trade_mode='otc' AND currency='人民币' "
            "AND name NOT LIKE '%后端%'",
        ),
        ("published_quota_current", "SELECT * FROM quota_current"),
        ("published_quota_snapshots", "SELECT * FROM quota_snapshots"),
        (
            "published_official_announcements",
            "SELECT * FROM official_announcements",
        ),
        ("published_official_quota_rules", "SELECT * FROM official_quota_rules"),
    ),
    "etf": (
        ("published_etf_metadata", "SELECT * FROM etf_metadata"),
        ("published_etf_quotes", "SELECT * FROM etf_quotes"),
        ("published_etf_daily", "SELECT * FROM etf_daily"),
        ("published_etf_announcements", "SELECT * FROM etf_announcements"),
    ),
}

_QDII_SCHEDULE_MINUTE = {
    SOURCE_EASTMONEY: 5,
    SOURCE_GUANGFA: 35,
    SOURCE_BOSERA: 40,
    SOURCE_EFUNDS: 45,
}


def _now():
    return datetime.now(BJT)


def _max_text(first, second):
    values = [value for value in (first, second) if value]
    return max(values) if values else None


def _source_times(conn, domain):
    sources = {}

    def merge(source, observed_at=None, effective_at=None):
        if not source:
            return
        current = sources.setdefault(source, {
            "observed_at": None, "effective_at": None,
        })
        current["observed_at"] = _max_text(
            current["observed_at"], observed_at
        )
        current["effective_at"] = _max_text(
            current["effective_at"], effective_at
        )

    if domain == "qdii":
        for row in conn.execute(
                "SELECT source,MAX(observed_at) observed_at "
                "FROM quota_current GROUP BY source"):
            merge(row[0], row[1])
        for row in conn.execute(
                "SELECT source,MAX(observed_at),MAX(effective_at) "
                "FROM official_quota_rules GROUP BY source"):
            source = row[0]
            if source in sources:
                # 同一基金公司可能既有官网当前观测，也有公告结构化规则。
                # 公告抓取较新不能掩盖官网当前观测已经过期。
                sources[source]["structured_observed_at"] = row[1]
                sources[source]["effective_at"] = _max_text(
                    sources[source]["effective_at"], row[2]
                )
            else:
                merge(source, row[1], row[2])
        for row in conn.execute(
                "SELECT source,MAX(fetched_at),MAX(effective_at) "
                "FROM official_announcements GROUP BY source"):
            merge(row[0], row[1], row[2])
    else:
        for row in conn.execute(
                "SELECT source,MAX(quote_at) FROM etf_quotes GROUP BY source"):
            merge(row[0], row[1], row[1])
        for row in conn.execute(
                "SELECT source,MAX(updated_at) FROM etf_metadata GROUP BY source"):
            merge(row[0], row[1])
        for row in conn.execute(
                "SELECT source,MAX(fetched_at),MAX(announcement_date) "
                "FROM etf_announcements GROUP BY source"):
            merge(row[0], row[1], row[2])
    return sources


def _snapshot_id(domain, as_of, generation):
    stamp = as_of.strftime("%Y%m%dT%H%M%S%z")
    return f"{domain}-{stamp}-{generation:06d}"


def _publish_with_conn(conn, domain, as_of=None):
    if domain not in DOMAINS:
        raise ValueError(f"未知快照域: {domain}")
    published_at = as_of or _now()
    if published_at.tzinfo is None:
        published_at = published_at.replace(tzinfo=BJT)
    state = conn.execute(
        "SELECT dataset_generation,qdii_generation,etf_generation "
        "FROM dataset_state WHERE singleton=1"
    ).fetchone()
    if state is None:
        conn.execute("INSERT INTO dataset_state(singleton) VALUES (1)")
        dataset_generation = domain_generation = 0
    else:
        dataset_generation = state[0]
        domain_generation = state[1 if domain == "qdii" else 2]

    for published, select_sql in _COPY_QUERIES[domain]:
        conn.execute(f"DELETE FROM {published}")
        conn.execute(f"INSERT INTO {published} {select_sql}")

    dataset_generation += 1
    domain_generation += 1
    snapshot_id = _snapshot_id(domain, published_at, domain_generation)
    source_as_of = json.dumps(
        _source_times(conn, domain), ensure_ascii=False, sort_keys=True,
    )
    prefix = "qdii" if domain == "qdii" else "etf"
    conn.execute(
        f"UPDATE dataset_state SET dataset_generation=?,dataset_version=?,"
        f"{prefix}_generation=?,{prefix}_snapshot_id=?,{prefix}_as_of=?,"
        f"{prefix}_source_as_of=?,updated_at=? WHERE singleton=1",
        (
            dataset_generation, f"dataset-{dataset_generation:08d}",
            domain_generation, snapshot_id,
            published_at.isoformat(timespec="seconds"), source_as_of,
            published_at.isoformat(timespec="seconds"),
        ),
    )
    return snapshot_id


def initialize_snapshots(conn):
    """为新库或升级后的现有库建立首个可读快照。"""
    conn.execute("INSERT OR IGNORE INTO dataset_state(singleton) VALUES (1)")
    state = conn.execute(
        "SELECT qdii_snapshot_id,etf_snapshot_id FROM dataset_state WHERE singleton=1"
    ).fetchone()
    if not state[0]:
        _publish_with_conn(conn, "qdii")
    if not state[1]:
        _publish_with_conn(conn, "etf")


def publish_snapshot(domain, as_of=None):
    """原子重建一个域的发布读模型并切换其当前 snapshot_id。"""
    from db import get_conn

    with get_conn() as conn:
        return _publish_with_conn(conn, domain, as_of)


def _parse_time(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=BJT)
    return parsed.astimezone(BJT)


def _previous_weekday(day):
    day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def _expected_qdii_run(source, now):
    minute = _QDII_SCHEDULE_MINUTE.get(source)
    if minute is None:
        return None
    day = now.date()
    if day.weekday() >= 5 or (now.hour, now.minute) < (10, minute):
        day = _previous_weekday(day)
        return datetime.combine(day, datetime.min.time(), BJT).replace(
            hour=15, minute=minute
        )
    hour = min(now.hour, 15)
    if now.hour <= 15 and now.minute < minute:
        hour -= 1
    return datetime.combine(day, datetime.min.time(), BJT).replace(
        hour=hour, minute=minute
    )


def source_freshness(source, observed_at, *, domain="qdii", now=None,
                     explicitly_stale=False):
    """按来源调度判断 fresh/stale/missing，不用来源间相对时差代替 SLA。"""
    observed = _parse_time(observed_at)
    if observed is None:
        return "missing"
    if explicitly_stale:
        return "stale"
    current = (now or _now()).astimezone(BJT)
    if domain == "qdii":
        expected = _expected_qdii_run(source, current)
        if expected is not None:
            cutoff = expected - timedelta(minutes=STALE_THRESHOLD_MINUTES)
            return "stale" if observed < cutoff else "fresh"
        # 公告和结构化规则是工作日每日低频来源；当日任务尚未到点时，
        # 最近应完成批次仍是上一个工作日。
        expected_day = current.date()
        if (expected_day.weekday() >= 5
                or (current.hour, current.minute) < (8, 55)):
            expected_day = _previous_weekday(expected_day)
        expected = datetime.combine(
            expected_day, datetime.min.time(), BJT
        ).replace(hour=8, minute=55)
        cutoff = expected - timedelta(hours=12)
        return "stale" if observed < cutoff else "fresh"
    # ETF 行情发布频率为 5 分钟；停盘期间允许最近交易日收盘快照。
    day = current.date()
    if day.weekday() >= 5 or (current.hour, current.minute) < (9, 30):
        day = _previous_weekday(day)
        expected = datetime.combine(day, datetime.min.time(), BJT).replace(hour=15)
    elif (current.hour, current.minute) <= (11, 30):
        minute = current.minute - current.minute % 5
        expected = current.replace(minute=minute, second=0, microsecond=0)
    elif (current.hour, current.minute) < (13, 0):
        expected = current.replace(hour=11, minute=30, second=0, microsecond=0)
    elif (current.hour, current.minute) <= (15, 0):
        minute = current.minute - current.minute % 5
        expected = current.replace(minute=minute, second=0, microsecond=0)
    else:
        expected = current.replace(hour=15, minute=0, second=0, microsecond=0)
    return "stale" if observed < expected - timedelta(minutes=15) else "fresh"


def _context_from_row(row):
    result = dict(row)
    for domain in DOMAINS:
        raw = result.pop(f"{domain}_source_as_of") or "{}"
        sources = json.loads(raw)
        for source, values in sources.items():
            values["freshness"] = source_freshness(
                source, values.get("observed_at"), domain=domain,
            )
        result[f"{domain}_source_as_of"] = sources
    return result


def snapshot_context(conn=None):
    """返回产品组合版本和两个域的当前发布版本。"""
    if conn is not None:
        row = conn.execute("SELECT * FROM dataset_state WHERE singleton=1").fetchone()
        return _context_from_row(row)
    from db import get_read_conn

    with get_read_conn() as read_conn:
        row = read_conn.execute(
            "SELECT * FROM dataset_state WHERE singleton=1"
        ).fetchone()
    return _context_from_row(row)


def domain_metadata(context, domain):
    snapshot_id = context[f"{domain}_snapshot_id"]
    return {
        "snapshot_id": snapshot_id,
        f"{domain}_snapshot_id": snapshot_id,
        "as_of": context[f"{domain}_as_of"],
        "source_as_of": context[f"{domain}_source_as_of"],
        "dataset_version": context["dataset_version"],
    }


@contextmanager
def snapshot_read(domain):
    """在一个 SQLite 读事务中固定发布数据和版本元数据。"""
    from db import get_read_conn

    with get_read_conn() as conn:
        owner = not conn.in_transaction
        if owner:
            conn.execute("BEGIN")
        try:
            context = snapshot_context(conn)
            yield conn, domain_metadata(context, domain)
        finally:
            if owner and conn.in_transaction:
                conn.rollback()


def snapshot_response(domain):
    """让一个查询接口在固定域快照上执行并附加统一版本字段。"""
    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            with snapshot_read(domain) as (_, metadata):
                result = function(*args, **kwargs)
            if isinstance(result, dict):
                return {**result, **metadata}
            return result
        return wrapped
    return decorate


def cache_token(path):
    """返回查询路径所属域的快照 ID，隔离不同版本的进程内缓存。"""
    qdii_paths = {
        "/api/bootstrap", "/api/stats", "/api/dashboard", "/api/trends",
        "/api/qdii", "/api/announcements",
    }
    if path.startswith("/api/targets/"):
        context = snapshot_context()
        return context["dataset_version"] or "unpublished"
    if path in qdii_paths or path.startswith(("/api/quota/", "/api/compare/")):
        domain = "qdii"
    elif path == "/api/etfs" or path.startswith("/api/etfs/"):
        domain = "etf"
    else:
        return ""
    context = snapshot_context()
    return context[f"{domain}_snapshot_id"] or "unpublished"
