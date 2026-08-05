import unittest

from collectors.announcements import parse_eid_announcements


HTML = """
<a name="section5"></a><div class="space_div"><table>
  <tr><td><a href="../disclose/instance_show_pdf_id.do?instanceid=123">
    关于暂停大额申购业务的公告</a></td><td>2026-08-01</td></tr>
  <tr><td><a href="../disclose/instance_show_pdf_id.do?instanceid=456">
    基金年度报告</a></td><td>2026-07-31</td></tr>
  <tr><td><a href="../disclose/instance_show_pdf_id.do?instanceid=123">
    重复公告</a></td><td>2026-08-01</td></tr>
</table></div>
<a name="section7"></a><div class="space_div"><table>
  <tr><td><a href="../disclose/instance_show_pdf_id.do?instanceid=789">
    关于旗下ETF新增申购赎回代办证券公司的公告</a></td><td>2026-08-02</td></tr>
</table></div>
"""


class TestAnnouncements(unittest.TestCase):
    def test_extracts_relevant_unique_official_link(self):
        rows = parse_eid_announcements(HTML)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source_key"], "123")
        self.assertEqual(rows[0]["announcement_date"], "2026-08-01")
        self.assertEqual(
            rows[0]["url"],
            "http://eid.csrc.gov.cn/fund/disclose/instance_show_pdf_id.do?instanceid=123",
        )

    def test_missing_temporary_announcement_section_fails_closed(self):
        self.assertIsNone(parse_eid_announcements(
            "<a href='instance_show_pdf_id.do?instanceid=1'>暂停申购</a>"
        ))


if __name__ == "__main__":
    unittest.main()
