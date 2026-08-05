import asyncio
import sqlite3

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

    def test_serialized_cache_supports_hit_etag_and_private_storage(self):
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
        self.assertIn("private", second.headers["cache-control"])
        self.assertEqual(second.headers["vary"], "Authorization")

    def test_cache_key_normalizes_query_parameter_order(self):
        with TestClient(app.app) as client:
            first = client.get("/api/qdii?sort=code_asc&limit=20")
            second = client.get("/api/qdii?limit=20&sort=code_asc")

        self.assertEqual(first.headers["x-qdii-cache"], "MISS")
        self.assertEqual(second.headers["x-qdii-cache"], "HIT")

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
        self.assertEqual(
            set(result), {"stats", "dashboard", "trends", "qdii"}
        )
        self.assertEqual(result["qdii"]["items"][0]["code"], "000001")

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


if __name__ == "__main__":
    import unittest

    unittest.main()
