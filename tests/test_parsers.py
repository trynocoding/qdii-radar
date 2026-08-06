"""采集器解析逻辑单元测试。

jbgk HTML 样本取自天天基金真实页面(tests/fixtures/),用于锁定
parse_trade_status / parse_manager 对开放/限大额/暂停三态的解析行为。
广发/博时/易方达解析器以接口契约示例构造输入, 覆盖三态与边界。
"""
import os
import unittest

from collectors.quota import (
    apply_sale_status,
    parse_manager,
    parse_sale_status,
    parse_trade_status,
)
from collectors.guangfa import parse_gf_limit
from collectors.bosera import parse_bosera_desc
from collectors.efunds import parse_efunds

FIX_DIR = os.path.join(os.path.dirname(__file__), "fixtures")


def _load(name):
    with open(os.path.join(FIX_DIR, name), encoding="utf-8") as f:
        return f.read()


class TestParseTradeStatus(unittest.TestCase):
    def test_open(self):
        p = parse_trade_status(_load("jbgk_000071.html"))
        self.assertEqual(p["subscribe_status"], "开放申购")
        self.assertIsNone(p["daily_limit_yuan"])
        self.assertIsNone(p["daily_limit_raw"])

    def test_limited(self):
        p = parse_trade_status(_load("jbgk_000041.html"))
        self.assertEqual(p["subscribe_status"], "限大额")
        self.assertEqual(p["daily_limit_yuan"], 10000.0)
        self.assertEqual(p["daily_limit_raw"], "1.00万元")

    def test_suspended(self):
        p = parse_trade_status(_load("jbgk_003321.html"))
        self.assertEqual(p["subscribe_status"], "暂停申购")
        self.assertEqual(p["daily_limit_yuan"], 0.0)
        self.assertIsNone(p["daily_limit_raw"])

    def test_empty_html(self):
        self.assertIsNone(parse_trade_status(""))
        self.assertIsNone(parse_trade_status(None))

    def test_channel_not_on_sale_overrides_fund_rule(self):
        rule = parse_trade_status(_load("jbgk_000041.html"))
        parsed = apply_sale_status(rule, False)
        self.assertEqual(parsed["subscribe_status"], "暂不销售")
        self.assertIsNone(parsed["daily_limit_yuan"])
        self.assertIn("基金申购规则", parsed["raw_text"])
        self.assertEqual(parsed["purchase_status"], "purchasable")
        self.assertEqual(parsed["sale_status"], "not_sold")
        self.assertEqual(parsed["limit_state"], "not_applicable")

    def test_channel_on_sale_keeps_fund_rule(self):
        rule = parse_trade_status(_load("jbgk_000041.html"))
        parsed = apply_sale_status(rule, True)
        self.assertEqual(parsed["subscribe_status"], "限大额")
        self.assertEqual(parsed["daily_limit_yuan"], 10000.0)
        self.assertEqual(parsed["sale_status"], "on_sale")

    def test_sale_flag_parser(self):
        self.assertFalse(parse_sale_status('var fundIsSale = false;'))
        self.assertTrue(parse_sale_status('var fundIsSale = "true";'))
        self.assertIsNone(parse_sale_status("var fundBuyStatus = '4';"))
        self.assertIsNone(apply_sale_status({"subscribe_status": "限大额"}, None))
        self.assertEqual(apply_sale_status(None, False)["subscribe_status"], "暂不销售")
        self.assertIsNone(apply_sale_status(None, True))


class TestParseManager(unittest.TestCase):
    def test_manager_present(self):
        self.assertEqual(parse_manager(_load("jbgk_000041.html")), "华夏基金")
        self.assertEqual(parse_manager(_load("jbgk_003321.html")), "易方达基金")

    def test_manager_absent(self):
        self.assertIsNone(parse_manager(""))
        self.assertIsNone(parse_manager(None))


class TestParseGfLimit(unittest.TestCase):
    def test_no_data(self):
        p = parse_gf_limit({"ERROR": "查无信息"})
        self.assertEqual(p["subscribe_status"], "无数据")
        self.assertIsNone(p["daily_limit_yuan"])

    def test_open(self):
        p = parse_gf_limit({"MAX_ALLOT_BALA": None})
        self.assertEqual(p["subscribe_status"], "无数据")
        self.assertIsNone(p["daily_limit_yuan"])

    def test_limited_plain(self):
        p = parse_gf_limit({"MAX_ALLOT_BALA": "5"})
        self.assertEqual(p["subscribe_status"], "限大额")
        self.assertEqual(p["daily_limit_yuan"], 5.0)

    def test_limited_wan(self):
        p = parse_gf_limit({"MAX_ALLOT_BALA": "60万"})
        self.assertEqual(p["daily_limit_yuan"], 600000.0)

    def test_limited_thousands(self):
        p = parse_gf_limit({"MAX_ALLOT_BALA": "1,000"})
        self.assertEqual(p["daily_limit_yuan"], 1000.0)

    def test_suspended(self):
        p = parse_gf_limit({"MAX_ALLOT_BALA": "0"})
        self.assertEqual(p["subscribe_status"], "暂停申购")
        self.assertEqual(p["daily_limit_yuan"], 0.0)

    def test_none_input(self):
        self.assertIsNone(parse_gf_limit(None))


class TestParseBoseraDesc(unittest.TestCase):
    def test_open_empty(self):
        self.assertEqual(parse_bosera_desc("")["subscribe_status"], "无数据")
        self.assertEqual(parse_bosera_desc(" ")["subscribe_status"], "无数据")

    def test_suspended(self):
        p = parse_bosera_desc("暂停申购")
        self.assertEqual(p["subscribe_status"], "暂停申购")
        self.assertEqual(p["daily_limit_yuan"], 0.0)

    def test_limited_single(self):
        p = parse_bosera_desc("单日基金账号限额500,000.00元")
        self.assertEqual(p["subscribe_status"], "限大额")
        self.assertEqual(p["daily_limit_yuan"], 500000.0)

    def test_limited_multi_takes_min(self):
        # 机构/个人多类型限额, 取最严格(最小)
        p = parse_bosera_desc("机构限额1,000,000.00元 个人限额500,000.00元")
        self.assertEqual(p["daily_limit_yuan"], 500000.0)

    def test_limited_prefers_personal_rule(self):
        p = parse_bosera_desc("机构限额1,000.00元 个人限额500,000.00元")
        self.assertEqual(p["daily_limit_yuan"], 500000.0)


class TestParseEfunds(unittest.TestCase):
    def _wrap(self, ch):
        return {"status": 1, "data": {"individual": [ch]}}

    def test_suspended(self):
        d = self._wrap({"agencyName": "网上直销", "subscription": False, "limit": ""})
        p = parse_efunds(d)
        self.assertEqual(p["subscribe_status"], "暂停申购")
        self.assertEqual(p["daily_limit_yuan"], 0.0)

    def test_limited(self):
        d = self._wrap({"agencyName": "网上直销", "subscription": True, "limit": "500万元"})
        p = parse_efunds(d)
        self.assertEqual(p["subscribe_status"], "限大额")
        self.assertEqual(p["daily_limit_yuan"], 5000000.0)

    def test_open(self):
        d = self._wrap({"agencyName": "网上直销", "subscription": True, "limit": ""})
        p = parse_efunds(d)
        self.assertEqual(p["subscribe_status"], "开放申购")
        self.assertIsNone(p["daily_limit_yuan"])

    def test_missing_direct_channel_is_no_data(self):
        # 不把非直销机构额度误标为官网个人直销额度
        d = self._wrap({"agencyName": "非直销机构", "subscription": True, "limit": "1万元"})
        p = parse_efunds(d)
        self.assertEqual(p["subscribe_status"], "无数据")
        self.assertIsNone(p["daily_limit_yuan"])

    def test_no_data(self):
        self.assertEqual(parse_efunds(None)["subscribe_status"], "无数据")
        self.assertEqual(parse_efunds({"status": 0})["subscribe_status"], "无数据")


if __name__ == "__main__":
    unittest.main()
