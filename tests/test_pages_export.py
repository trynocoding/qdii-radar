import json
from datetime import datetime
from pathlib import Path

from market_sessions import BJT
from scripts.export_pages import export_site
from snapshots import source_freshness
from tests.db_case import TemporaryDatabaseCase


class TestPagesExport(TemporaryDatabaseCase):
    def test_exports_public_queries_and_subdirectory_links(self):
        self.add_fund()
        self.publish_qdii()
        output = Path(self._tmp.name) / "site"
        export_site(output)

        funds = json.loads((output / "data/qdii.json").read_text(encoding="utf-8"))
        self.assertEqual([item["code"] for item in funds["items"]], ["000001"])
        self.assertTrue((output / "data/compare/000001.json").is_file())
        self.assertTrue((output / "announcements/index.html").is_file())

        home = (output / "index.html").read_text(encoding="utf-8")
        self.assertIn('href="announcements/"', home)
        self.assertIn('src="static-api.js"', home)
        self.assertIn('<time class="snapshot-stamp"', home)
        self.assertIn("--font-ui: system-ui", home)
        self.assertIn('id="theme-toggle" aria-pressed=', home)
        self.assertIn("Content-Security-Policy", home)
        self.assertNotIn("/api/analytics", home)
        self.assertNotIn("setInterval", home)

        target = (output / "targets/nasdaq-100/index.html").read_text(encoding="utf-8")
        self.assertIn('href="../../"', target)
        self.assertIn('src="../../static-api.js"', target)
        self.assertIn('const slug="nasdaq-100"', target)
        self.assertIn("--font-ui: system-ui", target)
        self.assertFalse(list(output.rglob("*.db")))

    def test_empty_database_does_not_replace_deployment(self):
        output = Path(self._tmp.name) / "site"
        with self.assertRaisesRegex(RuntimeError, "快照均为空"):
            export_site(output)
        self.assertFalse(output.exists())

    def test_etf_freshness_follows_the_two_daily_slots(self):
        friday_afternoon = "2026-08-07T14:00:00+08:00"
        monday_morning = "2026-08-10T11:00:00+08:00"
        for observed, hour, expected in (
            (friday_afternoon, 10, "fresh"),
            (friday_afternoon, 11, "stale"),
            (monday_morning, 13, "fresh"),
            (monday_morning, 14, "stale"),
        ):
            with self.subTest(observed=observed, hour=hour):
                now = datetime(2026, 8, 10, hour, 5, tzinfo=BJT)
                self.assertEqual(source_freshness("sse", observed, domain="etf", now=now), expected)
