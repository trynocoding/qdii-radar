import unittest
from types import SimpleNamespace

import db
from quota_store import (
    finish_run,
    save_observation,
    save_observations_batch,
    start_run,
)
from tests.db_case import TemporaryDatabaseCase


def observation(status, limit=None, raw=None):
    purchase_status = (
        "purchasable" if status in {"开放申购", "限大额"}
        else "suspended" if status == "暂停申购"
        else "unknown"
    )
    sale_status = "not_sold" if status == "暂不销售" else "unknown"
    limit_state = (
        "not_applicable" if status in {"暂停申购", "暂不销售"}
        else "known_amount" if limit is not None and limit > 0
        else "not_stated" if status == "开放申购"
        else "unknown"
    )
    return {
        "subscribe_status": status,
        "daily_limit_yuan": limit,
        "daily_limit_raw": raw,
        "raw_text": raw or status,
        "purchase_status": purchase_status,
        "sale_status": sale_status,
        "limit_state": limit_state,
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
        self.assertEqual(current["purchase_status"], "purchasable")
        self.assertEqual(current["sale_status"], "unknown")
        self.assertEqual(current["limit_state"], "known_amount")

    def test_official_limit_without_channel_is_not_labelled_direct(self):
        save_observation("000001", "guangfa", observation("限大额", 100, "100元"))
        with db.get_conn() as conn:
            current = conn.execute(
                "SELECT channel FROM quota_current WHERE source='guangfa'"
            ).fetchone()
        self.assertEqual(current["channel"], "official_public")

    def test_missing_semantic_dimensions_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "purchase_status"):
            save_observation(
                "000001", "eastmoney",
                {"subscribe_status": "限大额", "daily_limit_yuan": 100,
                 "daily_limit_raw": "100元", "raw_text": "限额100元"},
            )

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

    def test_batch_uses_observation_time_and_updates_changed_manager(self):
        item = SimpleNamespace(
            code="000001",
            parsed=observation("开放申购"),
            observed_at="2026-08-05T10:01:02",
            manager="测试基金",
        )
        self.assertEqual(
            save_observations_batch([item], "eastmoney"), ["success"],
        )
        with db.get_conn() as conn:
            current = conn.execute("SELECT * FROM quota_current").fetchone()
            snapshot = conn.execute("SELECT * FROM quota_snapshots").fetchone()
            manager = conn.execute(
                "SELECT manager FROM funds WHERE code='000001'"
            ).fetchone()[0]
        self.assertEqual(current["observed_at"], item.observed_at)
        self.assertEqual(snapshot["observed_at"], item.observed_at)
        self.assertEqual(snapshot["collected_at"], item.observed_at)
        self.assertEqual(manager, "测试基金")

    def test_same_or_empty_manager_does_not_write_fund_row(self):
        with db.get_conn() as conn:
            conn.execute("UPDATE funds SET manager='测试基金' WHERE code='000001'")
            conn.execute("CREATE TABLE manager_updates(count INTEGER)")
            conn.execute("INSERT INTO manager_updates VALUES (0)")
            conn.execute(
                "CREATE TRIGGER count_manager_updates AFTER UPDATE OF manager ON funds "
                "BEGIN UPDATE manager_updates SET count=count+1; END"
            )
        base = {
            "code": "000001",
            "parsed": observation("开放申购"),
            "observed_at": "2026-08-05T10:01:02",
        }
        save_observations_batch(
            [SimpleNamespace(**base, manager="测试基金")], "eastmoney",
        )
        save_observations_batch(
            [SimpleNamespace(**base, manager=None)], "eastmoney",
        )
        with db.get_conn() as conn:
            updates = conn.execute("SELECT count FROM manager_updates").fetchone()[0]
        self.assertEqual(updates, 0)

    def test_batch_rolls_back_only_its_own_transaction(self):
        self.add_fund(code="000002")
        self.add_fund(code="000003")
        first = SimpleNamespace(
            code="000001", parsed=observation("开放申购"),
            observed_at="2026-08-05T10:00:00", manager=None,
        )
        save_observations_batch([first], "eastmoney")
        second = SimpleNamespace(
            code="000002", parsed=observation("开放申购"),
            observed_at="2026-08-05T10:00:01", manager="应回滚基金",
        )
        invalid = SimpleNamespace(
            code="000003", parsed=observation("非法状态"),
            observed_at="2026-08-05T10:00:02", manager=None,
        )

        with self.assertRaises(ValueError):
            save_observations_batch([second, invalid], "eastmoney")

        with db.get_conn() as conn:
            codes = [row[0] for row in conn.execute(
                "SELECT fund_code FROM quota_current ORDER BY fund_code"
            )]
            rolled_back_manager = conn.execute(
                "SELECT manager FROM funds WHERE code='000002'"
            ).fetchone()[0]
        self.assertEqual(codes, ["000001"])
        self.assertIsNone(rolled_back_manager)

    def test_batch_keeps_anomaly_and_change_snapshot_boundaries(self):
        items = [
            SimpleNamespace(
                code="000001",
                parsed=observation("限大额", 1000, "1000元"),
                observed_at="2026-08-05T10:00:00", manager=None,
            ),
            SimpleNamespace(
                code="000001",
                parsed={
                    **observation("限大额", 1000, "1000元"),
                    "raw_text": "只改变原文",
                },
                observed_at="2026-08-05T10:00:01", manager=None,
            ),
            SimpleNamespace(
                code="000001",
                parsed=observation("限大额", 50000, "5万元"),
                observed_at="2026-08-05T10:00:02", manager=None,
            ),
            SimpleNamespace(
                code="000001",
                parsed=observation("限大额", 100, "100元"),
                observed_at="2026-08-05T10:00:03", manager=None,
            ),
        ]
        save_observations_batch(items, "eastmoney")

        with db.get_conn() as conn:
            current = conn.execute("SELECT * FROM quota_current").fetchone()
            snapshots = conn.execute(
                "SELECT is_anomaly FROM quota_snapshots ORDER BY id"
            ).fetchall()
        self.assertEqual(current["is_anomaly"], 1)
        self.assertEqual([row[0] for row in snapshots], [0, 0, 1])

    def test_single_and_batch_paths_keep_same_business_semantics(self):
        self.add_fund(code="000002")
        sequence = [
            observation("限大额", None, "限大额"),
            observation("限大额", 1000, "1000元"),
            {
                **observation("限大额", 1000, "1000元"),
                "raw_text": "额度相同但原文变化",
            },
            observation("无数据"),
        ]
        for index, item in enumerate(sequence):
            single_outcome = save_observation("000001", "eastmoney", item)
            batch_outcome = save_observations_batch(
                [SimpleNamespace(
                    code="000002", parsed=item,
                    observed_at=f"2026-08-05T10:00:0{index}", manager=None,
                )],
                "eastmoney",
            )[0]
            self.assertEqual(single_outcome, batch_outcome)

        current_fields = (
            "subscribe_status", "daily_limit_yuan", "daily_limit_raw",
            "raw_text", "quality", "is_anomaly",
        )
        snapshot_fields = (
            "subscribe_status", "daily_limit_yuan", "daily_limit_raw",
            "raw_text", "quality", "is_anomaly",
        )
        with db.get_conn() as conn:
            current_rows = {
                row["fund_code"]: tuple(row[field] for field in current_fields)
                for row in conn.execute(
                    "SELECT * FROM quota_current ORDER BY fund_code"
                )
            }
            snapshots = {
                code: [
                    tuple(row[field] for field in snapshot_fields)
                    for row in conn.execute(
                        "SELECT * FROM quota_snapshots WHERE fund_code=? ORDER BY id",
                        (code,),
                    )
                ]
                for code in ("000001", "000002")
            }
        self.assertEqual(current_rows["000001"], current_rows["000002"])
        self.assertEqual(snapshots["000001"], snapshots["000002"])

    def test_single_and_batch_paths_match_for_all_statuses(self):
        cases = [
            observation("开放申购"),
            observation("限大额", 1000, "1000元"),
            observation("暂停申购", 0),
            observation("暂不销售"),
            observation("无数据"),
            observation("未知"),
        ]
        business_fields = (
            "subscribe_status", "daily_limit_yuan", "daily_limit_raw",
            "raw_text", "quality", "is_anomaly",
        )
        for index, item in enumerate(cases):
            single_code = f"1{index:05d}"
            batch_code = f"2{index:05d}"
            with self.subTest(status=item["subscribe_status"]):
                single_outcome = save_observation(
                    single_code, "eastmoney", item,
                )
                batch_outcome = save_observations_batch(
                    [SimpleNamespace(
                        code=batch_code, parsed=item,
                        observed_at="2026-08-05T10:00:00", manager=None,
                    )],
                    "eastmoney",
                )[0]
                self.assertEqual(single_outcome, batch_outcome)

                with db.get_conn() as conn:
                    single_current = conn.execute(
                        "SELECT * FROM quota_current WHERE fund_code=?",
                        (single_code,),
                    ).fetchone()
                    batch_current = conn.execute(
                        "SELECT * FROM quota_current WHERE fund_code=?",
                        (batch_code,),
                    ).fetchone()
                    single_snapshots = conn.execute(
                        "SELECT * FROM quota_snapshots WHERE fund_code=?",
                        (single_code,),
                    ).fetchall()
                    batch_snapshots = conn.execute(
                        "SELECT * FROM quota_snapshots WHERE fund_code=?",
                        (batch_code,),
                    ).fetchall()

                if single_current is None:
                    self.assertIsNone(batch_current)
                else:
                    self.assertEqual(
                        tuple(single_current[field] for field in business_fields),
                        tuple(batch_current[field] for field in business_fields),
                    )
                self.assertEqual(len(single_snapshots), len(batch_snapshots))
                if single_snapshots:
                    self.assertEqual(
                        tuple(single_snapshots[0][field]
                              for field in business_fields),
                        tuple(batch_snapshots[0][field]
                              for field in business_fields),
                    )


if __name__ == "__main__":
    unittest.main()
