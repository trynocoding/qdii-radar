"""SQLite 数据库 schema 与连接管理。"""
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

import fcntl

from config import COLLECT_LOG_RETENTION_DAYS, DB_PATH, HISTORY_RETENTION_DAYS

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracking_targets (
    id            TEXT PRIMARY KEY,
    slug          TEXT NOT NULL UNIQUE,
    display_name  TEXT NOT NULL,
    aliases_json  TEXT NOT NULL
);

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
    tracking_target_id TEXT,                -- 标准化跟踪标的，仅在明确识别时填充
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

-- 场内 QDII ETF 使用独立语义，不与场外额度当前值/历史表混用。
CREATE TABLE IF NOT EXISTS etf_metadata (
    code              TEXT PRIMARY KEY,
    exchange          TEXT NOT NULL,
    short_name        TEXT NOT NULL,
    official_name     TEXT,
    tracking_target   TEXT,
    tracking_target_id TEXT,
    manager           TEXT,
    listing_date      TEXT,
    confirmation      TEXT NOT NULL,
    source            TEXT NOT NULL,
    source_url        TEXT NOT NULL,
    active            INTEGER NOT NULL DEFAULT 1,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_etf_metadata_scope
    ON etf_metadata(active, exchange, tracking_target, code);

CREATE TABLE IF NOT EXISTS etf_quotes (
    code              TEXT PRIMARY KEY,
    exchange          TEXT NOT NULL,
    source            TEXT NOT NULL,
    price             REAL,
    previous_close    REAL,
    change_pct        REAL,
    amount            REAL,
    iopv              REAL,
    iopv_origin       TEXT,
    premium_pct       REAL,
    security_status   TEXT NOT NULL DEFAULT 'unknown',
    raw_phase_code    TEXT,
    quote_at          TEXT NOT NULL,
    price_at          TEXT,
    iopv_at           TEXT,
    is_stale          INTEGER NOT NULL DEFAULT 0,
    updated_at        TEXT NOT NULL,
    FOREIGN KEY(code) REFERENCES etf_metadata(code)
);
CREATE INDEX IF NOT EXISTS idx_etf_quotes_sort
    ON etf_quotes(premium_pct, amount, change_pct, code);

CREATE TABLE IF NOT EXISTS etf_daily (
    code              TEXT NOT NULL,
    trade_date        TEXT NOT NULL,
    source            TEXT NOT NULL,
    close_price       REAL,
    iopv              REAL,
    premium_pct       REAL,
    amount            REAL,
    quote_at          TEXT NOT NULL,
    PRIMARY KEY(code, trade_date),
    FOREIGN KEY(code) REFERENCES etf_metadata(code)
);
CREATE INDEX IF NOT EXISTS idx_etf_daily_code_date
    ON etf_daily(code, trade_date DESC);

CREATE TABLE IF NOT EXISTS etf_announcements (
    source_key        TEXT PRIMARY KEY,
    code              TEXT NOT NULL,
    exchange          TEXT NOT NULL,
    title             TEXT NOT NULL,
    announcement_date TEXT,
    url               TEXT NOT NULL,
    category          TEXT NOT NULL,
    source            TEXT NOT NULL,
    fetched_at        TEXT NOT NULL,
    FOREIGN KEY(code) REFERENCES etf_metadata(code)
);
CREATE INDEX IF NOT EXISTS idx_etf_announcement_code_date
    ON etf_announcements(code, announcement_date DESC);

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
    fetched_at        TEXT NOT NULL,
    parsed_at         TEXT,
    parse_status      TEXT,
    parser_version    INTEGER,
    parse_message     TEXT
);
CREATE INDEX IF NOT EXISTS idx_announcement_fund_date
    ON official_announcements(fund_code, announcement_date DESC);

-- 从官方公告正文提取的份额级规则。公告主代码与实际适用份额不是一一对应，
-- 因此独立保存目标代码、渠道范围、业务口径和生效时间，不回写代销观测。
CREATE TABLE IF NOT EXISTS official_quota_rules (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    announcement_id   INTEGER NOT NULL,
    fund_code         TEXT NOT NULL,
    manager           TEXT NOT NULL,
    source            TEXT NOT NULL,
    channel_scope     TEXT NOT NULL,
    scope_note        TEXT,
    investor_type     TEXT NOT NULL DEFAULT 'all',
    operation         TEXT NOT NULL DEFAULT 'subscription',
    limit_period      TEXT NOT NULL DEFAULT 'daily',
    aggregation       TEXT,
    purchase_status   TEXT NOT NULL,
    limit_state       TEXT NOT NULL,
    daily_limit_yuan  REAL,
    daily_limit_raw   TEXT,
    effective_at      TEXT,
    announced_at      TEXT,
    evidence_title    TEXT NOT NULL,
    evidence_url      TEXT NOT NULL,
    rule_text         TEXT,
    observed_at       TEXT NOT NULL,
    quality           TEXT NOT NULL DEFAULT 'confirmed',
    parser_version    INTEGER NOT NULL,
    UNIQUE(announcement_id, fund_code, channel_scope, investor_type, operation)
);
CREATE INDEX IF NOT EXISTS idx_official_rule_fund_effective
    ON official_quota_rules(fund_code, effective_at DESC, announcement_id DESC);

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

-- 面向查询端的原子发布读模型。采集器只写上面的运行表；任务完成后由
-- snapshots 模块在同一事务中重建对应域并切换 dataset_state 指针。
CREATE TABLE IF NOT EXISTS published_qdii_funds AS
    SELECT * FROM funds WHERE 0;
CREATE TABLE IF NOT EXISTS published_quota_current AS
    SELECT * FROM quota_current WHERE 0;
CREATE TABLE IF NOT EXISTS published_quota_snapshots AS
    SELECT * FROM quota_snapshots WHERE 0;
CREATE TABLE IF NOT EXISTS published_official_announcements AS
    SELECT * FROM official_announcements WHERE 0;
CREATE TABLE IF NOT EXISTS published_official_quota_rules AS
    SELECT * FROM official_quota_rules WHERE 0;

CREATE TABLE IF NOT EXISTS published_etf_metadata AS
    SELECT * FROM etf_metadata WHERE 0;
CREATE TABLE IF NOT EXISTS published_etf_quotes AS
    SELECT * FROM etf_quotes WHERE 0;
CREATE TABLE IF NOT EXISTS published_etf_daily AS
    SELECT * FROM etf_daily WHERE 0;
CREATE TABLE IF NOT EXISTS published_etf_announcements AS
    SELECT * FROM etf_announcements WHERE 0;

CREATE TABLE IF NOT EXISTS dataset_state (
    singleton             INTEGER PRIMARY KEY CHECK(singleton=1),
    dataset_generation    INTEGER NOT NULL DEFAULT 0,
    dataset_version       TEXT,
    qdii_generation       INTEGER NOT NULL DEFAULT 0,
    qdii_snapshot_id      TEXT,
    qdii_as_of            TEXT,
    qdii_source_as_of     TEXT NOT NULL DEFAULT '{}',
    etf_generation        INTEGER NOT NULL DEFAULT 0,
    etf_snapshot_id       TEXT,
    etf_as_of             TEXT,
    etf_source_as_of      TEXT NOT NULL DEFAULT '{}',
    updated_at            TEXT
);
"""


def _create_query_indexes(conn):
    """创建当前 schema 的查询索引。"""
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
        CREATE INDEX IF NOT EXISTS idx_official_rule_fund_effective
            ON official_quota_rules(fund_code, effective_at DESC, announcement_id DESC);
        CREATE INDEX IF NOT EXISTS idx_funds_public_scope
            ON funds(is_qdii, active, trade_mode, currency, code);
        CREATE INDEX IF NOT EXISTS idx_funds_tracking_target
            ON funds(tracking_target_id, trade_mode, active, code);
        CREATE INDEX IF NOT EXISTS idx_published_qdii_funds_scope
            ON published_qdii_funds(is_qdii, active, trade_mode, currency, code);
        CREATE INDEX IF NOT EXISTS idx_published_qdii_target
            ON published_qdii_funds(tracking_target_id, code);
        CREATE INDEX IF NOT EXISTS idx_published_quota_scope
            ON published_quota_current(source, investor_type, operation, fund_code);
        CREATE INDEX IF NOT EXISTS idx_published_quota_status
            ON published_quota_current(source, investor_type, operation,
                                       purchase_status, sale_status, limit_state,
                                       daily_limit_yuan DESC, fund_code);
        CREATE INDEX IF NOT EXISTS idx_published_quota_history
            ON published_quota_snapshots(fund_code, source, collected_at);
        CREATE INDEX IF NOT EXISTS idx_published_announcement_latest
            ON published_official_announcements(
                fund_code, relevant, announcement_date DESC, id DESC);
        CREATE INDEX IF NOT EXISTS idx_published_rule_effective
            ON published_official_quota_rules(
                fund_code, effective_at DESC, announcement_id DESC);
        CREATE INDEX IF NOT EXISTS idx_published_etf_metadata_scope
            ON published_etf_metadata(active, exchange, tracking_target, code);
        CREATE INDEX IF NOT EXISTS idx_published_etf_target
            ON published_etf_metadata(tracking_target_id, active, code);
        CREATE INDEX IF NOT EXISTS idx_published_etf_quotes_sort
            ON published_etf_quotes(premium_pct, amount, change_pct, code);
        CREATE INDEX IF NOT EXISTS idx_published_etf_daily_date
            ON published_etf_daily(code, trade_date DESC);
        CREATE INDEX IF NOT EXISTS idx_published_etf_announcement_date
            ON published_etf_announcements(code, announcement_date DESC);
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
    """跨 Uvicorn worker 串行化 schema 初始化。"""
    lock_path = Path(f"{path}.init.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def init_db():
    """按当前 schema 初始化数据库；开发期旧库应直接重建。"""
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
                from tracking_targets import seed_tracking_targets
                seed_tracking_targets(conn)
                _create_query_indexes(conn)
                from snapshots import initialize_snapshots
                initialize_snapshots(conn)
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
        conn.execute(
            "DELETE FROM etf_daily WHERE trade_date < ?", (history_cutoff[:10],)
        )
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
