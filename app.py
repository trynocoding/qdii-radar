"""查询服务：FastAPI + Web 页面"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse, JSONResponse

from db import get_conn
from config import SOURCE_EASTMONEY

app = FastAPI(title="QDII 额度查询")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 仅查询人民币、非后端份额(用户只要人民币能直接购买的)
_RMB_FILTER = "f.currency='人民币' AND f.name NOT LIKE '%后端%'"

# 按申购状态排序权重：开放申购 > 限大额 > 无数据 > 暂停 > 未知
_STATUS_ORDER = """
    CASE q.subscribe_status
        WHEN '开放申购' THEN 0
        WHEN '限大额'   THEN 1
        WHEN '无数据'   THEN 2
        WHEN '暂停申购' THEN 3
        ELSE 4 END
"""


@app.get("/", response_class=HTMLResponse)
def index():
    with open(os.path.join(BASE_DIR, "templates", "index.html"), encoding="utf-8") as f:
        return f.read()


def _latest_join(source, alias="q"):
    """JOIN 最新额度快照的 SQL 片段(相关子查询取最新一条)。
    alias 指定 JOIN 表别名，便于同一查询 JOIN 多个源(代销+官网)。"""
    return (
        f"LEFT JOIN quota_snapshots {alias} "
        f"ON {alias}.fund_code=f.code AND {alias}.source=? "
        f"AND {alias}.collected_at=(SELECT MAX(collected_at) FROM quota_snapshots "
        f"WHERE fund_code=f.code AND source=?)"
    )


def _direct_join(alias="gf"):
    """JOIN 最新官网直销源快照(非代销源, 取最新一条)。
    一只基金只属一家公司, 故仅一个官网源; 自动覆盖所有已接入官网源(广发/博时/...)。"""
    return (
        f"LEFT JOIN quota_snapshots {alias} "
        f"ON {alias}.fund_code=f.code AND {alias}.source!='eastmoney' "
        f"AND {alias}.collected_at=(SELECT MAX(collected_at) FROM quota_snapshots "
        f"WHERE fund_code=f.code AND source!='eastmoney')"
    )


@app.get("/api/qdii")
def list_qdii(q: str = Query(default=""),
              status: str = Query(default=""),
              share_class: str = Query(default=""),
              sort: str = Query(default="buyable"),
              limit: int = Query(default=400)):
    """QDII 基金列表(仅人民币非后端份额) + 最新额度(代销 + 官网直销校验源)。"""
    sql = (
        "SELECT f.code, f.name, f.type, f.currency, f.share_class, "
        "q.subscribe_status, q.daily_limit_yuan, q.daily_limit_raw, "
        "q.collected_at, q.is_anomaly, "
        "gf.source AS gf_source, gf.subscribe_status AS gf_status, "
        "gf.daily_limit_yuan AS gf_limit, gf.daily_limit_raw AS gf_limit_raw "
        f"FROM funds f {_latest_join(SOURCE_EASTMONEY)} "
        f"{_direct_join('gf')} "
        f"WHERE f.is_qdii=1 AND {_RMB_FILTER}"
    )
    params = [SOURCE_EASTMONEY, SOURCE_EASTMONEY]
    if q:
        sql += " AND (f.code LIKE ? OR f.name LIKE ? OR f.pinyin LIKE ? OR f.pinyin_full LIKE ?)"
        kw = f"%{q}%"
        params += [kw, kw, kw.upper(), kw.upper()]
    if status:
        sql += " AND q.subscribe_status=?"
        params.append(status)
    if share_class:
        sc = "-" if share_class == "无" else share_class
        sql += " AND f.share_class=?"
        params.append(sc)

    order = {
        "buyable": f"{_STATUS_ORDER}, q.daily_limit_yuan DESC",
        "limit_desc": "q.daily_limit_yuan DESC",
        "limit_asc": "q.daily_limit_yuan ASC",
        "code_asc": "f.code ASC",
        "name_asc": "f.name ASC",
        "recent": "q.collected_at DESC",
    }.get(sort, f"{_STATUS_ORDER}, q.daily_limit_yuan DESC")
    sql += f" ORDER BY {order} LIMIT ?"
    params.append(limit)

    with get_conn() as conn:
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    return {"total": len(rows), "items": rows}


@app.get("/api/quota/{code}")
def fund_detail(code: str):
    """单基金最新额度 + 历史变化(最近50条)"""
    with get_conn() as conn:
        fund = conn.execute("SELECT * FROM funds WHERE code=?", (code,)).fetchone()
        if not fund:
            return JSONResponse({"error": "基金不存在"}, status_code=404)
        history = conn.execute(
            "SELECT subscribe_status, daily_limit_yuan, daily_limit_raw, "
            "collected_at, is_anomaly FROM quota_snapshots "
            "WHERE fund_code=? AND source=? ORDER BY collected_at DESC LIMIT 50",
            (code, SOURCE_EASTMONEY),
        ).fetchall()
    return {"fund": dict(fund), "history": [dict(r) for r in history]}


@app.get("/api/compare/{code}")
def compare_sources(code: str):
    """单基金 官网直销 vs 代销 限额对比 + 各源历史。

    用于多源校验：官网与代销执行同一限购公告，数值通常一致；
    不一致处提示采集异常或某源解析失败，并标注官网补全的数值。
    """
    with get_conn() as conn:
        fund = conn.execute("SELECT * FROM funds WHERE code=?", (code,)).fetchone()
        if not fund:
            return JSONResponse({"error": "基金不存在"}, status_code=404)
        rows = conn.execute(
            "SELECT source, subscribe_status, daily_limit_yuan, daily_limit_raw, "
            "collected_at, is_anomaly FROM quota_snapshots "
            "WHERE fund_code=? ORDER BY collected_at DESC LIMIT 100",
            (code,),
        ).fetchall()
    # 按源分组，取每源最新一条做对比
    by_source = {}
    for r in rows:
        by_source.setdefault(r["source"], []).append(dict(r))
    latest = {src: hist[0] for src, hist in by_source.items() if hist}
    # 校验结论: 一致 / 官网补全 / 官网额度更高 / 代销额度更高 / 状态差异 / 仅单源
    em = latest.get(SOURCE_EASTMONEY)
    gf, gf_src = None, None
    for src, snap in latest.items():
        if src != SOURCE_EASTMONEY:
            gf, gf_src = snap, src
            break
    if em and gf:
        em_v, gf_v = em["daily_limit_yuan"], gf["daily_limit_yuan"]
        if em["subscribe_status"] == gf["subscribe_status"] and em_v == gf_v:
            verdict = "一致"
        elif em["subscribe_status"] == gf["subscribe_status"] == "限大额" and em_v is None and gf_v is not None:
            verdict = "官网补全(代销解析失败)"
        elif em["subscribe_status"] == gf["subscribe_status"] == "限大额" and em_v is not None and gf_v is not None:
            verdict = f"官网额度更高({gf_src})" if gf_v > em_v else f"代销额度更高({gf_src})"
        else:
            verdict = "状态/数值差异"
    else:
        verdict = "仅单源" if (em or gf) else "无数据"
    return {"fund": dict(fund), "latest": latest, "verdict": verdict,
            "history": [dict(r) for r in rows]}


@app.get("/api/dashboard")
def dashboard():
    """看板：可买额度 TOP + 近期变化 + 异常(均限人民币非后端份额)"""
    with get_conn() as conn:
        top = conn.execute(
            f"SELECT f.code, f.name, f.share_class, q.subscribe_status, "
            f"q.daily_limit_yuan, q.daily_limit_raw, q.collected_at "
            f"FROM funds f {_latest_join(SOURCE_EASTMONEY)} "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} "
            f"AND q.subscribe_status IN ('开放申购','限大额') "
            f"ORDER BY {_STATUS_ORDER}, q.daily_limit_yuan DESC LIMIT 20",
            (SOURCE_EASTMONEY, SOURCE_EASTMONEY),
        ).fetchall()

        changes = conn.execute(
            f"SELECT f.code, f.name, f.share_class, "
            "cur.subscribe_status AS cur_status, cur.daily_limit_yuan AS cur_limit, "
            "prev.subscribe_status AS prev_status, prev.daily_limit_yuan AS prev_limit, "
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

        # 多源校验差异: 官网直销 vs 代销 不一致(数值或状态), 仅官网有数据的
        cross = conn.execute(
            f"SELECT f.code, f.name, f.share_class, "
            f"q.subscribe_status AS em_status, q.daily_limit_yuan AS em_limit, "
            f"gf.source AS gf_source, gf.subscribe_status AS gf_status, gf.daily_limit_yuan AS gf_limit, "
            f"gf.daily_limit_raw AS gf_limit_raw, q.collected_at "
            f"FROM funds f {_latest_join(SOURCE_EASTMONEY)} "
            f"{_direct_join('gf')} "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} "
            f"AND gf.subscribe_status IS NOT NULL "
            f"AND (q.daily_limit_yuan IS NOT gf.daily_limit_yuan "
            f"     OR q.subscribe_status IS NOT gf.subscribe_status) "
            f"ORDER BY f.code LIMIT 50",
            (SOURCE_EASTMONEY, SOURCE_EASTMONEY),
        ).fetchall()
    return {
        "top_buyable": [dict(r) for r in top],
        "recent_changes": [dict(r) for r in changes],
        "anomalies": [dict(r) for r in anomaly],
        "cross_check": [dict(r) for r in cross],
    }


@app.get("/api/stats")
def stats():
    with get_conn() as conn:
        total_qdii = conn.execute(
            f"SELECT COUNT(*) FROM funds f WHERE f.is_qdii=1 AND {_RMB_FILTER}").fetchone()[0]
        latest = conn.execute(
            "SELECT MAX(collected_at) FROM quota_snapshots").fetchone()[0]
        dist = conn.execute(
            f"SELECT q.subscribe_status, COUNT(*) AS c "
            f"FROM funds f {_latest_join(SOURCE_EASTMONEY)} "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} AND q.subscribe_status IS NOT NULL "
            "GROUP BY q.subscribe_status ORDER BY c DESC",
            (SOURCE_EASTMONEY, SOURCE_EASTMONEY),
        ).fetchall()
        cls = conn.execute(
            f"SELECT f.share_class, COUNT(*) AS c FROM funds f "
            f"WHERE f.is_qdii=1 AND {_RMB_FILTER} GROUP BY f.share_class ORDER BY c DESC"
        ).fetchall()
    return {
        "total_qdii": total_qdii,
        "latest_collect": latest,
        "status_dist": [dict(r) for r in dist],
        "share_class_dist": [dict(r) for r in cls],
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
