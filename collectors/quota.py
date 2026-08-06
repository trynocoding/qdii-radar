"""天天基金采集器：组合产品页渠道可售状态与 F10 申购规则。"""
import logging
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass

import requests
from bs4 import BeautifulSoup

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import (  # noqa: E402
    FUND_PAGE_URL, JBGK_URL, QDII_CONCURRENCY, QDII_DB_BATCH_SIZE,
    QDII_RATE_LIMIT, QUOTA_FETCH_INTERVAL, SOURCE_EASTMONEY, UNIT_MULTIPLIER,
)
from collectors.http_utils import RequestRateLimiter, http_get  # noqa: E402
from quota_store import now_bjt, save_observations_batch  # noqa: E402

log = logging.getLogger(__name__)

# 限额数值 + 单位，如 "5元" "100万元" "1亿元"
_LIMIT_RE = re.compile(
    r"单日(?:累计)?(?:申购|购买)?上限[^0-9-]*"
    r"(\d+(?:\.\d+)?)\s*(亿元|万元|万|元|亿)?"
)


def fetch_html(code, session=None, rate_limiter=None):
    """抓取单只基金 jbgk 页 HTML，失败返回 None"""
    url = JBGK_URL.format(code=code)
    r = http_get(url, session=session, rate_limiter=rate_limiter)
    if r is None:
        return None
    r.encoding = r.apparent_encoding or "utf-8"
    return r.text


def fetch_fund_page(code, session=None, rate_limiter=None):
    """抓取天天基金产品页；该页的 fundIsSale 表示该渠道是否销售。"""
    r = http_get(
        FUND_PAGE_URL.format(code=code), session=session,
        rate_limiter=rate_limiter,
    )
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
        rule_status = (parsed or {}).get("subscribe_status")
        purchase_status = (
            "purchasable" if rule_status in {"开放申购", "限大额"}
            else "suspended" if rule_status == "暂停申购" else "unknown"
        )
        limit_state = "not_applicable"
        return {
            "subscribe_status": "暂不销售",
            "daily_limit_yuan": None,
            "daily_limit_raw": None,
            "raw_text": f"天天基金产品页 fundIsSale=false；基金申购规则：{rule_text}",
            "purchase_status": purchase_status,
            "sale_status": "not_sold",
            "limit_state": limit_state,
        }
    if parsed is None:
        return None
    result = dict(parsed)
    rule_text = parsed.get("raw_text") or "-"
    result["raw_text"] = f"天天基金产品页 fundIsSale=true；基金申购规则：{rule_text}"
    result["sale_status"] = "on_sale"
    return result


def parse_trade_status(html):
    """从 jbgk 页解析交易状态。

    返回申购、渠道、限额三个语义维度及原始证据，解析失败返回 None。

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
                "purchase_status": "unknown",
                "sale_status": "unknown",
                "limit_state": "unknown",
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

    purchase_status = (
        "purchasable" if status in {"开放申购", "限大额"}
        else "suspended" if status == "暂停申购"
        else "unknown"
    )
    limit_state = (
        "known_amount" if limit_yuan is not None and limit_yuan > 0
        else "not_applicable" if purchase_status == "suspended"
        else "not_stated" if status == "开放申购"
        else "unknown"
    )
    return {
        "subscribe_status": status,
        "daily_limit_yuan": limit_yuan,
        "daily_limit_raw": limit_raw,
        "raw_text": text,
        "purchase_status": purchase_status,
        "sale_status": "unknown",
        "limit_state": limit_state,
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


@dataclass(frozen=True)
class FetchResult:
    """worker 返回的小型结构化结果，不跨线程传递页面内容。"""

    code: str
    parsed: dict | None
    manager: str | None
    observed_at: str
    error: str | None = None


class _ThreadSessions:
    """为每个 worker 延迟创建独立 Session，并统一关闭。"""

    def __init__(self, session_factory=None):
        self._local = threading.local()
        self._session_factory = session_factory or requests.Session
        self._lock = threading.Lock()
        self._sessions = []

    def get(self):
        session = getattr(self._local, "session", None)
        if session is None:
            session = self._session_factory()
            self._local.session = session
            with self._lock:
                self._sessions.append(session)
        return session

    def close_all(self):
        with self._lock:
            sessions = list(self._sessions)
            self._sessions.clear()
        for session in sessions:
            session.close()


def _fetch_one(code, sessions, rate_limiter):
    """抓取并解析单只基金；数据库写入由调用线程统一完成。"""
    session = sessions.get()
    html = fetch_html(code, session, rate_limiter)
    sale_html = fetch_fund_page(code, session, rate_limiter)
    rule = parse_trade_status(html) if html else None
    parsed = apply_sale_status(rule, parse_sale_status(sale_html))
    if parsed is None:
        return FetchResult(
            code, None, None, now_bjt(),
            error="规则或渠道可售状态解析失败",
        )
    manager = parse_manager(html)
    return FetchResult(code, parsed, manager, now_bjt())


def _count_outcomes(outcomes):
    no_data = sum(outcome == "no_data" for outcome in outcomes)
    return len(outcomes) - no_data, no_data


def _collect_quota_serial(codes, source, interval, run_id):
    """串行回退路径，保留逐只抓取顺序和基金间隔。"""
    session = requests.Session()
    success = no_data = fail = 0
    try:
        for i, code in enumerate(codes, 1):
            try:
                html = fetch_html(code, session)
                sale_html = fetch_fund_page(code, session)
                rule = parse_trade_status(html) if html else None
                parsed = apply_sale_status(rule, parse_sale_status(sale_html))
                manager = parse_manager(html) if parsed is not None else None
            except Exception:  # noqa: BLE001
                fail += 1
                log.exception("单只基金抓取或解析异常 %s", code)
            else:
                if parsed is None:
                    fail += 1
                    log.warning("规则或渠道可售状态解析失败 %s", code)
                else:
                    result = FetchResult(
                        code, parsed, manager, now_bjt(),
                    )
                    outcomes = save_observations_batch(
                        [result], source, run_id=run_id,
                    )
                    saved, incomplete = _count_outcomes(outcomes)
                    success += saved
                    no_data += incomplete
            if i % 50 == 0:
                log.info(
                    "限额采集进度 %d/%d (成功%d 无数据%d 失败%d)",
                    i, len(codes), success, no_data, fail,
                )
            if i < len(codes) and interval:
                time.sleep(interval)
    finally:
        session.close()
    return success, no_data, fail


def collect_quota(codes, source=SOURCE_EASTMONEY, interval=QUOTA_FETCH_INTERVAL,
                  run_id=None, *, concurrency=None, rate_limit=None,
                  batch_size=None):
    """采集个人场外申购额度。返回 (success, no_data, fail)。"""
    concurrency = QDII_CONCURRENCY if concurrency is None else concurrency
    rate_limit = QDII_RATE_LIMIT if rate_limit is None else rate_limit
    batch_size = QDII_DB_BATCH_SIZE if batch_size is None else batch_size
    if batch_size < 1:
        raise ValueError("batch_size 必须大于 0")

    total = len(codes)
    started = time.perf_counter()
    if concurrency <= 1:
        result = _collect_quota_serial(codes, source, interval, run_id)
        log.info(
            "限额串行采集汇总: 总数%d 成功%d 无数据%d 失败%d 耗时%.1fs",
            total, *result, time.perf_counter() - started,
        )
        return result
    if rate_limit <= 0:
        raise ValueError("rate_limit 必须大于 0")

    log.info(
        "限额并发采集配置: 总数%d worker=%d rate=%.2f req/s batch=%d",
        total, concurrency, rate_limit, batch_size,
    )
    limiter = RequestRateLimiter(rate_limit)
    sessions = _ThreadSessions()
    executor = ThreadPoolExecutor(
        max_workers=concurrency, thread_name_prefix="quota-fetch",
    )
    success = no_data = fail = 0
    completed = 0
    pending_writes = []
    try:
        futures = {
            executor.submit(_fetch_one, code, sessions, limiter): code
            for code in codes
        }
        for future in as_completed(futures):
            code = futures[future]
            completed += 1
            try:
                result = future.result()
            except Exception:  # noqa: BLE001
                fail += 1
                log.exception("单只基金抓取或解析异常 %s", code)
            else:
                if result.parsed is None:
                    fail += 1
                    log.warning("%s %s", result.error, code)
                else:
                    pending_writes.append(result)

            if len(pending_writes) >= batch_size:
                outcomes = save_observations_batch(
                    pending_writes, source, run_id=run_id,
                )
                saved, incomplete = _count_outcomes(outcomes)
                success += saved
                no_data += incomplete
                pending_writes.clear()

            if completed % 50 == 0:
                log.info(
                    "限额采集进度 %d/%d (成功%d 无数据%d 失败%d 待写%d)",
                    completed, total, success, no_data, fail,
                    len(pending_writes),
                )

        if pending_writes:
            outcomes = save_observations_batch(
                pending_writes, source, run_id=run_id,
            )
            saved, incomplete = _count_outcomes(outcomes)
            success += saved
            no_data += incomplete
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
        sessions.close_all()

    if success + no_data + fail != total:
        raise RuntimeError("限额采集计数不完整")
    stats = limiter.snapshot()
    log.info(
        "限额并发采集汇总: 总数%d 成功%d 无数据%d 失败%d "
        "HTTP尝试%d 重试%d 429数%d worker=%d rate=%.2f batch=%d 耗时%.1fs",
        total, success, no_data, fail, stats["attempts"], stats["retries"],
        stats["http_429"], concurrency, rate_limit, batch_size,
        time.perf_counter() - started,
    )
    return success, no_data, fail


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # 自测: 解析几只不同状态的 QDII
    test_codes = ["270042", "000041", "000834"]  # 广发纳指100 / 华夏全球 / 试探
    for c in test_codes:
        h = fetch_html(c)
        p = parse_trade_status(h)
        print(c, "->", p)
