"""轻量第一方访问统计：无 Cookie，不持久化原始 IP 或完整 UA。"""
import hashlib
import hmac
import ipaddress
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from config import (
    ANALYTICS_ENABLED,
    ANALYTICS_GEO_PROVIDER,
    ANALYTICS_MMDB_PATH,
    ANALYTICS_SECRET,
)
from db import get_conn, get_read_conn

log = logging.getLogger(__name__)
SHANGHAI = ZoneInfo("Asia/Shanghai")
UNKNOWN = "unknown"
BOT_PATTERN = re.compile(
    r"bot|crawler|spider|slurp|headless|preview|facebookexternalhit|"
    r"bingpreview|curl/|wget/|python-requests|uptime|monitor",
    re.IGNORECASE,
)
SEARCH_DOMAINS = (
    "baidu.com", "bing.com", "google.com", "google.com.hk", "sogou.com",
    "so.com", "sm.cn", "duckduckgo.com",
)
SOCIAL_DOMAINS = (
    "weixin.qq.com", "mp.weixin.qq.com", "weibo.com", "zhihu.com",
    "douyin.com", "xiaohongshu.com", "t.co", "x.com",
)


@dataclass(frozen=True)
class GeoResult:
    country_code: str = UNKNOWN
    region_code: str = UNKNOWN
    region_name: str = "未知"


class GeoProvider:
    """地域解析接口；实现只能返回粗粒度国家和一级行政区。"""

    name = "none"

    def lookup(self, ip):
        del ip
        return GeoResult()

    def status(self):
        return {"provider": self.name, "ready": False, "database_updated_at": None}


class MaxMindGeoProvider(GeoProvider):
    name = "maxmind"

    def __init__(self, path):
        self.path = Path(path)
        self._reader = None
        self._mtime_ns = None
        self._warned = False

    def _open(self):
        try:
            stat = self.path.stat()
        except OSError:
            if not self._warned:
                log.warning("访问统计地域库不存在: %s；地域将记为未知", self.path)
                self._warned = True
            return None
        if self._reader is not None and self._mtime_ns == stat.st_mtime_ns:
            return self._reader
        try:
            import maxminddb

            new_reader = maxminddb.open_database(str(self.path))
        except Exception:
            # MMDB 损坏、依赖不可用或 mmap 失败都只能让地域降级，不能中断统计。
            log.exception("访问统计地域库加载失败: %s", self.path)
            return None
        old_reader = self._reader
        self._reader = new_reader
        self._mtime_ns = stat.st_mtime_ns
        self._warned = False
        if old_reader is not None:
            old_reader.close()
        return self._reader

    def lookup(self, ip):
        reader = self._open()
        if reader is None:
            return GeoResult()
        try:
            record = reader.get(str(ip)) or {}
        except Exception:
            log.warning("地域查询失败", exc_info=True)
            return GeoResult()
        country_code = str(
            (record.get("country") or {}).get("iso_code") or UNKNOWN
        ).upper()
        subdivisions = record.get("subdivisions") or []
        subdivision = subdivisions[0] if subdivisions else {}
        region_code = str(subdivision.get("iso_code") or UNKNOWN).upper()
        names = subdivision.get("names") or {}
        region_name = names.get("zh-CN") or names.get("en") or "未知"
        return GeoResult(country_code, region_code, str(region_name)[:64])

    def status(self):
        reader = self._open()
        updated = None
        if reader is not None:
            try:
                updated = datetime.fromtimestamp(
                    self.path.stat().st_mtime, SHANGHAI
                ).isoformat(timespec="seconds")
            except OSError:
                pass
        return {
            "provider": self.name,
            "ready": reader is not None,
            "database_updated_at": updated,
        }


def _build_geo_provider():
    if ANALYTICS_GEO_PROVIDER == "maxmind":
        return MaxMindGeoProvider(ANALYTICS_MMDB_PATH)
    return GeoProvider()


geo_provider = _build_geo_provider()


def _normalized_ip(value):
    """只接受合法 IP；作用域标识会被移除，原始文本不会落库。"""
    try:
        return ipaddress.ip_address(str(value).split("%", 1)[0])
    except ValueError:
        return None


def is_bot(user_agent):
    return not user_agent or bool(BOT_PATTERN.search(user_agent[:512]))


def device_type(user_agent):
    ua = (user_agent or "").lower()
    if "ipad" in ua or "tablet" in ua:
        return "tablet"
    if "mobile" in ua or "iphone" in ua or "android" in ua:
        return "mobile"
    if any(token in ua for token in ("windows", "macintosh", "linux", "cros")):
        return "desktop"
    return "other"


def _browser_family(user_agent):
    ua = (user_agent or "").lower()
    for token, family in (
        ("edg/", "edge"), ("opr/", "opera"), ("chrome/", "chrome"),
        ("firefox/", "firefox"), ("safari/", "safari"),
    ):
        if token in ua:
            return family
    return "other"


def visitor_hash(ip, user_agent, now):
    coarse_ua = f"{device_type(user_agent)}:{_browser_family(user_agent)}"
    message = f"{now:%Y-%m}|{ip.compressed}|{coarse_ua}".encode("utf-8")
    return hmac.new(
        ANALYTICS_SECRET.encode("utf-8"), message, hashlib.sha256
    ).hexdigest()


def _hostname(url):
    if not url:
        return None
    try:
        value = urlsplit(url)
    except ValueError:
        return None
    if value.scheme not in {"http", "https"}:
        return None
    try:
        return value.hostname.encode("idna").decode("ascii").lower()[:253]
    except (AttributeError, UnicodeError, ValueError):
        return None


def _matches_domain(host, domains):
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def classify_referrer(referrer, site_host):
    host = _hostname(referrer)
    if not referrer:
        return "direct", None
    if not host:
        return "unknown", None
    normalized_site = (site_host or "").split(":", 1)[0].lower()
    if host == normalized_site:
        return "internal", host
    if _matches_domain(host, SEARCH_DOMAINS):
        return "search", host
    if _matches_domain(host, SOCIAL_DOMAINS):
        return "social", host
    return "referral", host


def record_pageview(ip_value, user_agent, referrer, site_host, now=None):
    """持久化一次页面访问；返回是否记录及原因，绝不保存原始 IP/UA。"""
    if not ANALYTICS_ENABLED:
        return False, "disabled"
    if is_bot(user_agent):
        return False, "bot"
    ip = _normalized_ip(ip_value)
    if ip is None:
        return False, "invalid_ip"
    now = now or datetime.now(SHANGHAI)
    day = now.date().isoformat()
    observed_at = now.isoformat(timespec="seconds")
    hashed = visitor_hash(ip, user_agent, now)
    geo = geo_provider.lookup(ip)
    ref_group, ref_domain = classify_referrer(referrer, site_host)
    device = device_type(user_agent)

    with get_conn() as conn:
        inserted = conn.execute(
            "INSERT OR IGNORE INTO analytics_visitor_day "
            "(day,visitor_hash,country_code,region_code,region_name,referrer_group,"
            "referrer_domain,device_type,pageviews,first_seen_at,last_seen_at) "
            "VALUES (?,?,?,?,?,?,?,?,1,?,?)",
            (day, hashed, geo.country_code, geo.region_code, geo.region_name,
             ref_group, ref_domain, device, observed_at, observed_at),
        ).rowcount == 1
        if not inserted:
            previous = conn.execute(
                "SELECT country_code,region_code,region_name,pageviews "
                "FROM analytics_visitor_day WHERE day=? AND visitor_hash=?",
                (day, hashed),
            ).fetchone()
            country_code = previous["country_code"]
            region_code = previous["region_code"]
            region_name = previous["region_name"]
            old_dimensions = {}
            if country_code == UNKNOWN and geo.country_code != UNKNOWN:
                old_dimensions = {
                    "country": country_code,
                    "region": f"{country_code}|{region_code}|{region_name}",
                }
                country_code = geo.country_code
                region_code = geo.region_code
                region_name = geo.region_name
            elif (
                    country_code == geo.country_code
                    and region_name in {UNKNOWN, "未知"}
                    and geo.region_name not in {UNKNOWN, "未知"}):
                old_dimensions = {
                    "region": f"{country_code}|{region_code}|{region_name}",
                }
                region_code = geo.region_code
                region_name = geo.region_name
            conn.execute(
                "UPDATE analytics_visitor_day SET country_code=?,region_code=?,"
                "region_name=?,pageviews=pageviews+1,last_seen_at=? "
                "WHERE day=? AND visitor_hash=?",
                (country_code, region_code, region_name, observed_at, day, hashed),
            )
            # 地理库后来启用时，把当天该访客既有聚合从“未知”迁到已知地域。
            # 原始 IP 已经丢弃，只能在同一访客再次访问时完成这项升级。
            for dimension, old_value in old_dimensions.items():
                new_value = (
                    country_code if dimension == "country"
                    else f"{country_code}|{region_code}|{region_name}"
                )
                prior_pageviews = previous["pageviews"]
                conn.execute(
                    "UPDATE analytics_dimension_daily SET pageviews=pageviews-?,"
                    "visitors=visitors-1 WHERE day=? AND dimension=? AND value=?",
                    (prior_pageviews, day, dimension, old_value),
                )
                conn.execute(
                    "DELETE FROM analytics_dimension_daily WHERE day=? AND "
                    "dimension=? AND value=? AND pageviews<=0 AND visitors<=0",
                    (day, dimension, old_value),
                )
                conn.execute(
                    "INSERT INTO analytics_dimension_daily"
                    "(day,dimension,value,pageviews,visitors) VALUES (?,?,?,?,1) "
                    "ON CONFLICT(day,dimension,value) DO UPDATE SET "
                    "pageviews=pageviews+excluded.pageviews,"
                    "visitors=visitors+excluded.visitors",
                    (day, dimension, new_value, prior_pageviews),
                )
        stored = conn.execute(
            "SELECT country_code,region_code,region_name,referrer_group,"
            "referrer_domain,device_type FROM analytics_visitor_day "
            "WHERE day=? AND visitor_hash=?", (day, hashed)
        ).fetchone()
        new_visitor = 1 if inserted else 0
        conn.execute(
            "INSERT INTO analytics_daily(day,pageviews,visitors) VALUES (?,1,?) "
            "ON CONFLICT(day) DO UPDATE SET pageviews=pageviews+1,"
            "visitors=visitors+excluded.visitors", (day, new_visitor)
        )
        dimensions = {
            "region": (
                f"{stored['country_code']}|{stored['region_code']}|{stored['region_name']}"
            ),
            "country": stored["country_code"],
            "referrer": stored["referrer_group"],
            "referrer_domain": stored["referrer_domain"] or UNKNOWN,
            "device": stored["device_type"],
        }
        conn.executemany(
            "INSERT INTO analytics_dimension_daily"
            "(day,dimension,value,pageviews,visitors) VALUES (?,?,?,1,?) "
            "ON CONFLICT(day,dimension,value) DO UPDATE SET "
            "pageviews=pageviews+1,visitors=visitors+excluded.visitors",
            [(day, key, value, new_visitor) for key, value in dimensions.items()],
        )
    return True, "recorded"


def _date_range(range_name, today):
    if range_name == "7d":
        return today - timedelta(days=6), today
    if range_name == "30d":
        return today - timedelta(days=29), today
    if range_name == "month":
        return today.replace(day=1), today
    raise ValueError("不支持的统计范围")


def _group_small(rows, minimum=5, limit=10):
    """低于最小 UV 的地域归入其他，避免暴露过细的小群体。"""
    result, other_pv, other_uv = [], 0, 0
    for row in rows:
        item = dict(row)
        if item["label"] in {UNKNOWN, "未知"}:
            result.append(item)
        elif item["uv"] < minimum or len(result) >= limit:
            other_pv += item["pv"]
            other_uv += item["uv"]
        else:
            result.append(item)
    if other_uv:
        result.append({"label": "其他", "pv": other_pv, "uv": other_uv})
    return result


def _complete_daily(rows, start, end):
    values = {row["day"]: dict(row) for row in rows}
    result = []
    cursor = start
    while cursor <= end:
        day = cursor.isoformat()
        result.append(values.get(day, {"day": day, "pv": 0, "uv": 0}))
        cursor += timedelta(days=1)
    return result


def summary(range_name="30d", now=None):
    now = now or datetime.now(SHANGHAI)
    today = now.date()
    start, end = _date_range(range_name, today)
    start_text, end_text = start.isoformat(), end.isoformat()
    month_start = today.replace(day=1).isoformat()
    with get_read_conn() as conn:
        today_row = conn.execute(
            "SELECT pageviews,visitors FROM analytics_daily WHERE day=?",
            (end_text,),
        ).fetchone()
        month_uv = conn.execute(
            "SELECT COUNT(DISTINCT visitor_hash) FROM analytics_visitor_day "
            "WHERE day BETWEEN ? AND ?", (month_start, end_text)
        ).fetchone()[0]
        range_uv = conn.execute(
            "SELECT COUNT(DISTINCT visitor_hash) FROM analytics_visitor_day "
            "WHERE day BETWEEN ? AND ?", (start_text, end_text)
        ).fetchone()[0]
        daily_rows = conn.execute(
            "SELECT day,pageviews AS pv,visitors AS uv FROM analytics_daily "
            "WHERE day BETWEEN ? AND ? ORDER BY day", (start_text, end_text)
        ).fetchall()
        dimension_rows = []
        dimension_columns = {
            "country": "country_code",
            "region": (
                "country_code || '|' || region_code || '|' || region_name"
            ),
            "referrer": "referrer_group",
            "referrer_domain": "COALESCE(referrer_domain, 'unknown')",
            "device": "device_type",
        }
        for dimension, expression in dimension_columns.items():
            rows = conn.execute(
                f"SELECT ? AS dimension,{expression} AS value,"
                "SUM(pageviews) AS pv,COUNT(DISTINCT visitor_hash) AS uv "
                "FROM analytics_visitor_day WHERE day BETWEEN ? AND ? "
                "GROUP BY value ORDER BY uv DESC,pv DESC",
                (dimension, start_text, end_text),
            ).fetchall()
            dimension_rows.extend(rows)

    by_dimension = {}
    for row in dimension_rows:
        by_dimension.setdefault(row["dimension"], []).append(dict(row))

    provinces, foreign = [], []
    for row in by_dimension.get("region", []):
        country, _code, name = row["value"].split("|", 2)
        item = {"label": name if country == "CN" else country,
                "pv": row["pv"], "uv": row["uv"]}
        if country == "CN":
            provinces.append(item)
        elif country != UNKNOWN:
            foreign.append(item)
    countries = [
        {"label": row["value"], "pv": row["pv"], "uv": row["uv"]}
        for row in by_dimension.get("country", []) if row["value"] != "CN"
    ]
    country_by_label = {item["label"]: item for item in countries}
    foreign = list(country_by_label.values()) or foreign

    total_uv_for_geo = sum(row["uv"] for row in by_dimension.get("country", []))
    unknown_uv = sum(
        row["uv"] for row in by_dimension.get("country", [])
        if row["value"] == UNKNOWN
    )
    return {
        "enabled": ANALYTICS_ENABLED,
        "range": range_name,
        "start": start_text,
        "end": end_text,
        "today": {
            "pv": today_row["pageviews"] if today_row else 0,
            "uv": today_row["visitors"] if today_row else 0,
        },
        "month_uv": month_uv,
        "range_uv": range_uv,
        "unknown_geo_ratio": (
            round(unknown_uv / total_uv_for_geo, 4) if total_uv_for_geo else 0
        ),
        "daily": _complete_daily(daily_rows, start, end),
        "provinces": _group_small(provinces),
        "countries": _group_small(foreign),
        "referrers": [
            {"label": row["value"], "pv": row["pv"], "uv": row["uv"]}
            for row in by_dimension.get("referrer", [])
        ],
        "referrer_domains": [
            {"label": row["value"], "pv": row["pv"], "uv": row["uv"]}
            for row in by_dimension.get("referrer_domain", [])
            if row["value"] != UNKNOWN
        ][:10],
        "devices": [
            {"label": row["value"], "pv": row["pv"], "uv": row["uv"]}
            for row in by_dimension.get("device", [])
        ],
        "geo": geo_provider.status(),
        "generated_at": now.isoformat(timespec="seconds"),
    }
