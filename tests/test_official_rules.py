import unittest
from unittest.mock import Mock, patch

import db
from collectors import official_rules
from tests.db_case import TemporaryDatabaseCase


DIRECT_TEXT = """
公告送出日期：2026 年 7 月 9 日
暂停大额申购起始日 2026年7月10日
（1）自2026年7月 10日起，对建信纳斯达克100指数型证券投资基金（QDII）人民币份额
（基金代码：539001（A 类）、012752（C类））在建信基金直销渠道投资者单日单个基金账户单笔
或多笔累计高于10万元的申购、定期定额投资业务进行限制（不同份额分别计算）。
（2）本限制仅针对在建信基金直销渠道投资上述人民币份额，其他情况参考相应公告。
"""

UNSPECIFIED_TEXT = """
公告送出日期：2026 年 2 月 26 日
（1）自2026年2月 27日起，对建信纳斯达克100指数型证券投资基金（QDII）人民币份额
（基金代码：539001（A类）、012752（C 类）、023422（D类））投资者单日单个基金账户单笔或
多笔累计高于100元的申购、定期定额投资业务进行限制。
"""


class TestOfficialRuleParser(unittest.TestCase):
    title = "建信纳斯达克100指数型证券投资基金（QDII）在直销渠道暂停大额申购公告"

    def test_direct_rule_maps_only_explicit_rmb_share_codes(self):
        rules = official_rules.parse_supported_rules(
            self.title, DIRECT_TEXT, "http://eid.csrc.gov.cn/fund/test", "2026-07-09"
        )
        self.assertEqual([rule["fund_code"] for rule in rules], ["539001", "012752"])
        self.assertEqual({rule["daily_limit_yuan"] for rule in rules}, {100_000})
        self.assertEqual({rule["channel_scope"] for rule in rules}, {"direct_online"})
        self.assertEqual({rule["effective_at"] for rule in rules}, {"2026-07-10"})

    def test_unspecified_rule_keeps_all_explicit_rmb_share_codes(self):
        rules = official_rules.parse_supported_rules(
            "建信纳斯达克100指数型证券投资基金（QDII）基金暂停大额申购公告",
            UNSPECIFIED_TEXT, "http://eid.csrc.gov.cn/fund/test", "2026-02-26",
        )
        self.assertEqual(
            [rule["fund_code"] for rule in rules], ["539001", "012752", "023422"]
        )
        self.assertEqual({rule["daily_limit_yuan"] for rule in rules}, {100})
        self.assertEqual({rule["channel_scope"] for rule in rules}, {"unspecified"})

    def test_supported_but_incomplete_body_does_not_invent_rule(self):
        self.assertEqual(
            official_rules.parse_supported_rules(
                self.title, "公告正文缺少份额代码和金额",
                "http://eid.csrc.gov.cn/fund/test",
            ),
            [],
        )

    def test_unrelated_title_is_not_parsed(self):
        self.assertIsNone(
            official_rules.parse_supported_rules(
                "其他基金暂停大额申购公告", DIRECT_TEXT,
                "http://eid.csrc.gov.cn/fund/test",
            )
        )

    def test_pdf_contract_rejects_non_pdf_content(self):
        with self.assertRaisesRegex(ValueError, "不是可接受的 PDF"):
            official_rules.extract_pdf_text(b"<html>blocked</html>")


class TestOfficialRuleSync(TemporaryDatabaseCase):
    def setUp(self):
        super().setUp()
        self.add_fund("539001", "建信纳斯达克100指数(QDII)A")
        self.add_fund("012752", "建信纳斯达克100指数(QDII)C", share_class="C")
        self.add_fund("023422", "建信纳斯达克100指数(QDII)D", share_class="D")
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO official_announcements "
                "(source_key,fund_code,title,announcement_date,url,fetched_at) "
                "VALUES ('jx-direct','539001',?,'2026-07-09',"
                "'http://eid.csrc.gov.cn/fund/test','2026-07-09T09:00:00')",
                (TestOfficialRuleParser.title,),
            )

    @patch("collectors.official_rules.extract_pdf_text", return_value=DIRECT_TEXT)
    @patch("collectors.official_rules.http_get")
    def test_sync_stores_share_rules_and_parse_audit(self, get, extract):
        get.return_value = Mock(content=b"%PDF-test")
        self.assertEqual(official_rules.sync_supported_official_rules(), (1, 0, 0))
        with db.get_conn() as conn:
            rows = conn.execute(
                "SELECT fund_code,channel_scope,daily_limit_yuan,effective_at "
                "FROM official_quota_rules ORDER BY fund_code"
            ).fetchall()
            audit = conn.execute(
                "SELECT parse_status,parser_version FROM official_announcements"
            ).fetchone()
        self.assertEqual(
            [tuple(row) for row in rows],
            [("012752", "direct_online", 100000, "2026-07-10"),
             ("539001", "direct_online", 100000, "2026-07-10")],
        )
        self.assertEqual(tuple(audit), ("ok", official_rules.PARSER_VERSION))
        get.assert_called_once()
        extract.assert_called_once()


if __name__ == "__main__":
    unittest.main()
