import json
from datetime import datetime, time, timezone, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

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
        self.assertEqual(rows[0]["tracking_target_id"], "nasdaq-100")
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
        self.assertEqual(by_code["513110"]["security_status"], "suspended")
        self.assertIsNone(by_code["513500"]["iopv"])
        self.assertIsNone(by_code["513500"]["premium_pct"])

        mismatch = fixture("szse_etf_quote.json")
        mismatch["data"]["marketTime"] = "2026-08-10 10:25:23"
        row = parse_szse_quote(mismatch)
        self.assertIsNone(row["premium_pct"])
        self.assertIsNone(row["iopv_at"])

    def test_szse_quote_uses_price_and_iopv_from_matching_observation(self):
        row = parse_szse_quote(fixture("szse_etf_quote.json"))
        self.assertEqual(row["security_status"], "normal")
        self.assertEqual(row["raw_phase_code"], "03")
        self.assertAlmostEqual(row["premium_pct"], (0.87 / 0.86 - 1) * 100)
        self.assertNotEqual(row["price_at"], row["iopv_at"])
        self.assertEqual(row["iopv_at"], "2026-08-10T10:15:00+08:00")
        self.assertEqual(row["iopv_origin"], "intraday_point")

    def test_unknown_exchange_phase_and_unproven_iopv_fail_closed(self):
        sse = fixture("sse_etf_quotes.json")
        sse["list"][0][11] = ""
        self.assertEqual(parse_sse_quotes(sse)[0]["security_status"], "unknown")

        szse = fixture("szse_etf_quote.json")
        szse["data"]["tradingPhaseCode1"] = "99"
        szse["data"]["picupdata"] = []
        row = parse_szse_quote(szse)
        self.assertEqual(row["security_status"], "unknown")
        self.assertEqual(row["iopv_origin"], "response_field")
        self.assertIsNone(row["iopv_at"])
        self.assertIsNone(row["premium_pct"])

    def test_exchange_phase_describes_security_not_current_market_session(self):
        rows = parse_sse_quotes(fixture("sse_etf_quotes.json"))
        by_code = {row["code"]: row for row in rows}
        self.assertEqual(by_code["513100"]["security_status"], "normal")
        self.assertEqual(by_code["513100"]["raw_phase_code"], "T111")
        self.assertEqual(by_code["513110"]["security_status"], "suspended")
        self.assertEqual(by_code["513110"]["raw_phase_code"], "P011")
        self.assertNotIn("trade_status", by_code["513100"])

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
                "tracking_target_id,confirmation,source,source_url,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                [
                    ("513100", "SSE", "纳指ETF国泰", "纳斯达克100指数",
                     "nasdaq-100", "sse_cross_border_etf", "sse",
                     "https://www.sse.com.cn/", now),
                    ("513110", "SSE", "纳指ETF华泰柏瑞", "NDX",
                     "nasdaq-100", "sse_cross_border_etf", "sse",
                     "https://www.sse.com.cn/", now),
                    ("159605", "SZSE", "中概互联ETF广发", "930796",
                     None, "szse_product_and_overseas_candidate", "szse",
                     "https://www.szse.cn/", now),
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
        szse = parse_szse_quote(fixture("szse_etf_quote.json"))
        szse["quote_at"] = quote_at
        szse["price_at"] = quote_at
        szse["iopv_at"] = quote_at
        rows.append(szse)
        _save_quotes(rows, now=datetime.now(BJT))
        self.publish_etf()

    def set_current_quote_time(self, value):
        """Align published quote freshness with a test's frozen market clock."""
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE etf_quotes SET quote_at=?,is_stale=0,"
                "price_at=CASE WHEN price IS NULL THEN NULL ELSE ? END,"
                "iopv_at=CASE WHEN iopv IS NULL THEN NULL ELSE ? END",
                (value, value, value),
            )
        self.publish_etf()

    def test_list_filters_sorts_and_paginates(self):
        result = app.list_etfs(
            q="纳指", exchange="SSE", tracking_target="纳斯达克100指数",
            sort="premium_desc", limit=1, offset=0,
        )
        self.assertEqual(result["total_count"], 2)
        self.assertEqual([item["code"] for item in result["items"]], ["513100"])
        self.assertIn("纳斯达克100", result["filters"]["tracking_targets"])
        self.assertNotIn("NDX", result["filters"]["tracking_targets"])
        self.assertTrue(result["items"][0]["premium_reliable"])
        second = app.list_etfs(
            q="纳指", exchange="SSE", tracking_target="纳斯达克100指数",
            sort="premium_desc", limit=1, offset=1,
        )
        self.assertEqual(second["items"][0]["premium_display"], "暂无可靠数据")

    def test_risk_sort_excludes_unreliable_premium_before_pagination(self):
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE etf_quotes SET price=2,iopv=1,premium_pct=100,"
                "price_at=quote_at,iopv_at='2026-08-10T09:00:00+08:00' "
                "WHERE code='513110'"
            )
        self.publish_etf()
        result = app.list_etfs(
            exchange="SSE", sort="premium_risk_desc", limit=1, offset=0,
        )
        self.assertEqual(result["items"][0]["code"], "513100")
        self.assertEqual(result["items"][0]["premium_quality"], "reliable")

    def test_minute_precision_iopv_time_remains_auditable_and_reliable(self):
        with db.get_conn() as conn:
            quote_at = conn.execute(
                "SELECT quote_at FROM etf_quotes WHERE code='513100'"
            ).fetchone()[0]
            iopv_at = (
                datetime.fromisoformat(quote_at) - timedelta(seconds=30)
            ).isoformat(timespec="seconds")
            conn.execute(
                "UPDATE etf_quotes SET iopv_at=? WHERE code='513100'",
                (iopv_at,),
            )
        self.publish_etf()
        item = app.list_etfs(q="513100", limit=20, offset=0)["items"][0]
        self.assertNotEqual(item["price_at"], item["iopv_at"])
        self.assertTrue(item["premium_snapshot_match"])
        self.assertTrue(item["premium_reliable"])

    def test_list_exposes_premium_risk_and_latest_official_warning(self):
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE etf_quotes SET price=2.2,iopv=2,premium_pct=10 "
                "WHERE code='513100'"
            )
            conn.execute(
                "INSERT INTO etf_announcements(source_key,code,exchange,title,"
                "announcement_date,url,category,source,fetched_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                ("risk-513100", "513100", "SSE", "二级市场溢价风险提示", "2026-08-10",
                 "https://www.sse.com.cn/risk.pdf", "risk", "sse",
                 "2026-08-10T09:00:00+08:00"),
            )
            conn.execute(
                "INSERT INTO etf_announcements(source_key,code,exchange,title,"
                "announcement_date,url,category,source,fetched_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                ("suspension-513100", "513100", "SSE", "临时停牌公告", "2026-08-11",
                 "https://www.sse.com.cn/suspension.pdf", "suspension", "sse",
                 "2026-08-11T09:00:00+08:00"),
            )
        self.publish_etf()
        item = app.list_etfs(q="513100", limit=20, offset=0)["items"][0]
        self.assertEqual(item["premium_risk_level"], "critical")
        self.assertEqual(item["premium_quality"], "reliable")
        self.assertEqual(item["risk_announcement"]["title"], "二级市场溢价风险提示")
        self.assertEqual(item["risk_announcement"]["category"], "risk")
        self.assertEqual(item["status_announcement"]["title"], "临时停牌公告")

    @patch("app._now")
    def test_list_uses_one_market_session_for_both_exchanges(self, now):
        now.return_value = datetime(2026, 8, 10, 12, 0, tzinfo=BJT)
        self.set_current_quote_time("2026-08-10T11:59:30+08:00")
        result = app.list_etfs(limit=100, offset=0)
        by_code = {item["code"]: item for item in result["items"]}
        self.assertEqual(by_code["513100"]["market_session"], "lunch_break")
        self.assertEqual(by_code["159605"]["market_session"], "lunch_break")
        self.assertEqual(by_code["513100"]["security_status"], "normal")
        self.assertEqual(by_code["159605"]["security_status"], "normal")
        self.assertNotIn("trade_status", by_code["513100"])

    @patch("app._now")
    def test_list_freezes_market_session_at_one_response_time(self, now):
        now.side_effect = [
            datetime(2026, 8, 10, 11, 29, 59, tzinfo=BJT),
            datetime(2026, 8, 10, 11, 30, 0, tzinfo=BJT),
            datetime(2026, 8, 10, 11, 30, 1, tzinfo=BJT),
        ]
        self.set_current_quote_time("2026-08-10T11:29:30+08:00")
        sessions = {
            item["market_session"]
            for item in app.list_etfs(limit=100, offset=0)["items"]
        }
        self.assertEqual(sessions, {"continuous"})
        self.assertEqual(now.call_count, 1)

    @patch("app._now")
    def test_weekday_session_requires_current_fresh_quote_confirmation(self, now):
        now.return_value = datetime(2026, 8, 10, 10, 0, tzinfo=BJT)
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE etf_quotes SET is_stale=1 WHERE code='513100'"
            )
        self.publish_etf()
        item = app.list_etfs(q="513100", limit=20, offset=0)["items"][0]
        self.assertEqual(item["scheduled_market_session"], "continuous")
        self.assertEqual(item["market_session"], "unconfirmed")
        self.assertEqual(item["market_session_quality"], "unconfirmed")

        now.return_value = datetime(2026, 8, 10, 12, 0, tzinfo=BJT)
        lunch_item = app.list_etfs(q="513100", limit=20, offset=0)["items"][0]
        self.assertEqual(lunch_item["scheduled_market_session"], "lunch_break")
        self.assertEqual(lunch_item["market_session"], "unconfirmed")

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

    def test_quote_collection_recovers_szse_outage_with_same_snapshot_iopv(self):
        fields = [""] * 88
        for index, value in {
            2: "159605", 3: "0.870", 4: "0.850", 30: "20260810101523",
            32: "2.35", 57: "870.00", 61: "ETF", 78: "0.860",
            81: "0.800", 82: "CNY",
        }.items():
            fields[index] = value
        tencent = Mock(content=('v_sz159605="' + "~".join(fields) + '";').encode())
        responses = [Mock(json=lambda: fixture("sse_etf_quotes.json")), None, tencent]
        now = datetime(2026, 8, 10, 10, 16, tzinfo=BJT)
        self.set_current_quote_time("2026-08-10T09:30:00+08:00")
        with patch("collectors.etf.http_get", side_effect=responses), \
                patch("collectors.etf.datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            self.assertEqual(collect_etf_quotes(limit=2), (2, 0, 0))
        self.publish_etf()
        with patch("app._now", return_value=now):
            item = app.list_etfs(q="159605", limit=20, offset=0)["items"][0]
        self.assertEqual(item["source"], "tencent_etf")
        self.assertEqual(item["price_at"], item["iopv_at"])
        self.assertEqual(item["amount"], 8_700_000)
        self.assertAlmostEqual(item["premium_pct"], (0.870 / 0.860 - 1) * 100)
        self.assertEqual(item["security_status"], "unknown")

    def test_configured_quote_schedule_keeps_previous_batch_during_collection(self):
        self.set_current_quote_time("2026-08-10T13:43:00+08:00")
        times = (time(13, 43), time(14, 13))
        with patch("snapshots.ETF_QUOTE_TIMES", times, create=True):
            for minute, expected in ((10, "fresh"), (16, "fresh"), (19, "stale")):
                with self.subTest(minute=minute):
                    now = datetime(2026, 8, 10, 14, minute, tzinfo=BJT)
                    with patch("app._now", return_value=now):
                        item = app.list_etfs(q="513100", limit=20, offset=0)["items"][0]
                    self.assertEqual(item["freshness"], expected)

    def test_incomplete_quote_does_not_destroy_last_complete_premium_snapshot(self):
        self.set_current_quote_time("2026-08-10T09:30:00+08:00")
        complete = parse_sse_quotes(fixture("sse_etf_quotes.json"))[0]
        complete["quote_at"] = "2026-08-10T15:00:00+08:00"
        complete["price_at"] = complete["quote_at"]
        complete["iopv_at"] = complete["quote_at"]
        _save_quotes(
            [complete], now=datetime(2026, 8, 10, 15, 0, tzinfo=BJT),
        )

        incomplete = {
            **complete,
            "price": 2.10,
            "iopv": None,
            "premium_pct": None,
            "quote_at": "2026-08-10T15:30:00+08:00",
            "price_at": "2026-08-10T15:30:00+08:00",
            "iopv_at": None,
        }
        _save_quotes(
            [incomplete], now=datetime(2026, 8, 10, 15, 30, tzinfo=BJT),
        )

        with db.get_conn() as conn:
            current = conn.execute(
                "SELECT price,iopv,premium_pct,quote_at,is_stale "
                "FROM etf_quotes WHERE code='513100'"
            ).fetchone()
            daily = conn.execute(
                "SELECT close_price,iopv,premium_pct,quote_at "
                "FROM etf_daily WHERE code='513100' AND trade_date='2026-08-10'"
            ).fetchone()
        self.assertEqual(current["price"], complete["price"])
        self.assertEqual(current["iopv"], complete["iopv"])
        self.assertEqual(current["premium_pct"], complete["premium_pct"])
        self.assertEqual(current["quote_at"], complete["quote_at"])
        self.assertEqual(current["is_stale"], 1)
        self.assertEqual(daily["close_price"], complete["price"])
        self.assertEqual(daily["iopv"], complete["iopv"])
        self.assertEqual(daily["premium_pct"], complete["premium_pct"])
        self.assertEqual(daily["quote_at"], complete["quote_at"])

    def test_incomplete_quote_is_reported_as_no_data(self):
        szse = fixture("szse_etf_quote.json")
        szse["data"]["picupdata"] = []
        responses = [
            Mock(json=lambda: fixture("sse_etf_quotes.json")),
            Mock(json=lambda: szse),
            None,
        ]
        self.set_current_quote_time("2026-08-10T09:30:00+08:00")
        with patch("collectors.etf.http_get", side_effect=responses), \
                patch("collectors.etf.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 8, 10, 10, 16, tzinfo=BJT)
            result = collect_etf_quotes(limit=2)
        self.assertEqual(result, (1, 1, 0))
        with db.get_conn() as conn:
            row = conn.execute(
                "SELECT premium_pct,is_stale FROM etf_quotes WHERE code='159605'"
            ).fetchone()
        self.assertIsNotNone(row["premium_pct"])
        self.assertEqual(row["is_stale"], 1)


class TestEtfTemplate(TemporaryDatabaseCase):
    def test_etf_view_is_lazy_and_keeps_rendered_results_on_failure(self):
        html = (Path(__file__).parent.parent / "templates" / "index.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('data-view="etf"', html)
        self.assertIn("name==='etf'&&!etfLoaded", html)
        self.assertIn("if(!hadRows)", html)
        self.assertIn("#etf-table tbody tr.etf-data-row", html)
        self.assertIn('value="premium_risk_desc">溢价风险 ↓', html)
        self.assertIn("premium-risk-critical", html)
        self.assertIn("item.risk_announcement", html)
        self.assertIn("function marketSecurityTag(session, security)", html)
        self.assertIn(
            "marketSecurityTag(item.market_session,item.security_status)", html
        )
        self.assertIn('class="iopv-value"', html)
        self.assertNotIn("marketSessionTag(item.market_session)", html)
        self.assertNotIn("securityStatusTag(item.security_status)", html)
