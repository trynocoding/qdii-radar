import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import app
import db
from quota_store import save_observation
from tests.db_case import TemporaryDatabaseCase


def observation(status, limit=None, raw=None, *, purchase=None, sale="on_sale",
                limit_state=None):
    if purchase is None:
        purchase = (
            "purchasable" if status in {"开放申购", "限大额"}
            else "suspended" if status == "暂停申购"
            else "unknown"
        )
    if status == "暂不销售":
        sale = "not_sold"
    if limit_state is None:
        limit_state = (
            "not_applicable" if status in {"暂停申购", "暂不销售"}
            else "known_amount" if limit is not None and limit > 0
            else "not_stated" if status == "开放申购"
            else "unknown"
        )
    return {
        "subscribe_status": status,
        "daily_limit_yuan": limit,
        "daily_limit_raw": raw,
        "raw_text": raw or status,
        "purchase_status": purchase,
        "sale_status": sale,
        "limit_state": limit_state,
    }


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
            "000001", "eastmoney", observation("限大额", 5000, "5000元"),
        )
        self.publish_qdii()

    def test_list_only_contains_otc_rmb_funds(self):
        result = app.list_qdii(
            q="", quick="", share_class="",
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
            q="", quick="", data_quality="no_data", share_class="",
            sort="code_asc", limit=100, offset=0,
        )
        self.assertEqual([x["code"] for x in result["items"]], ["000004"])

    def test_quick_index_filters_cover_full_names_and_abbreviations(self):
        self.add_fund("000005", "测试纳斯达克100指数(QDII)A")
        self.add_fund("000006", "测试纳指100指数(QDII)C", share_class="C")
        self.add_fund("000007", "测试标普500指数(QDII)A")
        self.add_fund("000008", "测试标普油气指数(QDII)A")
        self.publish_qdii()

        def codes(quick):
            result = app.list_qdii(
                q="", quick=quick, share_class="",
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
            "000005", "eastmoney", observation("开放申购"),
        )
        save_observation(
            "000006", "eastmoney", observation("限大额", 100, "100元"),
        )
        save_observation(
            "000007", "eastmoney", observation("暂停申购", 0),
        )
        save_observation(
            "000008", "eastmoney", observation("暂不销售", raw="fundIsSale=false"),
        )
        self.publish_qdii()

        def codes(sort, limit_state=""):
            result = app.list_qdii(
                q="", quick="", limit_state=limit_state, share_class="",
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
        self.assertEqual(codes("limit_asc", "known_amount"), ["000006", "000001"])

    def test_list_pagination_keeps_total_and_stable_pages(self):
        self.add_fund("000005", "测试第五只(QDII)A")
        self.publish_qdii()
        first = app.list_qdii(
            q="", quick="", share_class="",
            sort="code_asc", limit=1, offset=0,
        )
        second = app.list_qdii(
            q="", quick="", share_class="",
            sort="code_asc", limit=1, offset=1,
        )
        self.assertEqual(first["total_count"], 3)
        self.assertNotIn("total", first)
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
        self.publish_qdii()
        result = app.stats()
        self.assertEqual(result["total_qdii"], 5)
        self.assertEqual(result["sources"][0]["count"], 1)
        self.assertIn(
            {"subscribe_status": "无数据", "c": 4}, result["status_dist"]
        )
        classes = {row["share_class"] for row in result["share_class_dist"]}
        self.assertEqual(classes, {"A", "C", "F", "H", "-"})

    def test_stats_include_structured_official_rule_coverage(self):
        with db.get_conn() as conn:
            announcement_id = conn.execute(
                "INSERT INTO official_announcements "
                "(source_key,fund_code,title,announcement_date,url,relevant,fetched_at) "
                "VALUES (?,?,?,?,?,1,?)",
                ("stats-test", "000001", "测试额度公告", "2026-08-01",
                 "https://example.test/a.pdf", "2026-08-01T09:00:00+08:00"),
            ).lastrowid
            conn.execute(
                "INSERT INTO official_quota_rules "
                "(announcement_id,fund_code,manager,source,channel_scope,"
                "purchase_status,limit_state,daily_limit_yuan,effective_at,"
                "evidence_title,evidence_url,observed_at,parser_version) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (announcement_id, "000001", "建信基金", "jianxin", "direct_online",
                 "purchasable", "known_amount", 100000, "2026-08-01", "测试额度公告",
                 "https://example.test/a.pdf", "2026-08-01T09:00:00+08:00", 1),
            )
        self.publish_qdii()
        sources = {row["source"]: row for row in app.stats()["sources"]}
        self.assertEqual(sources["jianxin"]["count"], 1)
        self.assertEqual(sources["jianxin"]["display_name"], "建信基金官方公告")

    def test_dashboard_and_trends_queries_accept_new_schema(self):
        save_observation(
            "000001", "eastmoney", observation("限大额", 5000, "5000元"),
        )
        self.publish_qdii()
        dashboard = app.dashboard()
        trends = app.trends()
        self.assertEqual(
            dashboard["top_explicit_limits"][0]["limit_state"], "known_amount"
        )
        self.assertEqual(trends["items"], [])

    def test_dashboard_returns_every_change_event_from_last_30_days(self):
        now = app._now()
        if now.tzinfo is not None:
            now = now.astimezone(app.BJT).replace(tzinfo=None)
        rows = [
            (40, 1000),
            (20, 2000),
            (10, 3000),
            (2, 4000),
        ]
        with db.get_conn() as conn:
            conn.execute(
                "DELETE FROM quota_snapshots WHERE fund_code='000001'"
            )
            conn.executemany(
                "INSERT INTO quota_snapshots "
                "(fund_code,source,subscribe_status,daily_limit_yuan,"
                "daily_limit_raw,collected_at,is_anomaly,channel,"
                "investor_type,operation) VALUES "
                "('000001','eastmoney','限大额',?,?,?,?,"
                "'distributor','individual','subscription')",
                [
                    (
                        amount,
                        f"{amount}元",
                        (now - timedelta(days=days)).isoformat(timespec="seconds"),
                        0,
                    )
                    for days, amount in rows
                ],
            )
        self.publish_qdii()

        changes = [
            item for item in app.dashboard()["recent_changes"]
            if item["code"] == "000001"
        ]

        self.assertEqual(
            [item["cur_limit"] for item in changes],
            [4000, 3000, 2000],
        )

    def test_dashboard_source_difference_summary_is_not_truncated_at_50(self):
        codes = ["000001"]
        for number in range(100000, 100055):
            code = str(number)
            codes.append(code)
            self.add_fund(code, f"测试来源差异{code}(QDII)A")
            save_observation(
                code, "eastmoney", observation("限大额", 5000, "5000元"),
            )
        self.publish_qdii()
        rules = {
            code: [{
                "source": "guangfa",
                "channel_scope": "official_public",
                "subscribe_status": "限大额",
                "daily_limit_yuan": 100,
                "daily_limit_raw": "100元",
                "freshness": "fresh",
            }]
            for code in codes
        }

        with patch.object(app, "_official_rules_for_codes", return_value=rules):
            cross_check = app.dashboard()["cross_check"]

        self.assertEqual(len(cross_check), 56)

    def test_comparison_does_not_treat_official_limit_as_distributor_fill(self):
        save_observation(
            "000001", "guangfa",
            observation("限大额", 100, "100元", purchase="unknown", sale="unknown"),
        )
        self.publish_qdii()
        result = app.list_qdii(
            q="000001", quick="", share_class="",
            sort="code_asc", limit=10, offset=0,
        )
        item = result["items"][0]
        self.assertFalse(any(key.startswith("gf_") for key in item))
        self.assertEqual(item["official_rules"][0]["channel_scope"], "official_public")
        self.assertIsNone(item["official_direct_rule"])
        self.assertIn("渠道口径未标明", item["comparison_note"])
        self.assertEqual(item["comparison_kind"], "scope_uncertain")
        self.assertNotIn("conflict", item["quality_flags"])
        self.assertNotIn("补全", item["comparison_note"])

    def test_stale_official_observation_is_not_reported_as_current_conflict(self):
        save_observation(
            "000001", "guangfa",
            observation("限大额", 100, "100元", purchase="unknown", sale="unknown"),
        )
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE quota_current SET observed_at='2026-08-05T15:35:00' "
                "WHERE fund_code='000001' AND source='guangfa'"
            )
        self.publish_qdii()
        item = app.list_qdii(
            q="000001", quick="", share_class="",
            sort="code_asc", limit=10, offset=0,
        )["items"][0]
        official = item["official_rules"][0]
        self.assertEqual(official["freshness"], "stale")
        self.assertEqual(official["comparison_kind"], "stale_source")
        self.assertNotIn("conflict", item["quality_flags"])

    def test_official_rule_exposes_evidence_kind_and_verification_status(self):
        live = app._annotate_official_rule({
            "evidence_type": "official_observation",
            "observed_at": "2026-08-13T12:45:00+08:00",
            "freshness": "fresh",
        })
        self.assertEqual(live["evidence_kind"], "live_direct")
        self.assertEqual(live["verification_status"], "fresh")
        self.assertEqual(live["rule_status"], "current_observation")
        self.assertEqual(live["evidence_observed_at"], live["observed_at"])

        announcement = app._annotate_official_rule({
            "evidence_type": "announcement",
            "effective_at": "2026-06-04",
            "announced_at": "2026-06-03",
            "observed_at": "2026-08-10T13:57:36+08:00",
            "freshness": "stale",
        })
        self.assertEqual(announcement["evidence_kind"], "announcement")
        self.assertEqual(announcement["verification_status"], "stale")
        self.assertEqual(announcement["rule_status"], "announcement_unverified")

    def test_announcement_rule_is_returned_without_overwriting_anchor(self):
        observed_at = datetime.now().isoformat(timespec="seconds")
        with db.get_conn() as conn:
            announcement_id = conn.execute(
                "INSERT INTO official_announcements "
                "(source_key,fund_code,title,announcement_date,url,fetched_at) "
                "VALUES ('jx-test','000001','建信直销限额公告','2026-01-01',"
                "'http://eid.csrc.gov.cn/fund/test',?)",
                (observed_at,),
            ).lastrowid
            conn.execute(
                "INSERT INTO official_quota_rules "
                "(announcement_id,fund_code,manager,source,channel_scope,scope_note,"
                "purchase_status,limit_state,daily_limit_yuan,daily_limit_raw,"
                "effective_at,announced_at,evidence_title,evidence_url,observed_at,"
                "parser_version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (announcement_id, "000001", "建信基金", "jianxin", "direct_online",
                 "建信基金直销渠道", "purchasable", "known_amount", 100000,
                 "10万元", "2026-01-02", "2026-01-01", "建信直销限额公告",
                 "http://eid.csrc.gov.cn/fund/test", observed_at, 1),
            )
        self.publish_qdii()
        result = app.list_qdii(
            q="000001", quick="", share_class="",
            sort="code_asc", limit=10, offset=0,
        )
        item = result["items"][0]
        self.assertEqual(item["daily_limit_yuan"], 5000)
        self.assertEqual(item["official_rules"][0]["daily_limit_yuan"], 100000)
        self.assertEqual(item["official_rules"][0]["channel_scope"], "direct_online")
        self.assertEqual(item["official_direct_rule"]["daily_limit_yuan"], 100000)
        self.assertEqual(item["comparison_kind"], "channel_difference")
        self.assertNotIn("conflict", item["quality_flags"])

    def test_newer_all_channel_rule_is_the_effective_official_direct_rule(self):
        rules = [
            {
                "channel_scope": "direct", "daily_limit_yuan": 300,
                "effective_at": "2026-07-10", "announced_at": "2026-07-10",
            },
            {
                "channel_scope": "all_channels", "daily_limit_yuan": 10,
                "effective_at": "2026-07-27", "announced_at": "2026-07-27",
            },
        ]
        selected = app._latest_official_direct_rule(rules)
        self.assertEqual(selected["channel_scope"], "all_channels")
        self.assertEqual(selected["daily_limit_yuan"], 10)
        self.assertEqual(
            app._comparison_note(
                "限大额", 100, "限大额", 10, "morgan", "all_channels"
            )[1],
            "conflict",
        )

    def test_suspended_status_comparison_ignores_non_applicable_amount(self):
        self.assertEqual(
            app._comparison_note(
                "暂停申购", 0, "暂停申购", None, "guotai", "all_channels"
            ),
            ("全渠道规则与天天基金一致", "same"),
        )
        self.assertEqual(
            app._comparison_note(
                "暂停申购", 0, "暂停申购", None, "bosera", "direct"
            )[1],
            "channel_consistent",
        )
        self.assertEqual(
            app._comparison_note(
                "暂不销售", None, "暂停申购", None, "tianhong", "all_channels"
            ),
            ("天天基金渠道不代销；官方全渠道申购规则独立记录", "channel_difference"),
        )

    def test_not_on_sale_comparison_marks_official_sale_status_unknown(self):
        save_observation(
            "000001", "eastmoney", observation("暂不销售", raw="fundIsSale=false"),
        )
        save_observation(
            "000001", "guangfa",
            observation("限大额", 100, "100元", purchase="unknown", sale="unknown"),
        )
        self.publish_qdii()
        result = app.compare_sources("000001")
        self.assertEqual(result["latest"]["eastmoney"]["subscribe_status"], "暂不销售")
        self.assertIn("渠道口径未标明", result["verdict"])

    def test_semantic_filters_do_not_mix_channel_and_purchase_status(self):
        self.add_fund("000005", "测试渠道不代销(QDII)A")
        save_observation(
            "000005", "eastmoney",
            observation(
                "暂不销售", raw="fundIsSale=false", purchase="purchasable",
                limit_state="not_applicable",
            ),
        )
        self.publish_qdii()
        purchasable = app.list_qdii(
            q="", quick="", purchase_status="purchasable",
            sale_status="", limit_state="", share_class="", sort="code_asc",
            limit=100, offset=0,
        )
        not_sold = app.list_qdii(
            q="", quick="", purchase_status="",
            sale_status="not_sold", limit_state="", share_class="",
            sort="code_asc", limit=100, offset=0,
        )
        self.assertIn("000005", [item["code"] for item in purchasable["items"]])
        self.assertEqual([item["code"] for item in not_sold["items"]], ["000005"])

    def test_max_limit_only_returns_buyable_known_amounts_within_threshold(self):
        self.add_fund("000006", "测试低限额(QDII)A")
        self.add_fund("000007", "测试暂停(QDII)A")
        save_observation(
            "000006", "eastmoney", observation("限大额", 500, "500元"),
        )
        save_observation(
            "000007", "eastmoney", observation("暂停申购", 0),
        )
        self.publish_qdii()

        result = app.list_qdii(
            q="", quick="", purchase_status="", sale_status="", limit_state="",
            data_quality="", max_limit=1000, share_class="", sort="limit_asc",
            limit=100, offset=0,
        )

        self.assertEqual([item["code"] for item in result["items"]], ["000006"])

    def test_stop_sale_requires_two_comparable_channel_observations(self):
        self.assertEqual(
            app._change_type("暂不销售", "开放申购", 0),
            "停售",
        )


if __name__ == "__main__":
    unittest.main()
