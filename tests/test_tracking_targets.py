import unittest
from datetime import datetime, timedelta, timezone

import app
import db
from collectors.etf import _save_quotes
from snapshots import publish_snapshot
from tests.db_case import TemporaryDatabaseCase
from tracking_targets import canonical_target_id, infer_target_from_fund_name


class TestTrackingTargetVocabulary(unittest.TestCase):
    def test_nasdaq100_and_sp500_aliases_share_canonical_targets(self):
        for value in ("NDX", "纳斯达克100指数", "纳指100"):
            self.assertEqual(canonical_target_id(value), "nasdaq-100")
        for value in ("SPXNTR", "标准普尔500指数", "标普500指数"):
            self.assertEqual(canonical_target_id(value), "sp-500")

    def test_otc_name_inference_is_limited_to_explicit_index_names(self):
        self.assertEqual(
            infer_target_from_fund_name("广发纳斯达克100ETF联接(QDII)A"),
            "nasdaq-100",
        )
        self.assertEqual(
            infer_target_from_fund_name("摩根标普500指数(QDII)A"),
            "sp-500",
        )
        self.assertIsNone(infer_target_from_fund_name("华宝纳斯达克精选股票(QDII)A"))
        self.assertIsNone(infer_target_from_fund_name(None))

    def test_missing_or_unknown_alias_remains_unmapped(self):
        for value in (None, "", "未知指数"):
            self.assertIsNone(canonical_target_id(value))


class TestTrackingTargetApi(TemporaryDatabaseCase):
    def setUp(self):
        super().setUp()
        now = datetime.now(timezone(timedelta(hours=8))).replace(microsecond=0)
        quote_at = now.isoformat()
        self.add_fund("000001", "广发纳斯达克100ETF联接(QDII)A")
        self.add_fund(
            "513100", "纳指ETF国泰", trade_mode="exchange", share_class="-",
        )
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE funds SET tracking_target_id='nasdaq-100' WHERE code='000001'"
            )
            conn.execute(
                "INSERT INTO quota_current(fund_code,source,channel,investor_type,operation,"
                "subscribe_status,daily_limit_yuan,daily_limit_raw,observed_at,quality,"
                "purchase_status,sale_status,limit_state) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("000001", "eastmoney", "distributor", "individual", "subscription",
                 "限大额", 1000, "1000元", quote_at, "confirmed",
                 "purchasable", "on_sale", "known_amount"),
            )
            conn.execute(
                "INSERT INTO etf_metadata(code,exchange,short_name,tracking_target,"
                "tracking_target_id,confirmation,source,source_url,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                ("513100", "SSE", "纳指ETF国泰", "纳斯达克100指数",
                 "nasdaq-100", "sse_cross_border_etf", "sse",
                 "https://www.sse.com.cn/", quote_at),
            )
        _save_quotes([{
            "code": "513100", "exchange": "SSE", "source": "sse",
            "price": 2.2, "previous_close": 2.0, "change_pct": 10,
            "amount": 100_000_000, "iopv": 2.0,
            "iopv_origin": "exchange_quote_row", "premium_pct": 10,
            "security_status": "normal", "raw_phase_code": "T111",
            "quote_at": quote_at, "price_at": quote_at, "iopv_at": quote_at,
        }], now=now)
        publish_snapshot("qdii")
        publish_snapshot("etf")

    def test_target_detail_groups_otc_funds_and_exchange_etfs(self):
        result = app.target_detail("nasdaq-100")
        self.assertEqual(result["target"]["display_name"], "纳斯达克100")
        self.assertEqual([item["code"] for item in result["otc_funds"]], ["000001"])
        self.assertEqual(result["otc_funds"][0]["subscribe_status"], "限大额")
        self.assertEqual([item["code"] for item in result["etfs"]], ["513100"])
        self.assertEqual(result["etfs"][0]["premium_risk_level"], "critical")
        self.assertTrue(result["qdii_snapshot_id"])
        self.assertTrue(result["etf_snapshot_id"])

    def test_etf_list_links_to_canonical_target(self):
        item = app.list_etfs(q="513100", limit=20, offset=0)["items"][0]
        self.assertEqual(item["tracking_target_id"], "nasdaq-100")
        self.assertEqual(item["tracking_target_name"], "纳斯达克100")
        self.assertEqual(item["tracking_target_url"], "/targets/nasdaq-100")

    def test_target_page_is_a_public_combined_market_view(self):
        response = app.target_page("nasdaq-100")
        html = response.body.decode("utf-8")
        self.assertEqual(response.status_code, 200)
        self.assertIn("场外申购", html)
        self.assertIn("场内 ETF", html)
        self.assertIn("/api/targets/", html)
        self.assertIn("高溢价意味着买入成本风险", html)
        self.assertIn("data.qdii_as_of", html)
        self.assertIn("data.etf_as_of", html)


if __name__ == "__main__":
    unittest.main()
