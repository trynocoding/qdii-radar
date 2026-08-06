"""博时基金官网公开限额采集器(批量列表模式)。

博时无逐只 JSON 接口，但基金列表页 fund/index.html 内嵌 window.fundListJson
全量数组(761 只)，含 limitLargeDesc 限额字段。一次请求批量获取，本地过滤博时
旗下 QDII。该字段没有销售渠道标记，因此不把它解释为网上直销可申购。

limitLargeDesc 语义:
  '' / ' '(空格)               -> 未披露限额，不推断开放申购
  '暂停申购'                    -> 暂停申购
  '单日基金账号限额500,000.00元' -> 限大额, 单日上限 50万元
  多类型(机构/产品/个人)含多个金额 -> 优先个人；无明确个人标签时取最小值
  金额单位: 人民币份额为"元", 美元份额为"美元"(本源仅采人民币份额)
"""
import os
import sys
import re
import json
import logging

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import (  # noqa: E402
    BOSERA_LIST_URL, SOURCE_BOSERA,
)
from db import get_conn  # noqa: E402
from collectors.http_utils import http_get  # noqa: E402
from quota_store import save_observation  # noqa: E402

log = logging.getLogger(__name__)

# 列表页内嵌的 fundListJson 数组
_FUNDLIST_RE = re.compile(r"fundListJson\s*=\s*(\[.*?\]);", re.S)
# 限额金额: "限额500,000.00元" / "限额1,500,000.00美元"
_AMOUNT_RE = re.compile(r"限额\s*([\d,]+(?:\.\d+)?)\s*(元|美元)")
_PERSON_AMOUNT_RE = re.compile(
    r"个人[^。；;]{0,40}?限额\s*([\d,]+(?:\.\d+)?)\s*(元|美元)"
)


def fetch_bosera_list(session=None):
    """抓取博时基金列表页，返回 fundListJson 数组；失败返回 None"""
    r = http_get(BOSERA_LIST_URL, session=session)
    if r is None:
        return None
    r.encoding = "utf-8"  # 博时页面 UTF-8, 避免 requests 默认 latin-1 致中文乱码
    m = _FUNDLIST_RE.search(r.text)
    if not m:
        log.warning("博时列表页未找到 fundListJson")
        return None
    try:
        return json.loads(m.group(1))
    except ValueError:  # JSONDecodeError
        log.warning("博时 fundListJson 解析失败")
        return None


def parse_bosera_desc(desc):
    """解析 limitLargeDesc。

    返回申购、渠道、限额三个语义维度及原始证据。
    金额语义: 0=暂停, N=限大额上限, None=无数据/未知。
    """
    raw = desc or ""
    s = raw.strip()

    if "暂停" in s:
        return {"subscribe_status": "暂停申购", "daily_limit_yuan": 0.0,
                "daily_limit_raw": None, "raw_text": raw,
                "purchase_status": "suspended", "sale_status": "unknown",
                "limit_state": "not_applicable"}

    amounts = _AMOUNT_RE.findall(s)
    if amounts:
        # 产品面向个人投资者：有明确个人规则时只取个人额度；否则保守取最小值。
        person_amounts = _PERSON_AMOUNT_RE.findall(s)
        selected = person_amounts or amounts
        rmb = [float(n.replace(",", "")) for n, u in selected if u == "元"]
        if rmb:
            return {"subscribe_status": "限大额", "daily_limit_yuan": min(rmb),
                    "daily_limit_raw": s, "raw_text": raw,
                    "purchase_status": "unknown", "sale_status": "unknown",
                    "limit_state": "known_amount"}
        # 仅美元(人民币份额理论上不应出现)
        return {"subscribe_status": "限大额", "daily_limit_yuan": None,
                "daily_limit_raw": s, "raw_text": raw,
                "purchase_status": "unknown", "sale_status": "unknown",
                "limit_state": "unknown"}

    if not s:
        return {"subscribe_status": "无数据", "daily_limit_yuan": None,
                "daily_limit_raw": None, "raw_text": raw,
                "purchase_status": "unknown", "sale_status": "unknown",
                "limit_state": "unknown"}

    return {"subscribe_status": "未知", "daily_limit_yuan": None,
            "daily_limit_raw": s, "raw_text": raw,
            "purchase_status": "unknown", "sale_status": "unknown",
            "limit_state": "unknown"}


def get_bosera_codes():
    """博时旗下人民币 QDII 代码。

    优先用 funds.manager 精确筛选; 未回填时回退 name LIKE '博时%'。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT code FROM funds "
            "WHERE is_qdii=1 AND active=1 AND trade_mode='otc' "
            "AND currency='人民币' AND name NOT LIKE '%后端%' "
            "AND (manager='博时基金' OR (manager IS NULL AND name LIKE '博时%')) "
            "ORDER BY code"
        ).fetchall()
    return [r[0] for r in rows]


def collect_bosera(run_id=None):
    """采集博时官网公开限额(批量)。返回 (success, no_data, fail)。"""
    codes = get_bosera_codes()
    codeset = set(codes)
    arr = fetch_bosera_list()
    if arr is None:
        log.error("博时列表页抓取失败，跳过 %d 只", len(codes))
        return 0, 0, len(codes)
    idx = {x["fundCode"]: x for x in arr if x.get("fundCode") in codeset}

    success = no_data = fail = 0
    for code in codes:
        x = idx.get(code)
        if not x:
            no_data += 1
            continue
        parsed = parse_bosera_desc(x.get("limitLargeDesc", ""))
        outcome = save_observation(code, SOURCE_BOSERA, parsed, run_id=run_id)
        if outcome == "no_data":
            no_data += 1
        else:
            success += 1
    log.info("博时限额采集完成: 共 %d 只, 成功 %d, 无数据 %d, 失败 %d",
             len(codes), success, no_data, fail)
    return success, no_data, fail


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    arr = fetch_bosera_list()
    if arr:
        codes = get_bosera_codes()
        codeset = set(codes)
        print(f"博时旗下人民币 QDII 共 {len(codes)} 只")
        for x in arr:
            if x.get("fundCode") in codeset:
                p = parse_bosera_desc(x.get("limitLargeDesc", ""))
                print(f"  {x['fundCode']}  {p['subscribe_status']}/{p['daily_limit_yuan']}  <- {x.get('limitLargeDesc','')!r}")
