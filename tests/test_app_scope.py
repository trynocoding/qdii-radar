import json
import unittest
from datetime import datetime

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
        result = app.list_qdii(
            q="", quick="", status="", share_class="",
            sort="code_asc", limit=100, offset=0,
        )
        self.assertEqual([x["code"] for x in result["items"]], ["000001", "000004"])

    def test_expected_run_cutoff_handles_before_open_after_close_and_weekend(self):
        self.assertEqual(
            app._expected_main_run(datetime(2026, 8, 6, 9, 0)),
            datetime(2026, 8, 5, 15, 5),
        )
        self.assertEqual(
            app._expected_main_run(datetime(2026, 8, 6, 20, 0)),
            datetime(2026, 8, 6, 15, 5),
        )
        self.assertEqual(
            app._expected_main_run(datetime(2026, 8, 8, 12, 0)),
            datetime(2026, 8, 7, 15, 5),
        )

    def test_no_data_filter_means_no_trusted_current_state(self):
        result = app.list_qdii(
            q="", quick="", status="无数据", share_class="",
            sort="code_asc", limit=100, offset=0,
        )
        self.assertEqual([x["code"] for x in result["items"]], ["000004"])

    def test_quick_index_filters_cover_full_names_and_abbreviations(self):
        self.add_fund("000005", "测试纳斯达克100指数(QDII)A")
        self.add_fund("000006", "测试纳指100指数(QDII)C", share_class="C")
        self.add_fund("000007", "测试标普500指数(QDII)A")
        self.add_fund("000008", "测试标普油气指数(QDII)A")

        def codes(quick):
            result = app.list_qdii(
                q="", quick=quick, status="", share_class="",
                sort="code_asc", limit=100, offset=0,
            )
            return [item["code"] for item in result["items"]]

        self.assertEqual(codes("nasdaq100"), ["000005", "000006"])
        self.assertEqual(codes("sp500"), ["000007"])
        self.assertEqual(codes("nasdaq"), [])
        self.assertEqual(codes("sp"), [])

    def test_limit_sort_and_status_filter_return_expected_order(self):
        self.add_fund("000005", "测试开放(QDII)A")
        self.add_fund("000006", "测试低限额(QDII)A")
        self.add_fund("000007", "测试暂停(QDII)A")
        self.add_fund("000008", "测试停售(QDII)A")
        save_observation(
            "000005", "eastmoney",
            {"subscribe_status": "开放申购", "daily_limit_yuan": None,
             "daily_limit_raw": None, "raw_text": "开放申购"},
        )
        save_observation(
            "000006", "eastmoney",
            {"subscribe_status": "限大额", "daily_limit_yuan": 100,
             "daily_limit_raw": "100元", "raw_text": "限额100元"},
        )
        save_observation(
            "000007", "eastmoney",
            {"subscribe_status": "暂停申购", "daily_limit_yuan": 0,
             "daily_limit_raw": None, "raw_text": "暂停申购"},
        )
        save_observation(
            "000008", "eastmoney",
            {"subscribe_status": "暂不销售", "daily_limit_yuan": None,
             "daily_limit_raw": None, "raw_text": "fundIsSale=false"},
        )

        def codes(sort, status=""):
            result = app.list_qdii(
                q="", quick="", status=status, share_class="",
                sort=sort, limit=100, offset=0,
            )
            return [item["code"] for item in result["items"]]

        self.assertEqual(
            codes("limit_asc"),
            ["000006", "000001", "000005", "000007", "000008", "000004"],
        )
        self.assertEqual(
            codes("limit_desc"),
            ["000001", "000006", "000005", "000007", "000008", "000004"],
        )
        self.assertEqual(codes("limit_asc", "限大额"), ["000006", "000001"])

    def test_list_pagination_keeps_total_and_stable_pages(self):
        self.add_fund("000005", "测试第五只(QDII)A")
        first = app.list_qdii(
            q="", quick="", status="", share_class="",
            sort="code_asc", limit=1, offset=0,
        )
        second = app.list_qdii(
            q="", quick="", status="", share_class="",
            sort="code_asc", limit=1, offset=1,
        )
        self.assertEqual(first["total_count"], 3)
        self.assertEqual(first["limit"], 1)
        self.assertEqual(first["offset"], 0)
        self.assertEqual([item["code"] for item in first["items"]], ["000001"])
        self.assertEqual([item["code"] for item in second["items"]], ["000004"])

    def test_exchange_fund_detail_is_out_of_scope(self):
        response = app.fund_detail("000002")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(json.loads(response.body)["error"], "基金不存在")

    def test_stats_use_product_scope(self):
        self.add_fund("000005", "测试F份额(QDII)F", share_class="F")
        self.add_fund("000006", "测试H份额(QDII)H", share_class="H")
        self.add_fund("000007", "测试无标识(QDII)", share_class="-")
        result = app.stats()
        self.assertEqual(result["total_qdii"], 5)
        self.assertEqual(result["sources"][0]["count"], 1)
        self.assertIn(
            {"subscribe_status": "无数据", "c": 4}, result["status_dist"]
        )
        classes = {row["share_class"] for row in result["share_class_dist"]}
        self.assertEqual(classes, {"A", "C", "F", "H", "-"})

    def test_dashboard_and_trends_queries_accept_new_schema(self):
        save_observation(
            "000001", "eastmoney",
            {"subscribe_status": "限大额", "daily_limit_yuan": 5000,
             "daily_limit_raw": "5000元", "raw_text": "限额5000元",
             "sale_status": "on_sale"},
        )
        dashboard = app.dashboard()
        trends = app.trends()
        self.assertEqual(dashboard["top_buyable"][0]["code"], "000001")
        self.assertEqual(
            dashboard["top_explicit_limits"][0]["limit_state"], "known_amount"
        )
        self.assertEqual(trends, {"items": []})

    def test_comparison_does_not_treat_official_limit_as_distributor_fill(self):
        save_observation(
            "000001", "guangfa",
            {"subscribe_status": "限大额", "daily_limit_yuan": 100,
             "daily_limit_raw": "100元", "raw_text": "MAX_ALLOT_BALA=100"},
        )
        result = app.list_qdii(
            q="000001", quick="", status="", share_class="",
            sort="code_asc", limit=10, offset=0,
        )
        item = result["items"][0]
        self.assertEqual(item["gf_channel"], "official_public")
        self.assertIn("渠道/口径可能不同", item["comparison_note"])
        self.assertNotIn("补全", item["comparison_note"])

    def test_not_on_sale_comparison_marks_official_sale_status_unknown(self):
        save_observation(
            "000001", "eastmoney",
            {"subscribe_status": "暂不销售", "daily_limit_yuan": None,
             "daily_limit_raw": None, "raw_text": "fundIsSale=false"},
        )
        save_observation(
            "000001", "guangfa",
            {"subscribe_status": "限大额", "daily_limit_yuan": 100,
             "daily_limit_raw": "100元", "raw_text": "MAX_ALLOT_BALA=100"},
        )
        result = app.compare_sources("000001")
        self.assertEqual(result["latest"]["eastmoney"]["subscribe_status"], "暂不销售")
        self.assertIn("未标明销售渠道", result["verdict"])

    def test_first_channel_sale_evidence_is_not_labelled_as_new_stop_sale(self):
        self.assertEqual(
            app._change_type(
                "暂不销售", "限大额", 0,
                "天天基金产品页 fundIsSale=false；基金申购规则：限大额",
                "交易状态：限大额",
            ),
            "首次纳入渠道监控",
        )
        # 兼容本次迁移运行时已经写入数据库的早期中文证据格式。
        self.assertEqual(
            app._change_type(
                "暂不销售", "开放申购", 0,
                "天天基金渠道可售：否；基金申购规则：开放申购",
                "交易状态：开放申购",
            ),
            "首次纳入渠道监控",
        )

    def test_semantic_filters_do_not_mix_channel_and_purchase_status(self):
        self.add_fund("000005", "测试渠道不代销(QDII)A")
        save_observation(
            "000005", "eastmoney",
            {"subscribe_status": "暂不销售", "daily_limit_yuan": None,
             "daily_limit_raw": None, "raw_text": "fundIsSale=false",
             "purchase_status": "purchasable", "sale_status": "not_sold",
             "limit_state": "not_stated"},
        )
        purchasable = app.list_qdii(
            q="", quick="", status="", purchase_status="purchasable",
            sale_status="", limit_state="", share_class="", sort="code_asc",
            limit=100, offset=0,
        )
        not_sold = app.list_qdii(
            q="", quick="", status="", purchase_status="",
            sale_status="not_sold", limit_state="", share_class="",
            sort="code_asc", limit=100, offset=0,
        )
        self.assertIn("000005", [item["code"] for item in purchasable["items"]])
        self.assertEqual([item["code"] for item in not_sold["items"]], ["000005"])

    def test_stop_sale_requires_two_comparable_channel_observations(self):
        self.assertEqual(
            app._change_type(
                "暂不销售", "开放申购", 0,
                "天天基金产品页 fundIsSale=false",
                "天天基金产品页 fundIsSale=true；基金申购规则：开放申购",
            ),
            "停售",
        )


if __name__ == "__main__":
    unittest.main()
