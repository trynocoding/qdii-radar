import asyncio
import base64
import sqlite3
from unittest.mock import patch

from fastapi import Request
from fastapi.testclient import TestClient

import app
import db
from tests.db_case import TemporaryDatabaseCase


class TestWebPerformancePaths(TemporaryDatabaseCase):
    def setUp(self):
        super().setUp()
        app._hits.clear()
        app._response_cache.clear()
        self.add_fund("000001", "测试全球股票(QDII)A")
        self.publish_qdii()

    def test_serialized_cache_supports_hit_etag_and_public_storage(self):
        with TestClient(app.app) as client:
            first = client.get("/api/stats")
            second = client.get("/api/stats")
            not_modified = client.get(
                "/api/stats", headers={"If-None-Match": second.headers["etag"]}
            )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.headers["x-qdii-cache"], "MISS")
        self.assertEqual(second.headers["x-qdii-cache"], "HIT")
        self.assertEqual(first.content, second.content)
        self.assertEqual(not_modified.status_code, 304)
        self.assertEqual(not_modified.content, b"")
        self.assertIn("public", second.headers["cache-control"])
        self.assertEqual(second.headers["vary"], "Authorization")

    def test_normal_pages_are_public_when_admin_password_is_missing(self):
        with patch.object(app, "ADMIN_PASSWORD", ""):
            with TestClient(app.app) as client:
                homepage = client.get("/")
                stats = client.get("/api/stats")
                pageview = client.post("/api/analytics/pageview")

        self.assertEqual(homepage.status_code, 200)
        self.assertEqual(stats.status_code, 200)
        self.assertIn("public", stats.headers["cache-control"])
        self.assertEqual(pageview.status_code, 204)

    def test_admin_paths_fail_closed_when_password_is_missing(self):
        with patch.object(app, "ADMIN_PASSWORD", ""):
            with TestClient(app.app) as client:
                page = client.get("/analytics")
                summary = client.get("/api/analytics/summary")

        self.assertEqual(page.status_code, 503)
        self.assertEqual(summary.status_code, 503)
        self.assertEqual(page.json()["error"], "管理接口认证未配置")
        self.assertEqual(page.headers["cache-control"], "no-store")

    def test_admin_paths_require_valid_basic_auth_before_cache(self):
        credentials = base64.b64encode(b"admin:correct-password").decode()
        valid_headers = {"Authorization": f"Basic {credentials}"}
        wrong_headers = {"Authorization": "Basic YWRtaW46d3Jvbmc="}

        with (
            patch.object(app, "ADMIN_USERNAME", "admin"),
            patch.object(app, "ADMIN_PASSWORD", "correct-password"),
            TestClient(app.app) as client,
        ):
            anonymous_page = client.get("/analytics")
            wrong_page = client.get("/analytics", headers=wrong_headers)
            authenticated_page = client.get(
                "/analytics", headers=valid_headers
            )
            first_summary = client.get(
                "/api/analytics/summary", headers=valid_headers
            )
            cached_summary = client.get(
                "/api/analytics/summary", headers=valid_headers
            )
            anonymous_after_cache = client.get("/api/analytics/summary")

        self.assertEqual(anonymous_page.status_code, 401)
        self.assertIn("Basic", anonymous_page.headers["www-authenticate"])
        self.assertEqual(anonymous_page.headers["cache-control"], "no-store")
        self.assertEqual(wrong_page.status_code, 401)
        self.assertEqual(authenticated_page.status_code, 200)
        self.assertEqual(first_summary.status_code, 200)
        self.assertEqual(first_summary.headers["x-qdii-cache"], "MISS")
        self.assertEqual(cached_summary.headers["x-qdii-cache"], "HIT")
        self.assertIn("private", cached_summary.headers["cache-control"])
        self.assertEqual(anonymous_after_cache.status_code, 401)

    def test_cache_key_normalizes_query_parameter_order(self):
        with TestClient(app.app) as client:
            first = client.get("/api/qdii?sort=code_asc&limit=20")
            second = client.get("/api/qdii?limit=20&sort=code_asc")

        self.assertEqual(first.headers["x-qdii-cache"], "MISS")
        self.assertEqual(second.headers["x-qdii-cache"], "HIT")

    def test_snapshot_publish_moves_public_api_to_a_new_cache_namespace(self):
        with TestClient(app.app) as client:
            first = client.get("/api/stats")
            self.add_fund("000002", "第二只测试全球股票(QDII)A")
            self.publish_qdii()
            second = client.get("/api/stats")

        self.assertEqual(first.headers["x-qdii-cache"], "MISS")
        self.assertEqual(second.headers["x-qdii-cache"], "MISS")
        self.assertNotEqual(
            first.json()["qdii_snapshot_id"], second.json()["qdii_snapshot_id"]
        )
        self.assertEqual(second.json()["total_qdii"], 2)

    def test_non_success_response_does_not_poison_single_flight(self):
        with TestClient(app.app) as client:
            first = client.get("/api/quota/999999")
            second = client.get("/api/quota/999999")

        self.assertEqual(first.status_code, 404)
        self.assertEqual(second.status_code, 404)
        self.assertNotIn("/api/quota/999999", app._response_cache._inflight)

    def test_cancelled_cache_leader_releases_waiters(self):
        request = Request({
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/stats",
            "raw_path": b"/api/stats",
            "query_string": b"",
            "headers": [],
            "client": ("203.0.113.10", 12345),
            "server": ("testserver", 80),
        })

        async def cancelled(_request):
            raise asyncio.CancelledError

        async def exercise():
            with self.assertRaises(asyncio.CancelledError):
                await app.rate_limit_and_cache(request, cancelled)

        asyncio.run(exercise())
        self.assertNotIn("/api/stats", app._response_cache._inflight)

    def test_bootstrap_returns_all_homepage_sections(self):
        result = app.bootstrap()
        self.assertTrue({"stats", "dashboard", "qdii"}.issubset(result))
        self.assertEqual(result["qdii_snapshot_id"], result["stats"]["qdii_snapshot_id"])
        self.assertEqual(result["qdii_snapshot_id"], result["qdii"]["qdii_snapshot_id"])
        self.assertEqual(result["qdii"]["items"][0]["code"], "000001")

    def test_announcements_page_and_api_are_public_and_searchable(self):
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO official_announcements "
                "(source_key,fund_code,title,announcement_date,url,fetched_at) "
                "VALUES ('test','000001','暂停大额申购公告','2026-08-06',"
                "'http://eid.csrc.gov.cn/fund/test','2026-08-06T12:00:00')"
            )
        self.publish_qdii()
        with TestClient(app.app) as client:
            page = client.get("/announcements")
            response = client.get("/api/announcements?q=暂停大额")
        self.assertEqual(page.status_code, 200)
        self.assertIn("申购相关官方公告", page.text)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["items"][0]["fund_code"], "000001")

    def test_read_connection_is_reused_and_query_only(self):
        with db.get_read_conn() as first:
            first_id = id(first)
            self.assertEqual(first.execute("PRAGMA query_only").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                first.execute("UPDATE funds SET name='禁止写入'")
        with db.get_read_conn() as second:
            self.assertEqual(id(second), first_id)
            self.assertEqual(
                second.execute(
                    "SELECT name FROM funds WHERE code='000001'"
                ).fetchone()[0],
                "测试全球股票(QDII)A",
            )

    def test_performance_indexes_keep_analytics_schema(self):
        with db.get_read_conn() as conn:
            indexes = {
                row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )
            }
            tables = {
                row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        self.assertIn("idx_current_source_scope_fund", indexes)
        self.assertIn("idx_current_source_status_limit", indexes)
        self.assertIn("idx_funds_public_scope", indexes)
        self.assertIn("analytics_visitor_day", tables)
        self.assertIn("analytics_daily", tables)
        self.assertIn("dataset_state", tables)
        self.assertIn("published_quota_current", tables)


if __name__ == "__main__":
    import unittest

    unittest.main()
