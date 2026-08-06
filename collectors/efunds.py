"""易方达基金官网直销限额采集器(两步式日期驱动)。

易方达接口分渠道返回限额(非直销机构=代销, 网上直销/直销中心=官网直销),
取"网上直销"渠道(个人在官网/APP 直销)的限额作为官网直销额度。部分基金
"分开控"时官网与代销额度可能不同。

两步调用:
  1. GET /tradestatus/{code}/dates        -> 取最新交易日(data 数组末位)
  2. GET /tradestatus/{code}?date={date}  -> 该日交易状态(含分渠道限额)

返回 JSON 结构:
  data.individual / data.organization: 各 3 个渠道(非直销机构/网上直销/直销中心)
  每渠道: subscription(bool) + limit("500万元"/""/...) + quotaType("合并控"/"分开控")

三态:
  subscription=False                         -> 暂停申购
  subscription=True 且 limit 非空(如"500万元") -> 限大额, 单日上限 N 元
  subscription=True 且 limit=""               -> 开放申购(无限额)
"""
import os
import sys
import re
import json
import time
import logging

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import (  # noqa: E402
    EFUNDS_DATES_URL, EFUNDS_STATUS_URL, UNIT_MULTIPLIER, SOURCE_EFUNDS,
)
from db import get_conn  # noqa: E402
from collectors.http_utils import http_get  # noqa: E402
from quota_store import save_observation  # noqa: E402

log = logging.getLogger(__name__)

# 限额数值 + 单位, 如 "500万元" "5万元" "1万元" "2000万元"
_LIMIT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(亿元|万元|万|元|亿)?")
# 官网直销渠道名(个人在官网/APP 申购)
_DIRECT_CHANNEL = "网上直销"


def fetch_efunds_status(code, session=None):
    """两步调用易方达接口, 返回状态 JSON dict; 失败或无数据返回 None"""
    # 步骤1: 取最新交易日
    r1 = http_get(EFUNDS_DATES_URL.format(code=code), session=session)
    if r1 is None:
        return None
    try:
        dates = (r1.json() or {}).get("data") or []
    except ValueError:  # JSONDecodeError
        log.warning("易方达 dates 响应非 JSON %s", code)
        return None
    if not dates:
        return None  # 非易方达代码或无交易数据
    date = dates[-1]
    # 步骤2: 取该日交易状态
    r2 = http_get(EFUNDS_STATUS_URL.format(code=code), params={"date": date},
                  session=session)
    if r2 is None:
        return None
    try:
        return r2.json()
    except ValueError:  # JSONDecodeError
        log.warning("易方达 status 响应非 JSON %s", code)
        return None


def parse_efunds(data):
    """解析易方达状态 JSON, 取网上直销渠道。

    返回申购、渠道、限额三个语义维度及原始证据；
    data 为 None 或无渠道时返回"无数据"。
    """
    if not data or not isinstance(data, dict):
        return {"subscribe_status": "无数据", "daily_limit_yuan": None,
                "daily_limit_raw": None, "raw_text": "",
                "purchase_status": "unknown", "sale_status": "unknown",
                "limit_state": "unknown"}
    if data.get("status") != 1:
        return {"subscribe_status": "无数据", "daily_limit_yuan": None,
                "daily_limit_raw": None, "raw_text": json.dumps(data, ensure_ascii=False),
                "purchase_status": "unknown", "sale_status": "unknown",
                "limit_state": "unknown"}

    d = data.get("data") or {}
    individual = d.get("individual") or []
    if not individual:
        return {"subscribe_status": "无数据", "daily_limit_yuan": None,
                "daily_limit_raw": None, "raw_text": json.dumps(data, ensure_ascii=False),
                "purchase_status": "unknown", "sale_status": "unknown",
                "limit_state": "unknown"}

    # 只接受网上直销；缺失时不能把“非直销机构”误标成官网直销。
    ch = next((x for x in individual if x.get("agencyName") == _DIRECT_CHANNEL), None)
    if ch is None:
        return {"subscribe_status": "无数据", "daily_limit_yuan": None,
                "daily_limit_raw": None, "raw_text": json.dumps(data, ensure_ascii=False),
                "purchase_status": "unknown", "sale_status": "unknown",
                "limit_state": "unknown"}
    raw_text = json.dumps(ch, ensure_ascii=False)

    sub = ch.get("subscription")
    limit_str = (ch.get("limit") or "").strip()

    if not sub:  # 暂停申购
        return {"subscribe_status": "暂停申购", "daily_limit_yuan": 0.0,
                "daily_limit_raw": None, "raw_text": raw_text,
                "purchase_status": "suspended", "sale_status": "on_sale",
                "limit_state": "not_applicable"}

    if limit_str:
        m = _LIMIT_RE.search(limit_str)
        if m:
            num = float(m.group(1))
            unit = m.group(2) or "元"
            limit_yuan = num * UNIT_MULTIPLIER.get(unit, 1)
            return {"subscribe_status": "限大额", "daily_limit_yuan": limit_yuan,
                    "daily_limit_raw": limit_str, "raw_text": raw_text,
                    "purchase_status": "purchasable", "sale_status": "on_sale",
                    "limit_state": "known_amount"}
        return {"subscribe_status": "限大额", "daily_limit_yuan": None,
                "daily_limit_raw": limit_str, "raw_text": raw_text,
                "purchase_status": "purchasable", "sale_status": "on_sale",
                "limit_state": "unknown"}

    # subscription=True 且无限额 -> 开放申购
    return {"subscribe_status": "开放申购", "daily_limit_yuan": None,
            "daily_limit_raw": None, "raw_text": raw_text,
            "purchase_status": "purchasable", "sale_status": "on_sale",
            "limit_state": "not_stated"}


def get_efunds_codes():
    """易方达旗下人民币 QDII 代码。

    优先用 funds.manager 精确筛选; 未回填时回退 name LIKE '易方达%'。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT code FROM funds "
            "WHERE is_qdii=1 AND active=1 AND trade_mode='otc' "
            "AND currency='人民币' AND name NOT LIKE '%后端%' "
            "AND (manager='易方达基金' OR (manager IS NULL AND name LIKE '易方达%')) "
            "ORDER BY code"
        ).fetchall()
    return [r[0] for r in rows]


def collect_efunds(codes=None, interval=1, run_id=None):
    """采集易方达官网个人网上直销限额。返回 (success, no_data, fail)。"""
    codes = codes if codes is not None else get_efunds_codes()
    session = requests.Session()
    total = len(codes)
    success = no_data = fail = 0
    for i, code in enumerate(codes, 1):
        data = fetch_efunds_status(code, session)
        parsed = parse_efunds(data) if data is not None else None
        if parsed is None:
            fail += 1
            log.warning("易方达限额解析失败 %s", code)
        else:
            outcome = save_observation(code, SOURCE_EFUNDS, parsed, run_id=run_id)
            if outcome == "no_data":
                no_data += 1
            else:
                success += 1
        if i % 10 == 0:
            log.info("易方达限额采集进度 %d/%d (成功%d 无数据%d 失败%d)",
                     i, total, success, no_data, fail)
        if i < total and interval:
            time.sleep(interval)
    session.close()
    log.info("易方达限额采集完成: 共 %d 只, 成功 %d, 无数据 %d, 失败 %d",
             total, success, no_data, fail)
    return success, no_data, fail


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    codes = get_efunds_codes()
    print(f"易方达旗下人民币 QDII 共 {len(codes)} 只")
    session = requests.Session()
    for c in codes[:6]:
        p = parse_efunds(fetch_efunds_status(c, session))
        print(f"  {c}  -> {p['subscribe_status']}/{p['daily_limit_yuan']} ({p['daily_limit_raw']})")
        time.sleep(0.5)
    session.close()
