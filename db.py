"""SQLite 数据库 schema、幂等迁移与连接管理。"""
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

import fcntl

from config import COLLECT_LOG_RETENTION_DAYS, DB_PATH, HISTORY_RETENTION_DAYS

SCHEMA = """
CREATE TABLE IF NOT EXISTS funds (
    code        TEXT PRIMARY KEY,          -- 基金代码
    name        TEXT NOT NULL,             -- 基金简称
    type        TEXT,                      -- 基金类型，如 QDII-普通股票 / 指数型-海外股票
    pinyin      TEXT,                      -- 拼音缩写
    pinyin_full TEXT,                      -- 拼音全称
    is_qdii     INTEGER DEFAULT 0,         -- 是否 QDII/海外基金
    currency    TEXT,                      -- 币种: 人民币 / 非人民币(美元、港币现汇等)
    share_class TEXT,                      -- 份额类别: A/C/D/E/I/F/H/-(无标识)
    manager     TEXT,                      -- 基金管理人(公司简称, 来自 jbgk 页)
    trade_mode  TEXT DEFAULT 'otc',        -- otc=场外申购; exchange=场内 ETF
    active      INTEGER DEFAULT 1,         -- 是否仍在最新全量清单中
    last_seen_at TEXT,                     -- 最近一次在全量清单中出现
    eid_fund_id TEXT,                      -- 证监会电子披露平台内部基金 ID
    updated_at  TEXT                       -- 清单更新时间(ISO)
);

-- 仅在状态或额度发生变化时追加快照，形成可审计时间序列。
CREATE TABLE IF NOT EXISTS quota_snapshots (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    fund_code         TEXT NOT NULL,       -- 基金代码
    source            TEXT NOT NULL,       -- 数据源: eastmoney / 官网等
    subscribe_status  TEXT,                -- 申购状态: 开放/限大额/暂停/暂不销售/无数据
    daily_limit_yuan  REAL,                -- 单日限额(元); 0=暂停申购, NULL=开放无限额或未知
    daily_limit_raw   TEXT,                -- 限额原始文本, 如 "5元"/"100万元"
    raw_text          TEXT,                -- 交易状态整段原文, 便于追溯纠错
    collected_at      TEXT NOT NULL,       -- 采集时间(ISO)
    is_anomaly        INTEGER DEFAULT 0,   -- 异常标记: 限额突变待复核
    run_id            INTEGER,             -- 所属采集批次
    channel           TEXT,                -- 渠道: distributor/direct_online/official_public
    investor_type     TEXT DEFAULT 'individual',
    operation         TEXT DEFAULT 'subscription',
    observed_at       TEXT,                -- 单只基金实际观测时间
    quality           TEXT DEFAULT 'confirmed',
    purchase_status   TEXT DEFAULT 'unknown', -- purchasable/suspended/unknown
    sale_status       TEXT DEFAULT 'unknown', -- on_sale/not_sold/unknown
    limit_state       TEXT DEFAULT 'unknown'  -- known_amount/not_stated/not_applicable/unknown
);
CREATE INDEX IF NOT EXISTS idx_quota_code_src_time
    ON quota_snapshots(fund_code, source, collected_at);
CREATE INDEX IF NOT EXISTS idx_quota_src_time
    ON quota_snapshots(source, collected_at);
CREATE INDEX IF NOT EXISTS idx_quota_anomaly_time
    ON quota_snapshots(is_anomaly, collected_at);

-- 每个基金/渠道的当前可信状态。历史表只存变化，避免小时级重复快照无限增长。
CREATE TABLE IF NOT EXISTS quota_current (
    fund_code         TEXT NOT NULL,
    source            TEXT NOT NULL,
    channel           TEXT NOT NULL,
    investor_type     TEXT NOT NULL DEFAULT 'individual',
    operation         TEXT NOT NULL DEFAULT 'subscription',
    subscribe_status  TEXT,
    daily_limit_yuan  REAL,
    daily_limit_raw   TEXT,
    raw_text          TEXT,
    observed_at       TEXT NOT NULL,
    run_id            INTEGER,
    quality           TEXT NOT NULL DEFAULT 'confirmed',
    is_anomaly        INTEGER NOT NULL DEFAULT 0,
    purchase_status   TEXT NOT NULL DEFAULT 'unknown',
    sale_status       TEXT NOT NULL DEFAULT 'unknown',
    limit_state       TEXT NOT NULL DEFAULT 'unknown',
    PRIMARY KEY(fund_code, source, channel, investor_type, operation)
);
CREATE INDEX IF NOT EXISTS idx_current_src_time
    ON quota_current(source, observed_at);

-- 采集日志
CREATE TABLE IF NOT EXISTS collect_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task        TEXT NOT NULL,             -- fund_list / quota
    source      TEXT,
    status      TEXT,                      -- ok / fail / partial
    total       INTEGER,
    success     INTEGER,
    no_data     INTEGER DEFAULT 0,
    fail        INTEGER,
    started_at  TEXT,
    finished_at TEXT,
    message     TEXT
);
CREATE INDEX IF NOT EXISTS idx_collect_task_id ON collect_log(task, id);

-- 官方公告证据层：只保存可追溯元数据；结构化额度规则留空时不做猜测。
CREATE TABLE IF NOT EXISTS official_announcements (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key        TEXT NOT NULL UNIQUE,
    fund_code         TEXT NOT NULL,
    title             TEXT NOT NULL,
    announcement_date TEXT,
    url               TEXT NOT NULL,
    source            TEXT NOT NULL DEFAULT 'csrc_eid',
    relevant          INTEGER NOT NULL DEFAULT 1,
    effective_at      TEXT,
    channel_scope     TEXT,
    investor_type     TEXT,
    operation         TEXT,
    subscribe_status  TEXT,
    daily_limit_yuan  REAL,
    fetched_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_announcement_fund_date
    ON official_announcements(fund_code, announcement_date DESC);

-- 第一方访问统计：不保存原始 IP、完整 UA 或完整 referrer URL。
CREATE TABLE IF NOT EXISTS analytics_visitor_day (
    day             TEXT NOT NULL,
    visitor_hash    TEXT NOT NULL,
    country_code    TEXT NOT NULL DEFAULT 'unknown',
    region_code     TEXT NOT NULL DEFAULT 'unknown',
    region_name     TEXT NOT NULL DEFAULT '未知',
    referrer_group  TEXT NOT NULL DEFAULT 'unknown',
    referrer_domain TEXT,
    device_type     TEXT NOT NULL DEFAULT 'other',
    pageviews       INTEGER NOT NULL DEFAULT 1,
    first_seen_at   TEXT NOT NULL,
    last_seen_at    TEXT NOT NULL,
    PRIMARY KEY(day, visitor_hash)
);
CREATE INDEX IF NOT EXISTS idx_analytics_visitor_day_region
    ON analytics_visitor_day(day, country_code, region_code);

CREATE TABLE IF NOT EXISTS analytics_daily (
    day       TEXT PRIMARY KEY,
    pageviews INTEGER NOT NULL,
    visitors  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS analytics_dimension_daily (
    day       TEXT NOT NULL,
    dimension TEXT NOT NULL,
    value     TEXT NOT NULL,
    pageviews INTEGER NOT NULL,
    visitors  INTEGER NOT NULL,
    PRIMARY KEY(day, dimension, value)
);
CREATE INDEX IF NOT EXISTS idx_analytics_dimension_day
    ON analytics_dimension_daily(dimension, day);
"""


def _migrate(conn):
    """对已存在的库做字段迁移(幂等)"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(funds)")}
    if "currency" not in cols:
        conn.execute("ALTER TABLE funds ADD COLUMN currency TEXT")
    if "share_class" not in cols:
        conn.execute("ALTER TABLE funds ADD COLUMN share_class TEXT")
    if "manager" not in cols:
        conn.execute("ALTER TABLE funds ADD COLUMN manager TEXT")
    if "trade_mode" not in cols:
        conn.execute("ALTER TABLE funds ADD COLUMN trade_mode TEXT DEFAULT 'otc'")
    if "active" not in cols:
        conn.execute("ALTER TABLE funds ADD COLUMN active INTEGER DEFAULT 1")
    if "last_seen_at" not in cols:
        conn.execute("ALTER TABLE funds ADD COLUMN last_seen_at TEXT")
    if "eid_fund_id" not in cols:
        conn.execute("ALTER TABLE funds ADD COLUMN eid_fund_id TEXT")

    snap_cols = {r[1] for r in conn.execute("PRAGMA table_info(quota_snapshots)")}
    for name, ddl in {
        "run_id": "INTEGER",
        "channel": "TEXT",
        "investor_type": "TEXT DEFAULT 'individual'",
        "operation": "TEXT DEFAULT 'subscription'",
        "observed_at": "TEXT",
        "quality": "TEXT DEFAULT 'confirmed'",
        "purchase_status": "TEXT DEFAULT 'unknown'",
        "sale_status": "TEXT DEFAULT 'unknown'",
        "limit_state": "TEXT DEFAULT 'unknown'",
    }.items():
        if name not in snap_cols:
            conn.execute(f"ALTER TABLE quota_snapshots ADD COLUMN {name} {ddl}")

    current_cols = {r[1] for r in conn.execute("PRAGMA table_info(quota_current)")}
    for name, ddl in {
        "purchase_status": "TEXT NOT NULL DEFAULT 'unknown'",
        "sale_status": "TEXT NOT NULL DEFAULT 'unknown'",
        "limit_state": "TEXT NOT NULL DEFAULT 'unknown'",
    }.items():
        if name not in current_cols:
            conn.execute(f"ALTER TABLE quota_current ADD COLUMN {name} {ddl}")

    log_cols = {r[1] for r in conn.execute("PRAGMA table_info(collect_log)")}
    if "source" not in log_cols:
        conn.execute("ALTER TABLE collect_log ADD COLUMN source TEXT")
    if "no_data" not in log_cols:
        conn.execute("ALTER TABLE collect_log ADD COLUMN no_data INTEGER DEFAULT 0")

    # 历史数据兼容：ETF 联接仍是场外基金；纯 ETF 归为场内并从产品主视图排除。
    conn.execute(
        "UPDATE funds SET trade_mode=CASE "
        "WHEN UPPER(name) LIKE '%ETF%' AND name NOT LIKE '%联接%' THEN 'exchange' "
        "ELSE 'otc' END"
    )
    conn.execute("UPDATE funds SET active=1 WHERE active IS NULL")
    conn.execute("UPDATE funds SET last_seen_at=updated_at WHERE last_seen_at IS NULL")
    conn.execute("UPDATE quota_snapshots SET channel=CASE WHEN source='eastmoney' "
                 "THEN 'distributor' ELSE 'direct_online' END WHERE channel IS NULL")
    # 广发/博时来源只公开额度字段，响应没有渠道和可售标记；纠正旧版本将其
    # 误标为网上直销的记录。空限额字段也不能据此推断为“开放申购”。
    conn.execute(
        "DELETE FROM quota_current WHERE source IN ('guangfa','bosera') "
        "AND channel='direct_online' AND EXISTS (SELECT 1 FROM quota_current q2 "
        "WHERE q2.fund_code=quota_current.fund_code AND q2.source=quota_current.source "
        "AND q2.channel='official_public' AND q2.investor_type=quota_current.investor_type "
        "AND q2.operation=quota_current.operation)"
    )
    conn.execute(
        "UPDATE quota_current SET channel='official_public' "
        "WHERE source IN ('guangfa','bosera') AND channel='direct_online'"
    )
    conn.execute(
        "UPDATE quota_snapshots SET channel='official_public' "
        "WHERE source IN ('guangfa','bosera') AND channel='direct_online'"
    )
    conn.execute(
        "UPDATE quota_snapshots SET subscribe_status='无数据',quality='no_data' "
        "WHERE source IN ('guangfa','bosera') AND subscribe_status='开放申购'"
    )
    conn.execute(
        "DELETE FROM quota_current "
        "WHERE source IN ('guangfa','bosera') AND subscribe_status='开放申购'"
    )
    conn.execute("UPDATE quota_snapshots SET observed_at=collected_at WHERE observed_at IS NULL")
    conn.execute("UPDATE quota_snapshots SET quality=CASE "
                 "WHEN subscribe_status='无数据' THEN 'no_data' "
                 "WHEN subscribe_status='未知' OR (subscribe_status='限大额' AND daily_limit_yuan IS NULL) "
                 "THEN 'partial' ELSE 'confirmed' END")

    # 将旧版单字段状态保守回填为正交语义。无法从历史证据确认的维度保持 unknown，
    # 不因字段为空而猜测渠道在售或确认无限额。
    for table in ("quota_snapshots", "quota_current"):
        conn.execute(
            f"UPDATE {table} SET purchase_status=CASE "
            "WHEN subscribe_status IN ('开放申购','限大额') THEN 'purchasable' "
            "WHEN subscribe_status='暂停申购' THEN 'suspended' "
            "WHEN subscribe_status='暂不销售' AND "
            "     (raw_text LIKE '%基金申购规则：%开放申购%' "
            "      OR raw_text LIKE '%基金申购规则：%限大额%') THEN 'purchasable' "
            "WHEN subscribe_status='暂不销售' AND "
            "     raw_text LIKE '%基金申购规则：%暂停申购%' THEN 'suspended' "
            "ELSE 'unknown' END "
            "WHERE purchase_status IS NULL OR purchase_status='unknown'"
        )
        conn.execute(
            f"UPDATE {table} SET sale_status=CASE "
            "WHEN raw_text LIKE '%fundIsSale=false%' "
            "  OR raw_text LIKE '%天天基金渠道可售：否%' THEN 'not_sold' "
            "WHEN raw_text LIKE '%fundIsSale=true%' "
            "  OR raw_text LIKE '%天天基金渠道可售：是%' THEN 'on_sale' "
            "WHEN channel='direct_online' THEN 'on_sale' "
            "ELSE 'unknown' END "
            "WHERE sale_status IS NULL OR sale_status='unknown'"
        )
        conn.execute(
            f"UPDATE {table} SET limit_state=CASE "
            "WHEN sale_status='not_sold' THEN 'not_applicable' "
            "WHEN daily_limit_yuan>0 THEN 'known_amount' "
            "WHEN purchase_status='suspended' THEN 'not_applicable' "
            "WHEN purchase_status='purchasable' AND subscribe_status='开放申购' "
            "THEN 'not_stated' "
            "ELSE 'unknown' END "
            "WHERE limit_state IS NULL OR limit_state='unknown'"
        )

    # 为旧库建立当前状态；只补不存在的键，避免覆盖新系统的最新观测时间。
    conn.execute(
        "INSERT OR IGNORE INTO quota_current "
        "(fund_code,source,channel,investor_type,operation,subscribe_status,"
        " daily_limit_yuan,daily_limit_raw,raw_text,observed_at,run_id,quality,is_anomaly,"
        " purchase_status,sale_status,limit_state) "
        "SELECT q.fund_code,q.source,COALESCE(q.channel,CASE WHEN q.source='eastmoney' "
        "THEN 'distributor' ELSE 'direct_online' END),'individual','subscription',"
        "q.subscribe_status,q.daily_limit_yuan,q.daily_limit_raw,q.raw_text,"
        "COALESCE(q.observed_at,q.collected_at),q.run_id,COALESCE(q.quality,'confirmed'),q.is_anomaly,"
        "COALESCE(q.purchase_status,'unknown'),COALESCE(q.sale_status,'unknown'),"
        "COALESCE(q.limit_state,'unknown') "
        "FROM quota_snapshots q WHERE q.id=(SELECT q2.id FROM quota_snapshots q2 "
        "WHERE q2.fund_code=q.fund_code AND q2.source=q.source "
        "ORDER BY q2.collected_at DESC,q2.id DESC LIMIT 1) "
        "AND q.subscribe_status NOT IN ('无数据','未知') "
        "AND NOT (q.subscribe_status='限大额' AND q.daily_limit_yuan IS NULL)"
    )


def _create_performance_indexes(conn):
    """创建依赖迁移后字段的查询索引。"""
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_current_source_scope_fund
            ON quota_current(source, investor_type, operation, fund_code);
        CREATE INDEX IF NOT EXISTS idx_current_source_status_limit
            ON quota_current(source, investor_type, operation, subscribe_status,
                             daily_limit_yuan DESC, fund_code);
        CREATE INDEX IF NOT EXISTS idx_current_source_semantics
            ON quota_current(source, investor_type, operation, purchase_status,
                             sale_status, limit_state, daily_limit_yuan DESC, fund_code);
        CREATE INDEX IF NOT EXISTS idx_announcement_latest
            ON official_announcements(fund_code, relevant, announcement_date DESC, id DESC);
        CREATE INDEX IF NOT EXISTS idx_funds_public_scope
            ON funds(is_qdii, active, trade_mode, currency, code);
        """
    )


_read_local = threading.local()
_initialized = False
_initialized_path = None
_init_lock = threading.Lock()


def _close_thread_read_connection():
    conn = getattr(_read_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass
    _read_local.conn = None
    _read_local.path = None


@contextmanager
def _process_init_lock(path):
    """跨 Uvicorn worker 串行化 schema 迁移。"""
    lock_path = Path(f"{path}.init.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def init_db():
    """初始化数据库，并把迁移与 WAL 配置移出请求热路径。"""
    global _initialized, _initialized_path
    path = str(DB_PATH)
    with _init_lock:
        if getattr(_read_local, "path", None) != path:
            _close_thread_read_connection()
        with _process_init_lock(path):
            with sqlite3.connect(DB_PATH, timeout=30) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA busy_timeout=30000")
                conn.execute("PRAGMA wal_autocheckpoint=1000")
                conn.execute("PRAGMA journal_size_limit=67108864")
                conn.executescript(SCHEMA)
                _migrate(conn)
                _create_performance_indexes(conn)
                conn.execute("PRAGMA optimize")
        _initialized = True
        _initialized_path = path


def _ensure_initialized():
    if not _initialized or _initialized_path != str(DB_PATH):
        init_db()


def _configure_connection(conn, *, readonly=False):
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000" if readonly else "PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    if readonly:
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-4096")
        conn.execute("PRAGMA mmap_size=134217728")
        conn.execute("PRAGMA query_only=ON")
    else:
        conn.execute("PRAGMA synchronous=NORMAL")
    return conn


@contextmanager
def get_conn():
    """采集器与统计写入使用的短生命周期连接。"""
    _ensure_initialized()
    conn = _configure_connection(sqlite3.connect(DB_PATH, timeout=30))
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


@contextmanager
def get_read_conn():
    """FastAPI 同步查询线程复用的只读 autocommit 连接。"""
    _ensure_initialized()
    path = str(DB_PATH)
    conn = getattr(_read_local, "conn", None)
    if conn is None or getattr(_read_local, "path", None) != path:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        uri = DB_PATH.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)
        _configure_connection(conn, readonly=True)
        _read_local.conn = conn
        _read_local.path = path
    try:
        yield conn
    except sqlite3.Error:
        try:
            conn.close()
        finally:
            _read_local.conn = None
            _read_local.path = None
        raise


def prune_history(history_days=HISTORY_RETENTION_DAYS,
                  log_days=COLLECT_LOG_RETENTION_DAYS):
    """清理过期变化历史和运行日志，返回删除数量。"""
    history_cutoff = (datetime.now() - timedelta(days=history_days)).isoformat(timespec="seconds")
    log_cutoff = (datetime.now() - timedelta(days=log_days)).isoformat(timespec="seconds")
    with get_conn() as conn:
        snapshots = conn.execute(
            "DELETE FROM quota_snapshots WHERE observed_at < ?", (history_cutoff,)
        ).rowcount
        logs = conn.execute(
            "DELETE FROM collect_log WHERE started_at < ?", (log_cutoff,)
        ).rowcount
    return snapshots, logs


def prune_analytics(detail_days, aggregate_days):
    """清理访问统计明细和长期聚合，返回各表删除行数。"""
    today = datetime.now().date()
    detail_cutoff = (today - timedelta(days=detail_days - 1)).isoformat()
    aggregate_cutoff = (today - timedelta(days=aggregate_days - 1)).isoformat()
    with get_conn() as conn:
        details = conn.execute(
            "DELETE FROM analytics_visitor_day WHERE day < ?", (detail_cutoff,)
        ).rowcount
        daily = conn.execute(
            "DELETE FROM analytics_daily WHERE day < ?", (aggregate_cutoff,)
        ).rowcount
        dimensions = conn.execute(
            "DELETE FROM analytics_dimension_daily WHERE day < ?",
            (aggregate_cutoff,),
        ).rowcount
    return details, daily, dimensions


if __name__ == "__main__":
    init_db()
    print(f"数据库已初始化: {DB_PATH}")
