import unittest

import db
from quota_store import finish_run, save_observation, start_run
from tests.db_case import TemporaryDatabaseCase


def observation(status, limit=None, raw=None):
    return {
        "subscribe_status": status,
        "daily_limit_yuan": limit,
        "daily_limit_raw": raw,
        "raw_text": raw or status,
    }


class TestQuotaStore(TemporaryDatabaseCase):
    def setUp(self):
        super().setUp()
        self.add_fund()

    def test_change_only_history_and_current_refresh(self):
        save_observation("000001", "eastmoney", observation("限大额", 1000, "1000元"))
        save_observation("000001", "eastmoney", observation("限大额", 1000, "1000元"))
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM quota_snapshots").fetchone()[0], 1)
            current = conn.execute("SELECT * FROM quota_current").fetchone()
        self.assertEqual(current["daily_limit_yuan"], 1000)
        self.assertEqual(current["investor_type"], "individual")
        self.assertEqual(current["channel"], "distributor")

    def test_official_limit_without_channel_is_not_labelled_direct(self):
        save_observation("000001", "guangfa", observation("限大额", 100, "100元"))
        with db.get_conn() as conn:
            current = conn.execute(
                "SELECT channel FROM quota_current WHERE source='guangfa'"
            ).fetchone()
        self.assertEqual(current["channel"], "official_public")

    def test_no_data_and_partial_do_not_destroy_exact_current(self):
        save_observation("000001", "eastmoney", observation("限大额", 1000, "1000元"))
        self.assertEqual(
            save_observation("000001", "eastmoney", observation("无数据")), "no_data"
        )
        self.assertEqual(
            save_observation("000001", "eastmoney", observation("限大额", None, "限大额")),
            "no_data",
        )
        with db.get_conn() as conn:
            current = conn.execute("SELECT * FROM quota_current").fetchone()
            history_count = conn.execute("SELECT COUNT(*) FROM quota_snapshots").fetchone()[0]
        self.assertEqual(current["daily_limit_yuan"], 1000)
        self.assertEqual(current["quality"], "confirmed")
        self.assertEqual(history_count, 1)

    def test_large_change_is_marked_anomaly(self):
        save_observation("000001", "eastmoney", observation("限大额", 1000, "1000元"))
        save_observation("000001", "eastmoney", observation("限大额", 100000, "10万元"))
        with db.get_conn() as conn:
            current = conn.execute("SELECT is_anomaly FROM quota_current").fetchone()[0]
            snapshots = conn.execute(
                "SELECT is_anomaly FROM quota_snapshots ORDER BY id"
            ).fetchall()
        self.assertEqual(current, 1)
        self.assertEqual([r[0] for r in snapshots], [0, 1])

    def test_partial_first_observation_is_visible_but_counted_incomplete(self):
        outcome = save_observation(
            "000001", "eastmoney", observation("限大额", None, "限大额")
        )
        with db.get_conn() as conn:
            current = conn.execute("SELECT quality FROM quota_current").fetchone()[0]
        self.assertEqual(outcome, "no_data")
        self.assertEqual(current, "partial")

    def test_run_lifecycle_tracks_no_data_and_actual_total(self):
        run_id, _ = start_run("fund_list", "eastmoney", 1)
        finish_run(run_id, "ok", 500, 0, 0, "done", total=27000)
        with db.get_conn() as conn:
            row = conn.execute("SELECT * FROM collect_log WHERE id=?", (run_id,)).fetchone()
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["total"], 27000)
        self.assertEqual(row["success"], 500)


if __name__ == "__main__":
    unittest.main()
