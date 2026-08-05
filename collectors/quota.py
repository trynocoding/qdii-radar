"""天天基金采集器：组合产品页渠道可售状态与 F10 申购规则。"""
import os
import re
import sys
import time
import logging

import requests
from bs4 import BeautifulSoup

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import (  # noqa: E402
    FUND_PAGE_URL, JBGK_URL, QUOTA_FETCH_INTERVAL, SOURCE_EASTMONEY,
    UNIT_MULTIPLIER,
)
from db import get_conn  # noqa: E402
from collectors.http_utils import http_get  # noqa: E402
from quota_store import save_observation  # noqa: E402

log = logging.getLogger(__name__)

# 限额数值 + 单位，如 "5元" "100万元" "1亿元"
_LIMIT_RE = re.compile(
    r"单日(?:累计)?(?:申购|购买)?上限[^0-9-]*"
    r"(\d+(?:\.\d+)?)\s*(亿元|万元|万|元|亿)?"
)


def fetch_html(code, session=None):
    """抓取单只基金 jbgk 页 HTML，失败返回 None"""
    url = JBGK_URL.format(code=code)
    r = http_get(url, session=session)
    if r is None:
        return None
    r.encoding = r.apparent_encoding or "utf-8"
    return r.text


def fetch_fund_page(code, session=None):
    """抓取天天基金产品页；该页的 fundIsSale 表示该渠道是否销售。"""
    r = http_get(FUND_PAGE_URL.format(code=code), session=session)
    if r is None:
        return None
    r.encoding = r.apparent_encoding or "utf-8"
    return r.text


def parse_sale_status(html):
    """解析天天基金渠道可售标记，返回 ``True``/``False``/``None``。"""
    if not html:
        return None
    match = re.search(
        r"\bfundIsSale\s*=\s*['\"]?(true|false)['\"]?\s*;?",
        html,
        re.I,
    )
    if not match:
        return None
    return match.group(1).lower() == "true"


def apply_sale_status(parsed, is_sale):
    """把基金层申购规则与天天基金渠道可售状态合并。

    F10 的“限大额/暂停申购”是规则字段，不足以证明天天基金正在销售；
    渠道标记缺失时返回 None，避免把规则误显示成代销可售状态。
    """
    if is_sale is None:
        return None
    if not is_sale:
        rule_text = (parsed or {}).get("raw_text") or "未获取"
        return {
            "subscribe_status": "暂不销售",
            "daily_limit_yuan": None,
            "daily_limit_raw": None,
            "raw_text": f"天天基金产品页 fundIsSale=false；基金申购规则：{rule_text}",
        }
    if parsed is None:
        return None
    result = dict(parsed)
    rule_text = parsed.get("raw_text") or "-"
    result["raw_text"] = f"天天基金产品页 fundIsSale=true；基金申购规则：{rule_text}"
    return result


def parse_trade_status(html):
    """从 jbgk 页解析交易状态。

    返回 dict(subscribe_status, daily_limit_yuan, daily_limit_raw, raw_text)，
    解析失败返回 None。

    语义:
      daily_limit_yuan = 0   -> 暂停申购
      daily_limit_yuan = N   -> 限大额, 单日上限 N 元
      daily_limit_yuan = None-> 开放申购(无限额) 或 未知
    """
    if not html:
        return None
    soup = BeautifulSoup(html, "lxml")

    text = None
    # 优先: 含"交易状态"的 label
    for lab in soup.find_all("label"):
        t = lab.get_text(" ", strip=True)
        if "交易状态" in t:
            text = t
            break
    # 兜底1: 含"交易状态"的其它短文本标签
    if not text:
        for tag in soup.find_all(["td", "dd", "span", "div", "p"]):
            t = tag.get_text(" ", strip=True)
            if "交易状态" in t and len(t) < 200:
                text = t
                break
    # 兜底2: 整页正则
    if not text:
        m = re.search(r"交易状态[：:]\s*([^\n<]{2,80})", html)
        if m:
            text = "交易状态：" + m.group(1).strip()
    if not text:
        # 有效基金页但无交易状态字段(如后端收费份额、已清盘基金)
        if "基金基本概况" in html:
            return {
                "subscribe_status": "无数据",
                "daily_limit_yuan": None,
                "daily_limit_raw": None,
                "raw_text": "(该份额页面无交易状态字段)",
            }
        return None

    if "暂停申购" in text:
        status, limit_yuan, limit_raw = "暂停申购", 0.0, None
    elif "限大额" in text or "单日累计" in text or "上限" in text:
        status = "限大额"
        m = _LIMIT_RE.search(text)
        if m:
            num = float(m.group(1))
            unit = m.group(2) or "元"
            limit_yuan = num * UNIT_MULTIPLIER.get(unit, 1)
            limit_raw = f"{m.group(1)}{unit}"
        else:
            limit_yuan, limit_raw = None, None
    elif "开放申购" in text:
        status, limit_yuan, limit_raw = "开放申购", None, None
    else:
        status, limit_yuan, limit_raw = "未知", None, None

    return {
        "subscribe_status": status,
        "daily_limit_yuan": limit_yuan,
        "daily_limit_raw": limit_raw,
        "raw_text": text,
    }


def parse_manager(html):
    """从 jbgk 页解析基金管理人(基金公司简称)。

    注意区分"基金管理人"(公司)与"基金经理人"(个人基金经理)。
    失败返回 None。
    """
    if not html:
        return None
    soup = BeautifulSoup(html, "lxml")
    for th in soup.find_all("th"):
        if th.get_text(strip=True) == "基金管理人":
            td = th.find_next_sibling("td")
            if td:
                return td.get_text(strip=True)
    return None


def collect_quota(codes, source=SOURCE_EASTMONEY, interval=QUOTA_FETCH_INTERVAL,
                  run_id=None):
    """采集个人场外申购额度。返回 (success, no_data, fail)。"""
    session = requests.Session()
    total = len(codes)
    success = no_data = fail = 0
    for i, code in enumerate(codes, 1):
        html = fetch_html(code, session)
        sale_html = fetch_fund_page(code, session)
        rule = parse_trade_status(html) if html else None
        parsed = apply_sale_status(rule, parse_sale_status(sale_html))
        if parsed is None:
            fail += 1
            log.warning("规则或渠道可售状态解析失败 %s", code)
        else:
            manager = parse_manager(html)
            outcome = save_observation(code, source, parsed, run_id=run_id)
            if outcome == "no_data":
                no_data += 1
            else:
                success += 1
            if manager:
                with get_conn() as conn:
                    conn.execute("UPDATE funds SET manager=? WHERE code=?", (manager, code))
        if i % 50 == 0:
            log.info("限额采集进度 %d/%d (成功%d 无数据%d 失败%d)",
                     i, total, success, no_data, fail)
        if i < total and interval:
            time.sleep(interval)
    session.close()
    return success, no_data, fail


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # 自测: 解析几只不同状态的 QDII
    test_codes = ["270042", "000041", "000834"]  # 广发纳指100 / 华夏全球 / 试探
    for c in test_codes:
        h = fetch_html(c)
        p = parse_trade_status(h)
        print(c, "->", p)
