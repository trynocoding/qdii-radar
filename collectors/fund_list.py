"""基金清单采集器：抓取 fundcode_search.js，筛选 QDII，解析币种与份额类别，入库"""
import os
import re
import sys
import json
import logging
from datetime import datetime

# 允许直接 `python3 collectors/fund_list.py` 运行
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import FUNDCODE_URL  # noqa: E402
from db import get_conn  # noqa: E402
from collectors.http_utils import http_get  # noqa: E402
from tracking_targets import infer_target_from_fund_name  # noqa: E402

log = logging.getLogger(__name__)

# fundcode_search.js 形如:  var r = [["000001",...],...];
_ARRAY_RE = re.compile(r"var r = (\[.*\]);?\s*$", re.S)

# 非人民币份额关键词(美元/港币现汇现钞等)
NON_RMB = ["美元", "美钞", "美汇", "现汇", "现钞", "港币"]
# 基金名称中的英文缩写，解析份额类别时需先剔除，避免误判
_ABBR = ["ETF", "QDII", "LOF", "FOF", "REITs"]
# 份额类别: 去缩写后的独立单个大写字母即为份额类别
_SHARE_RE = re.compile(r"(?<![A-Za-z])([ACDEFHI])(?![A-Za-z])")


def parse_currency(name):
    """判定币种: 人民币 / 非人民币"""
    return "人民币" if not any(k in name for k in NON_RMB) else "非人民币"


def parse_share_class(name):
    """解析份额类别: A/C/D/E/I/F/H/-(无标识)。
    去掉 ETF/QDII/LOF/FOF/REITs 等缩写后，找独立的单个大写字母。"""
    n = name
    for a in _ABBR:
        n = n.replace(a, "")
    m = _SHARE_RE.search(n)
    return m.group(1) if m else "-"


def parse_trade_mode(name):
    """区分场外份额与场内 ETF；ETF 联接基金仍属于场外申购。"""
    upper = (name or "").upper()
    return "exchange" if "ETF" in upper and "联接" not in (name or "") else "otc"


def fetch_fund_list():
    """抓取全量基金清单，返回 list[[code, pinyin, name, type, pinyin_full]]"""
    r = http_get(FUNDCODE_URL)
    if r is None:
        raise RuntimeError("基金清单抓取失败")
    r.encoding = "utf-8"
    m = _ARRAY_RE.search(r.text)
    if not m:
        raise RuntimeError("无法解析 fundcode_search.js")
    return json.loads(m.group(1))


def upsert_funds(arr):
    """入库基金清单，标记 QDII、币种、份额类别。返回 (total, qdii_count)"""
    now = datetime.now().isoformat(timespec="seconds")
    rows = []
    for x in arr:
        if len(x) < 5:
            continue
        code, pinyin, name, ftype, pinyin_full = x[0], x[1], x[2], x[3], x[4]
        # 校验基金代码格式(6 位数字), 挡掉源站异常或被污染的脏数据进入库
        if not (isinstance(code, str) and re.fullmatch(r"\d{6}", code)):
            continue
        # fundcode_search.js 把海外指数基金(如纳指100、标普500)归为"指数型-海外股票"，
        # type 不含 QDII 字样，需综合 type 与 name 判定，避免漏标
        is_qdii = 1 if (
            "QDII" in (ftype or "") or "QDII" in (name or "") or "海外" in (ftype or "")
        ) else 0
        currency = parse_currency(name)
        share_class = parse_share_class(name) if is_qdii else "-"
        trade_mode = parse_trade_mode(name)
        tracking_target_id = infer_target_from_fund_name(name) if is_qdii else None
        rows.append((code, name, ftype, pinyin, pinyin_full,
                     is_qdii, currency, share_class, trade_mode,
                     tracking_target_id, now, now))
    # 防止源站返回截断数据时把绝大多数基金误标为下架。
    if len(rows) < 10_000:
        raise RuntimeError(f"基金清单数量异常: 仅 {len(rows)} 条")
    with get_conn() as conn:
        conn.execute("UPDATE funds SET active=0")
        conn.executemany(
            "INSERT INTO funds(code,name,type,pinyin,pinyin_full,is_qdii,currency,share_class,"
            "trade_mode,tracking_target_id,active,last_seen_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,1,?,?) "
            "ON CONFLICT(code) DO UPDATE SET "
            "name=excluded.name, type=excluded.type, pinyin=excluded.pinyin, "
            "pinyin_full=excluded.pinyin_full, is_qdii=excluded.is_qdii, "
            "currency=excluded.currency, share_class=excluded.share_class, "
            "trade_mode=excluded.trade_mode, tracking_target_id=excluded.tracking_target_id, "
            "active=1, last_seen_at=excluded.last_seen_at, "
            "updated_at=excluded.updated_at",
            rows,
        )
    return len(rows), sum(1 for r in rows if r[5] and r[8] == "otc")


def collect_fund_list():
    """完整流程：抓取 + 入库。返回 (total, qdii)"""
    arr = fetch_fund_list()
    total, qdii = upsert_funds(arr)
    log.info("基金清单更新完成: 共 %d 只, QDII %d 只", total, qdii)
    return total, qdii


def get_qdii_codes(rmb_only=True, exclude_backend=True):
    """取 QDII 基金代码。
    rmb_only: 仅人民币份额; exclude_backend: 排除后端份额(天天基金无独立额度数据)"""
    sql = "SELECT code FROM funds WHERE is_qdii=1 AND active=1 AND trade_mode='otc'"
    if rmb_only:
        sql += " AND currency='人民币'"
    if exclude_backend:
        sql += " AND name NOT LIKE '%后端%'"
    sql += " ORDER BY code"
    with get_conn() as conn:
        rows = conn.execute(sql).fetchall()
    return [r[0] for r in rows]


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    total, qdii = collect_fund_list()
    print(f"共 {total} 只基金, 其中 QDII {qdii} 只")
    with get_conn() as conn:
        print("人民币 QDII(非后端) 份额类别分布:")
        for r in conn.execute(
            "SELECT share_class, COUNT(*) c FROM funds "
            "WHERE is_qdii=1 AND currency='人民币' AND name NOT LIKE '%后端%' "
            "GROUP BY share_class ORDER BY c DESC"
        ):
            print(f"  {r[1]:4d}  份额类别={r[0] or '(空)'}")
