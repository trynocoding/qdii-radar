"""博时基金官网直销限额采集器(批量列表模式)。

博时无逐只 JSON 接口，但基金列表页 fund/index.html 内嵌 window.fundListJson
全量数组(761 只)，含 limitLargeDesc 限额字段。一次请求批量获取，本地过滤博时
旗下 QDII，作为天天基金代销源的独立校验源。

limitLargeDesc 语义:
  '' / ' '(空格)               -> 开放申购(无单日上限)
  '暂停申购'                    -> 暂停申购
  '单日基金账号限额500,000.00元' -> 限大额, 单日上限 50万元
  多类型(机构/产品/个人)含多个金额 -> 取最小值(最严格限额)
  金额单位: 人民币份额为"元", 美元份额为"美元"(本源仅采人民币份额)
"""
import os
import sys
import re
import json
import time
import logging
from datetime import datetime

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import (  # noqa: E402
    BOSERA_LIST_URL, UA, REQUEST_TIMEOUT, MAX_RETRY, SOURCE_BOSERA,
)
from db import get_conn  # noqa: E402
from collectors.quota import detect_anomaly  # noqa: E402

log = logging.getLogger(__name__)

# 列表页内嵌的 fundListJson 数组
_FUNDLIST_RE = re.compile(r"fundListJson\s*=\s*(\[.*?\]);", re.S)
# 限额金额: "限额500,000.00元" / "限额1,500,000.00美元"
_AMOUNT_RE = re.compile(r"限额\s*([\d,]+(?:\.\d+)?)\s*(元|美元)")


def fetch_bosera_list(session=None):
    """抓取博时基金列表页，返回 fundListJson 数组；失败返回 None"""
    sess = session or requests
    last_err = None
    for i in range(MAX_RETRY + 1):
        try:
            r = sess.get(BOSERA_LIST_URL, headers={"User-Agent": UA},
                         timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
            r.encoding = "utf-8"  # 博时页面 UTF-8, 避免 requests 默认 latin-1 致中文乱码
            m = _FUNDLIST_RE.search(r.text)
            if m:
                return json.loads(m.group(1))
            last_err = "未找到 fundListJson"
        except Exception as e:  # noqa: BLE001
            last_err = e
            if i < MAX_RETRY:
                time.sleep(2)
    log.warning("博时列表页抓取失败: %s", last_err)
    return None


def parse_bosera_desc(desc):
    """解析 limitLargeDesc。

    返回 dict(subscribe_status, daily_limit_yuan, daily_limit_raw, raw_text)。
    语义(与代销源对齐): 0=暂停, N=限大额上限, None=开放/未知。
    """
    raw = desc or ""
    s = raw.strip()

    if "暂停" in s:
        return {"subscribe_status": "暂停申购", "daily_limit_yuan": 0.0,
                "daily_limit_raw": None, "raw_text": raw}

    amounts = _AMOUNT_RE.findall(s)
    if amounts:
        # 多类型限额(机构/产品/个人)取最小值(最严格); 仅取人民币限额
        rmb = [float(n.replace(",", "")) for n, u in amounts if u == "元"]
        if rmb:
            return {"subscribe_status": "限大额", "daily_limit_yuan": min(rmb),
                    "daily_limit_raw": s, "raw_text": raw}
        # 仅美元(人民币份额理论上不应出现)
        return {"subscribe_status": "限大额", "daily_limit_yuan": None,
                "daily_limit_raw": s, "raw_text": raw}

    if not s:
        return {"subscribe_status": "开放申购", "daily_limit_yuan": None,
                "daily_limit_raw": None, "raw_text": raw}

    return {"subscribe_status": "未知", "daily_limit_yuan": None,
            "daily_limit_raw": s, "raw_text": raw}


def get_bosera_codes():
    """博时旗下人民币 QDII 代码(基金简称以"博时"开头)"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT code FROM funds "
            "WHERE is_qdii=1 AND currency='人民币' AND name NOT LIKE '%后端%' "
            "AND name LIKE '博时%' ORDER BY code"
        ).fetchall()
    return [r[0] for r in rows]


def collect_bosera():
    """采集博时官网限额快照(批量)。返回 (success, fail)"""
    codes = get_bosera_codes()
    codeset = set(codes)
    arr = fetch_bosera_list()
    now = datetime.now().isoformat(timespec="seconds")
    if arr is None:
        log.error("博时列表页抓取失败，跳过 %d 只", len(codes))
        return 0, len(codes)
    idx = {x["fundCode"]: x for x in arr if x.get("fundCode") in codeset}

    success = fail = 0
    with get_conn() as conn:
        cur = conn.cursor()
        for code in codes:
            x = idx.get(code)
            if not x:
                parsed = {"subscribe_status": "无数据", "daily_limit_yuan": None,
                          "daily_limit_raw": None, "raw_text": "列表未收录"}
                fail += 1
            else:
                parsed = parse_bosera_desc(x.get("limitLargeDesc", ""))
                success += 1
            anomaly = detect_anomaly(cur, code, SOURCE_BOSERA, parsed["daily_limit_yuan"])
            cur.execute(
                "INSERT INTO quota_snapshots "
                "(fund_code, source, subscribe_status, daily_limit_yuan, "
                " daily_limit_raw, raw_text, collected_at, is_anomaly) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (code, SOURCE_BOSERA, parsed["subscribe_status"],
                 parsed["daily_limit_yuan"], parsed["daily_limit_raw"],
                 parsed["raw_text"], now, anomaly),
            )
    log.info("博时限额采集完成: 共 %d 只, 成功 %d, 失败 %d", len(codes), success, fail)
    return success, fail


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
