import json
import unittest

import app
import db
from quota_store import save_observation
from tests.db_case import TemporaryDatabaseCase


class TestAppScope(TemporaryDatabaseCase):
    def setUp(self):
        super().setUp()
        self.add_fund("000001", "测试全球股票(QDII)A")
        self.add_fund(
            "000002", "测试纳指ETF(QDII)", trade_mode="exchange", share_class="-"
        )
        self.add_fund(
            "000003", "测试全球股票(QDII)美元", currency="非人民币", share_class="-"
        )
        self.add_fund("000004", "测试无额度(QDII)C", share_class="C")
        save_observation(
            "000001", "eastmoney",
            {"subscribe_status": "限大额", "daily_limit_yuan": 5000,
             "daily_limit_raw": "5000元", "raw_text": "限额5000元"},
        )

    def test_list_only_contains_otc_rmb_funds(self):
        result = app.list_qdii(q="", status="", share_class="", sort="code_asc", limit=100)
        self.assertEqual([x["code"] for x in result["items"]], ["000001", "000004"])

    def test_no_data_filter_means_no_trusted_current_state(self):
        result = app.list_qdii(
            q="", status="无数据", share_class="", sort="code_asc", limit=100
        )
        self.assertEqual([x["code"] for x in result["items"]], ["000004"])

    def test_exchange_fund_detail_is_out_of_scope(self):
        response = app.fund_detail("000002")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(json.loads(response.body)["error"], "基金不存在")

    def test_stats_use_product_scope(self):
        result = app.stats()
        self.assertEqual(result["total_qdii"], 2)
        self.assertEqual(result["sources"][0]["count"], 1)
        self.assertIn(
            {"subscribe_status": "无数据", "c": 1}, result["status_dist"]
        )

    def test_dashboard_and_trends_queries_accept_new_schema(self):
        dashboard = app.dashboard()
        trends = app.trends()
        self.assertEqual(dashboard["top_buyable"][0]["code"], "000001")
        self.assertEqual(trends, {"items": []})


if __name__ == "__main__":
    unittest.main()
