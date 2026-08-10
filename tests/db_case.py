import tempfile
import unittest
from pathlib import Path

import db
from snapshots import publish_snapshot


class TemporaryDatabaseCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_path = db.DB_PATH
        self._old_initialized = db._initialized
        self._old_initialized_path = db._initialized_path
        db._close_thread_read_connection()
        db.DB_PATH = Path(self._tmp.name) / "test.db"
        db._initialized = False
        db._initialized_path = None
        db.init_db()

    def tearDown(self):
        db._close_thread_read_connection()
        db.DB_PATH = self._old_path
        db._initialized = self._old_initialized
        db._initialized_path = self._old_initialized_path
        self._tmp.cleanup()

    def add_fund(self, code="000001", name="测试全球股票(QDII)A", **overrides):
        values = {
            "type": "QDII-普通股票",
            "currency": "人民币",
            "share_class": "A",
            "trade_mode": "otc",
            "active": 1,
        }
        values.update(overrides)
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO funds(code,name,type,is_qdii,currency,share_class,trade_mode,active) "
                "VALUES (?,?,?,1,?,?,?,?)",
                (code, name, values["type"], values["currency"],
                 values["share_class"], values["trade_mode"], values["active"]),
            )

    def publish_qdii(self):
        return publish_snapshot("qdii")

    def publish_etf(self):
        return publish_snapshot("etf")
