"""广发基金官网直销限额采集器。

调用广发官网 fund-person-limit 接口获取个人单日申购上限，记录网上直销渠道事实。
它与天天基金代销渠道并列保存；出现差异时不互相覆盖。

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

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import (  # noqa: E402
    GF_LIMIT_URL, GF_FETCH_INTERVAL, UNIT_MULTIPLIER, SOURCE_GUANGFA,
)
from db import get_conn  # noqa: E402
from collectors.http_utils import http_get  # noqa: E402
from quota_store import save_observation  # noqa: E402

log = logging.getLogger(__name__)

# 广发限额数值: 可能含千分位逗号和"万/亿"单位，如 "1,000" "60万" "500万"
_GF_LIMIT_RE = re.compile(r"([\d,]+(?:\.\d+)?)\s*(亿元|万元|万|元|亿)?")


def fetch_gf_limit(code, session=None):
    """调用广发官网限额接口，返回 dict；HTTP/解析失败返回 None"""
    url = GF_LIMIT_URL.format(code=code)
    r = http_get(url, headers={"Referer": "https://www.gffunds.com.cn/"}, session=session)
    if r is None:
        return None
    try:
        return r.json()
    except ValueError:  # JSONDecodeError
        log.warning("广发响应非 JSON %s", code)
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
    """广发旗下人民币 QDII 代码。

    优先用 funds.manager(基金管理人, 来自 jbgk 页)精确筛选;
    manager 未回填时回退 name LIKE '广发%'(fundcode_search.js 不含管理人)。
    """
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT code FROM funds "
            "WHERE is_qdii=1 AND active=1 AND trade_mode='otc' "
            "AND currency='人民币' AND name NOT LIKE '%后端%' "
            "AND (manager='广发基金' OR (manager IS NULL AND name LIKE '广发%')) "
            "ORDER BY code"
        ).fetchall()
    return [r[0] for r in rows]


def collect_gf(codes=None, interval=GF_FETCH_INTERVAL, run_id=None):
    """采集广发官网个人直销限额。返回 (success, no_data, fail)。"""
    codes = codes if codes is not None else get_gf_codes()
    session = requests.Session()
    total = len(codes)
    success = no_data = fail = 0
    for i, code in enumerate(codes, 1):
        data = fetch_gf_limit(code, session)
        parsed = parse_gf_limit(data) if data is not None else None
        if parsed is None:
            fail += 1
            log.warning("广发限额解析失败 %s", code)
        else:
            outcome = save_observation(code, SOURCE_GUANGFA, parsed, run_id=run_id)
            if outcome == "no_data":
                no_data += 1
            else:
                success += 1
        if i % 20 == 0:
            log.info("广发限额采集进度 %d/%d (成功%d 无数据%d 失败%d)",
                     i, total, success, no_data, fail)
        if i < total and interval:
            time.sleep(interval)
    session.close()
    log.info("广发限额采集完成: 共 %d 只, 成功 %d, 无数据 %d, 失败 %d",
             total, success, no_data, fail)
    return success, no_data, fail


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
    session.close()
