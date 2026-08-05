import unittest
from pathlib import Path


TEMPLATE = (
    Path(__file__).resolve().parent.parent / "templates" / "index.html"
).read_text(encoding="utf-8")


class TestSearchTemplateContract(unittest.TestCase):
    def test_common_index_quick_filters_are_available(self):
        for key, label in (
                ("nasdaq100", "纳斯达克100"),
                ("nasdaq", "纳斯达克"),
                ("sp500", "标普500"),
                ("sp", "标普")):
            self.assertIn(f'data-quick="{key}"', TEMPLATE)
            self.assertIn(f">{label}</button>", TEMPLATE)

    def test_search_controls_refresh_without_inline_handlers(self):
        self.assertNotIn('onclick="search()"', TEMPLATE)
        self.assertIn(
            "document.getElementById(id).addEventListener('change', search)",
            TEMPLATE,
        )
        self.assertIn(
            "document.getElementById('search-btn').addEventListener('click', search)",
            TEMPLATE,
        )

    def test_share_classes_are_built_from_current_stats(self):
        self.assertIn("syncShareClassOptions(r.share_class_dist||[])", TEMPLATE)
        self.assertIn("value==='-' ? '无标识'", TEMPLATE)
        self.assertNotIn('<option value="A">A类</option>', TEMPLATE)

    def test_status_and_sort_labels_explain_real_semantics(self):
        for text in (
                "开放（未见日限额）",
                "天天基金暂不销售",
                "无可信数据",
                "可申购额度 高→低",
                "有限额度 低→高",
                "最近更新"):
            self.assertIn(text, TEMPLATE)


if __name__ == "__main__":
    unittest.main()
