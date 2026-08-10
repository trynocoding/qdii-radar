from datetime import datetime
import sqlite3
from unittest.mock import patch
from zoneinfo import ZoneInfo

import app
import db
import scheduler
import snapshots
from quota_store import save_observation
from snapshots import publish_snapshot, snapshot_context, source_freshness
from tests.db_case import TemporaryDatabaseCase


BJT = ZoneInfo("Asia/Shanghai")


def open_observation():
    return {
        "subscribe_status": "开放申购",
        "daily_limit_yuan": None,
        "daily_limit_raw": None,
        "raw_text": "开放申购",
        "purchase_status": "purchasable",
        "sale_status": "on_sale",
        "limit_state": "not_stated",
    }


class TestSnapshotPublishing(TemporaryDatabaseCase):
    def test_combined_target_cache_uses_dataset_version(self):
        before = snapshots.cache_token("/api/targets/nasdaq-100")
        publish_snapshot("qdii")
        after_qdii = snapshots.cache_token("/api/targets/nasdaq-100")
        publish_snapshot("etf")
        after_etf = snapshots.cache_token("/api/targets/nasdaq-100")

        self.assertTrue(before.startswith("dataset-"))
        self.assertNotEqual(before, after_qdii)
        self.assertNotEqual(after_qdii, after_etf)

    def test_qdii_changes_are_invisible_until_atomic_publish(self):
        before = snapshot_context()
        self.add_fund()
        save_observation("000001", "eastmoney", open_observation())

        self.assertEqual(app.stats()["total_qdii"], 0)
        snapshot_id = publish_snapshot("qdii")
        result = app.stats()
        after = snapshot_context()

        self.assertEqual(result["total_qdii"], 1)
        self.assertEqual(result["qdii_snapshot_id"], snapshot_id)
        self.assertEqual(
            set(result["source_as_of"]["eastmoney"]),
            {"observed_at", "effective_at", "freshness"},
        )
        self.assertNotEqual(before["qdii_snapshot_id"], snapshot_id)
        self.assertEqual(before["etf_snapshot_id"], after["etf_snapshot_id"])
        self.assertNotEqual(before["dataset_version"], after["dataset_version"])

    def test_etf_publish_does_not_change_qdii_snapshot(self):
        before = snapshot_context()
        now = "2026-08-10T10:15:00+08:00"
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO etf_metadata(code,exchange,short_name,confirmation,"
                "source,source_url,updated_at) VALUES (?,?,?,?,?,?,?)",
                ("513100", "SSE", "纳指ETF", "sse_cross_border_etf",
                 "sse", "https://www.sse.com.cn/", now),
            )
        etf_snapshot_id = publish_snapshot("etf")
        result = app.list_etfs(limit=20, offset=0)
        after = snapshot_context()

        self.assertEqual(result["etf_snapshot_id"], etf_snapshot_id)
        self.assertEqual(result["total_count"], 1)
        self.assertEqual(before["qdii_snapshot_id"], after["qdii_snapshot_id"])

    def test_bootstrap_children_share_one_qdii_snapshot(self):
        self.add_fund()
        save_observation("000001", "eastmoney", open_observation())
        self.publish_qdii()
        result = app.bootstrap()
        listing = app.list_qdii(
            q="", quick="", share_class="", sort="code_asc", limit=20, offset=0,
        )
        detail = app.fund_detail("000001")
        ids = {
            result["qdii_snapshot_id"],
            result["stats"]["qdii_snapshot_id"],
            result["dashboard"]["qdii_snapshot_id"],
            result["qdii"]["qdii_snapshot_id"],
            listing["qdii_snapshot_id"],
            detail["qdii_snapshot_id"],
        }
        self.assertEqual(len(ids), 1)

    def test_failed_publish_rolls_back_tables_and_snapshot_pointer(self):
        before = snapshot_context()
        self.add_fund()
        original = snapshots._COPY_QUERIES["qdii"]
        broken = (
            original[0],
            ("published_quota_current", "SELECT * FROM table_does_not_exist"),
        )

        with patch.dict(snapshots._COPY_QUERIES, {"qdii": broken}):
            with self.assertRaises(sqlite3.OperationalError):
                publish_snapshot("qdii")

        after = snapshot_context()
        self.assertEqual(app.stats()["total_qdii"], 0)
        self.assertEqual(before["qdii_snapshot_id"], after["qdii_snapshot_id"])
        self.assertEqual(before["dataset_version"], after["dataset_version"])

    def test_source_freshness_uses_each_source_schedule(self):
        now = datetime(2026, 8, 10, 11, 20, tzinfo=BJT)
        self.assertEqual(
            source_freshness(
                "eastmoney", "2026-08-10T11:08:00", now=now
            ),
            "fresh",
        )
        self.assertEqual(
            source_freshness(
                "yifangda", "2026-08-05T15:45:00", now=now
            ),
            "stale",
        )

    def test_structured_rule_time_does_not_hide_stale_official_observation(self):
        self.add_fund()
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO quota_current(fund_code,source,channel,investor_type,"
                "operation,subscribe_status,observed_at,purchase_status,sale_status,"
                "limit_state) VALUES ('000001','guangfa','official_public',"
                "'individual','subscription','限大额','2026-08-05T15:35:00',"
                "'unknown','unknown','known_amount')"
            )
            announcement_id = conn.execute(
                "INSERT INTO official_announcements(source_key,fund_code,title,url,"
                "source,fetched_at) VALUES ('rule','000001','规则','https://example.test',"
                "'csrc_eid','2026-08-10T08:55:00')"
            ).lastrowid
            conn.execute(
                "INSERT INTO official_quota_rules(announcement_id,fund_code,manager,"
                "source,channel_scope,purchase_status,limit_state,effective_at,"
                "evidence_title,evidence_url,observed_at,parser_version) VALUES "
                "(?, '000001','广发基金','guangfa','all_channels','purchasable',"
                "'known_amount','2026-08-10','规则','https://example.test',"
                "'2026-08-10T08:55:00',1)",
                (announcement_id,),
            )
        publish_snapshot("qdii")
        source = snapshot_context()["qdii_source_as_of"]["guangfa"]
        self.assertEqual(source["observed_at"], "2026-08-05T15:35:00")
        self.assertEqual(source["structured_observed_at"], "2026-08-10T08:55:00")
        self.assertEqual(source["effective_at"], "2026-08-10")
        self.assertEqual(source["freshness"], "stale")
        stats_source = {
            item["source"]: item for item in app.stats()["sources"]
        }["guangfa"]
        self.assertEqual(stats_source["latest"], "2026-08-05T15:35:00")
        self.assertEqual(stats_source["observed_at"], "2026-08-05T15:35:00")
        self.assertEqual(stats_source["freshness"], "stale")

    def test_dataset_version_combines_independent_domain_versions(self):
        before = app.dataset_version()
        self.add_fund()
        publish_snapshot("qdii")
        after_qdii = app.dataset_version()
        publish_snapshot("etf")
        after_etf = app.dataset_version()

        self.assertNotEqual(
            before["dataset_version"], after_qdii["dataset_version"]
        )
        self.assertNotEqual(
            after_qdii["dataset_version"], after_etf["dataset_version"]
        )
        self.assertNotEqual(
            before["qdii_snapshot_id"], after_qdii["qdii_snapshot_id"]
        )
        self.assertEqual(
            before["etf_snapshot_id"], after_qdii["etf_snapshot_id"]
        )
        self.assertEqual(
            after_qdii["qdii_snapshot_id"], after_etf["qdii_snapshot_id"]
        )
        self.assertNotEqual(
            after_qdii["etf_snapshot_id"], after_etf["etf_snapshot_id"]
        )

    def test_failed_collection_keeps_previous_published_snapshot(self):
        before = snapshot_context()["qdii_snapshot_id"]

        def fail(_run_id):
            raise RuntimeError("collector failed")

        with patch.object(scheduler.log, "exception"):
            scheduler._run_task("quota", "eastmoney", 1, fail, "测试采集")
        after = snapshot_context()["qdii_snapshot_id"]
        with db.get_conn() as conn:
            status = conn.execute(
                "SELECT status FROM collect_log ORDER BY id DESC LIMIT 1"
            ).fetchone()[0]
        self.assertEqual(after, before)
        self.assertEqual(status, "fail")

    def test_partial_collection_publishes_preserved_current_state(self):
        before = snapshot_context()["qdii_snapshot_id"]
        scheduler._run_task(
            "quota", "eastmoney", 2, lambda _run_id: (1, 0, 1), "测试采集"
        )
        after = snapshot_context()["qdii_snapshot_id"]
        with db.get_conn() as conn:
            status = conn.execute(
                "SELECT status FROM collect_log ORDER BY id DESC LIMIT 1"
            ).fetchone()[0]
        self.assertNotEqual(after, before)
        self.assertEqual(status, "partial")
