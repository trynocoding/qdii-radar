import sqlite3
import tempfile
import unittest
from pathlib import Path

import db


class TestLegacyMigration(unittest.TestCase):
    def test_old_snapshots_build_only_trusted_current_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.db"
            with sqlite3.connect(path) as conn:
                conn.executescript(
                    """
                    CREATE TABLE funds (
                      code TEXT PRIMARY KEY, name TEXT NOT NULL, type TEXT, pinyin TEXT,
                      pinyin_full TEXT, is_qdii INTEGER DEFAULT 0, currency TEXT,
                      share_class TEXT, manager TEXT, updated_at TEXT
                    );
                    CREATE TABLE quota_snapshots (
                      id INTEGER PRIMARY KEY AUTOINCREMENT, fund_code TEXT NOT NULL,
                      source TEXT NOT NULL, subscribe_status TEXT, daily_limit_yuan REAL,
                      daily_limit_raw TEXT, raw_text TEXT, collected_at TEXT NOT NULL,
                      is_anomaly INTEGER DEFAULT 0
                    );
                    CREATE TABLE collect_log (
                      id INTEGER PRIMARY KEY AUTOINCREMENT, task TEXT NOT NULL, status TEXT,
                      total INTEGER, success INTEGER, fail INTEGER, started_at TEXT,
                      finished_at TEXT, message TEXT
                    );
                    INSERT INTO funds(code,name,is_qdii,currency,share_class,updated_at)
                      VALUES ('000001','测试ETF(QDII)',1,'人民币','-','2026-01-01T00:00:00'),
                             ('000002','测试ETF联接(QDII)A',1,'人民币','A','2026-01-01T00:00:00'),
                             ('000003','广发全球测试(QDII)A',1,'人民币','A','2026-01-01T00:00:00'),
                             ('000004','博时全球测试(QDII)A',1,'人民币','A','2026-01-01T00:00:00');
                    INSERT INTO quota_snapshots(
                      fund_code,source,subscribe_status,daily_limit_yuan,collected_at)
                      VALUES ('000001','eastmoney','无数据',NULL,'2026-01-01T00:00:00'),
                             ('000002','eastmoney','限大额',1000,'2026-01-01T00:00:00'),
                             ('000003','guangfa','开放申购',NULL,'2026-01-01T00:00:00'),
                             ('000004','bosera','限大额',100,'2026-01-01T00:00:00');
                    """
                )
            old_path, old_initialized = db.DB_PATH, db._initialized
            try:
                db.DB_PATH = path
                db._initialized = False
                db.init_db()
                with db.get_conn() as conn:
                    modes = dict(conn.execute("SELECT code,trade_mode FROM funds"))
                    current = conn.execute(
                        "SELECT fund_code,daily_limit_yuan,channel,purchase_status,"
                        "sale_status,limit_state FROM quota_current "
                        "ORDER BY fund_code"
                    ).fetchall()
                    qualities = dict(conn.execute(
                        "SELECT subscribe_status,quality FROM quota_snapshots"
                    ))
                self.assertEqual(
                    modes,
                    {"000001": "exchange", "000002": "otc",
                     "000003": "otc", "000004": "otc"},
                )
                self.assertEqual(
                    [tuple(r) for r in current],
                    [("000002", 1000, "distributor", "purchasable", "unknown",
                      "known_amount"),
                     ("000004", 100, "official_public", "purchasable", "unknown",
                      "known_amount")],
                )
                self.assertEqual(qualities["无数据"], "no_data")
            finally:
                db.DB_PATH = old_path
                db._initialized = old_initialized


if __name__ == "__main__":
    unittest.main()
