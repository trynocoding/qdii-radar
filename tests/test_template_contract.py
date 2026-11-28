import unittest
from pathlib import Path


TEMPLATE = (
    Path(__file__).resolve().parent.parent / "templates" / "index.html"
).read_text(encoding="utf-8")
ANALYTICS_TEMPLATE = (
    Path(__file__).resolve().parent.parent / "templates" / "analytics.html"
).read_text(encoding="utf-8")
PRIVACY_TEMPLATE = (
    Path(__file__).resolve().parent.parent / "templates" / "privacy.html"
).read_text(encoding="utf-8")
ANNOUNCEMENTS_TEMPLATE = (
    Path(__file__).resolve().parent.parent / "templates" / "announcements.html"
).read_text(encoding="utf-8")
TARGET_TEMPLATE = (
    Path(__file__).resolve().parent.parent / "templates" / "target.html"
).read_text(encoding="utf-8")


class TestSearchTemplateContract(unittest.TestCase):
    def test_common_index_quick_filters_are_available(self):
        for key, label in (
                ("nasdaq100", "纳斯达克100"),
                ("sp500", "标普500")):
            self.assertIn(f'data-quick="{key}"', TEMPLATE)
            self.assertIn(f">{label}</button>", TEMPLATE)
        self.assertNotIn('data-quick="nasdaq"', TEMPLATE)
        self.assertNotIn('data-quick="sp"', TEMPLATE)

    def test_search_controls_refresh_without_inline_handlers(self):
        self.assertNotIn('onclick="search()"', TEMPLATE)
        self.assertIn(
            "document.getElementById(id).addEventListener('change', ()=>search())",
            TEMPLATE,
        )
        self.assertIn("searchDebounce=setTimeout(()=>search(),280)", TEMPLATE)
        self.assertNotIn('id="search-btn"', TEMPLATE)
        self.assertIn('id="clear-filters"', TEMPLATE)

    def test_decision_filters_are_server_backed_and_report_result_count(self):
        self.assertIn('id="max_limit"', TEMPLATE)
        self.assertIn("if(maxLimit) params.set('max_limit',maxLimit)", TEMPLATE)
        self.assertIn('id="list-result-count"', TEMPLATE)
        self.assertIn('data-decision-filter="limit-100"', TEMPLATE)
        self.assertIn('data-decision-filter="anomaly"', TEMPLATE)
        self.assertIn("const DECISION_FILTER_VALUES", TEMPLATE)
        self.assertIn("DECISION_FILTER_FIELDS.forEach", TEMPLATE)

    def test_search_refresh_keeps_existing_rows_until_response_arrives(self):
        self.assertIn("const hasRenderedResults = tbody.dataset.loaded === 'true'", TEMPLATE)
        self.assertIn("tbody.dataset.loaded = 'true'", TEMPLATE)
        self.assertIn("if(!hasRenderedResults){", TEMPLATE)

    def test_search_summary_line_is_not_rendered(self):
        self.assertNotIn('id="list-meta"', TEMPLATE)
        self.assertNotIn("applied.join(' · ')", TEMPLATE)

    def test_share_classes_are_built_from_current_stats(self):
        self.assertIn("syncShareClassOptions(r.share_class_dist||[])", TEMPLATE)
        self.assertIn("value==='-' ? '无标识'", TEMPLATE)
        self.assertNotIn('<option value="A">A类</option>', TEMPLATE)

    def test_status_and_sort_labels_explain_real_semantics(self):
        for text in (
                "可申购",
                "天天基金渠道不代销",
                "暂无有效数据",
                "明确额度 高→低",
                "有限额度 低→高",
                "最近更新"):
            self.assertIn(text, TEMPLATE)

    def test_lists_have_independent_pagination(self):
        for pager_id in (
                "list-pager", "changes-pager",
                "anomaly-pager", "cross-pager"):
            self.assertIn(f'id="{pager_id}"', TEMPLATE)
        self.assertNotIn('id="top-pager"', TEMPLATE)
        self.assertIn("const SEARCH_PAGE_SIZE = 20", TEMPLATE)
        self.assertIn("offset:String(offset)", TEMPLATE)
        self.assertIn("const DASHBOARD_PAGE_SIZE = 10", TEMPLATE)
        self.assertIn("filtered.slice(start,start+DASHBOARD_PAGE_SIZE)", TEMPLATE)

    def test_changes_and_anomalies_use_full_width_panels(self):
        self.assertNotIn('<div class="cols-2">', TEMPLATE)
        self.assertIn('<table class="changes-table">', TEMPLATE)
        self.assertIn('class="change-flow">${changeTag(i.change_type)}', TEMPLATE)

    def test_stats_cards_use_structured_compact_layout(self):
        for class_name in (
                "stat-total", "stat-freshness", "stat-status", "stat-share",
                "source-grid", "status-list", "share-list"):
            self.assertIn(class_name, TEMPLATE)
        self.assertIn("grid-template-columns:repeat(12,minmax(0,1fr))", TEMPLATE)
        self.assertIn("主源：天天基金代销", TEMPLATE)
        self.assertIn("可信覆盖数", TEMPLATE)
        self.assertIn("相关官方公告", TEMPLATE)
        self.assertIn("s.freshness==='stale'", TEMPLATE)
        self.assertIn("fmtDuration", TEMPLATE)

    def test_pageview_beacon_is_single_page_event_and_has_privacy_links(self):
        self.assertIn("navigator.sendBeacon('/api/analytics/pageview'", TEMPLATE)
        self.assertIn("{path:'/', referrer:document.referrer||''}", TEMPLATE)
        self.assertIn('href="/analytics"', TEMPLATE)
        self.assertIn('href="/privacy"', TEMPLATE)

    def test_homepage_bootstraps_once_and_keeps_rolling_upgrade_fallback(self):
        self.assertIn("fetch('/api/bootstrap')", TEMPLATE)
        self.assertIn("loadStats(r.stats)", TEMPLATE)
        self.assertIn("loadDashboard(r.dashboard)", TEMPLATE)
        self.assertIn("Promise.allSettled([loadStats(),loadDashboard()", TEMPLATE)
        self.assertIn("search(currentSearchPage)", TEMPLATE)
        self.assertNotIn("loadTrends(r.trends)", TEMPLATE)

    def test_desktop_data_health_and_recovery_are_explicit(self):
        self.assertIn('id="data-health"', TEMPLATE)
        self.assertIn('id="request-status"', TEMPLATE)
        self.assertIn("主列表数据已过期", TEMPLATE)
        self.assertIn("当前仍显示上次成功获取的数据", TEMPLATE)
        self.assertIn("setInterval(()=>{", TEMPLATE)
        self.assertIn("},60_000);", TEMPLATE)

    def test_source_difference_language_separates_conflict_and_uncertainty(self):
        self.assertIn("需要人工核对的来源差异", TEMPLATE)
        self.assertIn("明确交易冲突", TEMPLATE)
        self.assertIn("渠道口径待确认", TEMPLATE)
        self.assertNotIn("交易判断差异 <b>", TEMPLATE)

    def test_desktop_view_state_is_addressable_and_tabs_support_keyboard(self):
        self.assertIn("function syncUrlState(mode='replace')", TEMPLATE)
        self.assertIn("history.pushState", TEMPLATE)
        self.assertIn("history.replaceState", TEMPLATE)
        self.assertIn("window.addEventListener('popstate'", TEMPLATE)
        self.assertIn("'ArrowLeft','ArrowRight','Home','End'", TEMPLATE)
        self.assertIn("item.tabIndex=selected?0:-1", TEMPLATE)

    def test_etf_rows_expose_quote_time_without_expanding_evidence(self):
        self.assertIn("· 行情 ${timeHtml(item.quote_at)}", TEMPLATE)

    def test_color_tokens_keep_links_and_primary_actions_distinct(self):
        self.assertIn("/* Shared theme */", TEMPLATE)
        self.assertIn("background:var(--primary-solid)", TEMPLATE)
        self.assertIn(".target-link{color:var(--primary)", TEMPLATE)

    def test_target_page_translates_internal_quality_states(self):
        for label in (
                "数据有效", "数据已过期", "缺少 IOPV",
                "行情时间不一致", "折溢价数据可靠"):
            self.assertIn(label, TARGET_TEMPLATE)
        self.assertIn("premiumQualityLabel(item.premium_quality)", TARGET_TEMPLATE)
        self.assertIn("freshnessLabel(item.freshness)", TARGET_TEMPLATE)

    def test_homepage_is_search_first_and_has_trust_contract(self):
        self.assertLess(TEMPLATE.index('id="view-quota"'), TEMPLATE.index('id="stats"'))
        for label in ("查额度", "最新变化", "来源差异", "数据说明"):
            self.assertIn(f">{label}</button>", TEMPLATE)
        self.assertIn("本网站不构成投资建议", TEMPLATE)
        self.assertIn('rel="canonical"', TEMPLATE)
        self.assertIn('property="og:title"', TEMPLATE)

    def test_homepage_exposes_clickable_decision_summary(self):
        for action in ("purchasable", "changes", "cross", "etf"):
            self.assertIn(f'data-summary-action="{action}"', TEMPLATE)
        self.assertIn('id="decision-summary"', TEMPLATE)
        self.assertIn("renderDecisionSummary()", TEMPLATE)
        self.assertIn("purchase_status=purchasable&sale_status=on_sale", TEMPLATE)

    def test_mobile_filters_and_navigation_have_compact_controls(self):
        self.assertIn('id="advanced-toggle"', TEMPLATE)
        self.assertIn('id="advanced-filters"', TEMPLATE)
        self.assertIn(".advanced-filters{display:none;", TEMPLATE)
        self.assertIn(".advanced-filters.open{display:grid;}", TEMPLATE)
        self.assertIn(".view-tabs{display:grid", TEMPLATE)
        self.assertIn("grid-template-columns:repeat(6,minmax(0,1fr))", TEMPLATE)
        self.assertIn(".quick-filters.decision-filters{display:none;}", TEMPLATE)

    def test_dashboard_has_change_and_source_difference_filters(self):
        self.assertIn('data-change-days="7"', TEMPLATE)
        self.assertIn('data-change-kind="limit-down"', TEMPLATE)
        self.assertIn('data-cross-kind="actionable"', TEMPLATE)
        self.assertIn("filteredDashboardItems(key)", TEMPLATE)

    def test_detail_uses_native_button_and_expansion_state(self):
        self.assertIn("data-detail-button aria-expanded=", TEMPLATE)
        self.assertIn('aria-label="查看 ${esc(i.code)} ${esc(i.name)} 详情"', TEMPLATE)
        self.assertIn("trigger.setAttribute('aria-controls'", TEMPLATE)
        self.assertNotIn('<tr class="data-row" tabindex="0"', TEMPLATE)

    def test_official_rules_show_channel_effective_date_and_evidence(self):
        self.assertIn("官方直销限额", TEMPLATE)
        self.assertIn("i&&i.official_direct_rule", TEMPLATE)
        self.assertNotIn("基金公司公开规则</th>", TEMPLATE)
        main_formatter = TEMPLATE.split(
            "function fmtOfficialDirect(i)", 1
        )[1].split("function fmtTime", 1)[0]
        self.assertNotIn("safeEvidenceUrl", main_formatter)
        self.assertNotIn("依据", main_formatter)
        self.assertIn("officialScopeLabel(rule.channel_scope)", TEMPLATE)
        self.assertIn("rule.effective_at", TEMPLATE)
        self.assertIn("safeEvidenceUrl(rule.evidence_url", TEMPLATE)
        self.assertIn(">查看公告</a>", TEMPLATE)
        self.assertIn("channel_difference", TEMPLATE)
        self.assertIn("scope==='direct'", TEMPLATE)
        self.assertIn("scope==='all_channels'", TEMPLATE)
        self.assertIn("全渠道公告同时适用于直销", TEMPLATE)
        self.assertIn("i.official_observed_at", TEMPLATE)
        self.assertIn("i.official_freshness==='stale'", TEMPLATE)
        self.assertIn("zhaoshang:'招商'", TEMPLATE)
        self.assertIn("morgan:'摩根'", TEMPLATE)
        self.assertIn("huaan:'华安'", TEMPLATE)
        self.assertIn("huitianfu:'汇添富'", TEMPLATE)
        self.assertIn("huatai:'华泰柏瑞'", TEMPLATE)
        self.assertIn("tianhong:'天弘'", TEMPLATE)

    def test_main_table_combines_tiantian_purchase_and_sale_state(self):
        self.assertIn("<th>天天状态</th><th>天天限额</th>", TEMPLATE)
        self.assertIn("function tiantianStatusTag(i)", TEMPLATE)
        self.assertIn("sale==='not_sold'", TEMPLATE)
        self.assertNotIn("<th>申购状态</th><th>天天渠道</th>", TEMPLATE)

    def test_etf_change_percentage_uses_a_share_market_colors(self):
        self.assertIn("function etf_change_class(value)", TEMPLATE)
        self.assertIn("return 'etf-change-up'", TEMPLATE)
        self.assertIn("return 'etf-change-down'", TEMPLATE)
        self.assertIn(".etf-change-up{color:var(--red)", TEMPLATE)
        self.assertIn(".etf-change-down{color:var(--green)", TEMPLATE)
        self.assertIn(
            "class=\"list-metric ${etf_change_class(item.change_pct)}\"", TEMPLATE
        )

    def test_etf_table_prioritizes_risk_and_folds_evidence(self):
        self.assertIn("function etfEvidenceCell(item)", TEMPLATE)
        self.assertIn('class="premium-risk-card"', TEMPLATE)
        self.assertIn('<summary>行情与证据</summary>', TEMPLATE)
        self.assertIn('<th class="list-metric">折溢价风险</th><th>状态与依据</th>', TEMPLATE)
        self.assertIn('#etf-table[data-quotes="missing"]', TEMPLATE)
        self.assertIn('id="etf-quote-status"', TEMPLATE)

    def test_data_state_is_not_presented_as_fund_quality(self):
        self.assertIn(">代销数据状态</th>", TEMPLATE)
        self.assertIn('aria-label="代销数据状态"', TEMPLATE)
        self.assertIn("function dataStateTag(i)", TEMPLATE)
        self.assertIn("代销数据状态”只评价天天基金代销主源", TEMPLATE)
        self.assertNotIn("此筛选只评价天天基金代销主源，不代表官方直销公告状态。", TEMPLATE)
        self.assertNotIn('class="filter-hint"', TEMPLATE)
        self.assertIn("代销/官网实时观测冲突", TEMPLATE)
        self.assertIn("代销数据较旧、异常或与官网实时观测冲突时", TEMPLATE)
        self.assertIn('class="data-state-ok"', TEMPLATE)
        self.assertNotIn(">质量</th>", TEMPLATE)
        self.assertNotIn("全部数据质量", TEMPLATE)

    def test_analytics_page_attributes_free_geo_database(self):
        self.assertIn('href="https://db-ip.com"', ANALYTICS_TEMPLATE)
        self.assertIn("IP Geolocation by DB-IP", ANALYTICS_TEMPLATE)

    def test_privacy_page_has_real_contact_and_matching_theme(self):
        self.assertNotIn("正式公开运营前", PRIVACY_TEMPLATE)
        self.assertIn("github.com/trynocoding/qdii-radar/issues", PRIVACY_TEMPLATE)
        self.assertIn("qdii-theme", PRIVACY_TEMPLATE)
        self.assertIn("需要管理认证", PRIVACY_TEMPLATE)

    def test_announcement_count_links_to_searchable_evidence_page(self):
        self.assertIn('href="/announcements"', TEMPLATE)
        self.assertIn("/api/announcements?", ANNOUNCEMENTS_TEMPLATE)
        self.assertIn("公告仅作为公开证据索引", ANNOUNCEMENTS_TEMPLATE)


if __name__ == "__main__":
    unittest.main()
