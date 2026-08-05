import unittest

from collectors.fund_list import parse_currency, parse_share_class, parse_trade_mode


class TestFundScope(unittest.TestCase):
    def test_exchange_etf_is_excluded(self):
        self.assertEqual(parse_trade_mode("华夏纳斯达克100ETF(QDII)"), "exchange")

    def test_etf_feeder_remains_otc(self):
        self.assertEqual(parse_trade_mode("华夏纳斯达克100ETF联接(QDII)A"), "otc")

    def test_non_etf_qdii_is_otc(self):
        self.assertEqual(parse_trade_mode("广发全球精选股票(QDII)"), "otc")

    def test_currency_and_share_class(self):
        name = "华夏纳斯达克100ETF联接(QDII)A"
        self.assertEqual(parse_currency(name), "人民币")
        self.assertEqual(parse_share_class(name), "A")
        self.assertEqual(parse_currency("某基金美元现汇"), "非人民币")


if __name__ == "__main__":
    unittest.main()
