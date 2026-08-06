"""从官方公告 PDF 提取份额级申购限额规则。

公告元数据只证明“存在一份公告”；本模块只有在正文同时给出目标份额代码、
生效日期、适用口径，以及明确金额或暂停状态时才生成结构化规则。每个产品解析器
和渠道范围只处理最新公告，避免重复抓取已经被后续规则替代的历史文件。
"""
import io
import logging
import re

import requests
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from collectors.http_utils import http_get
from config import (
    SOURCE_BAOYING, SOURCE_BOSERA, SOURCE_DACHENG, SOURCE_GUANGFA,
    SOURCE_GUOTAI, SOURCE_HUAAN, SOURCE_HUATAI, SOURCE_HUAXIA,
    SOURCE_HUITIANFU, SOURCE_JIANXIN, SOURCE_MORGAN, SOURCE_TIANHONG,
    SOURCE_WANJIA, SOURCE_ZHAOSHANG,
)
from db import get_conn
from quota_store import now_bjt

log = logging.getLogger(__name__)

PARSER_VERSION = 3
_JIANXIN_TITLE_RE = re.compile(
    r"建信纳斯达克\s*100.*(?:暂停大额申购|恢复申购.*暂停大额申购)"
)
_HUAXIA_TITLE_RE = re.compile(
    r"(?:直销电子交易平台|直销机构).*华夏纳斯达克\s*100.*人民币申购业务上限"
    r"|华夏纳斯达克\s*100.*(?:直销电子交易平台|直销机构).*申购业务上限"
)
_ZHAOSHANG_TITLE_RE = re.compile(
    r"招商纳斯达克\s*100.*在直销机构大额申购"
)
_MORGAN_TITLE_RE = re.compile(
    r"摩根纳斯达克\s*100.*调整(?:直销渠道)?大额申购.*限制金额"
)
_HUAAN_TITLE_RE = re.compile(r"华安纳斯达克\s*100.*暂停大额申购")
_GUANGFA_AC_TITLE_RE = re.compile(
    r"广发纳斯达克\s*100.*A类及C类.*调整大额申购.*业务限额"
)
_GUANGFA_F_TITLE_RE = re.compile(
    r"广发纳斯达克\s*100.*F类基金份额调整大额申购.*业务限额"
)
_HUITIANFU_TITLE_RE = re.compile(
    r"汇添富纳斯达克\s*100.*调整大额申购.*限制金额"
)
_WANJIA_TITLE_RE = re.compile(
    r"万家纳斯达克\s*100.*调整大额申购.*业务金额限制"
)
_BAOYING_TITLE_RE = re.compile(
    r"宝盈纳斯达克\s*100.*调整大额申购.*限制金额"
)
_DACHENG_TITLE_RE = re.compile(
    r"大成纳斯达克\s*100.*调整大额申购"
)
_HUATAI_TITLE_RE = re.compile(
    r"华泰柏瑞纳斯达克\s*100.*调整大额申购"
)
_HUAXIA_SP500_TITLE_RE = re.compile(
    r"(?:直销电子交易平台|直销机构).*华夏标普\s*500.*人民币申购业务上限"
    r"|华夏标普\s*500.*(?:直销电子交易平台|直销机构).*申购业务上限"
)
_MORGAN_SP500_TITLE_RE = re.compile(
    r"摩根标普\s*500.*调整(?:直销渠道)?大额申购.*限制金额"
)
_BOSERA_SP500_E_TITLE_RE = re.compile(
    r"博时标普\s*500.*E类份额调整大额申购"
)
_BOSERA_SP500_AC_SUSPEND_TITLE_RE = re.compile(
    r"博时标普\s*500.*A、?C两类份额暂停申购"
)
_DACHENG_SP500_TITLE_RE = re.compile(
    r"大成标普\s*500等权重.*调整大额申购"
)
_TIANHONG_SP500_SUSPEND_TITLE_RE = re.compile(
    r"天弘标普\s*500.*暂停申购及定期定额投资业务"
)
_GUOTAI_SP500_SUSPEND_TITLE_RE = re.compile(
    r"国泰标普\s*500.*暂停申购、定期定额投资业务"
)
_EFFECTIVE_RE = re.compile(
    r"(?:自\s*)?(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*起"
)
_SUSPEND_START_RE = re.compile(
    r"暂停申购(?:业务)?起始日\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日"
)
_RMB_RULE_RE = re.compile(
    r"人民币份额\s*[（(]\s*基金代码[:：]\s*(?P<codes>.*?)"
    r"投资者\s*单日单个基金账户\s*单笔\s*或\s*多笔累计\s*高于\s*"
    r"(?P<amount>[\d,]+(?:\.\d+)?)\s*(?P<unit>万元|元)",
    re.S,
)
_CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_HUAXIA_AMOUNT_RE = re.compile(
    r"金额各类别均应不超过人民币(?P<amount>[\d,]+(?:\.\d+)?)元"
)
_ZHAOSHANG_AMOUNT_RE = re.compile(
    r"单日单个基金账户单笔或累计申请金额超过(?P<amount>[\d,]+(?:\.\d+)?)元"
)
_MORGAN_AMOUNT_RE = re.compile(
    r"人民币份额类别的单日申购.*?金额累计限额为(?P<amount>[\d,]+(?:\.\d+)?)元"
)
_HUAAN_DIRECT_AMOUNT_RE = re.compile(
    r"通过本公司直销机构申购本基金.*?金额应不超过(?P<amount>[\d,]+(?:\.\d+)?)元"
)
_GUANGFA_AC_AMOUNT_RE = re.compile(
    r"A类及C类人民币份额调整投资者.*?业务限额为(?P<amount>[\d,]+(?:\.\d+)?)元"
)
_GUANGFA_F_AMOUNT_RE = re.compile(
    r"F类基金份额调整投资者.*?业务限额为(?P<amount>[\d,]+(?:\.\d+)?)元"
)
_HUITIANFU_AMOUNT_RE = re.compile(
    r"人民币A调整大额申购.*?金额不应超过(?P<amount>[\d,]+(?:\.\d+)?)人民币元"
)
_WANJIA_AMOUNT_RE = re.compile(
    r"A类份额和.*?累计金额限制调整为(?P<amount>[\d,]+(?:\.\d+)?)元"
)
_BAOYING_AMOUNT_RE = re.compile(
    r"限制金额为(?P<amount>[\d,]+(?:\.\d+)?)元，具体限制规则"
)
_DACHENG_DIRECT_AMOUNT_RE = re.compile(
    r"通过本公司直销渠道.*?累计金额应不超过(?P<amount>[\d,]+(?:\.\d+)?)元人民币"
)
_HUATAI_AMOUNT_RE = re.compile(
    r"业务限制金额由[\d,.]+元调整为(?P<amount>[\d,]+(?:\.\d+)?)元"
)
_BOSERA_SP500_E_DIRECT_AMOUNT_RE = re.compile(
    r"通过本公司直销渠道申购本基金E类人民币份额.*?累计金额应不超过"
    r"(?P<amount>[\d,]+(?:\.\d+)?)元"
)


def _normalized_title(title):
    return re.sub(r"[\s（）()]", "", title or "")


def _title_spec(title):
    """返回 ``(解析器, 来源, 公告适用范围)``；不支持时返回 None。"""
    normalized = _normalized_title(title)
    if _JIANXIN_TITLE_RE.search(normalized):
        scope = "direct_online" if "直销渠道" in normalized else "unspecified"
        return "jianxin", SOURCE_JIANXIN, scope
    if _HUAXIA_TITLE_RE.search(normalized):
        return "huaxia", SOURCE_HUAXIA, "direct_online"
    if _ZHAOSHANG_TITLE_RE.search(normalized):
        return "zhaoshang", SOURCE_ZHAOSHANG, "direct"
    if _MORGAN_TITLE_RE.search(normalized):
        scope = "direct" if "直销渠道" in normalized else "all_channels"
        return "morgan", SOURCE_MORGAN, scope
    if _HUAAN_TITLE_RE.search(normalized):
        return "huaan_direct", SOURCE_HUAAN, "direct"
    if _GUANGFA_AC_TITLE_RE.search(normalized):
        return "guangfa_ac", SOURCE_GUANGFA, "all_channels"
    if _GUANGFA_F_TITLE_RE.search(normalized):
        return "guangfa_f", SOURCE_GUANGFA, "all_channels"
    if _HUITIANFU_TITLE_RE.search(normalized):
        return "huitianfu", SOURCE_HUITIANFU, "all_channels"
    if _WANJIA_TITLE_RE.search(normalized):
        return "wanjia", SOURCE_WANJIA, "all_channels"
    if _BAOYING_TITLE_RE.search(normalized):
        return "baoying", SOURCE_BAOYING, "all_channels"
    if _DACHENG_TITLE_RE.search(normalized):
        return "dacheng_direct", SOURCE_DACHENG, "direct"
    if _HUATAI_TITLE_RE.search(normalized):
        return "huatai", SOURCE_HUATAI, "all_channels"
    if _HUAXIA_SP500_TITLE_RE.search(normalized):
        return "huaxia_sp500", SOURCE_HUAXIA, "direct_online"
    if _MORGAN_SP500_TITLE_RE.search(normalized):
        scope = "direct" if "直销渠道" in normalized else "all_channels"
        return "morgan_sp500", SOURCE_MORGAN, scope
    if _BOSERA_SP500_E_TITLE_RE.search(normalized):
        return "bosera_sp500_e", SOURCE_BOSERA, "direct"
    if _BOSERA_SP500_AC_SUSPEND_TITLE_RE.search(normalized):
        return "bosera_sp500_ac_suspended", SOURCE_BOSERA, "all_channels"
    if _DACHENG_SP500_TITLE_RE.search(normalized):
        return "dacheng_sp500_direct", SOURCE_DACHENG, "direct"
    if _TIANHONG_SP500_SUSPEND_TITLE_RE.search(normalized):
        return "tianhong_sp500_suspended", SOURCE_TIANHONG, "all_channels"
    if _GUOTAI_SP500_SUSPEND_TITLE_RE.search(normalized):
        return "guotai_sp500_suspended", SOURCE_GUOTAI, "all_channels"
    return None


def supports_structured_rules(title):
    """是否存在已验证的正文解析器；不能仅凭相关标题进入推断。"""
    return _title_spec(title) is not None


def extract_pdf_text(content):
    """提取 PDF 全文；损坏或非 PDF 内容由调用方按失败处理。"""
    if not content or len(content) > 8 * 1024 * 1024 or not content.startswith(b"%PDF"):
        raise ValueError("官方公告响应不是可接受的 PDF")
    reader = PdfReader(io.BytesIO(content), strict=False)
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def _iso_date(match):
    return f"{int(match.group(1)):04d}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"


def _effective_match(compact):
    return _EFFECTIVE_RE.search(compact) or _SUSPEND_START_RE.search(compact)


def _rules(codes, *, manager, source, channel_scope, scope_note, amount_yuan,
           raw_amount, effective_at, announced_at, title, evidence_url,
           rule_text, aggregation="single_account_cumulative",
           purchase_status="purchasable", limit_state="known_amount"):
    return [
        {
            "fund_code": code,
            "manager": manager,
            "source": source,
            "channel_scope": channel_scope,
            "scope_note": scope_note,
            "investor_type": "all",
            "operation": "subscription",
            "limit_period": "daily",
            "aggregation": aggregation,
            "purchase_status": purchase_status,
            "limit_state": limit_state,
            "daily_limit_yuan": amount_yuan,
            "daily_limit_raw": raw_amount,
            "effective_at": effective_at,
            "announced_at": announced_at,
            "evidence_title": title,
            "evidence_url": evidence_url,
            "rule_text": rule_text[:1000],
            "quality": "confirmed",
            "parser_version": PARSER_VERSION,
        }
        for code in codes
    ]


def _expected_codes(compact, codes):
    return list(codes) if all(code in compact for code in codes) else []


def _parse_jianxin(title, compact, evidence_url, announced_at, channel_scope):
    effective_match = _effective_match(compact)
    clause_match = _RMB_RULE_RE.search(compact)
    if not effective_match or not clause_match:
        return []

    codes = list(dict.fromkeys(_CODE_RE.findall(clause_match.group("codes"))))
    if not codes:
        return []
    amount = float(clause_match.group("amount").replace(",", ""))
    unit = clause_match.group("unit")
    amount_yuan = amount * (10_000 if unit == "万元" else 1)
    scope_note = (
        "建信基金直销渠道"
        if channel_scope == "direct_online"
        else "基金公司公告未限定销售渠道"
    )
    effective_at = _iso_date(effective_match)
    raw_amount = f"{clause_match.group('amount')}{unit}"
    return _rules(
        codes, manager="建信基金", source=SOURCE_JIANXIN,
        channel_scope=channel_scope, scope_note=scope_note,
        amount_yuan=amount_yuan, raw_amount=raw_amount,
        effective_at=effective_at, announced_at=announced_at, title=title,
        evidence_url=evidence_url, rule_text=clause_match.group(0),
    )


def _parse_fixed_codes(title, compact, evidence_url, announced_at, *, codes,
                       manager, source, channel_scope, scope_note, amount_re,
                       aggregation="single_account_cumulative"):
    effective_match = _effective_match(compact)
    amount_match = amount_re.search(compact)
    applicable_codes = _expected_codes(compact, codes)
    if not effective_match or not amount_match or not applicable_codes:
        return []
    raw_number = amount_match.group("amount")
    amount_yuan = float(raw_number.replace(",", ""))
    return _rules(
        applicable_codes, manager=manager, source=source,
        channel_scope=channel_scope, scope_note=scope_note,
        amount_yuan=amount_yuan, raw_amount=f"{raw_number}元",
        effective_at=_iso_date(effective_match), announced_at=announced_at,
        title=title, evidence_url=evidence_url,
        rule_text=amount_match.group(0), aggregation=aggregation,
    )


def _parse_suspended_codes(title, compact, evidence_url, announced_at, *, codes,
                           manager, source, channel_scope, scope_note):
    effective_match = _effective_match(compact)
    applicable_codes = _expected_codes(compact, codes)
    if not effective_match or not applicable_codes:
        return []
    return _rules(
        applicable_codes, manager=manager, source=source,
        channel_scope=channel_scope, scope_note=scope_note,
        amount_yuan=None, raw_amount=None, effective_at=_iso_date(effective_match),
        announced_at=announced_at, title=title, evidence_url=evidence_url,
        rule_text=compact[:1000], purchase_status="suspended",
        limit_state="not_applicable",
    )


def parse_supported_rules(title, text, evidence_url, announced_at=None):
    """解析已验证版式，返回份额级规则；不支持的标题返回 ``None``。"""
    spec = _title_spec(title)
    if spec is None:
        return None
    parser, source, channel_scope = spec
    compact = re.sub(r"[ \t\r\n]+", "", text or "")
    if parser == "jianxin":
        return _parse_jianxin(
            title, compact, evidence_url, announced_at, channel_scope,
        )
    if parser == "huaxia":
        return _parse_fixed_codes(
            title, compact, evidence_url, announced_at,
            codes=("015299", "015300"), manager="华夏基金", source=source,
            channel_scope=channel_scope, scope_note="华夏基金直销电子交易平台",
            amount_re=_HUAXIA_AMOUNT_RE,
        )
    if parser == "huaxia_sp500":
        return _parse_fixed_codes(
            title, compact, evidence_url, announced_at,
            codes=("018064", "018065"), manager="华夏基金", source=source,
            channel_scope=channel_scope, scope_note="华夏基金直销电子交易平台",
            amount_re=_HUAXIA_AMOUNT_RE,
        )
    if parser == "zhaoshang":
        return _parse_fixed_codes(
            title, compact, evidence_url, announced_at,
            codes=("019547", "019548"), manager="招商基金", source=source,
            channel_scope=channel_scope, scope_note="招商基金直销机构",
            amount_re=_ZHAOSHANG_AMOUNT_RE,
        )
    specs = {
        "morgan": (
            ("019172", "019173"), "摩根基金(中国)",
            "摩根基金直销渠道（直销柜台、网上交易、APP、微信公众号）"
            if channel_scope == "direct" else "摩根基金全渠道规则",
            _MORGAN_AMOUNT_RE, "single_account_cumulative",
        ),
        "morgan_sp500": (
            ("017641", "019305"), "摩根基金(中国)",
            "摩根基金直销渠道（直销柜台、网上交易、APP、微信公众号）"
            if channel_scope == "direct" else "摩根基金全渠道规则",
            _MORGAN_AMOUNT_RE, "single_account_cumulative",
        ),
        "huaan_direct": (
            ("040046", "014978"), "华安基金", "华安基金直销机构",
            _HUAAN_DIRECT_AMOUNT_RE, "single_account_cumulative",
        ),
        "guangfa_ac": (
            ("270042", "006479"), "广发基金", "广发基金全渠道规则",
            _GUANGFA_AC_AMOUNT_RE, "single_account_cumulative",
        ),
        "guangfa_f": (
            ("021778",), "广发基金", "广发基金全渠道规则",
            _GUANGFA_F_AMOUNT_RE, "single_account_cumulative",
        ),
        "huitianfu": (
            ("018966", "018967", "021773"), "汇添富基金",
            "汇添富基金全渠道规则", _HUITIANFU_AMOUNT_RE,
            "single_account_cumulative",
        ),
        "wanjia": (
            ("019441", "019442"), "万家基金", "万家基金全渠道规则",
            _WANJIA_AMOUNT_RE, "single_account_cumulative",
        ),
        "baoying": (
            ("019736", "019737"), "宝盈基金", "宝盈基金全渠道规则",
            _BAOYING_AMOUNT_RE, "single_account_cumulative",
        ),
        "dacheng_direct": (
            ("000834", "008971"), "大成基金", "大成基金直销渠道",
            _DACHENG_DIRECT_AMOUNT_RE, "single_account_cumulative",
        ),
        "dacheng_sp500_direct": (
            ("096001", "008401"), "大成基金", "大成基金直销渠道",
            _DACHENG_DIRECT_AMOUNT_RE, "single_account_cumulative",
        ),
        "bosera_sp500_e": (
            ("018738",), "博时基金", "博时基金直销渠道",
            _BOSERA_SP500_E_DIRECT_AMOUNT_RE, "single_account_cumulative",
        ),
        "huatai": (
            ("019524", "019525", "022664"), "华泰柏瑞基金",
            "华泰柏瑞基金全渠道规则；A、C、I份额合并计算",
            _HUATAI_AMOUNT_RE, "single_account_share_classes_combined",
        ),
    }
    suspended_specs = {
        "bosera_sp500_ac_suspended": (
            ("050025", "006075"), "博时基金", "博时基金全渠道暂停申购",
        ),
        "tianhong_sp500_suspended": (
            ("007721", "007722", "022523"), "天弘基金",
            "天弘基金全渠道暂停申购",
        ),
        "guotai_sp500_suspended": (
            ("017028", "017030"), "国泰基金", "国泰基金全渠道暂停申购",
        ),
    }
    if parser in suspended_specs:
        codes, manager, scope_note = suspended_specs[parser]
        return _parse_suspended_codes(
            title, compact, evidence_url, announced_at, codes=codes,
            manager=manager, source=source, channel_scope=channel_scope,
            scope_note=scope_note,
        )
    codes, manager, scope_note, amount_re, aggregation = specs[parser]
    return _parse_fixed_codes(
        title, compact, evidence_url, announced_at, codes=codes,
        manager=manager, source=source, channel_scope=channel_scope,
        scope_note=scope_note, amount_re=amount_re, aggregation=aggregation,
    )


def _candidate_rows(force=False):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id,title,announcement_date,url,fetched_at,parse_status,"
            "parser_version FROM official_announcements WHERE relevant=1 "
            "ORDER BY announcement_date DESC,id DESC"
        ).fetchall()
    latest = {}
    for row in rows:
        item = dict(row)
        spec = _title_spec(item["title"])
        if spec is None:
            continue
        key = (spec[0], spec[1], spec[2])
        if key not in latest:
            latest[key] = item
    return [
        item for item in latest.values()
        if force or item["parser_version"] != PARSER_VERSION
        or item["parse_status"] == "fail"
    ]


def supported_announcement_count(force=False):
    return len(_candidate_rows(force=force))


def _mark_parse(announcement_id, status, message=""):
    with get_conn() as conn:
        conn.execute(
            "UPDATE official_announcements SET parsed_at=?,parse_status=?,"
            "parser_version=?,parse_message=? WHERE id=?",
            (now_bjt(), status, PARSER_VERSION, message[:500], announcement_id),
        )


def _store_rules(announcement, rules):
    observed_at = announcement.get("fetched_at") or now_bjt()
    with get_conn() as conn:
        known_codes = {
            row[0] for row in conn.execute(
                "SELECT code FROM funds WHERE currency='人民币' AND active=1"
            )
        }
        applicable = [rule for rule in rules if rule["fund_code"] in known_codes]
        conn.execute(
            "DELETE FROM official_quota_rules WHERE announcement_id=?",
            (announcement["id"],),
        )
        for rule in applicable:
            conn.execute(
                "INSERT INTO official_quota_rules "
                "(announcement_id,fund_code,manager,source,channel_scope,scope_note,"
                "investor_type,operation,limit_period,aggregation,purchase_status,"
                "limit_state,daily_limit_yuan,daily_limit_raw,effective_at,announced_at,"
                "evidence_title,evidence_url,rule_text,observed_at,quality,parser_version) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    announcement["id"], rule["fund_code"], rule["manager"],
                    rule["source"], rule["channel_scope"], rule["scope_note"],
                    rule["investor_type"], rule["operation"], rule["limit_period"],
                    rule["aggregation"], rule["purchase_status"], rule["limit_state"],
                    rule["daily_limit_yuan"], rule["daily_limit_raw"],
                    rule["effective_at"], rule["announced_at"],
                    rule["evidence_title"], rule["evidence_url"], rule["rule_text"],
                    observed_at, rule["quality"], rule["parser_version"],
                ),
            )
        conn.execute(
            "UPDATE official_announcements SET parsed_at=?,parse_status=?,"
            "parser_version=?,parse_message=? WHERE id=?",
            (
                now_bjt(), "ok" if applicable else "no_data", PARSER_VERSION,
                f"提取{len(applicable)}条人民币份额规则", announcement["id"],
            ),
        )
    return len(applicable)


def sync_supported_official_rules(force=False, session=None):
    """下载并解析已支持公告，返回 ``(成功公告, 无规则公告, 失败公告)``。"""
    rows = _candidate_rows(force=force)
    own_session = session is None
    session = session or requests.Session()
    success = no_data = fail = 0
    try:
        for announcement in rows:
            response = http_get(announcement["url"], session=session)
            if response is None:
                fail += 1
                _mark_parse(announcement["id"], "fail", "公告 PDF 下载失败")
                continue
            try:
                text = extract_pdf_text(response.content)
                rules = parse_supported_rules(
                    announcement["title"], text, announcement["url"],
                    announcement.get("announcement_date"),
                )
            except (ValueError, OSError, PdfReadError) as exc:
                fail += 1
                _mark_parse(announcement["id"], "fail", str(exc))
                log.warning("官方公告规则解析失败 %s: %s", announcement["id"], exc)
                continue
            count = _store_rules(announcement, rules or [])
            if count:
                success += 1
            else:
                no_data += 1
    finally:
        if own_session:
            session.close()
    return success, no_data, fail
