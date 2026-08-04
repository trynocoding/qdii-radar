"""广发基金官网直销限额采集器。

调用广发官网 fund-person-limit 接口获取单日申购上限，作为天天基金代销源
(SOURCE_EASTMONEY) 的独立校验源。官网与代销执行同一限购公告，数值通常一致；
本源的价值在于交叉校验 + 补全代销页解析失败的限额数值。

接口返回示例:
  限大额:     {"MAX_ALLOT_BALA":"5",...}          -> 5 元
              {"MAX_ALLOT_BALA":"1,000",...}      -> 1000 元(千分位)
              {"MAX_ALLOT_BALA":"60万",...}        -> 60 万元
  开放申购:   {"MAX_ALLOT_BALA":null,...}         -> 无单日上限
  查无:       {"ERROR":"查无信息"}                -> 无数据(新发/定开/LOF)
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
    GF_LIMIT_URL, UA, REQUEST_TIMEOUT, MAX_RETRY, GF_FETCH_INTERVAL,
    UNIT_MULTIPLIER, SOURCE_GUANGFA,
)
from db import get_conn  # noqa: E402
from collectors.quota import detect_anomaly  # noqa: E402

log = logging.getLogger(__name__)

# 广发限额数值: 可能含千分位逗号和"万/亿"单位，如 "1,000" "60万" "500万"
_GF_LIMIT_RE = re.compile(r"([\d,]+(?:\.\d+)?)\s*(亿元|万元|万|元|亿)?")


def fetch_gf_limit(code, session=None):
    """调用广发官网限额接口，返回 dict；HTTP/解析失败返回 None"""
    url = GF_LIMIT_URL.format(code=code)
    sess = session or requests
    last_err = None
    for i in range(MAX_RETRY + 1):
        try:
            r = sess.get(
                url,
                headers={"User-Agent": UA, "Referer": "https://www.gffunds.com.cn/"},
                timeout=REQUEST_TIMEOUT,
            )
            r.raise_for_status()
            return r.json()
        except Exception as e:  # noqa: BLE001
            last_err = e
            if i < MAX_RETRY:
                time.sleep(2)
    log.warning("广发接口抓取失败 %s: %s", code, last_err)
    return None


def parse_gf_limit(data):
    """解析广发接口返回。

    返回 dict(subscribe_status, daily_limit_yuan, daily_limit_raw, raw_text)；
    data 为 None 时返回 None。

    语义(与代销源对齐):
      daily_limit_yuan = 0   -> 暂停申购
      daily_limit_yuan = N   -> 限大额, 单日上限 N 元
      daily_limit_yuan = None-> 开放申购(无限额) 或 无数据/未知
    """
    if not data:
        return None
    raw_text = json.dumps(data, ensure_ascii=False)

    if "ERROR" in data:
        return {
            "subscribe_status": "无数据",
            "daily_limit_yuan": None,
            "daily_limit_raw": None,
            "raw_text": raw_text,
        }

    maxb = data.get("MAX_ALLOT_BALA")
    if maxb is None:
        # null = 无单日上限 = 开放申购(SPEC 字段经对照不区分状态，忽略)
        return {
            "subscribe_status": "开放申购",
            "daily_limit_yuan": None,
            "daily_limit_raw": None,
            "raw_text": raw_text,
        }

    s = str(maxb).strip()
    m = _GF_LIMIT_RE.search(s)
    if not m:
        return {
            "subscribe_status": "未知",
            "daily_limit_yuan": None,
            "daily_limit_raw": s,
            "raw_text": raw_text,
        }
    num = float(m.group(1).replace(",", ""))
    unit = m.group(2) or "元"
    limit_yuan = num * UNIT_MULTIPLIER.get(unit, 1)
    status = "暂停申购" if limit_yuan == 0 else "限大额"
    return {
        "subscribe_status": status,
        "daily_limit_yuan": limit_yuan,
        "daily_limit_raw": f"{m.group(1)}{unit}",
        "raw_text": raw_text,
    }


def get_gf_codes():
    """广发旗下人民币 QDII 代码(基金简称以"广发"开头)。

    fundcode_search.js 不含管理人字段，故用 name LIKE '广发%' 筛选广发旗下；
    广发基金公司的 QDII 均以"广发"命名。接口对非广发基金返回"查无信息"可自动过滤。
    """
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT code FROM funds "
            "WHERE is_qdii=1 AND currency='人民币' AND name NOT LIKE '%后端%' "
            "AND name LIKE '广发%' ORDER BY code"
        ).fetchall()
    return [r[0] for r in rows]


def collect_gf(codes=None, interval=GF_FETCH_INTERVAL):
    """采集广发官网限额快照。返回 (success, fail)"""
    codes = codes if codes is not None else get_gf_codes()
    now = datetime.now().isoformat(timespec="seconds")
    session = requests.Session()
    total = len(codes)
    success = fail = 0
    for i, code in enumerate(codes, 1):
        data = fetch_gf_limit(code, session)
        parsed = parse_gf_limit(data) if data is not None else None
        if parsed is None:
            fail += 1
            log.warning("广发限额解析失败 %s", code)
        else:
            with get_conn() as conn:
                cur = conn.cursor()
                anomaly = detect_anomaly(cur, code, SOURCE_GUANGFA, parsed["daily_limit_yuan"])
                cur.execute(
                    "INSERT INTO quota_snapshots "
                    "(fund_code, source, subscribe_status, daily_limit_yuan, "
                    " daily_limit_raw, raw_text, collected_at, is_anomaly) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (code, SOURCE_GUANGFA, parsed["subscribe_status"],
                     parsed["daily_limit_yuan"], parsed["daily_limit_raw"],
                     parsed["raw_text"], now, anomaly),
                )
            success += 1
        if i % 20 == 0:
            log.info("广发限额采集进度 %d/%d (成功%d 失败%d)", i, total, success, fail)
        if i < total and interval:
            time.sleep(interval)
    log.info("广发限额采集完成: 共 %d 只, 成功 %d, 失败 %d", total, success, fail)
    return success, fail


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # 自测: 采集广发旗下 QDII 并打印解析结果
    codes = get_gf_codes()
    print(f"广发旗下人民币 QDII 共 {len(codes)} 只")
    session = requests.Session()
    for c in codes:
        p = parse_gf_limit(fetch_gf_limit(c, session))
        print(f"  {c}  -> {p}")
        time.sleep(0.5)
