#!/usr/bin/env python3
"""从现有公开查询导出 GitHub Pages 站点。"""
import argparse
import base64
import hashlib
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app as queries
from db import get_read_conn
from market_sessions import BJT
from tracking_targets import _ALIAS_TO_ID


QDII_SORTS = ("buyable", "limit_desc", "limit_asc", "code_asc", "name_asc", "recent")
ETF_SORTS = ("premium_risk_desc", "premium_desc", "premium_asc", *queries._ETF_SORTS)
QDII_QUALITY = ("valid", "stale", "anomaly", "conflict", "partial", "no_data")


def list_all(query, **filters):
    page_size = 100
    result = query(q="", limit=page_size, offset=0, **filters)
    for offset in range(page_size, result["total_count"], page_size):
        page = query(q="", limit=page_size, offset=offset, **filters)
        result["items"].extend(page["items"])
    return result


def qdii_list(**filters):
    return list_all(queries.list_qdii, quick="", share_class="", **filters)


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def public_etf_links(result):
    for item in result:
        url = item.get("tracking_target_url")
        if url:
            item["tracking_target_url"] = url.lstrip("/") + "/"


def html_page(destination, template, prefix, stamp, *, target=None):
    html = (ROOT / "templates" / template).read_text(encoding="utf-8")
    html = re.sub(r'<link rel="canonical"[^>]+>\n', "", html)
    html = html.replace('href="/"', f'href="{prefix or "./"}"')
    banner = (
        f'<p class="notice" role="note">静态快照生成于 {stamp}（北京时间）。'
        '行情、市场状态及数据时效以快照生成时间为准。</p>'
    )
    if template == "index.html":
        datetime_value = stamp.replace(" ", "T") + "+08:00"
        html = html.replace(
            "<!-- Pages snapshot time -->",
            f'<time class="snapshot-stamp" datetime="{datetime_value}" '
            f'title="静态快照生成于 {stamp}（北京时间）">快照 {stamp[5:]}</time>',
        )
        html = html.replace('href="/announcements"', 'href="announcements/"')
        html = html.replace(
            '  <a href="/privacy" style="color:inherit">访问统计与隐私说明</a>\n'
            '  <span aria-hidden="true"> · </span><a href="/analytics" style="color:inherit">管理统计</a>',
            "",
        )
        html, count = re.subn(
            r"setInterval\(\(\)=>\{.*?(?=</script>)", "", html, flags=re.S,
        )
        if count != 1 or "/api/analytics" in html:
            raise ValueError("首页模板的定时刷新或访问统计脚本已变化")
    else:
        html = re.sub(r"(<body[^>]*>)", lambda match: match[0] + "\n" + banner, html, count=1)
    if target:
        html, count = re.subn(
            r"const slug=decodeURIComponent\(location\.pathname[^;]+;",
            f"const slug={json.dumps(target)};", html,
        )
        if count != 1:
            raise ValueError("跟踪标的模板的路由已变化")

    # 页内代码沿用现有 API 接口形状。脚本路径同时提供项目站点的根 URL。
    pos = html.rindex("<script>")
    html = (html[:pos] + f'<script src="{prefix}static-api.js"></script>\n'
            + html[pos:].replace("<script>", "<script>\nconst fetch = radarFetch;\n", 1))
    hashes = " ".join(
        "'sha256-" + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode() + "'"
        for script in re.findall(r"<script>(.*?)</script>", html, flags=re.S)
    )
    csp = queries._csp("pages").replace("'nonce-pages'", hashes).split("; frame-ancestors")[0]
    html = html.replace("<head>", f'<head>\n<meta http-equiv="Content-Security-Policy" content="{csp}">', 1)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(html, encoding="utf-8", newline="\n")


def export_site(output, *, allow_empty=False):
    with get_read_conn() as conn:
        keywords = {
            row["code"]: [row["pinyin"], row["pinyin_full"]]
            for row in conn.execute("SELECT code,pinyin,pinyin_full FROM published_qdii_funds")
        }
        targets = [row["slug"] for row in conn.execute("SELECT slug FROM tracking_targets")]

    funds = qdii_list(sort="buyable")
    etfs = list_all(queries.list_etfs)
    if not allow_empty and not (funds["items"] or etfs["items"]):
        raise RuntimeError("场外和场内快照均为空，跳过发布")
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError(f"请指定空输出目录: {output}")

    funds["orders"] = {
        sort: [item["code"] for item in qdii_list(sort=sort)["items"]]
        for sort in QDII_SORTS if sort != "buyable"
    }
    funds["quality_filters"] = {
        quality: [item["code"] for item in qdii_list(data_quality=quality, sort="code_asc")["items"]]
        for quality in QDII_QUALITY
    }
    funds["keywords"] = {item["code"]: keywords[item["code"]] for item in funds["items"]}
    funds["quick_filters"] = queries._QUICK_NAME_FILTERS
    etfs["orders"] = {
        sort: [item["code"] for item in list_all(queries.list_etfs, sort=sort)["items"]]
        for sort in ETF_SORTS if sort != "premium_risk_desc"
    }
    etfs["target_aliases"] = _ALIAS_TO_ID
    public_etf_links(etfs["items"])

    data = output / "data"
    for path, result in (
        ("qdii", funds), ("etfs", etfs), ("bootstrap", queries.bootstrap()),
        ("stats", queries.stats()), ("trends", queries.trends()), ("dashboard", queries.dashboard()),
        ("announcements", list_all(queries.list_announcements)),
    ):
        write_json(data / f"{path}.json", result)
    for item in funds["items"]:
        code = item["code"]
        write_json(data / "compare" / f"{code}.json", queries.compare_sources(code))
    for item in etfs["items"]:
        code = item["code"]
        detail = queries.etf_detail(code)
        public_etf_links([detail["product"], *detail["peers"]])
        write_json(data / "etfs" / f"{code}.json", detail)

    stamp = datetime.now(BJT).strftime("%Y-%m-%d %H:%M")
    for slug in targets:
        write_json(data / "targets" / f"{slug}.json", queries.target_detail(slug))
        html_page(output / "targets" / slug / "index.html", "target.html", "../../", stamp, target=slug)
    html_page(output / "index.html", "index.html", "", stamp)
    html_page(output / "announcements" / "index.html", "announcements.html", "../", stamp)
    shutil.copyfile(ROOT / "scripts" / "static-api.js", output / "static-api.js")
    (output / ".nojekyll").touch()
    print(f"已导出 {len(funds['items'])} 只场外份额、{len(etfs['items'])} 只 ETF 至 {output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "site")
    parser.add_argument("--allow-empty", action="store_true", help="用空数据库验证静态构建")
    args = parser.parse_args()
    export_site(args.output, allow_empty=args.allow_empty)
