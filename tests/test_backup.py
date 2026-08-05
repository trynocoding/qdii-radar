import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts.backup_db import backup_database


class TestBackup(unittest.TestCase):
    def test_online_backup_is_readable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.db"
            output = root / "backups"
            with sqlite3.connect(source) as conn:
                conn.execute("CREATE TABLE sample(value TEXT)")
                conn.execute("INSERT INTO sample VALUES ('ok')")
            target = backup_database(source, output, keep_days=14)
            with sqlite3.connect(target) as conn:
                self.assertEqual(conn.execute("SELECT value FROM sample").fetchone()[0], "ok")
                self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")


if __name__ == "__main__":
    unittest.main()
