"""场内外共用的标准化跟踪标的词汇表。"""
import json
import re


TARGETS = (
    {
        "id": "nasdaq-100",
        "slug": "nasdaq-100",
        "display_name": "纳斯达克100",
        "aliases": (
            "NDX", "NASDAQ100", "NASDAQ-100", "纳斯达克100指数",
            "纳斯达克100", "纳指100",
        ),
    },
    {
        "id": "sp-500",
        "slug": "sp-500",
        "display_name": "标普500",
        "aliases": (
            "SPXNTR", "SP500", "S&P500", "S&P 500", "标准普尔500指数",
            "标普500指数", "标普500",
        ),
    },
)


def _normalized(value):
    return re.sub(r"[\s_\-]+", "", str(value or "")).upper()


_ALIAS_TO_ID = {
    _normalized(alias): target["id"]
    for target in TARGETS
    for alias in target["aliases"]
}


def canonical_target_id(value):
    """将交易所代码或中文名称映射为标准标的 ID；未知值保持未映射。"""
    return _ALIAS_TO_ID.get(_normalized(value))


def infer_target_from_fund_name(name):
    """仅根据明确的指数全名识别场外基金，避免把泛纳斯达克主题误归类。"""
    normalized = _normalized(name)
    if "纳斯达克100" in normalized or "纳指100" in normalized:
        return "nasdaq-100"
    if "标普500" in normalized or "标准普尔500" in normalized:
        return "sp-500"
    return None


def seed_tracking_targets(conn):
    """幂等写入标准标的定义。"""
    conn.executemany(
        "INSERT INTO tracking_targets(id,slug,display_name,aliases_json) VALUES (?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET slug=excluded.slug,display_name=excluded.display_name,"
        "aliases_json=excluded.aliases_json",
        [
            (
                target["id"], target["slug"], target["display_name"],
                json.dumps(target["aliases"], ensure_ascii=False),
            )
            for target in TARGETS
        ],
    )
