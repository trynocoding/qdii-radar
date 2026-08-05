import json
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

import analytics
import app
from db import get_conn, prune_analytics
from tests.db_case import TemporaryDatabaseCase


class FakeGeoProvider:
    name = "fake"

    def lookup(self, ip):
        if str(ip).startswith("203.0.113."):
            return analytics.GeoResult("CN", "BJ", "北京")
        return analytics.GeoResult("US", "CA", "California")

    def status(self):
        return {"provider": self.name, "ready": True,
                "database_updated_at": "2026-08-01T00:00:00+08:00"}


class TestAnalytics(TemporaryDatabaseCase):
    def setUp(self):
        super().setUp()
        app._hits.clear()
        app._analytics_hits.clear()
        self.enabled = patch.object(analytics, "ANALYTICS_ENABLED", True)
        self.secret = patch.object(
            analytics, "ANALYTICS_SECRET", "test-secret-that-is-at-least-32-bytes"
        )
        self.geo = patch.object(analytics, "geo_provider", FakeGeoProvider())
        self.enabled.start()
        self.secret.start()
        self.geo.start()
        self.addCleanup(self.geo.stop)
        self.addCleanup(self.secret.stop)
        self.addCleanup(self.enabled.stop)
        self.now = datetime(2026, 8, 5, 14, 0, tzinfo=ZoneInfo("Asia/Shanghai"))

    def test_duplicate_pageviews_increment_pv_not_uv_and_store_no_raw_identity(self):
        for _ in range(2):
            recorded, reason = analytics.record_pageview(
                "203.0.113.8",
                "Mozilla/5.0 (Windows NT 10.0) Chrome/130.0",
                "https://www.baidu.com/s?wd=qdii-secret-query",
                "sky.trynocoding.top",
                now=self.now,
            )
            self.assertTrue(recorded)
            self.assertEqual(reason, "recorded")

        result = analytics.summary("7d", now=self.now)
        self.assertEqual(result["today"], {"pv": 2, "uv": 1})
        self.assertEqual(result["month_uv"], 1)
        self.assertEqual(len(result["daily"]), 7)
        self.assertEqual(result["referrers"][0]["label"], "search")
        with get_conn() as conn:
            row = dict(conn.execute(
                "SELECT * FROM analytics_visitor_day"
            ).fetchone())
        serialized = json.dumps(row, ensure_ascii=False)
        self.assertNotIn("203.0.113.8", serialized)
        self.assertNotIn("Chrome/130.0", serialized)
        self.assertNotIn("qdii-secret-query", serialized)
        self.assertEqual(row["referrer_domain"], "www.baidu.com")

    def test_repeat_visit_upgrades_unknown_geo_after_database_is_enabled(self):
        analytics.geo_provider = analytics.GeoProvider()
        analytics.record_pageview(
            "203.0.113.8", "Mozilla/5.0 (Windows NT 10.0)", "",
            "sky.trynocoding.top", now=self.now,
        )
        analytics.geo_provider = FakeGeoProvider()
        analytics.record_pageview(
            "203.0.113.8", "Mozilla/5.0 (Windows NT 10.0)", "",
            "sky.trynocoding.top", now=self.now,
        )

        with get_conn() as conn:
            visitor = conn.execute(
                "SELECT country_code,region_code,region_name,pageviews "
                "FROM analytics_visitor_day"
            ).fetchone()
            region_rollups = conn.execute(
                "SELECT value,pageviews,visitors FROM analytics_dimension_daily "
                "WHERE dimension='region'"
            ).fetchall()
        self.assertEqual(tuple(visitor), ("CN", "BJ", "北京", 2))
        self.assertEqual(
            [tuple(row) for row in region_rollups],
            [("CN|BJ|北京", 2, 1)],
        )

    def test_range_summary_returns_aggregates_and_groups_small_regions(self):
        for last_octet in range(1, 7):
            analytics.record_pageview(
                f"203.0.113.{last_octet}",
                "Mozilla/5.0 (iPhone) Mobile Safari/605.1",
                "", "sky.trynocoding.top", now=self.now,
            )
        analytics.record_pageview(
            "198.51.100.2", "Mozilla/5.0 (X11; Linux) Firefox/120.0",
            "https://example.org/path?private=value", "sky.trynocoding.top",
            now=self.now,
        )
        result = analytics.summary("month", now=self.now)
        self.assertEqual(result["range_uv"], 7)
        self.assertEqual(result["provinces"][0]["label"], "北京")
        self.assertEqual(result["provinces"][0]["uv"], 6)
        self.assertEqual(result["countries"], [
            {"label": "其他", "pv": 1, "uv": 1}
        ])
        self.assertNotIn("visitor_hash", json.dumps(result))

    def test_bot_and_invalid_ip_are_not_recorded(self):
        self.assertEqual(
            analytics.record_pageview(
                "203.0.113.8", "Googlebot/2.1", "", "example.com", self.now
            ),
            (False, "bot"),
        )
        self.assertEqual(
            analytics.record_pageview(
                "not-an-ip", "Mozilla/5.0 (Windows NT 10.0)", "", "example.com",
                self.now,
            ),
            (False, "invalid_ip"),
        )
        self.assertEqual(analytics.summary("7d", self.now)["today"]["pv"], 0)

    def test_beacon_validates_origin_path_and_body(self):
        client = TestClient(app.app)
        headers = {
            "Origin": "http://testserver",
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/130.0",
            "X-Forwarded-For": "203.0.113.9",
        }
        response = client.post(
            "/api/analytics/pageview", headers=headers,
            content=json.dumps({"path": "/", "referrer": ""}),
        )
        self.assertEqual(response.status_code, 204)
        invalid = client.post(
            "/api/analytics/pageview",
            headers={**headers, "Origin": "https://evil.example"},
            content=json.dumps({"path": "/", "referrer": ""}),
        )
        self.assertEqual(invalid.status_code, 403)
        wrong_path = client.post(
            "/api/analytics/pageview", headers=headers,
            content=json.dumps({"path": "/api/stats", "referrer": ""}),
        )
        self.assertEqual(wrong_path.status_code, 400)
        with get_conn() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM analytics_visitor_day"
            ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_retention_prunes_detail_and_aggregate_independently(self):
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO analytics_visitor_day "
                "(day,visitor_hash,first_seen_at,last_seen_at) VALUES "
                "('2000-01-01','hash','2000-01-01','2000-01-01')"
            )
            conn.execute(
                "INSERT INTO analytics_daily VALUES ('2000-01-01',1,1)"
            )
            conn.execute(
                "INSERT INTO analytics_dimension_daily VALUES "
                "('2000-01-01','device','other',1,1)"
            )
        self.assertEqual(prune_analytics(35, 365), (1, 1, 1))


if __name__ == "__main__":
    unittest.main()
