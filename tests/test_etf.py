import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch

import app
import db
from collectors.etf import (
    _save_quotes,
    collect_etf_quotes,
    parse_sse_announcements,
    parse_sse_metadata,
    parse_sse_quotes,
    parse_szse_metadata,
    parse_szse_announcements,
    parse_szse_quote,
    parse_szse_pcf,
)
from scheduler import is_etf_trade_time
from tests.db_case import TemporaryDatabaseCase


FIXTURES = Path(__file__).parent / "fixtures"
BJT = timezone(timedelta(hours=8))


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class TestEtfParsers(TemporaryDatabaseCase):
    def test_sse_metadata_only_accepts_official_cross_border_type(self):
        rows = parse_sse_metadata(fixture("sse_etf_list.json"))
        self.assertEqual([row["code"] for row in rows], ["513100"])
        self.assertEqual(rows[0]["tracking_target"], "纳斯达克100指数")
        self.assertEqual(rows[0]["listing_date"], "2013-05-15")

    def test_szse_product_confirmation_excludes_hong_kong_connect_etf(self):
        payload = [{"data": [{
            "sys_key": "<a><u>159545</u></a>",
            "kzjcurl": "<a><u>恒生红利低波ETF易方达</u></a>",
            "nhzs": "HSHYLV", "glrmc": "易方达基金管理有限公司",
        }]}]
        self.assertIsNotNone(parse_szse_metadata(
            payload, {"code": "159545", "name": "恒生红利低波ETF易方达"}
        ))
        self.assertIsNone(parse_szse_metadata(
            payload, {"code": "159545", "name": "恒生港股通红利ETF易方达"}
        ))
        pcf = parse_szse_pcf(
            (FIXTURES / "szse_etf_pcf.txt").read_text(encoding="utf-8")
        )
        self.assertEqual(pcf["fund_type"], "跨境ETF")
        self.assertEqual(pcf["tracking_target"], "NDX")

    def test_premium_requires_positive_iopv_and_same_snapshot(self):
        rows = parse_sse_quotes(fixture("sse_etf_quotes.json"))
        by_code = {row["code"]: row for row in rows}
        self.assertAlmostEqual(by_code["513100"]["premium_pct"], 1.5)
        self.assertIsNone(by_code["513110"]["price"])
        self.assertIsNone(by_code["513110"]["premium_pct"])
        self.assertEqual(by_code["513110"]["trade_status"], "suspended")
        self.assertIsNone(by_code["513500"]["iopv"])
        self.assertIsNone(by_code["513500"]["premium_pct"])

        mismatch = fixture("szse_etf_quote.json")
        mismatch["data"]["marketTime"] = "2026-08-10 10:25:23"
        row = parse_szse_quote(mismatch)
        self.assertIsNone(row["premium_pct"])
        self.assertIsNone(row["iopv_at"])

    def test_szse_quote_uses_price_and_iopv_from_matching_observation(self):
        row = parse_szse_quote(fixture("szse_etf_quote.json"))
        self.assertEqual(row["trade_status"], "trading")
        self.assertAlmostEqual(row["premium_pct"], (0.87 / 0.86 - 1) * 100)
        self.assertEqual(row["price_at"], row["iopv_at"])

    def test_announcements_keep_only_official_risk_and_suspension(self):
        rows = parse_sse_announcements(
            fixture("sse_etf_announcements.json"), "513100"
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["category"], "suspension")
        self.assertTrue(rows[0]["url"].startswith("https://www.sse.com.cn/"))
        szse = parse_szse_announcements(
            fixture("szse_etf_announcements.json"), "159605"
        )
        self.assertEqual(len(szse), 1)
        self.assertEqual(szse[0]["category"], "risk")
        self.assertTrue(szse[0]["url"].startswith("https://disc.static.szse.cn/download/"))

    def test_trade_window_excludes_lunch_and_preopen(self):
        self.assertFalse(is_etf_trade_time(datetime(2026, 8, 10, 9, 25, tzinfo=BJT)))
        self.assertTrue(is_etf_trade_time(datetime(2026, 8, 10, 9, 30, tzinfo=BJT)))
        self.assertFalse(is_etf_trade_time(datetime(2026, 8, 10, 12, 0, tzinfo=BJT)))
        self.assertTrue(is_etf_trade_time(datetime(2026, 8, 10, 15, 0, tzinfo=BJT)))


class TestEtfApi(TemporaryDatabaseCase):
    def setUp(self):
        super().setUp()
        self.add_fund("513100", "纳指ETF国泰", trade_mode="exchange", share_class="-")
        self.add_fund("513110", "纳指ETF华泰柏瑞", trade_mode="exchange", share_class="-")
        self.add_fund("159605", "中概互联ETF广发", trade_mode="exchange", share_class="-")
        now = "2026-08-10T10:15:00+08:00"
        with db.get_conn() as conn:
            conn.executemany(
                "INSERT INTO etf_metadata(code,exchange,short_name,tracking_target,"
                "confirmation,source,source_url,updated_at) VALUES (?,?,?,?,?,?,?,?)",
                [
                    ("513100", "SSE", "纳指ETF国泰", "纳斯达克100指数",
                     "sse_cross_border_etf", "sse", "https://www.sse.com.cn/", now),
                    ("513110", "SSE", "纳指ETF华泰柏瑞", "纳斯达克100指数",
                     "sse_cross_border_etf", "sse", "https://www.sse.com.cn/", now),
                    ("159605", "SZSE", "中概互联ETF广发", "930796",
                     "szse_product_and_overseas_candidate", "szse", "https://www.szse.cn/", now),
                ],
            )
        rows = parse_sse_quotes(fixture("sse_etf_quotes.json"), {"513100", "513110"})
        quote_at = datetime.now(BJT).replace(microsecond=0).isoformat()
        for row in rows:
            row["quote_at"] = quote_at
            if row.get("price_at"):
                row["price_at"] = quote_at
            if row.get("iopv_at"):
                row["iopv_at"] = quote_at
        _save_quotes(rows, now=datetime.now(BJT))
        self.publish_etf()

    def test_list_filters_sorts_and_paginates(self):
        result = app.list_etfs(
            q="纳指", exchange="SSE", tracking_target="纳斯达克100指数",
            sort="premium_desc", limit=1, offset=0,
        )
        self.assertEqual(result["total_count"], 2)
        self.assertEqual([item["code"] for item in result["items"]], ["513100"])
        self.assertTrue(result["items"][0]["premium_reliable"])
        second = app.list_etfs(
            q="纳指", exchange="SSE", tracking_target="纳斯达克100指数",
            sort="premium_desc", limit=1, offset=1,
        )
        self.assertEqual(second["items"][0]["premium_display"], "暂无可靠数据")

    def test_detail_returns_30_day_history_peers_and_announcements(self):
        with db.get_conn() as conn:
            for day in range(1, 36):
                date = f"2026-07-{day:02d}" if day <= 31 else f"2026-08-{day-31:02d}"
                conn.execute(
                    "INSERT INTO etf_daily(code,trade_date,source,close_price,iopv,"
                    "premium_pct,amount,quote_at) VALUES (?,?,?,?,?,?,?,?)",
                    ("513100", date, "sse", 2.0, 1.99, 0.5, 1000, date + "T15:00:00+08:00"),
                )
            conn.execute(
                "INSERT INTO etf_announcements(source_key,code,exchange,title,"
                "announcement_date,url,category,source,fetched_at) VALUES (?,?,?,?,?,?,?,?,?)",
                ("a", "513100", "SSE", "溢价风险提示", "2026-08-01",
                 "https://www.sse.com.cn/a.pdf", "risk", "sse", "2026-08-01T09:00:00+08:00"),
            )
        self.publish_etf()
        result = app.etf_detail("513100")
        self.assertEqual(len(result["history"]), 30)
        self.assertEqual([item["code"] for item in result["peers"]], ["513110"])
        self.assertEqual(result["announcements"][0]["category"], "risk")

    def test_quote_failure_preserves_previous_values_and_marks_stale(self):
        with patch("collectors.etf.http_get", return_value=None):
            success, no_data, fail = collect_etf_quotes(limit=1)
        self.assertEqual((success, no_data, fail), (0, 0, 1))
        with db.get_conn() as conn:
            row = conn.execute(
                "SELECT price,premium_pct,is_stale FROM etf_quotes WHERE code='513100'"
            ).fetchone()
        self.assertEqual(row["price"], 2.03)
        self.assertAlmostEqual(row["premium_pct"], 1.5)
        self.assertEqual(row["is_stale"], 1)
        self.publish_etf()
        item = app.list_etfs(q="513100", limit=20, offset=0)["items"][0]
        self.assertEqual(item["freshness"], "stale")
        self.assertIsNone(item["premium_pct"])


class TestEtfTemplate(TemporaryDatabaseCase):
    def test_etf_view_is_lazy_and_keeps_rendered_results_on_failure(self):
        html = (Path(__file__).parent.parent / "templates" / "index.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('data-view="etf"', html)
        self.assertIn("tab.dataset.view==='etf'&&!etfLoaded", html)
        self.assertIn("if(!hadRows)", html)
        self.assertIn("#etf-table tbody tr.etf-data-row", html)
        self.assertNotIn("2%风险", html)
        self.assertNotIn("5%风险", html)
