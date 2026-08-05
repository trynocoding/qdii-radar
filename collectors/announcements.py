"""中国证监会电子披露平台的 QDII 申购公告元数据采集器。

公告是权威证据层，不直接覆盖渠道实时观测。标题无法完整表达个人/机构、
直销/代销及累计范围时，保留原文链接而不猜测额度。
"""
import logging
import os
import re
import sys
import time
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from collectors.fund_list import get_qdii_codes  # noqa: E402
from collectors.http_utils import http_get, http_post  # noqa: E402
from config import CSRC_EID_BASE_URL, CSRC_EID_INTERVAL, SOURCE_CSRC_EID  # noqa: E402
from db import get_conn  # noqa: E402
from quota_store import now_bjt  # noqa: E402

log = logging.getLogger(__name__)
_INSTANCE_RE = re.compile(r"instanceid=(\d+)")
_RELEVANT_RE = re.compile(
    r"大额.{0,12}申购|限制.{0,12}申购|调整.{0,12}申购|"
    r"暂停.{0,12}申购|恢复.{0,12}申购|开放.{0,12}申购|"
    r"申购.{0,12}(?:上限|限额)|定期定额.{0,12}(?:上限|限额)"
)
_IRRELEVANT_RE = re.compile(r"申购赎回代办|申购赎回清单|申购赎回代理")


def _is_relevant_title(title):
    return bool(title and _RELEVANT_RE.search(title) and not _IRRELEVANT_RE.search(title))


def parse_eid_announcements(html, base_url=CSRC_EID_BASE_URL):
    """提取申购规则公告；页面结构不符合契约时返回 None。"""
    if not html:
        return None
    soup = BeautifulSoup(html, "lxml")
    # 详情页后半段还有“基金管理人公告”，其中会混入同公司其他 ETF 的申赎公告。
    # section5 是当前基金的“临时公告”；结构缺失时宁可报失败，不做官方误关联。
    marker = soup.select_one("a[name='section5']")
    section = marker.find_next_sibling("div", class_="space_div") if marker else None
    if section is None:
        return None
    result = []
    seen = set()
    for a in section.select("a[href*='instance_show_pdf_id.do?instanceid=']"):
        title = a.get_text(" ", strip=True)
        if not _is_relevant_title(title):
            continue
        match = _INSTANCE_RE.search(a.get("href", ""))
        if not match or match.group(1) in seen:
            continue
        seen.add(match.group(1))
        row = a.find_parent("tr")
        cells = row.find_all("td") if row else []
        announcement_date = cells[-1].get_text(strip=True) if len(cells) >= 2 else None
        result.append({
            "source_key": match.group(1),
            "title": title,
            "announcement_date": announcement_date,
            "url": urljoin(f"{base_url.rstrip('/')}/fund/disclose/", a.get("href")),
        })
    return result


def _resolve_fund_id(code, session):
    r = http_post(
        f"{CSRC_EID_BASE_URL}/fund/disclose/validate_fund.do",
        data={"cFundCode": code}, session=session,
    )
    if r is None:
        return None
    try:
        data = r.json()
    except ValueError:
        return None
    return str(data.get("fundId")) if data.get("isSuccess") and data.get("fundId") else None


def _fund_id(code, session):
    with get_conn() as conn:
        row = conn.execute("SELECT eid_fund_id FROM funds WHERE code=?", (code,)).fetchone()
    if row and row[0]:
        return row[0]
    fund_id = _resolve_fund_id(code, session)
    if fund_id:
        with get_conn() as conn:
            conn.execute("UPDATE funds SET eid_fund_id=? WHERE code=?", (fund_id, code))
    return fund_id


def collect_announcements(codes=None, interval=CSRC_EID_INTERVAL, run_id=None):
    """采集官方申购公告元数据。返回 (success, no_data, fail)。"""
    del run_id  # 公告表自身按 source_key 幂等，不写额度快照。
    codes = codes if codes is not None else get_qdii_codes()
    session = requests.Session()
    success = no_data = fail = 0
    try:
        for index, code in enumerate(codes, 1):
            fund_id = _fund_id(code, session)
            if not fund_id:
                no_data += 1
                continue
            url = f"{CSRC_EID_BASE_URL}/fund/disclose/fund_detail.do"
            r = http_get(url, params={"fundId": fund_id}, session=session)
            if r is None:
                fail += 1
                continue
            items = parse_eid_announcements(r.text)
            if items is None:
                fail += 1
                log.warning("官方公告页面结构异常 %s", code)
                continue
            fetched_at = now_bjt()
            with get_conn() as conn:
                # 规则收紧后回查既有元数据，旧版本误收的管理人/ETF 申赎公告降级为不相关。
                existing = conn.execute(
                    "SELECT id,title FROM official_announcements WHERE fund_code=? AND source=?",
                    (code, SOURCE_CSRC_EID),
                ).fetchall()
                for old in existing:
                    conn.execute(
                        "UPDATE official_announcements SET relevant=? WHERE id=?",
                        (int(_is_relevant_title(old["title"])), old["id"]),
                    )
                for item in items:
                    conn.execute(
                        "INSERT INTO official_announcements "
                        "(source_key,fund_code,title,announcement_date,url,source,relevant,fetched_at) "
                        "VALUES (?,?,?,?,?,?,1,?) ON CONFLICT(source_key) DO UPDATE SET "
                        "fund_code=excluded.fund_code,title=excluded.title,"
                        "announcement_date=excluded.announcement_date,url=excluded.url,"
                        "relevant=1,fetched_at=excluded.fetched_at",
                        (item["source_key"], code, item["title"],
                         item["announcement_date"], item["url"], SOURCE_CSRC_EID,
                         fetched_at),
                    )
            success += 1
            if index % 50 == 0:
                log.info("官方公告采集进度 %d/%d", index, len(codes))
            if index < len(codes) and interval:
                time.sleep(interval)
    finally:
        session.close()
    return success, no_data, fail
