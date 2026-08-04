"""QDII 额度查询工具 - 全局配置"""
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)
DB_PATH = DATA_DIR / "qdii.db"

# ---- 数据源：天天基金(代销) ----
FUNDCODE_URL = "https://fund.eastmoney.com/js/fundcode_search.js"
JBGK_URL = "http://fundf10.eastmoney.com/jbgk_{code}.html"
SOURCE_EASTMONEY = "eastmoney"

# ---- 数据源：广发基金官网(直销) ----
# 官网直销限额接口，返回 JSON {"MAX_ALLOT_BALA":"5",...}，与代销执行同一限购公告，
# 作为 L1 天天基金的独立校验源，并可补全代销页解析失败的限额数值。
GF_LIMIT_URL = "https://www.gffunds.com.cn/api/v1/funds/fund-person-limit.shtml?fundcode={code}"
SOURCE_GUANGFA = "guangfa"

# ---- HTTP ----
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
REQUEST_TIMEOUT = 20
# 单只基金限额采集间隔(秒)，控制对源站压力。
# 全量约 740 只 × 2s ≈ 25 分钟，可在一小时内完成一轮。
QUOTA_FETCH_INTERVAL = 2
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
