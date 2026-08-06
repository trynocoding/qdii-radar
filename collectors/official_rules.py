"""从官方公告 PDF 提取份额级申购限额规则。

公告元数据只证明“存在一份公告”；本模块只有在正文同时给出目标份额代码、
人民币金额、生效日期和适用口径时才生成结构化规则。当前先支持建信纳斯达克
100 的标准公告版式，后续基金公司解析器可复用同一入库契约。
"""
import io
import logging
import re

import requests
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from collectors.http_utils import http_get
from config import SOURCE_JIANXIN
from db import get_conn
from quota_store import now_bjt

log = logging.getLogger(__name__)

PARSER_VERSION = 1
_SUPPORTED_TITLE_RE = re.compile(
    r"建信纳斯达克\s*100.*(?:暂停大额申购|恢复申购.*暂停大额申购)"
)
_EFFECTIVE_RE = re.compile(
    r"自\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*起"
)
_RMB_RULE_RE = re.compile(
    r"人民币份额\s*[（(]\s*基金代码[:：]\s*(?P<codes>.*?)"
    r"投资者\s*单日单个基金账户\s*单笔\s*或\s*多笔累计\s*高于\s*"
    r"(?P<amount>[\d,]+(?:\.\d+)?)\s*(?P<unit>万元|元)",
    re.S,
)
_CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")


def supports_structured_rules(title):
    """是否存在已验证的正文解析器；不能仅凭相关标题进入推断。"""
    return bool(title and _SUPPORTED_TITLE_RE.search(title.replace(" ", "")))


def extract_pdf_text(content):
    """提取 PDF 全文；损坏或非 PDF 内容由调用方按失败处理。"""
    if not content or len(content) > 8 * 1024 * 1024 or not content.startswith(b"%PDF"):
        raise ValueError("官方公告响应不是可接受的 PDF")
    reader = PdfReader(io.BytesIO(content), strict=False)
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def _iso_date(match):
    return f"{int(match.group(1)):04d}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"


def parse_supported_rules(title, text, evidence_url, announced_at=None):
    """解析已验证版式，返回份额级规则；不支持的标题返回 ``None``。"""
    if not supports_structured_rules(title):
        return None
    compact = re.sub(r"[ \t\r\n]+", "", text or "")
    effective_match = _EFFECTIVE_RE.search(compact)
    clause_match = _RMB_RULE_RE.search(compact)
    if not effective_match or not clause_match:
        return []

    codes = list(dict.fromkeys(_CODE_RE.findall(clause_match.group("codes"))))
    if not codes:
        return []
    amount = float(clause_match.group("amount").replace(",", ""))
    unit = clause_match.group("unit")
    amount_yuan = amount * (10_000 if unit == "万元" else 1)
    channel_scope = "direct_online" if "直销渠道" in compact else "unspecified"
    scope_note = (
        "建信基金直销渠道"
        if channel_scope == "direct_online"
        else "基金公司公告未限定销售渠道"
    )
    effective_at = _iso_date(effective_match)
    raw_amount = f"{clause_match.group('amount')}{unit}"
    rule_text = clause_match.group(0)[:1000]
    return [
        {
            "fund_code": code,
            "manager": "建信基金",
            "source": SOURCE_JIANXIN,
            "channel_scope": channel_scope,
            "scope_note": scope_note,
            "investor_type": "all",
            "operation": "subscription",
            "limit_period": "daily",
            "aggregation": "single_account_cumulative",
            "purchase_status": "purchasable",
            "limit_state": "known_amount",
            "daily_limit_yuan": amount_yuan,
            "daily_limit_raw": raw_amount,
            "effective_at": effective_at,
            "announced_at": announced_at,
            "evidence_title": title,
            "evidence_url": evidence_url,
            "rule_text": rule_text,
            "quality": "confirmed",
            "parser_version": PARSER_VERSION,
        }
        for code in codes
    ]


def _candidate_rows(force=False):
    where = "WHERE relevant=1"
    if not force:
        where += (
            " AND (parser_version IS NULL OR parser_version!=? "
            "OR parse_status='fail')"
        )
    params = () if force else (PARSER_VERSION,)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id,title,announcement_date,url,fetched_at "
            f"FROM official_announcements {where} "
            "ORDER BY announcement_date,id",
            params,
        ).fetchall()
    return [dict(row) for row in rows if supports_structured_rules(row["title"])]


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
