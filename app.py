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

import anyio

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fastapi import FastAPI, Query, Path, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

import analytics as site_analytics
from db import get_read_conn, init_db
from config import (
    SOURCE_EASTMONEY, SOURCE_GUANGFA, SOURCE_BOSERA, SOURCE_EFUNDS,
    SOURCE_DISPLAY, STALE_THRESHOLD_MINUTES, TREND_DAYS, TREND_TOP,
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
    title="QDII 额度雷达",
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
    lifespan=_lifespan,
)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
log = logging.getLogger(__name__)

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
    if path == "/api/qdii":
        return int(os.getenv("QDII_CACHE_LIST_TTL", "30"))
    if path == "/api/analytics/summary":
        return int(os.getenv("QDII_CACHE_ANALYTICS_TTL", "60"))
    if path.startswith("/api/quota/") or path.startswith("/api/compare/"):
        return int(os.getenv("QDII_CACHE_DETAIL_TTL", "60"))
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
    key = _cache_key(request) if ttl > 0 else None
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

# 常用指数快捷筛选。中文全称同时覆盖基金名称中的常见简称。
_QUICK_NAME_FILTERS = {
    "nasdaq100": ("纳斯达克100", "纳指100"),
    "nasdaq": ("纳斯达克", "纳指"),
    "sp500": ("标普500",),
    "sp": ("标普",),
}

# collect_log.task -> quota_current.source 映射(采集任务名 -> 数据源标识)
_TASK_TO_SOURCE = {
    "quota": SOURCE_EASTMONEY,
    "quota_gf": SOURCE_GUANGFA,
    "quota_bosera": SOURCE_BOSERA,
    "quota_efunds": SOURCE_EFUNDS,
}

# 按申购状态排序权重：开放申购 > 限大额 > 无数据 > 暂停/暂不销售 > 未知
_STATUS_ORDER = """
    CASE q.subscribe_status
        WHEN '开放申购' THEN 0
        WHEN '限大额'   THEN 1
        WHEN '无数据'   THEN 2
        WHEN '暂停申购' THEN 3
        WHEN '暂不销售' THEN 3
        ELSE 4 END
"""

# 可申购额度排序：开放申购视为未见明确上限；暂停/停售不是“0 元额度”，统一靠后；
# 无可信当前观测最后。有限额度低到高时，先展示真实的正数额度。
_LIMIT_ASC_KEY = (
    "CASE WHEN q.daily_limit_yuan > 0 THEN 0 "
    "WHEN q.subscribe_status='开放申购' THEN 1 "
    "WHEN q.subscribe_status IN ('暂停申购','暂不销售') THEN 2 ELSE 3 END, "
    "CASE WHEN q.daily_limit_yuan > 0 THEN q.daily_limit_yuan END ASC"
)
_LIMIT_DESC_KEY = (
    "CASE WHEN q.subscribe_status='开放申购' THEN 0 "
    "WHEN q.daily_limit_yuan > 0 THEN 1 "
    "WHEN q.subscribe_status IN ('暂停申购','暂不销售') THEN 2 ELSE 3 END, "
    "CASE WHEN q.daily_limit_yuan > 0 THEN q.daily_limit_yuan END DESC"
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


def _load_html_templates():
    templates = {}
    for name in ("index.html", "analytics.html", "privacy.html"):
        with open(os.path.join(BASE_DIR, "templates", name), encoding="utf-8") as f:
            templates[name] = re.sub(
                r"<script\b", '<script nonce="__CSP_NONCE__"', f.read()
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
        f"LEFT JOIN quota_current {alias} "
        f"ON {alias}.fund_code=f.code AND {alias}.source=? "
        f"AND {alias}.investor_type='individual' AND {alias}.operation='subscription'"
    )


def _official_join(alias="gf"):
    """JOIN 当前基金公司官网观测。

    易方达数据明确区分网上直销；广发、博时仅提供官网公开限额字段。
    一只基金只属一家公司，故当前只会匹配一个官网源。
    """
    return (
        f"LEFT JOIN quota_current {alias} "
        f"ON {alias}.fund_code=f.code AND {alias}.source!='eastmoney' "
        f"AND {alias}.investor_type='individual' "
        f"AND {alias}.operation='subscription'"
    )


def _comparison_note(em_status, em_limit, official_status, official_limit,
                     official_source=None, official_channel=None):
    """生成保守的跨来源说明，不把官网字段当作代销数据的补全或真值。"""
    if not em_status and not official_status:
        return "无数据", "neutral"
    if not em_status or not official_status:
        return "仅单一来源", "neutral"

    is_direct = (official_channel == "direct_online"
                 or official_source == SOURCE_EFUNDS)
    if em_status == "暂不销售":
        if is_direct:
            return "天天基金暂不销售；网上直销状态见右列", "different"
        return "天天基金暂不销售；官网规则未标明销售渠道", "uncertain"

    same = em_status == official_status and em_limit == official_limit
    if is_direct:
        if same:
            return "代销与网上直销规则一致", "same"
        if (em_status == official_status == "限大额"
                and em_limit is None and official_limit is not None):
            return "天天基金未披露金额；网上直销另有额度", "uncertain"
        if em_status == official_status == "限大额":
            return "代销与网上直销额度不同", "different"
        return "代销与网上直销状态不同", "different"

    if same:
        return "规则字段一致；官网信息未标明销售渠道", "uncertain"
    if (em_status == official_status == "限大额"
            and em_limit is None and official_limit is not None):
        return "天天基金未披露金额；官网额度不能补全代销", "uncertain"
    if em_status == official_status == "限大额":
        return "两来源额度不同；渠道/口径可能不同", "different"
    return "两来源规则不同；渠道/口径可能不同", "different"


def _announcement_join(alias="oa"):
    return (
        f"LEFT JOIN official_announcements {alias} ON {alias}.fund_code=f.code "
        f"AND {alias}.relevant=1 AND {alias}.id=(SELECT id FROM official_announcements "
        f"WHERE fund_code=f.code AND relevant=1 ORDER BY announcement_date DESC,id DESC LIMIT 1)"
    )


def _has_channel_sale_evidence(raw_text):
    """是否已取得天天基金产品页的渠道可售标记。"""
    text = raw_text or ""
    return ("fundIsSale=" in text
            or "天天基金渠道可售：" in text)


def _change_type(cur_status, prev_status, is_anomaly=0,
                 cur_raw_text=None, prev_raw_text=None):
    """根据前后申购状态判定变化类型(用于近期变化看板分类着色)。

    旧快照只有 F10 基金规则；新快照首次加入产品页渠道可售标记时，属于
    “首次确认渠道状态”，不能误称为刚刚发生的停售。
    """
    if (_has_channel_sale_evidence(cur_raw_text)
            and not _has_channel_sale_evidence(prev_raw_text)):
        ct = "首次确认渠道状态"
    elif cur_status == "暂不销售" and prev_status != "暂不销售":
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


def _stale_cutoff(conn):
    """主源本轮基准时间 − 过期阈值。早于此时间的观测视为本轮未成功采集。

    以主源 MAX(collected_at) 为基准而非当前时间:scheduler 仅交易时段每小时采一轮,
    用当前时间会在收盘/夜间把全库误判为过期。返回 ISO 字符串(可与 observed_at 字典序比较);
    主源无数据时返回 None(此时 CASE 中 < NULL 为假,is_stale 恒为 0)。
    """
    row = conn.execute(
        f"SELECT MAX(q.observed_at) FROM quota_current q JOIN funds f ON f.code=q.fund_code "
        f"WHERE q.source=? AND f.is_qdii=1 AND {_RMB_FILTER}",
        (SOURCE_EASTMONEY,)).fetchone()
    if not row or not row[0]:
        return None
    return (datetime.fromisoformat(row[0]) - timedelta(minutes=STALE_THRESHOLD_MINUTES)).isoformat(timespec="seconds")


@app.get("/api/qdii")
def list_qdii(q: str = Query(default=""),
              quick: str = Query(default=""),
              status: str = Query(default=""),
              share_class: str = Query(default=""),
              sort: str = Query(default="buyable"),
              limit: int = Query(default=20, ge=1, le=100),
              offset: int = Query(default=0, ge=0)):
    """个人场外人民币 QDII 列表及代销/基金公司官网当前信息。

    返回 total_count(匹配总数,不含分页)与 items(当前页);total 为 items 条数,向后兼容。
    """
    select_cols = (
        "f.code, f.name, f.type, f.currency, f.share_class, "
        "q.subscribe_status, q.daily_limit_yuan, q.daily_limit_raw, "
        "q.observed_at AS collected_at, q.is_anomaly, q.quality, "
        "gf.source AS gf_source, gf.channel AS gf_channel, gf.subscribe_status AS gf_status, "
        "gf.daily_limit_yuan AS gf_limit, gf.daily_limit_raw AS gf_limit_raw, "
        "gf.observed_at AS gf_observed_at, gf.quality AS gf_quality, "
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
    if status == "无数据":
        filters.append("q.subscribe_status IS NULL")
    elif status:
        filters.append("q.subscribe_status=?")
        filter_params.append(status)
    if share_class:
        sc = "-" if share_class == "无" else share_class
        filters.append("f.share_class=?")
        filter_params.append(sc)

    where_sql = " WHERE " + " AND ".join(filters)
    base = (f"FROM funds f {_latest_join(SOURCE_EASTMONEY)} "
            f"{_official_join('gf')} "
            f"{_announcement_join('oa')}" + where_sql)
    select_params = [SOURCE_EASTMONEY] + filter_params

    # COUNT 不读取返回列；无状态筛选时也不需要 quota_current。
    count_base = "FROM funds f "
    count_params = list(filter_params)
    if status:
        count_base += _latest_join(SOURCE_EASTMONEY) + " "
        count_params.insert(0, SOURCE_EASTMONEY)
    count_base += where_sql

    order = {
        "buyable": f"{_STATUS_ORDER}, q.daily_limit_yuan DESC, f.code ASC",
        "limit_desc": f"{_LIMIT_DESC_KEY}, f.code ASC",
        "limit_asc": f"{_LIMIT_ASC_KEY}, f.code ASC",
        "code_asc": "f.code ASC",
        "name_asc": "f.name ASC, f.code ASC",
        "recent": "q.observed_at DESC, f.code ASC",
    }.get(sort, f"{_STATUS_ORDER}, q.daily_limit_yuan DESC, f.code ASC")

    with get_read_conn() as conn:
        cutoff = _stale_cutoff(conn)
        total_count = conn.execute(
            f"SELECT COUNT(*) {count_base}", count_params
        ).fetchone()[0]
        rows = [dict(r) for r in conn.execute(
            f"SELECT {select_cols} {base} ORDER BY {order} LIMIT ? OFFSET ?",
            [cutoff] + select_params + [limit, offset]).fetchall()]
    for row in rows:
        row["comparison_note"], row["comparison_kind"] = _comparison_note(
            row.get("subscribe_status"), row.get("daily_limit_yuan"),
            row.get("gf_status"), row.get("gf_limit"),
            row.get("gf_source"), row.get("gf_channel"))
    return {
        "total": len(rows),
        "total_count": total_count,
        "limit": limit,
        "offset": offset,
        "items": rows,
    }


@app.get("/api/quota/{code}")
def fund_detail(code: str = Path(..., pattern=r"^\d{6}$")):
    """单基金最新额度 + 历史变化(最近50条)"""
    with get_read_conn() as conn:
        fund = conn.execute(
            f"SELECT * FROM funds f WHERE code=? AND f.is_qdii=1 AND {_RMB_FILTER}",
            (code,),
        ).fetchone()
        if not fund:
            return JSONResponse({"error": "基金不存在"}, status_code=404)
        history = conn.execute(
            "SELECT subscribe_status, daily_limit_yuan, daily_limit_raw, "
            "collected_at, is_anomaly FROM quota_snapshots "
            "WHERE fund_code=? AND source=? ORDER BY collected_at DESC LIMIT 50",
            (code, SOURCE_EASTMONEY),
        ).fetchall()
        announcement = conn.execute(
            "SELECT title,announcement_date,url FROM official_announcements "
            "WHERE fund_code=? AND relevant=1 ORDER BY announcement_date DESC,id DESC LIMIT 1",
            (code,),
        ).fetchone()
    return {"fund": dict(fund), "history": [dict(r) for r in history],
            "announcement": dict(announcement) if announcement else None}


@app.get("/api/compare/{code}")
def compare_sources(code: str = Path(..., pattern=r"^\d{6}$")):
    """单基金个人场外渠道额度对比、变化历史和官方公告证据。"""
    with get_read_conn() as conn:
        fund = conn.execute(
            f"SELECT * FROM funds f WHERE code=? AND f.is_qdii=1 AND {_RMB_FILTER}",
            (code,),
        ).fetchone()
        if not fund:
            return JSONResponse({"error": "基金不存在"}, status_code=404)
        current = conn.execute(
            "SELECT source,channel,subscribe_status,daily_limit_yuan,daily_limit_raw,"
            "observed_at AS collected_at,is_anomaly,quality FROM quota_current "
            "WHERE fund_code=? AND investor_type='individual' AND operation='subscription' "
            "ORDER BY observed_at DESC",
            (code,),
        ).fetchall()
        rows = conn.execute(
            "SELECT source, subscribe_status, daily_limit_yuan, daily_limit_raw, "
            "collected_at, is_anomaly FROM quota_snapshots "
            "WHERE fund_code=? ORDER BY collected_at DESC LIMIT 100",
            (code,),
        ).fetchall()
        announcement = conn.execute(
            "SELECT title,announcement_date,url FROM official_announcements "
            "WHERE fund_code=? AND relevant=1 ORDER BY announcement_date DESC,id DESC LIMIT 1",
            (code,),
        ).fetchone()
    latest = {r["source"]: dict(r) for r in current}
    # 来源差异提示：明确区分渠道状态与仅公开额度的官网字段。
    em = latest.get(SOURCE_EASTMONEY)
    gf, gf_src = None, None
    for src, snap in latest.items():
        if src != SOURCE_EASTMONEY:
            gf, gf_src = snap, src
            break
    verdict, verdict_kind = _comparison_note(
        em.get("subscribe_status") if em else None,
        em.get("daily_limit_yuan") if em else None,
        gf.get("subscribe_status") if gf else None,
        gf.get("daily_limit_yuan") if gf else None,
        gf_src,
        gf.get("channel") if gf else None,
    )
    return {"fund": dict(fund), "latest": latest, "verdict": verdict,
            "verdict_kind": verdict_kind,
            "history": [dict(r) for r in rows],
            "announcement": dict(announcement) if announcement else None}


@app.get("/api/dashboard")
def dashboard():
    """看板：可买额度 TOP + 近期变化 + 异常(均限人民币非后端份额)"""
    with get_read_conn() as conn:
        cutoff = _stale_cutoff(conn)
        top = conn.execute(
            f"SELECT f.code, f.name, f.share_class, q.subscribe_status, "
            f"q.daily_limit_yuan, q.daily_limit_raw, q.observed_at AS collected_at, "
            f"q.quality, CASE WHEN q.observed_at IS NULL THEN 0 "
            f"WHEN q.observed_at < ? THEN 1 ELSE 0 END AS is_stale "
            f"FROM funds f {_latest_join(SOURCE_EASTMONEY)} "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} "
            f"AND q.subscribe_status IN ('开放申购','限大额') "
            f"ORDER BY {_STATUS_ORDER}, q.daily_limit_yuan DESC LIMIT 20",
            (cutoff, SOURCE_EASTMONEY),
        ).fetchall()

        changes = conn.execute(
            f"SELECT f.code, f.name, f.share_class, "
            "cur.subscribe_status AS cur_status, cur.daily_limit_yuan AS cur_limit, "
            "prev.subscribe_status AS prev_status, prev.daily_limit_yuan AS prev_limit, "
            "cur.raw_text AS cur_raw_text, prev.raw_text AS prev_raw_text, "
            "cur.daily_limit_raw AS cur_limit_raw, cur.is_anomaly AS cur_anomaly, "
            "cur.collected_at "
            "FROM funds f "
            "JOIN quota_snapshots cur ON cur.fund_code=f.code AND cur.source=? "
            "  AND cur.collected_at=(SELECT MAX(collected_at) FROM quota_snapshots "
            "  WHERE fund_code=f.code AND source=?) "
            "JOIN quota_snapshots prev ON prev.fund_code=f.code AND prev.source=? "
            "  AND prev.collected_at=(SELECT MAX(collected_at) FROM quota_snapshots "
            "  WHERE fund_code=f.code AND source=? AND collected_at<cur.collected_at) "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} "
            "  AND (cur.subscribe_status IS NOT prev.subscribe_status "
            "       OR cur.daily_limit_yuan IS NOT prev.daily_limit_yuan) "
            "ORDER BY cur.collected_at DESC LIMIT 30",
            (SOURCE_EASTMONEY,) * 4,
        ).fetchall()

        anomaly = conn.execute(
            f"SELECT f.code, f.name, f.share_class, q.subscribe_status, "
            f"q.daily_limit_yuan, q.daily_limit_raw, q.collected_at "
            f"FROM funds f JOIN quota_snapshots q ON q.fund_code=f.code "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} AND q.is_anomaly=1 "
            "ORDER BY q.collected_at DESC LIMIT 30"
        ).fetchall()

        # 来源差异：天天基金代销与基金公司官网公开信息不同。
        cross = conn.execute(
            f"SELECT f.code, f.name, f.share_class, "
            f"q.subscribe_status AS em_status, q.daily_limit_yuan AS em_limit, "
            f"gf.source AS gf_source, gf.channel AS gf_channel, "
            f"gf.subscribe_status AS gf_status, gf.daily_limit_yuan AS gf_limit, "
            f"gf.daily_limit_raw AS gf_limit_raw, q.observed_at AS collected_at "
            f"FROM funds f {_latest_join(SOURCE_EASTMONEY)} "
            f"{_official_join('gf')} "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} "
            f"AND gf.subscribe_status IS NOT NULL "
            f"AND (q.daily_limit_yuan IS NOT gf.daily_limit_yuan "
            f"     OR q.subscribe_status IS NOT gf.subscribe_status) "
            f"ORDER BY f.code LIMIT 50",
            (SOURCE_EASTMONEY,),
        ).fetchall()
    recent_changes = []
    for r in changes:
        d = dict(r)
        d["change_type"] = _change_type(
            d.get("cur_status"), d.get("prev_status"), d.get("cur_anomaly"),
            d.get("cur_raw_text"), d.get("prev_raw_text"))
        d.pop("cur_raw_text", None)
        d.pop("prev_raw_text", None)
        recent_changes.append(d)
    cross_check = []
    for r in cross:
        d = dict(r)
        d["comparison_note"], d["comparison_kind"] = _comparison_note(
            d.get("em_status"), d.get("em_limit"), d.get("gf_status"),
            d.get("gf_limit"), d.get("gf_source"), d.get("gf_channel"))
        cross_check.append(d)
    return {
        "top_buyable": [dict(r) for r in top],
        "recent_changes": recent_changes,
        "anomalies": [dict(r) for r in anomaly],
        "cross_check": cross_check,
    }


@app.get("/api/trends")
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
            "FROM quota_snapshots cur JOIN funds f ON f.code=cur.fund_code "
            "JOIN quota_snapshots prev ON prev.fund_code=cur.fund_code AND prev.source=cur.source "
            "  AND prev.collected_at=(SELECT MAX(collected_at) FROM quota_snapshots "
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
            f"FROM quota_snapshots s JOIN funds f ON f.code=s.fund_code "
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
def stats():
    with get_read_conn() as conn:
        total_qdii = conn.execute(
            f"SELECT COUNT(*) FROM funds f WHERE f.is_qdii=1 AND {_RMB_FILTER}").fetchone()[0]
        # 主源(代销)最近成功时间:反映主列表数据真实新鲜度,不再取全库跨源 MAX
        latest = conn.execute(
            f"SELECT MAX(q.observed_at) FROM quota_current q JOIN funds f ON f.code=q.fund_code "
            f"WHERE q.source=? AND f.is_qdii=1 AND {_RMB_FILTER}",
            (SOURCE_EASTMONEY,)).fetchone()[0]
        # 各源覆盖数与最近成功时间(按时间降序),用于展示采集健康度
        src_rows = conn.execute(
            f"SELECT q.source, COUNT(DISTINCT q.fund_code) AS count, MAX(q.observed_at) AS latest "
            f"FROM quota_current q JOIN funds f ON f.code=q.fund_code "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} "
            f"GROUP BY q.source ORDER BY latest DESC").fetchall()
        # 各源最近一次采集运行记录(成功/失败数),取每个 task 的最新一条
        run_rows = conn.execute(
            "SELECT task, status, success, no_data, fail, finished_at FROM collect_log cl "
            "WHERE id = (SELECT MAX(id) FROM collect_log WHERE task = cl.task)").fetchall()
        dist = conn.execute(
            f"SELECT COALESCE(q.subscribe_status,'无数据') AS subscribe_status, COUNT(*) AS c "
            f"FROM funds f {_latest_join(SOURCE_EASTMONEY)} "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} "
            "GROUP BY COALESCE(q.subscribe_status,'无数据') ORDER BY c DESC",
            (SOURCE_EASTMONEY,),
        ).fetchall()
        cls = conn.execute(
            f"SELECT f.share_class, COUNT(*) AS c FROM funds f "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} GROUP BY f.share_class ORDER BY c DESC"
        ).fetchall()
        announcement_stats = conn.execute(
            "SELECT COUNT(*),MAX(announcement_date) FROM official_announcements WHERE relevant=1"
        ).fetchone()
    run_by_source = {_TASK_TO_SOURCE.get(r["task"]): r for r in run_rows}
    sources = []
    for r in src_rows:
        run = run_by_source.get(r["source"])
        sources.append({
            "source": r["source"],
            "display_name": SOURCE_DISPLAY.get(r["source"], r["source"]),
            "count": r["count"],
            "latest": r["latest"],
            "last_run": ({"status": run["status"], "success": run["success"],
                          "no_data": run["no_data"], "fail": run["fail"],
                          "finished_at": run["finished_at"]}
                         if run else None),
        })
    return {
        "total_qdii": total_qdii,
        "latest_collect": latest,
        "sources": sources,
        "status_dist": [dict(r) for r in dist],
        "share_class_dist": [dict(r) for r in cls],
        "official_announcements": announcement_stats[0],
        "latest_announcement": announcement_stats[1],
    }


@app.get("/api/bootstrap")
def bootstrap():
    """一次返回首页首屏数据，减少公网往返与重复鉴权。"""
    return {
        "stats": stats(),
        "dashboard": dashboard(),
        "trends": trends(),
        "qdii": list_qdii(
            q="", quick="", status="", share_class="",
            sort="buyable", limit=20, offset=0,
        ),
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
                f"SELECT COUNT(*) FROM funds f WHERE f.is_qdii=1 AND {_RMB_FILTER}"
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
