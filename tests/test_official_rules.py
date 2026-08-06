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

HUAXIA_TEXT = """
本公司决定自2026年8月3日起在本公司直销电子交易平台调整本基金人民币申购业务上限。
单个投资者通过本公司直销电子交易平台单日累计申购申请A（人民币）（015299）或
C（015300）的金额各类别均应不超过人民币100元。
"""

ZHAOSHANG_TEXT = """
基金主代码019547，下属分级基金的交易代码019547、019548。
本公司决定自2026年7月27日起调整本基金在本公司直销机构大额申购业务，
如单日单个基金账户单笔或累计申请金额超过100元，本基金有权部分或全部拒绝。
"""

MORGAN_DIRECT_TEXT = """
基金主代码019172，下属分级基金交易代码019172、019173、019174、019175。
本公司决定自2026年7月10日起对在直销渠道的本基金申购业务进行限制，
本基金直销渠道投资者单个基金账户单个人民币份额类别的单日申购、定期定额投资及
转换转入金额累计限额为300.00元（含300.00元）。
"""

MORGAN_GLOBAL_TEXT = """
基金主代码019172，下属分级基金交易代码019172、019173、019174、019175。
本公司决定自2026年7月27日起对本基金申购业务进行限制，本基金投资者单个基金账户
单个人民币份额类别的单日申购、定期定额投资及转换转入金额累计限额为10.00元。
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

    def test_huaxia_electronic_direct_rule(self):
        title = (
            "关于在基金管理人直销电子交易平台调整华夏纳斯达克100交易型开放式"
            "指数证券投资基金发起式联接基金（QDII）人民币申购业务上限的公告"
        )
        rules = official_rules.parse_supported_rules(
            title, HUAXIA_TEXT, "http://eid.csrc.gov.cn/fund/huaxia", "2026-07-31"
        )
        self.assertEqual([rule["fund_code"] for rule in rules], ["015299", "015300"])
        self.assertEqual({rule["daily_limit_yuan"] for rule in rules}, {100})
        self.assertEqual({rule["channel_scope"] for rule in rules}, {"direct_online"})
        self.assertEqual({rule["effective_at"] for rule in rules}, {"2026-08-03"})

    def test_zhaoshang_direct_rule(self):
        title = (
            "关于调整招商纳斯达克100交易型开放式指数证券投资基金发起式联接基金"
            "（QDII）在直销机构大额申购（含定期定额投资）业务的公告"
        )
        rules = official_rules.parse_supported_rules(
            title, ZHAOSHANG_TEXT,
            "http://eid.csrc.gov.cn/fund/zhaoshang", "2026-07-24",
        )
        self.assertEqual([rule["fund_code"] for rule in rules], ["019547", "019548"])
        self.assertEqual({rule["daily_limit_yuan"] for rule in rules}, {100})
        self.assertEqual({rule["channel_scope"] for rule in rules}, {"direct"})

    def test_newer_morgan_all_channel_rule_overrides_direct_amount(self):
        direct_title = (
            "摩根纳斯达克100指数型发起式证券投资基金(QDII)调整直销渠道大额申购、"
            "定期定额投资及转换转入业务限制金额的公告"
        )
        global_title = (
            "摩根纳斯达克100指数型发起式证券投资基金(QDII)调整大额申购、"
            "定期定额投资及转换转入业务限制金额的公告"
        )
        direct = official_rules.parse_supported_rules(
            direct_title, MORGAN_DIRECT_TEXT,
            "http://eid.csrc.gov.cn/fund/morgan-direct", "2026-07-10",
        )
        global_rules = official_rules.parse_supported_rules(
            global_title, MORGAN_GLOBAL_TEXT,
            "http://eid.csrc.gov.cn/fund/morgan-global", "2026-07-27",
        )
        self.assertEqual({rule["daily_limit_yuan"] for rule in direct}, {300})
        self.assertEqual({rule["channel_scope"] for rule in direct}, {"direct"})
        self.assertEqual({rule["daily_limit_yuan"] for rule in global_rules}, {10})
        self.assertEqual(
            {rule["channel_scope"] for rule in global_rules}, {"all_channels"}
        )

    def test_additional_current_nasdaq_100_rules(self):
        cases = [
            {
                "title": "关于华安纳斯达克100交易型开放式指数证券投资基金联接基金（QDII）暂停大额申购、大额定期定额投资的公告",
                "text": "基金代码040046、014978。自2026年7月23日起，投资者通过本公司直销机构申购本基金，每一类基金份额单日每个基金账户的累计申购金额应不超过100元。",
                "codes": {"040046", "014978"}, "amount": 100,
                "scope": "direct", "effective": "2026-07-23",
            },
            {
                "title": "关于广发纳斯达克100交易型开放式指数证券投资基金联接基金（QDII）A类及C类基金份额调整大额申购业务限额的公告",
                "text": "代码270042、006479。自2026年7月21日起，本基金A类及C类人民币份额调整投资者单日单个基金账户申购业务限额为5.00元。投资者通过多家销售渠道的申请累计计算。",
                "codes": {"270042", "006479"}, "amount": 5,
                "scope": "all_channels", "effective": "2026-07-21",
            },
            {
                "title": "关于广发纳斯达克100交易型开放式指数证券投资基金联接基金（QDII）F类基金份额调整大额申购业务限额的公告",
                "text": "代码021778。自2026年7月13日起，本基金F类基金份额调整投资者单日单个基金账户申购业务限额为100.00元。",
                "codes": {"021778"}, "amount": 100,
                "scope": "all_channels", "effective": "2026-07-13",
            },
            {
                "title": "关于汇添富纳斯达克100交易型开放式指数证券投资基金发起式联接基金（QDII）调整大额申购、定期定额投资业务限制金额的公告",
                "text": "代码018966、018967、021773。自2026年07月17日起，人民币A调整大额申购业务限制金额，单日累计金额不应超过10人民币元。",
                "codes": {"018966", "018967", "021773"}, "amount": 10,
                "scope": "all_channels", "effective": "2026-07-17",
            },
            {
                "title": "关于万家纳斯达克100指数型发起式证券投资基金（QDII）调整大额申购业务金额限制并调整总规模上限的公告",
                "text": "代码019441、019442。自2026年7月9日起，A类份额和C类份额单日单个基金账户累计金额限制调整为10元。",
                "codes": {"019441", "019442"}, "amount": 10,
                "scope": "all_channels", "effective": "2026-07-09",
            },
            {
                "title": "宝盈纳斯达克100指数型发起式证券投资基金（QDII）调整大额申购、定期定额投资业务限制金额的公告",
                "text": "代码019736、019737。自2026年6月11日起，本基金的申购限制金额为10元，具体限制规则为单日单个基金账户累计上限10元。",
                "codes": {"019736", "019737"}, "amount": 10,
                "scope": "all_channels", "effective": "2026-06-11",
            },
            {
                "title": "关于大成纳斯达克100交易型开放式指数证券投资基金联接基金（QDII）调整大额申购的公告",
                "text": "代码000834、008971。2026年06月04日起，投资人通过本公司直销渠道申购A类或C类份额单日单个基金账户累计金额应不超过100元人民币。",
                "codes": {"000834", "008971"}, "amount": 100,
                "scope": "direct", "effective": "2026-06-04",
            },
            {
                "title": "华泰柏瑞纳斯达克100交易型开放式指数证券投资基金发起式联接基金（QDII）调整大额申购业务的公告",
                "text": "代码019524、019525、022664。自2026年4月23日起，业务限制金额由100元调整为10元，A、C、I份额合并计算。",
                "codes": {"019524", "019525", "022664"}, "amount": 10,
                "scope": "all_channels", "effective": "2026-04-23",
                "aggregation": "single_account_share_classes_combined",
            },
        ]
        for case in cases:
            with self.subTest(title=case["title"][:12]):
                rules = official_rules.parse_supported_rules(
                    case["title"], case["text"],
                    "http://eid.csrc.gov.cn/fund/current", "2026-08-01",
                )
                self.assertEqual({rule["fund_code"] for rule in rules}, case["codes"])
                self.assertEqual({rule["daily_limit_yuan"] for rule in rules}, {case["amount"]})
                self.assertEqual({rule["channel_scope"] for rule in rules}, {case["scope"]})
                self.assertEqual({rule["effective_at"] for rule in rules}, {case["effective"]})
                if case.get("aggregation"):
                    self.assertEqual(
                        {rule["aggregation"] for rule in rules},
                        {case["aggregation"]},
                    )

    def test_current_sp500_amount_rules(self):
        cases = [
            {
                "title": "关于在基金管理人直销电子交易平台调整华夏标普500交易型开放式指数证券投资基金发起式联接基金（QDII）人民币申购业务上限的公告",
                "text": "自2026年8月3日起，代码018064、018065的金额各类别均应不超过人民币100元。",
                "codes": {"018064", "018065"}, "amount": 100,
                "scope": "direct_online", "effective": "2026-08-03",
            },
            {
                "title": "摩根标普500指数型发起式证券投资基金(QDII)调整直销渠道大额申购、定期定额投资及转换转入业务限制金额的公告",
                "text": "代码017641、019305。自2026年7月10日起，本基金直销渠道投资者单个基金账户单个人民币份额类别的单日申购金额累计限额为300.00元。",
                "codes": {"017641", "019305"}, "amount": 300,
                "scope": "direct", "effective": "2026-07-10",
            },
            {
                "title": "摩根标普500指数型发起式证券投资基金(QDII)调整大额申购、定期定额投资及转换转入业务限制金额的公告",
                "text": "代码017641、019305。自2026年7月27日起，本基金投资者单个基金账户单个人民币份额类别的单日申购金额累计限额为10.00元。",
                "codes": {"017641", "019305"}, "amount": 10,
                "scope": "all_channels", "effective": "2026-07-27",
            },
            {
                "title": "博时标普500交易型开放式指数证券投资基金联接基金E类份额调整大额申购、转换转入、定期定额投资业务公告",
                "text": "代码018738。2026年7月15日起，投资人通过本公司直销渠道申购本基金E类人民币份额单日每个基金账户累计金额应不超过100元。",
                "codes": {"018738"}, "amount": 100,
                "scope": "direct", "effective": "2026-07-15",
            },
            {
                "title": "关于大成标普500等权重指数证券投资基金调整大额申购（含定期定额申购）的公告",
                "text": "代码096001、008401。2026年06月04日起，投资人通过本公司直销渠道申购A类或C类份额单日累计金额应不超过100元人民币。",
                "codes": {"096001", "008401"}, "amount": 100,
                "scope": "direct", "effective": "2026-06-04",
            },
        ]
        for case in cases:
            with self.subTest(title=case["title"][:14]):
                rules = official_rules.parse_supported_rules(
                    case["title"], case["text"],
                    "http://eid.csrc.gov.cn/fund/sp500", "2026-08-01",
                )
                self.assertEqual({rule["fund_code"] for rule in rules}, case["codes"])
                self.assertEqual({rule["daily_limit_yuan"] for rule in rules}, {case["amount"]})
                self.assertEqual({rule["channel_scope"] for rule in rules}, {case["scope"]})
                self.assertEqual({rule["effective_at"] for rule in rules}, {case["effective"]})
                self.assertEqual({rule["purchase_status"] for rule in rules}, {"purchasable"})

    def test_current_sp500_suspension_rules_do_not_invent_zero_limits(self):
        cases = [
            (
                "博时标普500交易型开放式指数证券投资基金联接基金A、C两类份额暂停申购、转换转入、定期定额投资业务公告",
                "代码050025、006075。暂停申购起始日2026年5月11日。",
                {"050025", "006075"}, "2026-05-11",
            ),
            (
                "天弘基金管理有限公司关于天弘标普500发起式证券投资基金（QDII-FOF）暂停申购及定期定额投资业务的公告",
                "代码007721、007722、022523。暂停申购起始日2026年06月01日。",
                {"007721", "007722", "022523"}, "2026-06-01",
            ),
            (
                "国泰标普500交易型开放式指数证券投资基金发起式联接基金（QDII）暂停申购、定期定额投资业务的公告",
                "代码017028、017030。暂停申购业务起始日2025年10月17日。",
                {"017028", "017030"}, "2025-10-17",
            ),
        ]
        for title, text, codes, effective in cases:
            with self.subTest(title=title[:14]):
                rules = official_rules.parse_supported_rules(
                    title, text, "http://eid.csrc.gov.cn/fund/suspended", "2026-08-01"
                )
                self.assertEqual({rule["fund_code"] for rule in rules}, codes)
                self.assertEqual({rule["purchase_status"] for rule in rules}, {"suspended"})
                self.assertEqual({rule["limit_state"] for rule in rules}, {"not_applicable"})
                self.assertEqual({rule["daily_limit_yuan"] for rule in rules}, {None})
                self.assertEqual({rule["effective_at"] for rule in rules}, {effective})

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


class TestLatestCandidateSelection(TemporaryDatabaseCase):
    def test_only_latest_announcement_per_manager_and_scope_is_selected(self):
        huaxia_title = (
            "关于在基金管理人直销电子交易平台调整华夏纳斯达克100交易型开放式"
            "指数证券投资基金发起式联接基金（QDII）人民币申购业务上限的公告"
        )
        morgan_direct_title = (
            "摩根纳斯达克100指数型发起式证券投资基金(QDII)调整直销渠道大额申购、"
            "定期定额投资及转换转入业务限制金额的公告"
        )
        morgan_global_title = (
            "摩根纳斯达克100指数型发起式证券投资基金(QDII)调整大额申购、"
            "定期定额投资及转换转入业务限制金额的公告"
        )
        rows = [
            ("hx-old", "015300", huaxia_title, "2026-07-06"),
            ("hx-new", "015300", huaxia_title, "2026-07-31"),
            ("m-direct", "019173", morgan_direct_title, "2026-07-10"),
            ("m-global", "019173", morgan_global_title, "2026-07-27"),
        ]
        with db.get_conn() as conn:
            conn.executemany(
                "INSERT INTO official_announcements "
                "(source_key,fund_code,title,announcement_date,url,fetched_at) "
                "VALUES (?,?,?,?,?,'2026-08-01T09:00:00')",
                [(*row, f"http://eid.csrc.gov.cn/fund/{row[0]}") for row in rows],
            )
        candidates = official_rules._candidate_rows(force=True)
        keys = {row["url"].rsplit("/", 1)[-1] for row in candidates}
        self.assertEqual(keys, {"hx-new", "m-direct", "m-global"})


if __name__ == "__main__":
    unittest.main()
