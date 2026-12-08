"""沪深交易所场内 QDII ETF 元数据、行情与公告采集。"""
import hashlib
import json
import logging
import math
import re
from datetime import datetime, timedelta, timezone

from collectors.http_utils import http_get, http_post
from config import (
    SOURCE_SSE,
    SOURCE_SZSE,
    SOURCE_TENCENT_ETF,
    SSE_ETF_ANNOUNCEMENT_URL,
    SSE_ETF_LIST_URL,
    SSE_ETF_QUOTE_URL,
    SZSE_ETF_QUOTE_URL,
    SZSE_ETF_ANNOUNCEMENT_URL,
    SZSE_ETF_PCF_URL,
    SZSE_REPORT_URL,
    TENCENT_ETF_QUOTE_URL,
)
from db import get_conn
from snapshots import source_freshness
from tracking_targets import canonical_target_id

log = logging.getLogger(__name__)
BJT = timezone(timedelta(hours=8))
SSE_REFERER = "https://www.sse.com.cn/assortment/fund/list/etfinfo/"
SZSE_REFERER = "https://www.szse.cn/market/product/list/etfList/index.html"


def _number(value, *, positive=False):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(result) or (positive and result <= 0):
        return None
    return result


def _exchange_time(date_value, time_value):
    """将交易所 YYYYMMDD/HHMMSS 数值组合成带北京时间偏移的 ISO 时间。"""
    try:
        date_text = str(int(date_value))
        time_text = str(int(time_value)).zfill(6)
        value = datetime.strptime(date_text + time_text[:6], "%Y%m%d%H%M%S")
    except (TypeError, ValueError):
        return None
    return value.replace(tzinfo=BJT).isoformat(timespec="seconds")


def _premium(price, iopv, *, price_at, iopv_at, source_matches=True,
             max_skew_seconds=0):
    """只在同源、时间可核对且两值均为正数时计算折溢价。"""
    if (not source_matches or price is None or iopv is None
            or price <= 0 or iopv <= 0 or not price_at or not iopv_at):
        return None
    try:
        skew = abs(
            (datetime.fromisoformat(price_at) - datetime.fromisoformat(iopv_at))
            .total_seconds()
        )
    except (TypeError, ValueError):
        return None
    if skew > max_skew_seconds:
        return None
    return (price / iopv - 1) * 100


def parse_sse_metadata(payload):
    """解析上交所 FUND_LIST 的跨境 ETF（subClass=33）固定响应。"""
    page = payload.get("pageHelp") or {}
    data = page.get("data") or payload.get("result") or []
    rows = []
    for item in data:
        code = str(item.get("fundCode") or "")
        if not re.fullmatch(r"\d{6}", code) or str(item.get("subClass")) != "33":
            continue
        listing = str(item.get("listingDate") or "")
        if re.fullmatch(r"\d{8}", listing):
            listing = f"{listing[:4]}-{listing[4:6]}-{listing[6:]}"
        else:
            listing = None
        tracking_target = item.get("INDEX_NAME") or item.get("INDEX_CODE") or None
        rows.append({
            "code": code,
            "exchange": "SSE",
            "short_name": item.get("secNameFull") or item.get("fundAbbr") or code,
            "official_name": None,
            "tracking_target": tracking_target,
            "tracking_target_id": canonical_target_id(tracking_target),
            "manager": item.get("companyName") or None,
            "listing_date": listing,
            "confirmation": "sse_cross_border_etf",
            "source": SOURCE_SSE,
            "source_url": "https://www.sse.com.cn/assortment/fund/list/etfinfo/",
        })
    return rows


_TAG_RE = re.compile(r"<[^>]+>")


def _html_text(value):
    return _TAG_RE.sub("", value or "").strip()


def parse_szse_metadata(payload, candidate):
    """解析深交所 ETF 产品目录中的单只查询结果。

    深交所目录未直接返回 QDII 法律标签，因此只接受已有海外 ETF 候选，且
    明确排除名称含“港股通”的境内跨市场 ETF。
    """
    sections = payload if isinstance(payload, list) else []
    data = sections[0].get("data", []) if sections else []
    if not data:
        return None
    item = data[0]
    code_match = re.search(r"\b(\d{6})\b", item.get("sys_key") or "")
    code = code_match.group(1) if code_match else ""
    if code != candidate.get("code"):
        return None
    short_name = _html_text(item.get("kzjcurl")).split(" ")[0] or candidate.get("name") or code
    if "港股通" in short_name or "港股通" in (candidate.get("name") or ""):
        return None
    tracking_target = (item.get("nhzs") or "").strip() or None
    return {
        "code": code,
        "exchange": "SZSE",
        "short_name": short_name,
        "official_name": None,
        "tracking_target": tracking_target,
        "tracking_target_id": canonical_target_id(tracking_target),
        "manager": item.get("glrmc") or None,
        "listing_date": None,
        "confirmation": "szse_product_and_overseas_candidate",
        "source": SOURCE_SZSE,
        "source_url": "https://www.szse.cn/market/product/list/etfList/index.html",
    }


def parse_szse_pcf(text):
    """解析深交所官方申购赎回清单中的产品类型和基础资料。"""
    fields = {}
    for key, output in (
        ("基金名称", "fund_name"), ("基金管理公司名称", "manager"),
        ("目标指数代码", "tracking_target"), ("基金类型", "fund_type"),
    ):
        match = re.search(rf"{key}[：:]\s*([^\r\n]+)", text or "")
        fields[output] = match.group(1).strip() if match else None
    return fields


SSE_QUOTE_FIELDS = (
    "code,name,last,prev_close,open,high,low,chg_rate,volume,amount,iopv,tradephase"
)


def _sse_security_status(value):
    """从产品阶段识别证券自身状态，不把它当作交易所当前会话。"""
    phase = str(value or "").strip()
    if phase.startswith("P"):
        return "suspended"
    if phase.startswith("T"):
        return "normal"
    return "unknown"


def parse_sse_quotes(payload, allowed_codes=None):
    quote_at = _exchange_time(payload.get("date"), payload.get("time"))
    rows = []
    for values in payload.get("list") or []:
        if len(values) < 12:
            continue
        code = str(values[0])
        if allowed_codes is not None and code not in allowed_codes:
            continue
        price = _number(values[2], positive=True)
        iopv = _number(values[10], positive=True)
        rows.append({
            "code": code,
            "exchange": "SSE",
            "source": SOURCE_SSE,
            "price": price,
            "previous_close": _number(values[3], positive=True),
            "change_pct": _number(values[7]),
            "amount": _number(values[9]),
            "iopv": iopv,
            "iopv_origin": "exchange_quote_row",
            "premium_pct": _premium(
                price, iopv, price_at=quote_at, iopv_at=quote_at
            ),
            "security_status": _sse_security_status(values[11]),
            "raw_phase_code": str(values[11] or "").strip() or None,
            "quote_at": quote_at,
            "price_at": quote_at,
            "iopv_at": quote_at,
        })
    return rows


def _parse_iso_minute(value):
    try:
        return datetime.fromisoformat(value).replace(tzinfo=BJT)
    except (TypeError, ValueError):
        return None


def parse_szse_quote(payload):
    data = payload.get("data") or {}
    code = str(data.get("code") or "")
    if not re.fullmatch(r"\d{6}", code):
        return None
    quote_dt = _parse_iso_minute(data.get("marketTime"))
    quote_at = quote_dt.isoformat(timespec="seconds") if quote_dt else None
    points = data.get("picupdata") or []
    last_point = points[-1] if points else None
    iopv = _number(data.get("netValue"), positive=True)
    iopv_origin = "response_field"
    iopv_at = None
    if last_point and len(last_point) >= 8 and quote_dt:
        try:
            point_time = datetime.strptime(last_point[0], "%H:%M").time()
            point_dt = datetime.combine(quote_dt.date(), point_time, tzinfo=BJT)
            if abs((point_dt - quote_dt).total_seconds()) <= 120:
                iopv = _number(last_point[7], positive=True)
                iopv_at = point_dt.isoformat(timespec="seconds")
                iopv_origin = "intraday_point"
            else:
                iopv_at = None
        except (TypeError, ValueError):
            iopv_at = None
    price = _number(data.get("now"), positive=True)
    phase = str(data.get("tradingPhaseCode1") or "")
    status = (
        "suspended" if phase == "06"
        else "normal" if phase in {"03", "11"}
        else "unknown"
    )
    return {
        "code": code,
        "exchange": "SZSE",
        "source": SOURCE_SZSE,
        "price": price,
        "previous_close": _number(data.get("close"), positive=True),
        "change_pct": _number(data.get("deltaPercent")),
        "amount": _number(data.get("amount")),
        "iopv": iopv,
        "iopv_origin": iopv_origin,
        "premium_pct": _premium(
            price, iopv, price_at=quote_at, iopv_at=iopv_at,
            max_skew_seconds=60,
        ),
        "security_status": status,
        "raw_phase_code": phase or None,
        "quote_at": quote_at,
        "price_at": quote_at,
        "iopv_at": iopv_at,
    }


def announcement_category(title):
    title = title or ""
    if "停牌" in title:
        return "suspension"
    if "溢价" in title or "风险提示" in title:
        return "risk"
    if "暂停申购" in title or "暂停赎回" in title or "暂停申赎" in title:
        return "subscription_suspension"
    return "other"


def parse_sse_announcements(payload, code):
    page = payload.get("pageHelp") or {}
    rows = []
    for item in page.get("data") or payload.get("result") or []:
        title = item.get("TITLE") or ""
        category = announcement_category(title)
        if category == "other":
            continue
        url = item.get("URL") or ""
        if url.startswith("/"):
            url = "https://www.sse.com.cn" + url
        source_key = hashlib.sha256(f"sse|{code}|{url}".encode()).hexdigest()
        rows.append({
            "source_key": source_key,
            "code": code,
            "exchange": "SSE",
            "title": title,
            "announcement_date": item.get("SSEDATE") or None,
            "url": url,
            "category": category,
            "source": SOURCE_SSE,
        })
    return rows


def parse_szse_announcements(payload, code):
    """解析深交所 ETF 公告 API；仅保留风险、停牌和暂停申赎类。"""
    rows = []
    for item in payload.get("data") or payload.get("announcements") or []:
        title = item.get("title") or item.get("announcementTitle") or ""
        category = announcement_category(title)
        if category == "other":
            continue
        path = item.get("attachPath") or item.get("url") or ""
        if path.startswith("/"):
            url = "https://disc.static.szse.cn/download" + path
        else:
            url = path
        published = item.get("publishTime") or item.get("announcementTime") or None
        if isinstance(published, (int, float)):
            published = datetime.fromtimestamp(
                published / 1000 if published > 10_000_000_000 else published,
                tz=BJT,
            ).date().isoformat()
        elif published:
            published = str(published)[:10].replace("/", "-")
        source_key = hashlib.sha256(f"szse|{code}|{url}".encode()).hexdigest()
        rows.append({
            "source_key": source_key, "code": code, "exchange": "SZSE",
            "title": title, "announcement_date": published, "url": url,
            "category": category, "source": SOURCE_SZSE,
        })
    return rows


def _candidate_rows():
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT code,name,type FROM funds WHERE active=1 AND trade_mode='exchange' "
            "AND is_qdii=1 ORDER BY code"
        ).fetchall()
    return [dict(row) for row in rows]


def _upsert_metadata(exchange, rows, *, full_refresh=True):
    now = datetime.now(BJT).isoformat(timespec="seconds")
    with get_conn() as conn:
        if full_refresh:
            conn.execute("UPDATE etf_metadata SET active=0 WHERE exchange=?", (exchange,))
        conn.executemany(
            "INSERT INTO etf_metadata(code,exchange,short_name,official_name,"
            "tracking_target,tracking_target_id,manager,listing_date,confirmation,source,"
            "source_url,active,updated_at) "
            "VALUES (:code,:exchange,:short_name,:official_name,:tracking_target,"
            ":tracking_target_id,:manager,"
            ":listing_date,:confirmation,:source,:source_url,1,:updated_at) "
            "ON CONFLICT(code) DO UPDATE SET exchange=excluded.exchange,"
            "short_name=excluded.short_name,official_name=excluded.official_name,"
            "tracking_target=excluded.tracking_target,"
            "tracking_target_id=excluded.tracking_target_id,manager=excluded.manager,"
            "listing_date=excluded.listing_date,confirmation=excluded.confirmation,"
            "source=excluded.source,source_url=excluded.source_url,active=1,"
            "updated_at=excluded.updated_at",
            [{**row, "updated_at": now} for row in rows],
        )


def collect_etf_metadata(limit=None):
    """更新正式场内范围，返回 (success, no_data, fail)。"""
    candidates = _candidate_rows()
    if limit is not None:
        sse_candidates = [row for row in candidates if row["code"].startswith(("51", "52"))]
        szse_candidates = [row for row in candidates if row["code"].startswith("15")]
        sse_limit = (limit + 1) // 2
        candidates = sse_candidates[:sse_limit] + szse_candidates[:limit - sse_limit]
    candidate_codes = {row["code"] for row in candidates}
    successes = failures = 0

    sse = http_get(
        SSE_ETF_LIST_URL,
        params={
            "isPagination": "true", "sqlId": "FUND_LIST",
            "pageHelp.pageSize": 500, "pageHelp.pageNo": 1,
            "pageHelp.beginPage": 1, "pageHelp.cacheSize": 1,
            "pageHelp.endPage": 1, "fundType": "00", "subClass": "33",
        },
        headers={"Referer": SSE_REFERER},
    )
    if sse is None:
        failures += sum(code.startswith(("51", "52")) for code in candidate_codes)
    else:
        rows = [row for row in parse_sse_metadata(sse.json()) if row["code"] in candidate_codes]
        _upsert_metadata("SSE", rows, full_refresh=limit is None)
        successes += len(rows)

    sz_rows = []
    for candidate in (row for row in candidates if row["code"].startswith("15")):
        response = http_get(
            SZSE_REPORT_URL,
            params={
                "SHOWTYPE": "JSON", "CATALOGID": "1945", "TABKEY": "tab1",
                "PAGENO": 1, "txtQueryKeyAndJC": candidate["code"],
            },
            headers={"Referer": SZSE_REFERER},
        )
        if response is None:
            failures += 1
            continue
        row = parse_szse_metadata(response.json(), candidate)
        if not row:
            continue
        pcf_response = http_get(
            SZSE_ETF_PCF_URL.format(
                code=candidate["code"], date=datetime.now(BJT).strftime("%Y%m%d")
            ),
            headers={"Referer": SZSE_REFERER},
        )
        if pcf_response is None:
            failures += 1
            continue
        pcf_response.encoding = "gb18030"
        pcf = parse_szse_pcf(pcf_response.text)
        if pcf.get("fund_type") != "跨境ETF":
            continue
        row.update({
            "official_name": pcf.get("fund_name"),
            "tracking_target": pcf.get("tracking_target") or row["tracking_target"],
            "manager": pcf.get("manager") or row["manager"],
            "confirmation": "szse_cross_border_etf_pcf",
            "source_url": "https://www.szse.cn/disclosure/fund/currency/index.html",
        })
        row["tracking_target_id"] = canonical_target_id(row["tracking_target"])
        sz_rows.append(row)
        successes += 1
    if not failures or sz_rows:
        _upsert_metadata(
            "SZSE", sz_rows, full_refresh=limit is None and failures == 0
        )
    return successes, max(0, len(candidates) - successes - failures), failures


def _active_codes(exchange):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT code FROM etf_metadata WHERE active=1 AND exchange=? ORDER BY code",
            (exchange,),
        ).fetchall()
    return [row[0] for row in rows]


def _has_complete_premium_snapshot(row):
    """价格和 IOPV 必须来自可配对的同一行情快照。"""
    return (
        row.get("price") is not None
        and row.get("iopv") is not None
        and row.get("premium_pct") is not None
        and bool(row.get("price_at"))
        and bool(row.get("iopv_at"))
    )


def parse_tencent_quotes(payload, tickers):
    """腾讯 ETF 报价内的成交价、时间和 IOPV 属于同一快照。"""
    rows = {}
    for quote in re.finditer(r'v_((?:sh|sz)\d{6})="([^"\r\n]*)";', payload):
        ticker, raw = quote.groups()
        fields = raw.split("~")
        if (ticker not in tickers or len(fields) <= 82 or fields[2] != ticker[2:]
                or fields[61] != "ETF" or fields[82] != "CNY"):
            continue
        stamp = fields[30]
        quote_at = _exchange_time(stamp[:8], stamp[8:]) if re.fullmatch(r"\d{14}", stamp) else None
        price = _number(fields[3], positive=True)
        iopv = _number(fields[78], positive=True)
        amount = _number(fields[57])  # 原始精度，单位为万元
        rows[ticker[2:]] = {
            "code": ticker[2:],
            "exchange": "SSE" if ticker.startswith("sh") else "SZSE",
            "source": SOURCE_TENCENT_ETF,
            "price": price,
            "previous_close": _number(fields[4], positive=True),
            "change_pct": _number(fields[32]),
            "amount": amount * 10_000 if amount is not None and amount >= 0 else None,
            "iopv": iopv,
            "iopv_origin": "tencent_quote_row",
            "premium_pct": _premium(price, iopv, price_at=quote_at, iopv_at=quote_at),
            "security_status": "unknown",
            "raw_phase_code": None,
            "quote_at": quote_at,
            "price_at": quote_at,
            "iopv_at": quote_at if iopv is not None else None,
        }
    return rows


def _fresh_premium_snapshot(row, now):
    return (
        row is not None and _has_complete_premium_snapshot(row)
        and source_freshness(row["source"], row["quote_at"], domain="etf", now=now) == "fresh"
    )


def _collect_tencent_quotes(tickers):
    rows = {}
    for start in range(0, len(tickers), 50):
        batch = tickers[start:start + 50]
        response = http_get(
            TENCENT_ETF_QUOTE_URL + ",".join(batch),
            headers={"Referer": "https://gu.qq.com/"},
        )
        if response is not None:
            rows.update(parse_tencent_quotes(response.content.decode("gb18030", errors="replace"), batch))
    return rows


def _quote_payload(response):
    if response is not None:
        try:
            data = response.json()
            if isinstance(data, dict):
                return data
        except ValueError:
            log.warning("交易所行情返回无法解析的 JSON")
    return None


def _save_quotes(rows, *, now=None):
    saved_at = (now or datetime.now(BJT)).isoformat(timespec="seconds")
    prepared = [
        {
            **row,
            "updated_at": saved_at,
            "_premium_complete": int(_has_complete_premium_snapshot(row)),
        }
        for row in rows if row.get("quote_at")
    ]
    with get_conn() as conn:
        conn.executemany(
            "INSERT INTO etf_quotes(code,exchange,source,price,previous_close,change_pct,"
            "amount,iopv,iopv_origin,premium_pct,security_status,raw_phase_code,quote_at,"
            "price_at,iopv_at,"
            "is_stale,updated_at) "
            "VALUES (:code,:exchange,:source,:price,:previous_close,:change_pct,:amount,:iopv,"
            ":iopv_origin,:premium_pct,:security_status,:raw_phase_code,:quote_at,:price_at,"
            ":iopv_at,0,:updated_at) "
            "ON CONFLICT(code) DO UPDATE SET exchange=excluded.exchange,"
            "source=CASE WHEN :_premium_complete OR etf_quotes.premium_pct IS NULL "
            "THEN excluded.source ELSE etf_quotes.source END,"
            "price=CASE WHEN :_premium_complete OR etf_quotes.premium_pct IS NULL "
            "THEN excluded.price ELSE etf_quotes.price END,"
            "previous_close=CASE WHEN :_premium_complete OR etf_quotes.premium_pct IS NULL "
            "THEN excluded.previous_close ELSE etf_quotes.previous_close END,"
            "change_pct=CASE WHEN :_premium_complete OR etf_quotes.premium_pct IS NULL "
            "THEN excluded.change_pct ELSE etf_quotes.change_pct END,"
            "amount=CASE WHEN :_premium_complete OR etf_quotes.premium_pct IS NULL "
            "THEN excluded.amount ELSE etf_quotes.amount END,"
            "iopv=CASE WHEN :_premium_complete OR etf_quotes.premium_pct IS NULL "
            "THEN excluded.iopv ELSE etf_quotes.iopv END,"
            "iopv_origin=CASE WHEN :_premium_complete OR etf_quotes.premium_pct IS NULL "
            "THEN excluded.iopv_origin ELSE etf_quotes.iopv_origin END,"
            "premium_pct=CASE WHEN :_premium_complete OR etf_quotes.premium_pct IS NULL "
            "THEN excluded.premium_pct ELSE etf_quotes.premium_pct END,"
            "security_status=excluded.security_status,raw_phase_code=excluded.raw_phase_code,"
            "quote_at=CASE WHEN :_premium_complete OR etf_quotes.premium_pct IS NULL "
            "THEN excluded.quote_at ELSE etf_quotes.quote_at END,"
            "price_at=CASE WHEN :_premium_complete OR etf_quotes.premium_pct IS NULL "
            "THEN excluded.price_at ELSE etf_quotes.price_at END,"
            "iopv_at=CASE WHEN :_premium_complete OR etf_quotes.premium_pct IS NULL "
            "THEN excluded.iopv_at ELSE etf_quotes.iopv_at END,"
            "is_stale=CASE WHEN :_premium_complete THEN 0 "
            "WHEN etf_quotes.premium_pct IS NOT NULL THEN 1 ELSE 0 END,"
            "updated_at=excluded.updated_at "
            "WHERE excluded.quote_at>=etf_quotes.quote_at",
            prepared,
        )
        for row in rows:
            quote_at = row.get("quote_at")
            if not quote_at or row.get("price") is None:
                continue
            quote_dt = datetime.fromisoformat(quote_at)
            current = now or datetime.now(BJT)
            if quote_dt.date() < current.date() or current.time() >= datetime.strptime("15:00", "%H:%M").time():
                conn.execute(
                    "INSERT INTO etf_daily(code,trade_date,source,close_price,iopv,premium_pct,amount,quote_at) "
                    "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(code,trade_date) DO UPDATE SET "
                    "source=excluded.source,close_price=excluded.close_price,iopv=excluded.iopv,"
                    "premium_pct=excluded.premium_pct,amount=excluded.amount,quote_at=excluded.quote_at "
                     "WHERE excluded.quote_at>=etf_daily.quote_at AND "
                     "(excluded.premium_pct IS NOT NULL OR etf_daily.premium_pct IS NULL)",
                    (row["code"], quote_dt.date().isoformat(), row["source"], row["price"],
                     row["iopv"], row["premium_pct"], row["amount"], quote_at),
                )


def _mark_stale(codes):
    if not codes:
        return
    placeholders = ",".join("?" for _ in codes)
    with get_conn() as conn:
        conn.execute(
            f"UPDATE etf_quotes SET is_stale=1 WHERE code IN ({placeholders})", codes
        )


def collect_etf_quotes(limit=None):
    """采集当前行情。失败时只标记旧值陈旧，不覆盖上次成功快照。"""
    sse_codes = _active_codes("SSE")
    szse_codes = _active_codes("SZSE")
    if limit is not None:
        sse_limit = (limit + 1) // 2
        sse_codes = sse_codes[:sse_limit]
        szse_codes = szse_codes[:limit - sse_limit]
    rows = {}
    failed = set()
    if sse_codes:
        response = http_get(
            SSE_ETF_QUOTE_URL,
            params={"select": SSE_QUOTE_FIELDS, "begin": 0, "end": 2000},
            headers={"Referer": SSE_REFERER},
        )
        payload = _quote_payload(response)
        if payload is None:
            failed.update(sse_codes)
        else:
            rows.update((row["code"], row) for row in parse_sse_quotes(payload, set(sse_codes)))
    for code in szse_codes:
        response = http_get(
            SZSE_ETF_QUOTE_URL,
            params={"marketId": 1, "code": code},
            headers={"Referer": SZSE_REFERER},
            timeout=3,
            max_retry=0,
        )
        payload = _quote_payload(response)
        row = parse_szse_quote(payload) if payload is not None else None
        if row and row["code"] == code and row.get("quote_at"):
            rows[code] = row
        else:
            failed.add(code)

    now = datetime.now(BJT)
    tickers = {code: "sh" + code for code in sse_codes}
    tickers.update({code: "sz" + code for code in szse_codes})
    candidates = [
        ticker for code, ticker in tickers.items()
        if not _fresh_premium_snapshot(rows.get(code), now)
        and (rows.get(code) or {}).get("security_status") != "suspended"
    ]
    backup = _collect_tencent_quotes(candidates)
    recovered = 0
    for code, row in backup.items():
        if not _fresh_premium_snapshot(row, now):
            continue
        rows[code] = row
        failed.discard(code)
        recovered += 1
    if candidates:
        log.info("腾讯 ETF 备用行情: 请求%d 恢复%d", len(candidates), recovered)

    _save_quotes(rows.values(), now=now)
    _mark_stale([code for code in tickers if code not in rows])
    success = sum(_fresh_premium_snapshot(row, now) for row in rows.values())
    fail = len(failed)
    no_data = len(tickers) - success - fail
    return success, no_data, fail


def collect_etf_announcements(limit=None):
    """采集沪深交易所官方风险、停牌和暂停申赎类公告。"""
    sse_codes = _active_codes("SSE")
    szse_codes = _active_codes("SZSE")
    if limit is not None:
        sse_limit = (limit + 1) // 2
        sse_codes = sse_codes[:sse_limit]
        szse_codes = szse_codes[:limit - sse_limit]
    fetched_at = datetime.now(BJT).isoformat(timespec="seconds")
    success = no_data = fail = 0
    for code in sse_codes:
        response = http_get(
            SSE_ETF_ANNOUNCEMENT_URL,
            params={
                "sqlId": "COMMON_PL_JJXX_JJGG_L", "isPagination": "true",
                "SECURITY_CODE": code, "ORG_BULLETIN_TYPE": "", "OTHER_TYPE": "",
                "START_DATE": (datetime.now(BJT).date() - timedelta(days=90)).isoformat(),
                "END_DATE": datetime.now(BJT).date().isoformat(),
                "pageHelp.pageSize": 30, "pageHelp.pageNo": 1,
                "pageHelp.beginPage": 1, "pageHelp.cacheSize": 1,
                "pageHelp.endPage": 1,
            },
            headers={"Referer": SSE_REFERER},
        )
        if response is None:
            fail += 1
            continue
        rows = parse_sse_announcements(response.json(), code)
        if rows:
            with get_conn() as conn:
                conn.executemany(
                    "INSERT INTO etf_announcements(source_key,code,exchange,title,"
                    "announcement_date,url,category,source,fetched_at) "
                    "VALUES (:source_key,:code,:exchange,:title,:announcement_date,:url,"
                    ":category,:source,:fetched_at) ON CONFLICT(source_key) DO UPDATE SET "
                    "title=excluded.title,announcement_date=excluded.announcement_date,"
                    "category=excluded.category,fetched_at=excluded.fetched_at",
                    [{**row, "fetched_at": fetched_at} for row in rows],
                )
            success += 1
        else:
            no_data += 1
    for code in szse_codes:
        response = http_post(
            SZSE_ETF_ANNOUNCEMENT_URL,
            data=json.dumps({
                "type": 3, "pageSize": 50, "pageNum": 1,
                "stock": [code], "channelCode": ["etfNotice_disc"],
            }, ensure_ascii=False),
            headers={
                "Referer": f"https://www.szse.cn/disclosure/fund/etf/index.html?stock={code}",
                "X-Request-Type": "ajax",
                "Content-Type": "application/json",
            },
        )
        if response is None:
            fail += 1
            continue
        rows = parse_szse_announcements(response.json(), code)
        if rows:
            with get_conn() as conn:
                conn.executemany(
                    "INSERT INTO etf_announcements(source_key,code,exchange,title,"
                    "announcement_date,url,category,source,fetched_at) "
                    "VALUES (:source_key,:code,:exchange,:title,:announcement_date,:url,"
                    ":category,:source,:fetched_at) ON CONFLICT(source_key) DO UPDATE SET "
                    "title=excluded.title,announcement_date=excluded.announcement_date,"
                    "category=excluded.category,fetched_at=excluded.fetched_at",
                    [{**row, "fetched_at": fetched_at} for row in rows],
                )
            success += 1
        else:
            no_data += 1
    return success, no_data, fail
