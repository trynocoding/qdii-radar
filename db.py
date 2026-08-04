"""SQLite 数据库 schema 与连接管理"""
import sqlite3
from contextlib import contextmanager
from config import DB_PATH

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
    updated_at  TEXT                       -- 清单更新时间(ISO)
);

-- 每次采集插入一条快照，形成时间序列，便于看额度变化历史
CREATE TABLE IF NOT EXISTS quota_snapshots (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    fund_code         TEXT NOT NULL,       -- 基金代码
    source            TEXT NOT NULL,       -- 数据源: eastmoney / 官网等
    subscribe_status  TEXT,                -- 申购状态: 开放申购/限大额/暂停申购/无数据
    daily_limit_yuan  REAL,                -- 单日限额(元); 0=暂停申购, NULL=开放无限额或未知
    daily_limit_raw   TEXT,                -- 限额原始文本, 如 "5元"/"100万元"
    raw_text          TEXT,                -- 交易状态整段原文, 便于追溯纠错
    collected_at      TEXT NOT NULL,       -- 采集时间(ISO)
    is_anomaly        INTEGER DEFAULT 0    -- 异常标记: 限额突变待复核
);
CREATE INDEX IF NOT EXISTS idx_quota_code_src_time
    ON quota_snapshots(fund_code, source, collected_at);

-- 采集日志
CREATE TABLE IF NOT EXISTS collect_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task        TEXT NOT NULL,             -- fund_list / quota
    status      TEXT,                      -- ok / fail / partial
    total       INTEGER,
    success     INTEGER,
    fail        INTEGER,
    started_at  TEXT,
    finished_at TEXT,
    message     TEXT
);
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


def init_db():
    """初始化数据库(幂等)"""
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(SCHEMA)
        _migrate(conn)


_initialized = False


@contextmanager
def get_conn():
    global _initialized
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    # WAL: 读不阻塞写、写不阻塞读(仅写-写互斥), 改善 web 读 + scheduler 写 并发。
    # synchronous=NORMAL: WAL 下足够安全且更快(默认 FULL 每次写 fsync)。
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    if not _initialized:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.commit()
        _initialized = True
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


if __name__ == "__main__":
    init_db()
    print(f"数据库已初始化: {DB_PATH}")
