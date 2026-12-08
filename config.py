"""QDII 额度雷达 - 全局配置"""
import math
import os
from pathlib import Path


def _env_int(name, default, *, minimum=None):
    """读取整数环境变量，并在启动阶段拒绝无效配置。"""
    raw = os.getenv(name)
    try:
        value = default if raw is None else int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} 必须是整数，当前值: {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} 必须 >= {minimum}，当前值: {value}")
    return value


def _env_float(name, default, *, minimum_exclusive=None):
    """读取浮点环境变量，并在启动阶段拒绝无效配置。"""
    raw = os.getenv(name)
    try:
        value = default if raw is None else float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} 必须是数字，当前值: {raw!r}") from exc
    if not math.isfinite(value):
        raise ValueError(f"{name} 必须是有限数字，当前值: {raw!r}")
    if minimum_exclusive is not None and value <= minimum_exclusive:
        raise ValueError(
            f"{name} 必须 > {minimum_exclusive}，当前值: {value}"
        )
    return value


def _env_bool(name, default=False):
    """读取布尔环境变量，仅接受常见且无歧义的取值。"""
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} 必须是 0/1 或 true/false，当前值: {raw!r}")


BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("QDII_DATA_DIR", BASE_DIR / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = Path(os.getenv("QDII_DB_PATH", DATA_DIR / "qdii-radar.db"))

# ---- 数据源：天天基金(代销) ----
FUNDCODE_URL = "https://fund.eastmoney.com/js/fundcode_search.js"
JBGK_URL = "https://fundf10.eastmoney.com/jbgk_{code}.html"
FUND_PAGE_URL = "https://fund.eastmoney.com/{code}.html"
SOURCE_EASTMONEY = "eastmoney"

# ---- 数据源：广发基金官网(直销) ----
# 官网公开的个人限额接口，返回 JSON {"MAX_ALLOT_BALA":"5",...}。
# 响应未携带销售渠道/可售状态，因此只作为官网限额信息，不据此推断直销在售。
GF_LIMIT_URL = "https://www.gffunds.com.cn/api/v1/funds/fund-person-limit.shtml?fundcode={code}"
SOURCE_GUANGFA = "guangfa"

# ---- 数据源：博时基金官网(直销, 批量列表模式) ----
# 列表页内嵌 window.fundListJson 全量数组(含 limitLargeDesc 限额字段)，一次请求批量获取。
# 字段未标明销售渠道，因此只作为官网公开限额信息。
BOSERA_LIST_URL = "https://www.bosera.com/fund/index.html"
SOURCE_BOSERA = "bosera"

# ---- 数据源：易方达基金官网(直销, 两步式日期驱动) ----
# 分渠道返回限额(非直销机构=代销, 网上直销/直销中心=官网直销), 取网上直销渠道作官网额度。
# 两步调用: 先 /dates 取最新交易日, 再查该日交易状态。limit 字段带"万元"单位。
EFUNDS_DATES_URL = "https://api.efunds.com.cn/xcowch/front/fund/tradestatus/{code}/dates"
EFUNDS_STATUS_URL = "https://api.efunds.com.cn/xcowch/front/fund/tradestatus/{code}"
SOURCE_EFUNDS = "yifangda"

# ---- 基金公司官方公告结构化规则 ----
# 公开交易入口可能需要登录；额度以证监会披露的基金公司公告正文为证据。
SOURCE_JIANXIN = "jianxin"
SOURCE_HUAXIA = "huaxia"
SOURCE_HUAAN = "huaan"
SOURCE_ZHAOSHANG = "zhaoshang"
SOURCE_MORGAN = "morgan"
SOURCE_WANJIA = "wanjia"
SOURCE_HUITIANFU = "huitianfu"
SOURCE_BAOYING = "baoying"
SOURCE_DACHENG = "dacheng"
SOURCE_HUATAI = "huatai"
SOURCE_TIANHONG = "tianhong"
SOURCE_GUOTAI = "guotai"

# ---- 中国证监会基金电子披露网站(官方公告证据层) ----
# 该平台当前公开页面仍通过 HTTP 提供；这里只采集公开公告元数据和原文链接，
# 不把公告标题自动推断成额度，以免丢失个人/机构、渠道和累计范围等关键语义。
CSRC_EID_BASE_URL = "http://eid.csrc.gov.cn"
CSRC_EID_INTERVAL = 0.5
SOURCE_CSRC_EID = "csrc_eid"

# ---- 沪深交易所公开 ETF 数据 ----
SOURCE_SSE = "sse"
SOURCE_SZSE = "szse"
SOURCE_TENCENT_ETF = "tencent_etf"
SSE_ETF_LIST_URL = "https://query.sse.com.cn/commonSoaQuery.do"
SSE_ETF_QUOTE_URL = "https://yunhq.sse.com.cn:32042/v1/sh1/list/exchange/etf"
SSE_ETF_ANNOUNCEMENT_URL = "https://query.sse.com.cn/commonQuery.do"
SZSE_REPORT_URL = "https://www.szse.cn/api/report/ShowReport/data"
SZSE_ETF_QUOTE_URL = "https://www.szse.cn/api/market/ssjjhq/getTimeData"
TENCENT_ETF_QUOTE_URL = "https://qt.gtimg.cn/q="
SZSE_ETF_ANNOUNCEMENT_URL = "https://www.szse.cn/api/disc/announcement/annList"
SZSE_ETF_PCF_URL = "https://reportdocs.static.szse.cn/files/text/etf/ETF{code}{date}.txt"

# ---- 来源展示名(业务语义) ----
# eastmoney 域名实为东方财富旗下"天天基金"代销渠道数据,故对外展示为"天天基金(代销)";
# 官网源为基金管理人直销渠道。二者是不同业务事实,非互验关系。
SOURCE_DISPLAY = {
    SOURCE_EASTMONEY: "天天基金(代销)",
    SOURCE_GUANGFA: "广发官网(公开规则)",
    SOURCE_BOSERA: "博时官网(公开规则)",
    SOURCE_EFUNDS: "易方达官网(直销)",
    SOURCE_JIANXIN: "建信基金官方公告",
    SOURCE_HUAXIA: "华夏基金官方公告",
    SOURCE_HUAAN: "华安基金官方公告",
    SOURCE_ZHAOSHANG: "招商基金官方公告",
    SOURCE_MORGAN: "摩根基金官方公告",
    SOURCE_WANJIA: "万家基金官方公告",
    SOURCE_HUITIANFU: "汇添富基金官方公告",
    SOURCE_BAOYING: "宝盈基金官方公告",
    SOURCE_DACHENG: "大成基金官方公告",
    SOURCE_HUATAI: "华泰柏瑞基金官方公告",
    SOURCE_TIANHONG: "天弘基金官方公告",
    SOURCE_GUOTAI: "国泰基金官方公告",
    SOURCE_SSE: "上海证券交易所",
    SOURCE_SZSE: "深圳证券交易所",
    SOURCE_TENCENT_ETF: "腾讯行情（备用）",
}

# 基金管理人(公司简称, 来自 jbgk 页"基金管理人"字段) -> 基金公司官网数据源
# 用于官网采集器按管理人精确筛选旗下基金, 替代 name LIKE 前缀匹配
MANAGER_TO_SOURCE = {
    "广发基金": SOURCE_GUANGFA,
    "博时基金": SOURCE_BOSERA,
    "易方达基金": SOURCE_EFUNDS,
}

# ---- HTTP ----
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
REQUEST_TIMEOUT = 20
# 单只基金限额采集间隔(秒)，控制对源站压力。
# 场外人民币 QDII 数量随清单变化；2 秒间隔可控制源站压力。
QUOTA_FETCH_INTERVAL = 2
# 天天基金并发采集参数。并发仅用于 HTTP 抓取/解析，SQLite 仍由主线程写入。
QDII_CONCURRENCY = _env_int("QDII_CONCURRENCY", 4, minimum=1)
QDII_RATE_LIMIT = _env_float("QDII_RATE_LIMIT", 4.0, minimum_exclusive=0)
QDII_DB_BATCH_SIZE = _env_int("QDII_DB_BATCH_SIZE", 50, minimum=1)
# 广发官网接口轻量，间隔 1s 即可；广发旗下 QDII 约 30 只，一轮 < 1 分钟。
GF_FETCH_INTERVAL = 1
# 单批采集失败重试次数
MAX_RETRY = 2

# ---- 调度 ----
# 交易时段(北京时间)每小时采集限额；9:00-15:59 视为交易时段
TRADE_HOURS = set(range(9, 16))

# ---- 解析 ----
# 限额单位换算到"元"
UNIT_MULTIPLIER = {
    "元": 1,
    "万元": 10_000,
    "万": 10_000,
    "亿元": 100_000_000,
    "亿": 100_000_000,
}

# ---- Phase 3: 趋势图 ----
# 看板全局趋势图：回看近 N 天、展示变化最多的前 N 只基金限额走势
TREND_DAYS = 7
TREND_TOP = 8

# ---- 过期判定 ----
# 主源(代销)在交易时段每小时一轮。
# 某基金最近成功快照早于"最近应完成的主源调度点 − 此阈值"视为已过期。
# 查询层按工作日 10:05-15:05 推算调度点，既避免收盘/周末误报，也能发现
# 整套采集器停摆。45 分钟 > 单轮时长(不误判同轮先采的)，< 60 分钟
# (两轮间隔，能识别上一轮失败的)。
STALE_THRESHOLD_MINUTES = 45

# ---- 数据保留 ----
# quota_snapshots 已改为仅记录状态/额度变化；保留两年足够覆盖长期趋势。
HISTORY_RETENTION_DAYS = 730
COLLECT_LOG_RETENTION_DAYS = 180

# ---- 第一方访问统计 ----
# 默认关闭，避免未配置密钥时意外开始处理访问数据。直接经 Caddy 暴露的部署
# 使用本地 GeoLite2 City 或兼容 MMDB；缺库时仅地域降级为“未知”，
# PV/UV 仍可统计。provider 名称表示读取格式，不限定数据库供应商。
ANALYTICS_ENABLED = _env_bool("ANALYTICS_ENABLED", False)
ANALYTICS_SECRET = os.getenv("ANALYTICS_SECRET", "")
if ANALYTICS_ENABLED and len(ANALYTICS_SECRET.encode("utf-8")) < 32:
    raise ValueError("ANALYTICS_ENABLED=1 时 ANALYTICS_SECRET 至少需要 32 字节")
ANALYTICS_GEO_PROVIDER = os.getenv("ANALYTICS_GEO_PROVIDER", "none").strip().lower()
if ANALYTICS_GEO_PROVIDER not in {"none", "maxmind"}:
    raise ValueError("ANALYTICS_GEO_PROVIDER 仅支持 none/maxmind")
ANALYTICS_MMDB_PATH = Path(os.getenv(
    "ANALYTICS_MMDB_PATH", DATA_DIR / "GeoLite2-City.mmdb"
))
ANALYTICS_DETAIL_RETENTION_DAYS = _env_int(
    "ANALYTICS_DETAIL_RETENTION_DAYS", 35, minimum=35
)
ANALYTICS_AGGREGATE_RETENTION_DAYS = _env_int(
    "ANALYTICS_AGGREGATE_RETENTION_DAYS", 365, minimum=35
)
