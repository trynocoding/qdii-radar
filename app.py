"""查询服务：FastAPI + Web 页面"""
import asyncio
import base64
import binascii
import hashlib
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from collections import OrderedDict, defaultdict, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, urlencode
from zoneinfo import ZoneInfo

import anyio

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fastapi import FastAPI, Query, Path, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

import analytics as site_analytics
from db import get_read_conn, init_db
from snapshots import (
    cache_token, snapshot_context, snapshot_read, snapshot_response,
    source_freshness,
)
from tracking_targets import canonical_target_id
from market_sessions import ETF_QUOTE_TIMES, market_session as scheduled_market_session
from config import (
    SOURCE_EASTMONEY, SOURCE_GUANGFA, SOURCE_BOSERA, SOURCE_EFUNDS,
    SOURCE_JIANXIN, SOURCE_DISPLAY, STALE_THRESHOLD_MINUTES, TREND_DAYS,
    TREND_TOP, SOURCE_SSE, SOURCE_SZSE,
)

# 生产默认关闭交互式文档(/docs /redoc /openapi.json),避免接口结构向公网泄露;
# 本地开发需 Swagger 时: QDII_DOCS=1 python app.py
_docs_enabled = os.getenv("QDII_DOCS", "0") == "1"
WEB_THREADS = max(2, int(os.getenv("QDII_WEB_THREADS", "12")))


@asynccontextmanager
async def _lifespan(_app):
    init_db()
    anyio.to_thread.current_default_thread_limiter().total_tokens = WEB_THREADS
    yield


app = FastAPI(
    title="QDII 场内外监控雷达",
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
    lifespan=_lifespan,
)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
log = logging.getLogger(__name__)
BJT = ZoneInfo("Asia/Shanghai")


def _now():
    return datetime.now(BJT)


def _market_session(now=None):
    """返回当前沪深竞价会话；证券停牌状态由 security_status 单独表达。"""
    return scheduled_market_session(now or _now())

# ---- 接口限流与进程内序列化响应缓存 ----
# 每个 Uvicorn worker 独立维护此状态；限额也是每 worker、每 IP 的窗口上限。
RATE_LIMIT = max(1, int(os.getenv("QDII_API_RATE_LIMIT", "300")))
RATE_WINDOW = max(1, int(os.getenv("QDII_API_RATE_WINDOW", "60")))
_hits: dict[str, deque[float]] = defaultdict(deque)
_last_cleanup = 0.0
_analytics_hits: dict[str, list[float]] = defaultdict(list)
_last_analytics_cleanup = 0.0
ANALYTICS_RATE_LIMIT = 10
ADMIN_USERNAME = os.getenv("QDII_ADMIN_USERNAME", "qdii")
ADMIN_PASSWORD = os.getenv("QDII_ADMIN_PASSWORD", "")
_ADMIN_PATHS = {"/analytics", "/api/analytics/summary"}
CACHE_VISIBILITY = os.getenv("QDII_CACHE_VISIBILITY", "public").lower()
if CACHE_VISIBILITY not in {"private", "public"}:
    raise ValueError("QDII_CACHE_VISIBILITY 必须是 private 或 public")


@dataclass(frozen=True)
class _CacheEntry:
    created_at: float
    expires_at: float
    status_code: int
    headers: dict[str, str]
    body: bytes
    etag: str


class _SerializedResponseCache:
    """有界、进程内 single-flight 的完整响应缓存。"""

    def __init__(self, max_entries=512):
        self.max_entries = max_entries
        self._entries = OrderedDict()
        self._inflight = {}
        self._lock = threading.Lock()

    def clear(self):
        with self._lock:
            self._entries.clear()
            inflight = list(self._inflight.values())
            self._inflight.clear()
        for future in inflight:
            if not future.done():
                future.set_result(False)

    def reserve(self, key):
        now = time.monotonic()
        loop = asyncio.get_running_loop()
        with self._lock:
            entry = self._entries.get(key)
            if entry and entry.expires_at > now:
                self._entries.move_to_end(key)
                return "hit", entry, None
            if entry:
                self._entries.pop(key, None)
            future = self._inflight.get(key)
            if future is not None:
                return "wait", None, future
            future = loop.create_future()
            self._inflight[key] = future
            return "load", None, future

    def store(self, key, ttl, status_code, headers, body):
        now = time.monotonic()
        etag = '"' + hashlib.blake2s(body, digest_size=12).hexdigest() + '"'
        entry = _CacheEntry(now, now + ttl, status_code, headers, body, etag)
        with self._lock:
            self._entries[key] = entry
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
            future = self._inflight.pop(key, None)
        if future is not None and not future.done():
            future.set_result(True)
        return entry

    def abort(self, key):
        with self._lock:
            future = self._inflight.pop(key, None)
        if future is not None and not future.done():
            future.set_result(False)


_response_cache = _SerializedResponseCache(
    max_entries=max(64, int(os.getenv("QDII_CACHE_MAX_ENTRIES", "512")))
)


def _cache_ttl(path):
    if path == "/api/bootstrap":
        return int(os.getenv("QDII_CACHE_BOOTSTRAP_TTL", "60"))
    if path in {"/api/stats", "/api/dashboard"}:
        return int(os.getenv("QDII_CACHE_DASHBOARD_TTL", "60"))
    if path == "/api/trends":
        return int(os.getenv("QDII_CACHE_TRENDS_TTL", "120"))
    if path == "/api/announcements":
        return int(os.getenv("QDII_CACHE_ANNOUNCEMENTS_TTL", "120"))
    if path == "/api/qdii":
        return int(os.getenv("QDII_CACHE_LIST_TTL", "30"))
    if path == "/api/etfs":
        return int(os.getenv("QDII_CACHE_ETF_LIST_TTL", "30"))
    if path == "/api/analytics/summary":
        return int(os.getenv("QDII_CACHE_ANALYTICS_TTL", "60"))
    if path.startswith("/api/quota/") or path.startswith("/api/compare/"):
        return int(os.getenv("QDII_CACHE_DETAIL_TTL", "60"))
    if path.startswith("/api/etfs/"):
        return int(os.getenv("QDII_CACHE_ETF_DETAIL_TTL", "60"))
    if path.startswith("/api/targets/"):
        return int(os.getenv("QDII_CACHE_TARGET_DETAIL_TTL", "60"))
    return 0


def _cache_key(request):
    query = urlencode(sorted(parse_qsl(request.url.query, keep_blank_values=True)))
    return request.url.path + ("?" + query if query else "")


def _cache_visibility(path):
    if path == "/api/analytics/summary":
        return "private"
    return CACHE_VISIBILITY


def _client_ip(request):
    """取客户端真实 IP: 优先 X-Forwarded-For 首段(反代场景), 否则连接 IP"""
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _admin_credentials_valid(request):
    authorization = request.headers.get("authorization", "")
    scheme, separator, encoded = authorization.partition(" ")
    if not separator or scheme.lower() != "basic" or not encoded:
        return False
    try:
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return False
    username, separator, password = decoded.partition(":")
    if not separator:
        return False
    username_valid = secrets.compare_digest(username, ADMIN_USERNAME)
    password_valid = secrets.compare_digest(password, ADMIN_PASSWORD)
    return username_valid and password_valid


def _admin_auth_response(request):
    if request.url.path not in _ADMIN_PATHS:
        return None
    if not ADMIN_PASSWORD:
        response = JSONResponse(
            {"error": "管理接口认证未配置"}, status_code=503
        )
    elif not _admin_credentials_valid(request):
        response = JSONResponse(
            {"error": "需要管理接口认证"},
            status_code=401,
            headers={
                "WWW-Authenticate": 'Basic realm="QDII Analytics", charset="UTF-8"'
            },
        )
    else:
        return None
    response.headers["Cache-Control"] = "no-store"
    _add_security_headers(response)
    return response


def _response_from_cache(
        entry, *, hit, ttl, visibility, not_modified=False):
    headers = dict(entry.headers)
    headers.update({
        "Cache-Control": (
            f"{visibility}, max-age={ttl}, stale-while-revalidate={ttl * 2}"
        ),
        "ETag": entry.etag,
        "Age": str(max(0, int(time.monotonic() - entry.created_at))),
        "Vary": "Authorization",
        "X-QDII-Cache": "HIT" if hit else "MISS",
    })
    response = Response(
        status_code=304 if not_modified else entry.status_code,
        content=b"" if not_modified else entry.body,
        headers=headers,
    )
    _add_security_headers(response)
    return response


@app.middleware("http")
async def rate_limit_and_cache(request, call_next):
    global _last_cleanup
    auth_response = _admin_auth_response(request)
    if auth_response is not None:
        return auth_response

    if request.url.path.startswith("/api/"):
        ip = _client_ip(request)
        now = time.time()
        if now - _last_cleanup > 300:
            _last_cleanup = now
            for k in list(_hits):
                window = _hits[k]
                while window and now - window[0] >= RATE_WINDOW:
                    window.popleft()
                if not window:
                    del _hits[k]
        window = _hits[ip]
        while window and now - window[0] >= RATE_WINDOW:
            window.popleft()
        if len(window) >= RATE_LIMIT:
            response = JSONResponse(
                {"error": "请求过于频繁, 请稍后再试"},
                status_code=429,
                headers={"Retry-After": str(RATE_WINDOW)})
            _add_security_headers(response)
            return response
        window.append(now)

    ttl = _cache_ttl(request.url.path) if request.method == "GET" else 0
    version_token = (
        await run_in_threadpool(cache_token, request.url.path) if ttl > 0 else ""
    )
    key = (
        f"{version_token}|{_cache_key(request)}" if version_token
        else _cache_key(request) if ttl > 0 else None
    )
    leader = False
    completed = False
    if key:
        while True:
            action, entry, future = _response_cache.reserve(key)
            if action == "hit":
                return _response_from_cache(
                    entry, hit=True, ttl=ttl,
                    visibility=_cache_visibility(request.url.path),
                    not_modified=request.headers.get("if-none-match") == entry.etag,
                )
            if action == "wait":
                await future
                continue
            leader = True
            break

    try:
        response = await call_next(request)
        if leader and response.status_code == 200:
            body = b"".join([chunk async for chunk in response.body_iterator])
            headers = {
                k: v for k, v in response.headers.items()
                if k.lower() not in {
                    "content-length", "transfer-encoding", "cache-control", "etag"
                }
            }
            entry = _response_cache.store(
                key, ttl, response.status_code, headers, body
            )
            completed = True
            return _response_from_cache(
                entry, hit=False, ttl=ttl,
                visibility=_cache_visibility(request.url.path),
            )

        if request.url.path in _ADMIN_PATHS:
            response.headers.setdefault("Cache-Control", "no-store")
        _add_security_headers(response)
        return response
    finally:
        if leader and not completed:
            _response_cache.abort(key)


def _add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("X-Frame-Options", "DENY")


@app.exception_handler(Exception)
async def _unhandled_exception(request, exc):
    """兜底未处理异常: 堆栈记入日志, 对客户端只返回通用 500, 不泄露 SQL/路径等细节"""
    log.exception("未处理异常 %s %s", request.method, request.url.path)
    return JSONResponse({"error": "服务器内部错误"}, status_code=500)


# 产品范围：个人投资者可场外申购的人民币 QDII 份额。
_RMB_FILTER = (
    "f.currency='人民币' AND f.name NOT LIKE '%后端%' "
    "AND f.active=1 AND f.trade_mode='otc'"
)

# 非重叠的指数名称快捷筛选；泛关键词继续使用搜索框，避免包含关系误导。
_QUICK_NAME_FILTERS = {
    "nasdaq100": ("纳斯达克100", "纳指100"),
    "sp500": ("标普500",),
}

# collect_log.task -> 发布读模型的 source 映射(采集任务名 -> 数据源标识)
_TASK_TO_SOURCE = {
    "quota": SOURCE_EASTMONEY,
    "quota_gf": SOURCE_GUANGFA,
    "quota_bosera": SOURCE_BOSERA,
    "quota_efunds": SOURCE_EFUNDS,
    "official_rules": SOURCE_JIANXIN,
}

# 额度排序只把明确金额放入数值序；未披露、暂停/停售和无数据依次靠后。
_LIMIT_ASC_KEY = (
    "CASE q.limit_state WHEN 'known_amount' THEN 0 WHEN 'not_stated' THEN 1 "
    "WHEN 'not_applicable' THEN 2 ELSE 3 END, "
    "CASE WHEN q.daily_limit_yuan > 0 THEN q.daily_limit_yuan END ASC, "
    "CASE WHEN q.purchase_status='suspended' THEN 0 "
    "WHEN q.sale_status='not_sold' THEN 1 ELSE 2 END"
)
_LIMIT_DESC_KEY = (
    "CASE q.limit_state WHEN 'known_amount' THEN 0 WHEN 'not_stated' THEN 1 "
    "WHEN 'not_applicable' THEN 2 ELSE 3 END, "
    "CASE WHEN q.daily_limit_yuan > 0 THEN q.daily_limit_yuan END DESC, "
    "CASE WHEN q.purchase_status='suspended' THEN 0 "
    "WHEN q.sale_status='not_sold' THEN 1 ELSE 2 END"
)


def _csp(nonce):
    """Content-Security-Policy: 仅允许同源 + chart.js CDN + 带 nonce 的内联脚本。
    style-src 放开 unsafe-inline(页面大量内联样式/ style 属性); 其余收紧。
    作为 XSS 的第三道兜底: 即便转义漏一处, 注入的脚本无 nonce 也无法执行。"""
    return (
        "default-src 'self'; "
        f"script-src 'self' https://cdn.jsdelivr.net 'nonce-{nonce}'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "font-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'none'"
    )


def read_page_template(name):
    with open(os.path.join(BASE_DIR, "templates", name), encoding="utf-8") as file:
        return file.read().replace("/* Shared theme */", _THEME_CSS)


with open(os.path.join(BASE_DIR, "templates", "theme.css"), encoding="utf-8") as _theme_file:
    _THEME_CSS = _theme_file.read()


def _load_html_templates():
    templates = {}
    for name in (
        "index.html",
        "target.html",
        "analytics.html",
        "privacy.html",
        "announcements.html",
    ):
        templates[name] = re.sub(
            r"<script\b", '<script nonce="__CSP_NONCE__"', read_page_template(name)
        )
    return templates


_HTML_TEMPLATES = _load_html_templates()


def _html_template(name):
    """为进程内预加载的模板注入逐请求 CSP nonce。"""
    nonce = secrets.token_urlsafe(16)
    html = _HTML_TEMPLATES[name].replace("__CSP_NONCE__", nonce)
    return HTMLResponse(html, headers={"Content-Security-Policy": _csp(nonce)})


@app.get("/", response_class=HTMLResponse)
def index():
    return _html_template("index.html")


@app.get("/analytics", response_class=HTMLResponse)
def analytics_page():
    return _html_template("analytics.html")


@app.get("/privacy", response_class=HTMLResponse)
def privacy_page():
    return _html_template("privacy.html")


@app.get("/announcements", response_class=HTMLResponse)
def announcements_page():
    return _html_template("announcements.html")


@app.get("/targets/{slug}", response_class=HTMLResponse)
def target_page(slug: str = Path(pattern=r"^[a-z0-9-]+$")):
    """标准跟踪标的的场内外联合视图。"""
    return _html_template("target.html")


def _same_origin(request, origin):
    """Beacon 必须来自当前站点；不信任客户端自报的 Host 以外代理头。"""
    if not origin or len(origin) > 255:
        return False
    try:
        from urllib.parse import urlsplit

        parsed = urlsplit(origin)
        return (parsed.scheme in {"http", "https"}
                and parsed.netloc.lower() == request.headers.get("host", "").lower()
                and parsed.path in {"", "/"}
                and not parsed.query and not parsed.fragment)
    except ValueError:
        return False


def _analytics_rate_allowed(ip):
    global _last_analytics_cleanup
    now = time.time()
    if now - _last_analytics_cleanup > 300:
        _last_analytics_cleanup = now
        for key in list(_analytics_hits):
            _analytics_hits[key][:] = [
                hit for hit in _analytics_hits[key] if now - hit < RATE_WINDOW
            ]
            if not _analytics_hits[key]:
                del _analytics_hits[key]
    window = _analytics_hits[ip]
    window[:] = [hit for hit in window if now - hit < RATE_WINDOW]
    if len(window) >= ANALYTICS_RATE_LIMIT:
        return False
    window.append(now)
    return True


@app.post("/api/analytics/pageview")
async def analytics_pageview(request: Request):
    """接收首页一次性 beacon；统计失败不影响基金页面。"""
    if not site_analytics.ANALYTICS_ENABLED:
        return Response(status_code=204)
    if request.headers.get("sec-gpc") == "1":
        return Response(status_code=204)
    if not _same_origin(request, request.headers.get("origin")):
        return JSONResponse({"error": "非法来源"}, status_code=403)
    content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
    if content_type != "application/json":
        return JSONResponse({"error": "仅支持 JSON"}, status_code=415)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 1024:
            return JSONResponse({"error": "请求体过大"}, status_code=413)
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JSONResponse({"error": "JSON 无效"}, status_code=400)
    if not isinstance(payload, dict) or payload.get("path") != "/":
        return JSONResponse({"error": "页面路径无效"}, status_code=400)
    referrer = payload.get("referrer", "")
    if not isinstance(referrer, str) or len(referrer) > 512:
        return JSONResponse({"error": "来源字段无效"}, status_code=400)
    ip = _client_ip(request)
    if not _analytics_rate_allowed(ip):
        return Response(status_code=429, headers={"Retry-After": str(RATE_WINDOW)})
    try:
        await run_in_threadpool(
            site_analytics.record_pageview,
            ip, request.headers.get("user-agent", ""), referrer,
            request.headers.get("host", ""),
        )
    except Exception:
        # 统计属于非关键路径；失败只记录服务端日志，仍向浏览器返回无内容。
        log.exception("访问统计写入失败")
    return Response(status_code=204)


@app.get("/api/analytics/summary")
def analytics_summary(range: str = Query("30d", pattern="^(7d|30d|month)$")):
    """只返回聚合指标，不暴露访客哈希或单访客记录。"""
    return site_analytics.summary(range)


def _latest_join(source, alias="q"):
    """JOIN 当前可信额度；source 参数保留调用语义，值通过占位符传入。"""
    del source
    return (
        f"LEFT JOIN published_quota_current {alias} "
        f"ON {alias}.fund_code=f.code AND {alias}.source=? "
        f"AND {alias}.investor_type='individual' AND {alias}.operation='subscription'"
    )


def _official_join(alias="gf"):
    """JOIN 当前基金公司官网观测。

    易方达数据明确区分网上直销；广发、博时仅提供官网公开限额字段。
    一只基金只属一家公司，故当前只会匹配一个官网源。
    """
    return (
        f"LEFT JOIN published_quota_current {alias} "
        f"ON {alias}.fund_code=f.code AND {alias}.source!='eastmoney' "
        f"AND {alias}.investor_type='individual' "
        f"AND {alias}.operation='subscription'"
    )


def _annotate_official_rule(item):
    """为官方限额补充证据口径，避免把证据过旧误报为规则失效。"""
    evidence_kind = (
        "live_direct"
        if item.get("evidence_type") == "official_observation"
        else "announcement"
    )
    freshness = item.get("freshness") or "missing"
    if evidence_kind == "live_direct":
        rule_status = (
            "current_observation" if freshness == "fresh"
            else "observation_unverified"
        )
    else:
        rule_status = (
            "announcement_current" if freshness == "fresh"
            else "announcement_unverified"
        )
    item.update({
        "evidence_kind": evidence_kind,
        "evidence_observed_at": item.get("observed_at"),
        "verification_status": freshness,
        "rule_status": rule_status,
    })
    return item


def _official_rules_for_codes(conn, codes):
    """返回基金代码 -> 当前官网/API/公告规则列表，保留渠道和证据口径。"""
    result = {code: [] for code in codes}
    if not codes:
        return result
    placeholders = ",".join("?" for _ in codes)

    observations = conn.execute(
        "SELECT fund_code,source,channel,investor_type,operation,subscribe_status,"
        "purchase_status,sale_status,limit_state,daily_limit_yuan,daily_limit_raw,"
        "observed_at,quality FROM published_quota_current "
        f"WHERE source!=? AND fund_code IN ({placeholders}) "
        "ORDER BY observed_at DESC",
        [SOURCE_EASTMONEY] + list(codes),
    ).fetchall()
    for row in observations:
        item = dict(row)
        channel = item.pop("channel")
        item.update({
            "source_name": SOURCE_DISPLAY.get(item["source"], item["source"]),
            "channel_scope": channel,
            "scope_note": (
                "基金公司网上直销"
                if channel == "direct_online"
                else "基金公司公开规则未标明销售渠道"
            ),
            "limit_period": "daily",
            "aggregation": None,
            "effective_at": None,
            "announced_at": None,
            "evidence_type": "official_observation",
            "evidence_title": None,
            "evidence_url": None,
            "freshness": source_freshness(
                item["source"], item.get("observed_at"), domain="qdii"
            ),
        })
        _annotate_official_rule(item)
        result[item["fund_code"]].append(item)

    today = datetime.now(BJT).date().isoformat()
    rows = conn.execute(
        "SELECT fund_code,manager,source,channel_scope,scope_note,investor_type,"
        "operation,limit_period,aggregation,purchase_status,limit_state,"
        "daily_limit_yuan,daily_limit_raw,effective_at,announced_at,evidence_title,"
        "evidence_url,observed_at,quality,announcement_id "
        f"FROM published_official_quota_rules WHERE fund_code IN ({placeholders}) "
        "AND (effective_at IS NULL OR effective_at<=?) "
        "ORDER BY fund_code,effective_at DESC,announcement_id DESC",
        list(codes) + [today],
    ).fetchall()
    seen = set()
    for row in rows:
        item = dict(row)
        key = (
            item["fund_code"], item["source"], item["channel_scope"],
            item["investor_type"], item["operation"],
        )
        if key in seen:
            continue
        seen.add(key)
        item["source_name"] = SOURCE_DISPLAY.get(item["source"], item["manager"])
        item["subscribe_status"] = (
            "暂停申购" if item["purchase_status"] == "suspended"
            else "限大额" if item["limit_state"] == "known_amount"
            else "开放申购" if item["purchase_status"] == "purchasable"
            else "未知"
        )
        item["sale_status"] = "unknown"
        item["evidence_type"] = "announcement"
        # effective_at 表达规则效力；freshness 只表达该来源的采集新鲜度。
        item["freshness"] = source_freshness(
            item["source"], item.get("observed_at"), domain="qdii"
        )
        _annotate_official_rule(item)
        item.pop("announcement_id", None)
        result[item["fund_code"]].append(item)

    scope_order = {
        "direct_online": 0, "direct": 0, "all_channels": 1,
        "official_public": 2, "unspecified": 3,
    }
    for items in result.values():
        items.sort(key=lambda item: (
            scope_order.get(item.get("channel_scope"), 3),
            item.get("effective_at") or item.get("observed_at") or "",
        ), reverse=False)
    return result


def _latest_official_direct_rule(rules):
    """选择当前适用于基金公司直销渠道、且生效时间最新的规则。"""
    candidates = [
        rule for rule in rules
        if rule.get("channel_scope") in {
            "direct_online", "direct", "all_channels",
        }
    ]
    return max(
        candidates,
        key=lambda rule: (
            rule.get("effective_at") or rule.get("observed_at") or "",
            rule.get("announced_at") or "",
        ),
        default=None,
    )


def _comparison_note(em_status, em_limit, official_status, official_limit,
                     official_source=None, official_channel=None,
                     official_freshness=None):
    """生成保守的跨来源说明，不把官网字段当作代销数据的补全或真值。"""
    if not em_status and not official_status:
        return "无数据", "neutral"
    if not em_status or not official_status:
        return "仅单一来源", "neutral"
    if official_freshness == "stale":
        return "官方证据较旧，当前渠道待复核", "stale_source"

    if em_status == "暂不销售":
        if official_channel == "all_channels":
            return "天天基金渠道不代销；官方全渠道申购规则独立记录", "channel_difference"
        is_direct = (official_channel in {"direct_online", "direct"}
                     or official_source == SOURCE_EFUNDS)
        if is_direct:
            return "天天基金渠道不代销；网上直销规则独立适用", "channel_difference"
        return "天天基金渠道不代销；官网规则渠道口径未标明", "scope_uncertain"

    if official_channel == "all_channels":
        same = (
            em_status == official_status == "暂停申购"
            or (em_status == official_status and em_limit == official_limit)
        )
        if same:
            return "全渠道规则与天天基金一致", "same"
        return "全渠道规则与天天基金展示不一致", "conflict"

    is_direct = (official_channel in {"direct_online", "direct"}
                 or official_source == SOURCE_EFUNDS)
    same = (
        em_status == official_status == "暂停申购"
        or (em_status == official_status and em_limit == official_limit)
    )
    if is_direct:
        if same:
            return "代销与网上直销数值一致，但渠道独立", "channel_consistent"
        if (em_status == official_status == "限大额"
                and em_limit is None and official_limit is not None):
            return "天天基金未披露金额；网上直销另有额度", "channel_difference"
        if em_status == official_status == "限大额":
            return "代销与网上直销额度不同", "channel_difference"
        return "代销与网上直销状态不同", "channel_difference"

    if official_channel == "distributor":
        if same:
            return "同一代销渠道规则一致", "same"
        return "同一代销渠道来源不一致", "conflict"

    if same:
        return "规则数值一致；官网信息未标明销售渠道", "scope_uncertain"
    if (em_status == official_status == "限大额"
            and em_limit is None and official_limit is not None):
        return "天天基金未披露金额；官网规则渠道口径未标明", "scope_uncertain"
    if em_status == official_status == "限大额":
        return "两来源额度不同；官网规则渠道口径未标明", "scope_uncertain"
    return "两来源规则不同；官网规则渠道口径未标明", "scope_uncertain"


def _announcement_join(alias="oa"):
    return (
        f"LEFT JOIN published_official_announcements {alias} ON {alias}.fund_code=f.code "
        f"AND {alias}.relevant=1 AND {alias}.id=(SELECT id FROM published_official_announcements "
        f"WHERE fund_code=f.code AND relevant=1 ORDER BY announcement_date DESC,id DESC LIMIT 1)"
    )


def _change_type(cur_status, prev_status, is_anomaly=0):
    """根据前后申购状态判定变化类型(用于近期变化看板分类着色)。"""
    if cur_status == "暂不销售" and prev_status != "暂不销售":
        ct = "停售"
    elif prev_status == "暂不销售" and cur_status != "暂不销售":
        ct = "恢复销售"
    elif cur_status == "暂停申购" and prev_status != "暂停申购":
        ct = "暂停"
    elif prev_status == "暂停申购" and cur_status != "暂停申购":
        ct = "恢复"
    elif cur_status == prev_status == "限大额":
        ct = "限额调整"
    elif cur_status != prev_status:
        ct = "状态切换"
    else:
        ct = "变化"
    if is_anomaly:
        ct += "+异常"
    return ct


def _previous_weekday(day):
    day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def _expected_main_run(now=None):
    """返回北京时间下最近一个应完成的主源调度点（工作日 10:05-15:05）。"""
    current = now or datetime.now(BJT)
    if current.tzinfo is not None:
        current = current.astimezone(BJT).replace(tzinfo=None)
    run_day = current.date()
    if run_day.weekday() >= 5:
        run_day = _previous_weekday(run_day)
        return datetime.combine(run_day, datetime.min.time()).replace(hour=15, minute=5)
    if (current.hour, current.minute) < (10, 5):
        run_day = _previous_weekday(run_day)
        return datetime.combine(run_day, datetime.min.time()).replace(hour=15, minute=5)
    hour = min(current.hour, 15)
    if current.hour <= 15 and current.minute < 5:
        hour -= 1
    return datetime.combine(run_day, datetime.min.time()).replace(hour=hour, minute=5)


def _stale_cutoff(now=None):
    """按调度预期而非库内最新记录计算过期线，能识别整套采集器停摆。"""
    return (_expected_main_run(now) - timedelta(
        minutes=STALE_THRESHOLD_MINUTES
    )).isoformat(timespec="seconds")


_ETF_SORTS = {
    "amount_desc": "q.amount IS NULL, q.amount DESC, m.code",
    "change_desc": "q.change_pct IS NULL, q.change_pct DESC, m.code",
    "change_asc": "q.change_pct IS NULL, q.change_pct ASC, m.code",
    "code_asc": "m.code ASC",
}

_ETF_ITEM_COLUMNS = (
    "m.code,m.short_name AS name,m.official_name,m.exchange,m.tracking_target,"
    "m.tracking_target_id,t.display_name AS tracking_target_name,m.manager,"
    "m.listing_date,m.confirmation,m.source AS metadata_source,m.source_url,"
    "q.source,q.price,q.previous_close,q.change_pct,q.amount,q.iopv,q.iopv_origin,"
    "q.premium_pct,q.security_status,q.raw_phase_code,q.quote_at,q.price_at,q.iopv_at,"
    "COALESCE(q.is_stale,0) AS is_stale"
)


def _etf_timestamps_match(price_at, iopv_at, *, max_skew_seconds=60):
    if not price_at or not iopv_at:
        return False
    try:
        price_time = datetime.fromisoformat(price_at)
        iopv_time = datetime.fromisoformat(iopv_at)
    except (TypeError, ValueError):
        return False
    return abs((price_time - iopv_time).total_seconds()) <= max_skew_seconds


def _etf_item(row, *, market_session=None, market_now=None):
    item = dict(row)
    current = market_now or _now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=BJT)
    else:
        current = current.astimezone(BJT)
    item["source_name"] = SOURCE_DISPLAY.get(item.get("source"), item.get("source"))
    item["observed_at"] = item.get("quote_at")
    item["effective_at"] = item.get("quote_at")
    item["freshness"] = source_freshness(
        item.get("source"), item.get("quote_at"), domain="etf",
        explicitly_stale=bool(item.get("is_stale")),
        now=current,
    )
    if item.get("price") is None:
        item["premium_quality"] = "missing_price"
    elif item.get("iopv") is None:
        item["premium_quality"] = "missing_iopv"
    elif item["freshness"] != "fresh":
        item["premium_quality"] = "stale"
    elif not item.get("price_at") or not item.get("iopv_at"):
        item["premium_quality"] = "timestamp_missing"
    elif not _etf_timestamps_match(item.get("price_at"), item.get("iopv_at")):
        item["premium_quality"] = "timestamp_mismatch"
    elif item.get("premium_pct") is None:
        item["premium_quality"] = "unavailable"
    else:
        item["premium_quality"] = "reliable"
    item["premium_reliable"] = (
        item.get("premium_pct") is not None
        and item["premium_quality"] == "reliable"
    )
    item["premium_snapshot_match"] = _etf_timestamps_match(
        item.get("price_at"), item.get("iopv_at")
    )
    if not item["premium_reliable"]:
        item["premium_pct"] = None
    item["premium_display"] = (
        item.get("premium_pct") if item["premium_reliable"] else "暂无可靠数据"
    )
    premium = item.get("premium_pct")
    if not item["premium_reliable"]:
        item["premium_risk_level"] = "unavailable"
    elif premium >= 10:
        item["premium_risk_level"] = "critical"
    elif premium >= 5:
        item["premium_risk_level"] = "high"
    elif premium >= 2:
        item["premium_risk_level"] = "watch"
    else:
        item["premium_risk_level"] = "normal"
    item["premium_risk_note"] = "高溢价意味着二级市场买入成本可能明显高于基金份额参考净值"
    item["iopv_note"] = "IOPV 为行情快照中的基金份额参考净值"
    scheduled_session = market_session or _market_session(current)
    try:
        quote_time = datetime.fromisoformat(item.get("quote_at") or "")
        if quote_time.tzinfo is None:
            quote_time = quote_time.replace(tzinfo=BJT)
        else:
            quote_time = quote_time.astimezone(BJT)
    except (TypeError, ValueError):
        quote_time = None
    session_confirmed = (
        item["freshness"] == "fresh"
        and quote_time is not None
        and quote_time.date() == current.date()
    )
    item["scheduled_market_session"] = scheduled_session
    confirmation_required = scheduled_session != "closed"
    item["market_session_quality"] = (
        "confirmed" if session_confirmed
        else "unconfirmed" if confirmation_required
        else "scheduled"
    )
    item["market_session"] = (
        "unconfirmed"
        if confirmation_required and not session_confirmed
        else scheduled_session
    )
    target_id = item.get("tracking_target_id")
    item["tracking_target_url"] = f"/targets/{target_id}" if target_id else None
    return item


def _premium_sort_key(item, *, descending):
    reliable_rank = 0 if item.get("premium_reliable") else 1
    premium = item.get("premium_pct")
    if premium is None:
        premium_rank = 0
    else:
        premium_rank = -premium if descending else premium
    return reliable_rank, premium_rank, item.get("code") or ""


def _attach_etf_risk_announcements(conn, items):
    codes = [item["code"] for item in items]
    if not codes:
        return
    placeholders = ",".join("?" for _ in codes)
    rows = conn.execute(
        "SELECT code,title,announcement_date,url,category,source,fetched_at "
        "FROM published_etf_announcements "
        f"WHERE code IN ({placeholders}) AND category IN ('risk','suspension') "
        "ORDER BY announcement_date DESC,source_key DESC",
        codes,
    ).fetchall()
    latest_risk = {}
    latest_status = {}
    for row in rows:
        announcement = dict(row)
        if row["category"] == "risk":
            latest_risk.setdefault(row["code"], announcement)
        elif row["category"] == "suspension":
            latest_status.setdefault(row["code"], announcement)
    for item in items:
        item["risk_announcement"] = latest_risk.get(item["code"])
        item["status_announcement"] = latest_status.get(item["code"])


@app.get("/api/etfs")
@snapshot_response("etf")
def list_etfs(q: str = Query(default=""),
              exchange: str = Query(default="", pattern="^(|SSE|SZSE)$"),
              tracking_target: str = Query(default=""),
              sort: str = Query(default="premium_risk_desc"),
              limit: int = Query(default=20, ge=1, le=100),
              offset: int = Query(default=0, ge=0)):
    """正式标识范围内的场内 QDII ETF 当前行情。"""
    q = q if isinstance(q, str) else ""
    exchange = exchange if isinstance(exchange, str) else ""
    tracking_target = tracking_target if isinstance(tracking_target, str) else ""
    sort = sort if isinstance(sort, str) else "premium_risk_desc"
    market_now = _now()
    market_session = _market_session(market_now)
    filters = ["m.active=1"]
    params = []
    if q:
        filters.append(
            "(m.code LIKE ? OR m.short_name LIKE ? OR m.official_name LIKE ?)"
        )
        keyword = f"%{q}%"
        params.extend([keyword, keyword, keyword])
    if exchange in {"SSE", "SZSE"}:
        filters.append("m.exchange=?")
        params.append(exchange)
    if tracking_target:
        target_id = canonical_target_id(tracking_target)
        if target_id:
            filters.append("m.tracking_target_id=?")
            params.append(target_id)
        else:
            filters.append("m.tracking_target=?")
            params.append(tracking_target)
    where = " AND ".join(filters)
    with get_read_conn() as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM published_etf_metadata m "
            f"WHERE {where}", params,
        ).fetchone()[0]
        if sort in {"premium_risk_desc", "premium_desc", "premium_asc"}:
            all_rows = conn.execute(
                f"SELECT {_ETF_ITEM_COLUMNS} FROM published_etf_metadata m "
                "LEFT JOIN tracking_targets t ON t.id=m.tracking_target_id "
                "LEFT JOIN published_etf_quotes q ON q.code=m.code "
                f"WHERE {where}", params,
            ).fetchall()
            all_items = [
                _etf_item(
                    row, market_session=market_session, market_now=market_now,
                ) for row in all_rows
            ]
            all_items.sort(key=lambda item: _premium_sort_key(
                item, descending=sort != "premium_asc",
            ))
            items = all_items[offset:offset + limit]
        else:
            rows = conn.execute(
                f"SELECT {_ETF_ITEM_COLUMNS} FROM published_etf_metadata m "
                "LEFT JOIN tracking_targets t ON t.id=m.tracking_target_id "
                "LEFT JOIN published_etf_quotes q ON q.code=m.code "
                f"WHERE {where} ORDER BY {_ETF_SORTS.get(sort, _ETF_SORTS['code_asc'])} "
                "LIMIT ? OFFSET ?",
                params + [limit, offset],
            ).fetchall()
            items = [
                _etf_item(
                    row, market_session=market_session, market_now=market_now,
                ) for row in rows
            ]
        _attach_etf_risk_announcements(conn, items)
        targets = [row[0] for row in conn.execute(
            "SELECT DISTINCT COALESCE(t.display_name,m.tracking_target) AS target_name "
            "FROM published_etf_metadata m "
            "LEFT JOIN tracking_targets t ON t.id=m.tracking_target_id "
            "WHERE m.active=1 AND m.tracking_target IS NOT NULL "
            "AND m.tracking_target!='' ORDER BY target_name"
        ).fetchall()]
    return {
        "total_count": total,
        "limit": limit,
        "offset": offset,
        "items": items,
        "filters": {"exchanges": ["SSE", "SZSE"], "tracking_targets": targets},
        "quote_times": [f"{clock:%H:%M}" for clock in ETF_QUOTE_TIMES],
        "disclaimer": "IOPV 仅为基金份额参考净值；本页展示客观行情，不构成买卖建议。",
    }


@app.get("/api/etfs/{code}")
@snapshot_response("etf")
def etf_detail(code: str = Path(pattern=r"^\d{6}$")):
    """单只 ETF 资料、最近30个交易日、同标的产品和官方公告。"""
    market_now = _now()
    market_session = _market_session(market_now)
    with get_read_conn() as conn:
        row = conn.execute(
            f"SELECT {_ETF_ITEM_COLUMNS} "
            "FROM published_etf_metadata m "
            "LEFT JOIN tracking_targets t ON t.id=m.tracking_target_id "
            "LEFT JOIN published_etf_quotes q ON q.code=m.code "
            "WHERE m.code=? AND m.active=1",
            (code,),
        ).fetchone()
        if row is None:
            return JSONResponse({"error": "ETF 不存在"}, status_code=404)
        product = _etf_item(
            row, market_session=market_session, market_now=market_now,
        )
        history = [dict(item) for item in conn.execute(
            "SELECT trade_date,close_price AS price,iopv,premium_pct,amount,source,quote_at "
            "FROM published_etf_daily WHERE code=? ORDER BY trade_date DESC LIMIT 30", (code,)
        ).fetchall()]
        peers = []
        if product.get("tracking_target_id"):
            peers = [_etf_item(
                item, market_session=market_session, market_now=market_now,
            ) for item in conn.execute(
                f"SELECT {_ETF_ITEM_COLUMNS} "
                "FROM published_etf_metadata m "
                "LEFT JOIN tracking_targets t ON t.id=m.tracking_target_id "
                "LEFT JOIN published_etf_quotes q ON q.code=m.code WHERE m.active=1 "
                "AND m.tracking_target_id=? AND m.code!=? "
                "ORDER BY q.amount IS NULL,q.amount DESC",
                (product["tracking_target_id"], code),
            ).fetchall()]
        announcements = [dict(item) for item in conn.execute(
            "SELECT title,announcement_date,url,category,source,fetched_at "
            "FROM published_etf_announcements WHERE code=? "
            "ORDER BY announcement_date DESC,source_key DESC LIMIT 50", (code,)
        ).fetchall()]
        for item in announcements:
            item["observed_at"] = item.get("fetched_at")
            item["effective_at"] = item.get("announcement_date")
            item["freshness"] = source_freshness(
                item.get("source"), item.get("fetched_at"), domain="etf"
            )
    return {
        "product": product,
        "history": list(reversed(history)),
        "peers": peers,
        "announcements": announcements,
        "disclaimer": "IOPV 为基金份额参考净值，折溢价按同一来源的行情快照计算。",
    }


@app.get("/api/targets/{slug}")
def target_detail(slug: str = Path(pattern=r"^[a-z0-9-]+$")):
    """标准跟踪标的下的场外份额与场内 ETF 联合视图。"""
    market_now = _now()
    market_session = _market_session(market_now)
    with snapshot_read("qdii") as (conn, _):
        target_row = conn.execute(
            "SELECT id,slug,display_name,aliases_json FROM tracking_targets WHERE slug=?",
            (slug,),
        ).fetchone()
        if target_row is None:
            return JSONResponse({"error": "跟踪标的不存在"}, status_code=404)
        target = dict(target_row)
        target["aliases"] = json.loads(target.pop("aliases_json"))

        otc_rows = [dict(row) for row in conn.execute(
            "SELECT f.code,f.name,f.type,f.share_class,f.manager,"
            "q.subscribe_status,q.daily_limit_yuan,q.daily_limit_raw,"
            "q.purchase_status,q.sale_status,q.limit_state,q.observed_at,q.quality,"
            "COALESCE(q.is_anomaly,0) AS is_anomaly "
            "FROM published_qdii_funds f "
            "LEFT JOIN published_quota_current q ON q.fund_code=f.code "
            "AND q.source=? AND q.investor_type='individual' "
            "AND q.operation='subscription' "
            "WHERE f.tracking_target_id=? ORDER BY f.code",
            (SOURCE_EASTMONEY, target["id"]),
        ).fetchall()]
        official_map = _official_rules_for_codes(
            conn, [item["code"] for item in otc_rows],
        )
        for item in otc_rows:
            item["source"] = SOURCE_EASTMONEY
            item["source_name"] = SOURCE_DISPLAY[SOURCE_EASTMONEY]
            item["freshness"] = source_freshness(
                SOURCE_EASTMONEY, item.get("observed_at"), domain="qdii",
            )
            rules = official_map.get(item["code"], [])
            item["official_rules"] = rules
            item["official_direct_rule"] = _latest_official_direct_rule(rules)

        etfs = [_etf_item(
            row, market_session=market_session, market_now=market_now,
        ) for row in conn.execute(
            f"SELECT {_ETF_ITEM_COLUMNS} FROM published_etf_metadata m "
            "LEFT JOIN tracking_targets t ON t.id=m.tracking_target_id "
            "LEFT JOIN published_etf_quotes q ON q.code=m.code "
            "WHERE m.active=1 AND m.tracking_target_id=?",
            (target["id"],),
        ).fetchall()]
        etfs.sort(key=lambda item: _premium_sort_key(item, descending=True))
        _attach_etf_risk_announcements(conn, etfs)
        context = snapshot_context(conn)
    return {
        "target": target,
        "otc_funds": otc_rows,
        "etfs": etfs,
        "disclaimer": "场外申购规则与场内二级市场交易是不同渠道；本页不构成投资建议。",
        **context,
    }


@app.get("/api/qdii")
@snapshot_response("qdii")
def list_qdii(q: str = Query(default=""),
              quick: str = Query(default=""),
              purchase_status: str = Query(default=""),
              sale_status: str = Query(default=""),
              limit_state: str = Query(default=""),
              data_quality: str = Query(default=""),
              max_limit: int | None = Query(default=None, gt=0, le=100_000_000),
              share_class: str = Query(default=""),
              sort: str = Query(default="buyable"),
              limit: int = Query(default=20, ge=1, le=100),
              offset: int = Query(default=0, ge=0)):
    """个人场外人民币 QDII 列表及代销/基金公司官网当前信息。

    返回 total_count(匹配总数,不含分页)与 items(当前页)。
    max_limit 仅匹配天天基金在售、可申购且披露了明确单日金额的份额，
    并以人民币元为上限过滤；未披露额度和暂停申购不进入结果。
    """
    # 测试和 bootstrap 会直接调用端点函数；此时未显式传入的 FastAPI Query
    # 默认值不是字符串，先归一化为公开 API 的空筛选语义。
    purchase_status = purchase_status if isinstance(purchase_status, str) else ""
    sale_status = sale_status if isinstance(sale_status, str) else ""
    limit_state = limit_state if isinstance(limit_state, str) else ""
    data_quality = data_quality if isinstance(data_quality, str) else ""
    max_limit = max_limit if isinstance(max_limit, int) else None
    cutoff = _stale_cutoff()
    select_cols = (
        "f.code, f.name, f.type, f.currency, f.share_class, "
        "q.subscribe_status, q.daily_limit_yuan, q.daily_limit_raw, "
        "q.purchase_status, q.sale_status, q.limit_state, "
        "q.observed_at AS collected_at, q.is_anomaly, q.quality, q.channel, "
        "oa.title AS announcement_title, oa.announcement_date, oa.url AS announcement_url, "
        "CASE WHEN q.observed_at IS NULL THEN 0 WHEN q.observed_at < ? THEN 1 ELSE 0 END AS is_stale"
    )
    filters = [f"f.is_qdii=1 AND {_RMB_FILTER}"]
    filter_params = []
    if q:
        filters.append(
            "(f.code LIKE ? OR f.name LIKE ? OR f.pinyin LIKE ? OR f.pinyin_full LIKE ?)"
        )
        kw = f"%{q}%"
        filter_params += [kw, kw, kw.upper(), kw.upper()]
    quick_names = _QUICK_NAME_FILTERS.get(quick)
    if quick_names:
        filters.append("(" + " OR ".join("f.name LIKE ?" for _ in quick_names) + ")")
        filter_params += [f"%{name}%" for name in quick_names]
    elif quick:
        filters.append("0")
    for field, value, allowed in (
            ("purchase_status", purchase_status,
             {"purchasable", "suspended", "unknown"}),
            ("sale_status", sale_status, {"on_sale", "not_sold", "unknown"}),
            ("limit_state", limit_state,
             {"known_amount", "not_stated", "not_applicable", "unknown"})):
        if value in allowed:
            filters.append(f"q.{field}=?")
            filter_params.append(value)
    quality_filters = {
        "no_data": "q.subscribe_status IS NULL",
        "partial": "q.quality='partial'",
        "anomaly": "q.is_anomaly=1",
        "stale": "q.observed_at IS NOT NULL AND q.observed_at<?",
        "conflict": (
            "gf.subscribe_status IS NOT NULL AND gf.channel=q.channel AND "
            "(q.daily_limit_yuan IS NOT gf.daily_limit_yuan "
            "OR q.subscribe_status IS NOT gf.subscribe_status)"
        ),
        "valid": (
            "q.subscribe_status IS NOT NULL AND q.quality='confirmed' "
            "AND q.is_anomaly=0 AND q.observed_at>=? AND NOT "
            "(gf.subscribe_status IS NOT NULL AND gf.channel=q.channel AND "
            "(q.daily_limit_yuan IS NOT gf.daily_limit_yuan "
            "OR q.subscribe_status IS NOT gf.subscribe_status))"
        ),
    }
    if data_quality in quality_filters:
        filters.append(quality_filters[data_quality])
        if data_quality in {"stale", "valid"}:
            filter_params.append(cutoff)
    if max_limit is not None:
        filters.append(
            "q.purchase_status='purchasable' AND q.sale_status='on_sale' "
            "AND q.limit_state='known_amount' AND q.daily_limit_yuan<=?"
        )
        filter_params.append(max_limit)
    if share_class:
        sc = "-" if share_class == "无" else share_class
        filters.append("f.share_class=?")
        filter_params.append(sc)

    where_sql = " WHERE " + " AND ".join(filters)
    base = (f"FROM published_qdii_funds f {_latest_join(SOURCE_EASTMONEY)} "
            f"{_official_join('gf')} "
            f"{_announcement_join('oa')}" + where_sql)
    select_params = [SOURCE_EASTMONEY] + filter_params

    count_base = (f"FROM published_qdii_funds f {_latest_join(SOURCE_EASTMONEY)} "
                  f"{_official_join('gf')}" + where_sql)
    count_params = [SOURCE_EASTMONEY] + filter_params

    order = {
        "buyable": (
            "CASE WHEN q.purchase_status='purchasable' AND q.sale_status='on_sale' "
            "THEN 0 WHEN q.purchase_status='purchasable' THEN 1 "
            "WHEN q.purchase_status='suspended' THEN 2 ELSE 3 END, "
            "CASE q.limit_state WHEN 'known_amount' THEN 0 WHEN 'not_stated' THEN 1 "
            "ELSE 2 END, q.daily_limit_yuan DESC, f.code ASC"
        ),
        "limit_desc": f"{_LIMIT_DESC_KEY}, f.code ASC",
        "limit_asc": f"{_LIMIT_ASC_KEY}, f.code ASC",
        "code_asc": "f.code ASC",
        "name_asc": "f.name ASC, f.code ASC",
        "recent": "q.observed_at DESC, f.code ASC",
    }.get(sort, "f.code ASC")

    with get_read_conn() as conn:
        total_count = conn.execute(
            f"SELECT COUNT(DISTINCT f.code) {count_base}", count_params
        ).fetchone()[0]
        rows = [dict(r) for r in conn.execute(
            f"SELECT {select_cols} {base} ORDER BY {order} LIMIT ? OFFSET ?",
            [cutoff] + select_params + [limit, offset]).fetchall()]
        official_rule_map = _official_rules_for_codes(
            conn, [row["code"] for row in rows]
        )
    for row in rows:
        row["official_rules"] = official_rule_map.get(row["code"], [])
        for rule in row["official_rules"]:
            rule["comparison_note"], rule["comparison_kind"] = _comparison_note(
                row.get("subscribe_status"), row.get("daily_limit_yuan"),
                rule.get("subscribe_status"), rule.get("daily_limit_yuan"),
                rule.get("source"), rule.get("channel_scope"),
                rule.get("freshness"),
            )
        row["official_direct_rule"] = _latest_official_direct_rule(
            row["official_rules"]
        )
        primary_rule = (
            row["official_direct_rule"]
            or (row["official_rules"][0] if row["official_rules"] else None)
        )
        row["comparison_note"], row["comparison_kind"] = _comparison_note(
            row.get("subscribe_status"), row.get("daily_limit_yuan"),
            primary_rule.get("subscribe_status") if primary_rule else None,
            primary_rule.get("daily_limit_yuan") if primary_rule else None,
            primary_rule.get("source") if primary_rule else None,
            primary_rule.get("channel_scope") if primary_rule else None,
            primary_rule.get("freshness") if primary_rule else None,
        )
        row["observed_at"] = row.get("collected_at")
        row["effective_at"] = None
        row["freshness"] = "stale" if row.get("is_stale") else (
            "fresh" if row.get("collected_at") else "missing"
        )
        flags = []
        if row.get("is_anomaly"):
            flags.append("anomaly")
        if row.get("comparison_kind") == "conflict":
            flags.append("conflict")
        if row.get("is_stale"):
            flags.append("stale")
        if row.get("quality") == "partial":
            flags.append("partial")
        if not row.get("subscribe_status"):
            flags.append("no_data")
        if not flags:
            flags.append("valid")
        row["quality_flags"] = flags
        row["data_quality"] = flags[0]
    return {
        "total_count": total_count,
        "limit": limit,
        "offset": offset,
        "items": rows,
    }


@app.get("/api/quota/{code}")
@snapshot_response("qdii")
def fund_detail(code: str = Path(..., pattern=r"^\d{6}$")):
    """单基金最新额度 + 历史变化(最近50条)"""
    with get_read_conn() as conn:
        fund = conn.execute(
            f"SELECT * FROM published_qdii_funds f WHERE code=? AND f.is_qdii=1 AND {_RMB_FILTER}",
            (code,),
        ).fetchone()
        if not fund:
            return JSONResponse({"error": "基金不存在"}, status_code=404)
        history = conn.execute(
            "SELECT subscribe_status,purchase_status,sale_status,limit_state,"
            "daily_limit_yuan,daily_limit_raw,collected_at,is_anomaly,quality "
            "FROM published_quota_snapshots "
            "WHERE fund_code=? AND source=? ORDER BY collected_at DESC LIMIT 50",
            (code, SOURCE_EASTMONEY),
        ).fetchall()
        announcement = conn.execute(
            "SELECT title,announcement_date,url,source,fetched_at "
            "FROM published_official_announcements "
            "WHERE fund_code=? AND relevant=1 ORDER BY announcement_date DESC,id DESC LIMIT 1",
            (code,),
        ).fetchone()
        official_rules = _official_rules_for_codes(conn, [code]).get(code, [])
    if not announcement and official_rules:
        rule = official_rules[0]
        if rule.get("evidence_url"):
            announcement = {
                "title": rule.get("evidence_title"),
                "announcement_date": rule.get("announced_at"),
                "url": rule.get("evidence_url"),
                "source": rule.get("source"),
                "observed_at": rule.get("observed_at"),
                "effective_at": rule.get("effective_at"),
            }
    history_items = [dict(r) for r in history]
    for item in history_items:
        item["source"] = SOURCE_EASTMONEY
        item["observed_at"] = item.get("collected_at")
        item["effective_at"] = None
        item["freshness"] = source_freshness(
            SOURCE_EASTMONEY, item.get("collected_at"), domain="qdii"
        )
    announcement_item = dict(announcement) if announcement else None
    if announcement_item:
        announcement_item["observed_at"] = (
            announcement_item.get("fetched_at")
            or announcement_item.get("observed_at")
        )
        announcement_item["effective_at"] = (
            announcement_item.get("announcement_date")
            or announcement_item.get("effective_at")
        )
        announcement_item["freshness"] = source_freshness(
            announcement_item.get("source"),
            announcement_item.get("observed_at"), domain="qdii",
        )
    return {"fund": dict(fund), "history": history_items,
            "official_rules": official_rules,
            "announcement": announcement_item}


@app.get("/api/compare/{code}")
@snapshot_response("qdii")
def compare_sources(code: str = Path(..., pattern=r"^\d{6}$")):
    """单基金个人场外渠道额度对比、变化历史和官方公告证据。"""
    with get_read_conn() as conn:
        fund = conn.execute(
            f"SELECT * FROM published_qdii_funds f WHERE code=? AND f.is_qdii=1 AND {_RMB_FILTER}",
            (code,),
        ).fetchone()
        if not fund:
            return JSONResponse({"error": "基金不存在"}, status_code=404)
        current = conn.execute(
            "SELECT source,channel,subscribe_status,daily_limit_yuan,daily_limit_raw,"
            "purchase_status,sale_status,limit_state,"
            "observed_at AS collected_at,is_anomaly,quality FROM published_quota_current "
            "WHERE fund_code=? AND investor_type='individual' AND operation='subscription' "
            "ORDER BY observed_at DESC",
            (code,),
        ).fetchall()
        rows = conn.execute(
            "SELECT source,subscribe_status,purchase_status,sale_status,limit_state,"
            "daily_limit_yuan,daily_limit_raw,collected_at,is_anomaly,quality "
            "FROM published_quota_snapshots "
            "WHERE fund_code=? ORDER BY collected_at DESC LIMIT 100",
            (code,),
        ).fetchall()
        announcement = conn.execute(
            "SELECT title,announcement_date,url,source,fetched_at "
            "FROM published_official_announcements "
            "WHERE fund_code=? AND relevant=1 ORDER BY announcement_date DESC,id DESC LIMIT 1",
            (code,),
        ).fetchone()
        official_rules = _official_rules_for_codes(conn, [code]).get(code, [])
    latest = {r["source"]: dict(r) for r in current}
    for source, snap in latest.items():
        snap["observed_at"] = snap.get("collected_at")
        snap["effective_at"] = None
        snap["freshness"] = source_freshness(
            source, snap.get("collected_at"), domain="qdii"
        )
        snap["is_stale"] = int(snap["freshness"] == "stale")
    # 来源差异提示：明确区分渠道状态与仅公开额度的官网字段。
    em = latest.get(SOURCE_EASTMONEY)
    gf = _latest_official_direct_rule(official_rules)
    if gf is None and official_rules:
        gf = official_rules[0]
    gf_src = gf.get("source") if gf else None
    verdict, verdict_kind = _comparison_note(
        em.get("subscribe_status") if em else None,
        em.get("daily_limit_yuan") if em else None,
        gf.get("subscribe_status") if gf else None,
        gf.get("daily_limit_yuan") if gf else None,
        gf_src,
        gf.get("channel_scope") if gf else None,
        gf.get("freshness") if gf else None,
    )
    for rule in official_rules:
        rule["comparison_note"], rule["comparison_kind"] = _comparison_note(
            em.get("subscribe_status") if em else None,
            em.get("daily_limit_yuan") if em else None,
            rule.get("subscribe_status"), rule.get("daily_limit_yuan"),
            rule.get("source"), rule.get("channel_scope"),
            rule.get("freshness"),
        )
    if not announcement and official_rules:
        rule = official_rules[0]
        if rule.get("evidence_url"):
            announcement = {
                "title": rule.get("evidence_title"),
                "announcement_date": rule.get("announced_at"),
                "url": rule.get("evidence_url"),
                "source": rule.get("source"),
                "observed_at": rule.get("observed_at"),
                "effective_at": rule.get("effective_at"),
            }
    history_items = [dict(r) for r in rows]
    for item in history_items:
        item["observed_at"] = item.get("collected_at")
        item["effective_at"] = None
        item["freshness"] = source_freshness(
            item.get("source"), item.get("collected_at"), domain="qdii"
        )
    announcement_item = dict(announcement) if announcement else None
    if announcement_item:
        announcement_item["observed_at"] = (
            announcement_item.get("fetched_at")
            or announcement_item.get("observed_at")
        )
        announcement_item["effective_at"] = (
            announcement_item.get("announcement_date")
            or announcement_item.get("effective_at")
        )
        announcement_item["freshness"] = source_freshness(
            announcement_item.get("source"),
            announcement_item.get("observed_at"), domain="qdii",
        )
    return {"fund": dict(fund), "latest": latest, "verdict": verdict,
            "verdict_kind": verdict_kind,
            "history": history_items,
            "official_rules": official_rules,
            "announcement": announcement_item}


@app.get("/api/announcements")
@snapshot_response("qdii")
def list_announcements(q: str = Query(default=""),
                       limit: int = Query(default=50, ge=1, le=100),
                       offset: int = Query(default=0, ge=0)):
    """返回可追溯的申购相关官方公告元数据，不从标题猜测额度。"""
    filters = ["oa.relevant=1"]
    params = []
    if q:
        filters.append("(oa.fund_code LIKE ? OR f.name LIKE ? OR oa.title LIKE ?)")
        keyword = f"%{q}%"
        params.extend((keyword, keyword, keyword))
    where_sql = " WHERE " + " AND ".join(filters)
    base = "FROM published_official_announcements oa LEFT JOIN published_qdii_funds f ON f.code=oa.fund_code"
    with get_read_conn() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) {base}{where_sql}", params
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT oa.fund_code,f.name,oa.title,oa.announcement_date,oa.url,"
            f"oa.source,oa.fetched_at {base}{where_sql} "
            "ORDER BY oa.announcement_date DESC,oa.id DESC LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
    items = [dict(row) for row in rows]
    for item in items:
        item["observed_at"] = item.get("fetched_at")
        item["effective_at"] = item.get("announcement_date")
        item["freshness"] = source_freshness(
            item.get("source"), item.get("fetched_at"), domain="qdii"
        )
    return {"total_count": total, "limit": limit, "offset": offset,
            "items": items}


@app.get("/api/dashboard")
@snapshot_response("qdii")
def dashboard():
    """看板：明确额度 TOP + 30 天完整变化 + 异常(均限人民币非后端份额)。"""
    with get_read_conn() as conn:
        cutoff = _stale_cutoff()
        change_now = _now()
        if change_now.tzinfo is None:
            change_now = change_now.replace(tzinfo=BJT)
        else:
            change_now = change_now.astimezone(BJT)
        change_cutoff = (
            change_now - timedelta(days=30)
        ).replace(tzinfo=None).isoformat(timespec="seconds")
        top = conn.execute(
            f"SELECT f.code, f.name, f.share_class, q.subscribe_status, "
            f"q.daily_limit_yuan, q.daily_limit_raw, q.observed_at AS collected_at, "
            f"q.purchase_status,q.sale_status,q.limit_state,q.quality, "
            f"CASE WHEN q.observed_at IS NULL THEN 0 "
            f"WHEN q.observed_at < ? THEN 1 ELSE 0 END AS is_stale "
            f"FROM published_qdii_funds f {_latest_join(SOURCE_EASTMONEY)} "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} "
            f"AND q.purchase_status='purchasable' AND q.sale_status='on_sale' "
            f"AND q.limit_state='known_amount' AND q.daily_limit_yuan>0 "
            f"AND q.quality='confirmed' AND q.is_anomaly=0 AND q.observed_at>=? "
            f"ORDER BY q.daily_limit_yuan DESC,f.code LIMIT 20",
            (cutoff, SOURCE_EASTMONEY, cutoff),
        ).fetchall()

        changes = conn.execute(
            "WITH history AS ("
            "  SELECT q.fund_code,q.subscribe_status,q.daily_limit_yuan,"
            "         q.daily_limit_raw,q.is_anomaly,q.collected_at,"
            "         LAG(q.subscribe_status) OVER ("
            "           PARTITION BY q.fund_code ORDER BY q.collected_at,q.id"
            "         ) AS prev_status,"
            "         LAG(q.daily_limit_yuan) OVER ("
            "           PARTITION BY q.fund_code ORDER BY q.collected_at,q.id"
            "         ) AS prev_limit,"
            "         LAG(q.collected_at) OVER ("
            "           PARTITION BY q.fund_code ORDER BY q.collected_at,q.id"
            "         ) AS prev_collected_at "
            "  FROM published_quota_snapshots q "
            "  WHERE q.source=? AND q.investor_type='individual' "
            "    AND q.operation='subscription'"
            ") "
            f"SELECT f.code,f.name,f.share_class,"
            "history.subscribe_status AS cur_status,"
            "history.daily_limit_yuan AS cur_limit,"
            "history.prev_status,history.prev_limit,"
            "history.daily_limit_raw AS cur_limit_raw,"
            "history.is_anomaly AS cur_anomaly,history.collected_at "
            "FROM history JOIN published_qdii_funds f "
            "ON f.code=history.fund_code "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} "
            "AND history.prev_collected_at IS NOT NULL "
            "AND history.collected_at>=? "
            "AND (history.subscribe_status IS NOT history.prev_status "
            "     OR history.daily_limit_yuan IS NOT history.prev_limit) "
            "ORDER BY history.collected_at DESC,history.fund_code",
            (SOURCE_EASTMONEY, change_cutoff),
        ).fetchall()

        anomaly = conn.execute(
            f"SELECT f.code, f.name, f.share_class, q.subscribe_status, "
            f"q.daily_limit_yuan, q.daily_limit_raw, q.collected_at "
            f"FROM published_qdii_funds f JOIN published_quota_snapshots q ON q.fund_code=f.code "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} AND q.is_anomaly=1 "
            "ORDER BY q.collected_at DESC LIMIT 30"
        ).fetchall()

        # 来源差异：统一合并官网接口观测与公告正文规则，再按渠道口径解释。
        cross_funds = conn.execute(
            f"SELECT f.code,f.name,f.share_class,q.subscribe_status AS em_status,"
            f"q.daily_limit_yuan AS em_limit,q.observed_at AS collected_at "
            f"FROM published_qdii_funds f {_latest_join(SOURCE_EASTMONEY)} "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} "
            "AND q.subscribe_status IS NOT NULL ORDER BY f.code",
            (SOURCE_EASTMONEY,),
        ).fetchall()
        cross_rule_map = _official_rules_for_codes(
            conn, [row["code"] for row in cross_funds]
        )
    recent_changes = []
    for r in changes:
        d = dict(r)
        d["change_type"] = _change_type(
            d.get("cur_status"), d.get("prev_status"), d.get("cur_anomaly"))
        recent_changes.append(d)
    cross_check = []
    for r in cross_funds:
        d = dict(r)
        rules = cross_rule_map.get(d["code"], [])
        if not rules:
            continue
        official = _latest_official_direct_rule(rules) or rules[0]
        if (d.get("em_status") == official.get("subscribe_status")
                and d.get("em_limit") == official.get("daily_limit_yuan")):
            continue
        d.update({
            "official_source": official.get("source"),
            "official_channel": official.get("channel_scope"),
            "official_status": official.get("subscribe_status"),
            "official_limit": official.get("daily_limit_yuan"),
            "official_limit_raw": official.get("daily_limit_raw"),
            "official_effective_at": official.get("effective_at"),
            "official_announced_at": official.get("announced_at"),
            "official_observed_at": official.get("observed_at"),
            "official_freshness": official.get("freshness"),
            "official_evidence_type": official.get("evidence_type"),
            "official_evidence_kind": official.get("evidence_kind"),
            "official_verification_status": official.get("verification_status"),
            "official_rule_status": official.get("rule_status"),
            "official_evidence_url": official.get("evidence_url"),
        })
        d["comparison_note"], d["comparison_kind"] = _comparison_note(
            d.get("em_status"), d.get("em_limit"), d.get("official_status"),
            d.get("official_limit"), d.get("official_source"),
            d.get("official_channel"), d.get("official_freshness"))
        cross_check.append(d)
    return {
        "top_explicit_limits": [dict(r) for r in top],
        "recent_changes": recent_changes,
        "anomalies": [dict(r) for r in anomaly],
        "cross_check": cross_check,
    }


@app.get("/api/trends")
@snapshot_response("qdii")
def trends():
    """看板全局趋势：近 TREND_DAYS 天限额有变化的基金(Top TREND_TOP)的代销限额时间序列。

    用于看板折线图：一眼看出近期哪些场外 QDII 限额在波动。仅取 eastmoney 代销源。
    "有变化" = 同基金相邻快照的 subscribe_status 或 daily_limit_yuan 不同(NULL-safe)。
    """
    cutoff = (datetime.now() - timedelta(days=TREND_DAYS)).isoformat(timespec="seconds")
    with get_read_conn() as conn:
        # 1) 近 TREND_DAYS 天有变化的基金 + 变化次数
        changed = conn.execute(
            "SELECT cur.fund_code AS code, COUNT(*) AS change_count "
            "FROM published_quota_snapshots cur JOIN published_qdii_funds f ON f.code=cur.fund_code "
            "JOIN published_quota_snapshots prev ON prev.fund_code=cur.fund_code AND prev.source=cur.source "
            "  AND prev.collected_at=(SELECT MAX(collected_at) FROM published_quota_snapshots "
            "  WHERE fund_code=cur.fund_code AND source=cur.source AND collected_at<cur.collected_at) "
            f"WHERE cur.source=? AND cur.collected_at>=? AND f.is_qdii=1 AND {_RMB_FILTER} "
            "  AND (cur.subscribe_status IS NOT prev.subscribe_status "
            "       OR cur.daily_limit_yuan IS NOT prev.daily_limit_yuan) "
            "GROUP BY cur.fund_code ORDER BY change_count DESC LIMIT ?",
            (SOURCE_EASTMONEY, cutoff, TREND_TOP),
        ).fetchall()
        if not changed:
            return {"items": []}
        codes = [r["code"] for r in changed]
        # 2) 这些基金近 TREND_DAYS 天的代销快照时间序列
        placeholders = ",".join("?" * len(codes))
        rows = conn.execute(
            f"SELECT s.fund_code AS code, f.name, f.share_class, "
            f"s.collected_at, s.daily_limit_yuan, s.subscribe_status, s.is_anomaly "
            f"FROM published_quota_snapshots s JOIN published_qdii_funds f ON f.code=s.fund_code "
            f"WHERE s.source=? AND s.collected_at>=? AND f.is_qdii=1 AND {_RMB_FILTER} "
            f"AND s.fund_code IN ({placeholders}) "
            f"ORDER BY s.fund_code, s.collected_at",
            [SOURCE_EASTMONEY, cutoff] + codes,
        ).fetchall()
    by_code, meta = {}, {}
    for r in rows:
        c = r["code"]
        meta[c] = {"code": c, "name": r["name"], "share_class": r["share_class"]}
        by_code.setdefault(c, []).append({
            "t": r["collected_at"], "limit": r["daily_limit_yuan"],
            "status": r["subscribe_status"], "anomaly": r["is_anomaly"],
        })
    items = []
    for r in changed:
        c = r["code"]
        m = meta.get(c, {"code": c, "name": c, "share_class": ""})
        m["change_count"] = r["change_count"]
        m["points"] = by_code.get(c, [])
        items.append(m)
    return {"items": items}


@app.get("/api/stats")
@snapshot_response("qdii")
def stats():
    with get_read_conn() as conn:
        version_context = snapshot_context(conn)
        source_context = version_context["qdii_source_as_of"]
        stale_cutoff = _stale_cutoff()
        total_qdii = conn.execute(
            f"SELECT COUNT(*) FROM published_qdii_funds f WHERE f.is_qdii=1 AND {_RMB_FILTER}").fetchone()[0]
        # 主源(代销)最近成功时间:反映主列表数据真实新鲜度,不再取全库跨源 MAX
        latest = conn.execute(
            f"SELECT MAX(q.observed_at) FROM published_quota_current q JOIN published_qdii_funds f ON f.code=q.fund_code "
            f"WHERE q.source=? AND f.is_qdii=1 AND {_RMB_FILTER}",
            (SOURCE_EASTMONEY,)).fetchone()[0]
        # 各源覆盖数与最近成功时间(按时间降序),用于展示采集健康度
        src_rows = conn.execute(
            f"SELECT q.source, COUNT(DISTINCT q.fund_code) AS count, MAX(q.observed_at) AS latest "
            f"FROM published_quota_current q JOIN published_qdii_funds f ON f.code=q.fund_code "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} "
            f"GROUP BY q.source ORDER BY latest DESC").fetchall()
        official_src_rows = conn.execute(
            f"SELECT r.source,COUNT(DISTINCT r.fund_code) AS count,"
            f"MAX(r.observed_at) AS latest FROM published_official_quota_rules r "
            f"JOIN published_qdii_funds f ON f.code=r.fund_code "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} GROUP BY r.source"
        ).fetchall()
        # 各源最近一次采集运行记录(成功/失败数),取每个 task 的最新一条
        run_rows = conn.execute(
            "SELECT task, status, success, no_data, fail, finished_at FROM collect_log cl "
            "WHERE id = (SELECT MAX(id) FROM collect_log WHERE task = cl.task)").fetchall()
        dist = conn.execute(
            f"SELECT COALESCE(q.subscribe_status,'无数据') AS subscribe_status, COUNT(*) AS c "
            f"FROM published_qdii_funds f {_latest_join(SOURCE_EASTMONEY)} "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} "
            "GROUP BY COALESCE(q.subscribe_status,'无数据') ORDER BY c DESC",
            (SOURCE_EASTMONEY,),
        ).fetchall()
        purchase_dist = conn.execute(
            f"SELECT COALESCE(q.purchase_status,'unknown') AS value,COUNT(*) AS c "
            f"FROM published_qdii_funds f {_latest_join(SOURCE_EASTMONEY)} "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} GROUP BY value ORDER BY c DESC",
            (SOURCE_EASTMONEY,),
        ).fetchall()
        limit_dist = conn.execute(
            f"SELECT COALESCE(q.limit_state,'unknown') AS value,COUNT(*) AS c "
            f"FROM published_qdii_funds f {_latest_join(SOURCE_EASTMONEY)} "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} GROUP BY value ORDER BY c DESC",
            (SOURCE_EASTMONEY,),
        ).fetchall()
        cls = conn.execute(
            f"SELECT f.share_class, COUNT(*) AS c FROM published_qdii_funds f "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} GROUP BY f.share_class ORDER BY c DESC"
        ).fetchall()
        announcement_stats = conn.execute(
            "SELECT COUNT(*),MAX(announcement_date) FROM published_official_announcements WHERE relevant=1"
        ).fetchone()
    run_by_source = {_TASK_TO_SOURCE.get(r["task"]): r for r in run_rows}
    source_summary = {r["source"]: dict(r) for r in src_rows}
    for r in official_src_rows:
        current = source_summary.get(r["source"])
        if current:
            current["count"] = max(current["count"], r["count"])
        else:
            source_summary[r["source"]] = dict(r)
    sources = []
    for r in sorted(
        source_summary.values(), key=lambda item: item["latest"] or "", reverse=True
    ):
        run = run_by_source.get(r["source"])
        source_time = source_context.get(r["source"], {})
        sources.append({
            "source": r["source"],
            "display_name": SOURCE_DISPLAY.get(r["source"], r["source"]),
            "count": r["count"],
            "latest": r["latest"],
            "observed_at": source_time.get("observed_at") or r["latest"],
            "effective_at": source_time.get("effective_at"),
            "freshness": source_time.get("freshness") or source_freshness(
                r["source"], r["latest"], domain="qdii"
            ),
            "last_run": ({"status": run["status"], "success": run["success"],
                          "no_data": run["no_data"], "fail": run["fail"],
                          "finished_at": run["finished_at"]}
                         if run else None),
        })
    return {
        "total_qdii": total_qdii,
        "latest_collect": latest,
        "expected_main_run": _expected_main_run().isoformat(timespec="seconds"),
        "main_is_stale": not latest or latest < stale_cutoff,
        "sources": sources,
        "status_dist": [dict(r) for r in dist],
        "purchase_status_dist": [dict(r) for r in purchase_dist],
        "limit_state_dist": [dict(r) for r in limit_dist],
        "share_class_dist": [dict(r) for r in cls],
        "official_announcements": announcement_stats[0],
        "latest_announcement": announcement_stats[1],
    }


@app.get("/api/bootstrap")
@snapshot_response("qdii")
def bootstrap():
    """一次返回首页首屏数据，减少公网往返与重复鉴权。"""
    return {
        "stats": stats(),
        "dashboard": dashboard(),
        "qdii": list_qdii(
            q="", quick="", share_class="",
            purchase_status="", sale_status="", limit_state="", data_quality="",
            max_limit=None, sort="buyable", limit=20, offset=0,
        ),
    }


@app.get("/api/version")
def dataset_version():
    """返回产品组合版本以及 QDII/ETF 各自的当前发布版本。"""
    context = snapshot_context()
    return {
        "dataset_version": context["dataset_version"],
        "qdii_snapshot_id": context["qdii_snapshot_id"],
        "qdii_as_of": context["qdii_as_of"],
        "qdii_source_as_of": context["qdii_source_as_of"],
        "etf_snapshot_id": context["etf_snapshot_id"],
        "etf_as_of": context["etf_as_of"],
        "etf_source_as_of": context["etf_source_as_of"],
    }


@app.get("/health/live")
def health_live():
    return {"status": "ok"}


@app.get("/health/ready")
def health_ready():
    try:
        with get_read_conn() as conn:
            conn.execute("SELECT 1").fetchone()
            funds = conn.execute(
                f"SELECT COUNT(*) FROM published_qdii_funds f WHERE f.is_qdii=1 AND {_RMB_FILTER}"
            ).fetchone()[0]
        return {"status": "ready", "otc_qdii_funds": funds}
    except Exception:
        log.exception("readiness 检查失败")
        return JSONResponse({"status": "not_ready"}, status_code=503)


if __name__ == "__main__":
    import uvicorn
    # 监听地址可配: 容器内须 0.0.0.0 供反代容器访问;
    # 裸机部署经 Caddy 反代时应设 QDII_HOST=127.0.0.1, 仅本机可达, 不直接暴露公网
    host = os.getenv("QDII_HOST", "0.0.0.0")
    # Caddy 已提供脱敏访问日志；默认关闭重复的 Uvicorn access log，避免把
    # /api/qdii?q=... 中的搜索内容写入容器或 journal。开发时可显式开启。
    access_log = os.getenv("QDII_ACCESS_LOG", "0") == "1"
    uvicorn.run(app, host=host, port=8000, access_log=access_log)
