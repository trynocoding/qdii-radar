"""调度器：交易时段每小时采集限额，每日更新基金清单"""
import os
import sys
import logging
from datetime import datetime, timezone, timedelta

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from collectors.fund_list import collect_fund_list, get_qdii_codes  # noqa: E402
from collectors.quota import collect_quota  # noqa: E402
from collectors.guangfa import collect_gf, get_gf_codes  # noqa: E402
from collectors.bosera import collect_bosera, get_bosera_codes  # noqa: E402
from collectors.efunds import collect_efunds, get_efunds_codes  # noqa: E402
from collectors.announcements import collect_announcements  # noqa: E402
from collectors.official_rules import (  # noqa: E402
    supported_announcement_count, sync_supported_official_rules,
)
from collectors.etf import (  # noqa: E402
    collect_etf_announcements, collect_etf_metadata, collect_etf_quotes,
)
from db import get_conn  # noqa: E402
from db import prune_analytics, prune_history  # noqa: E402
from config import (  # noqa: E402
    ANALYTICS_AGGREGATE_RETENTION_DAYS, ANALYTICS_DETAIL_RETENTION_DAYS,
    SOURCE_BOSERA, SOURCE_CSRC_EID, SOURCE_EASTMONEY, SOURCE_EFUNDS,
    SOURCE_GUANGFA, TRADE_HOURS,
)
from quota_store import finish_run, start_run  # noqa: E402
from snapshots import publish_snapshot  # noqa: E402
from market_sessions import ETF_QUOTE_TIMES, quote_collection_allowed  # noqa: E402

log = logging.getLogger(__name__)
BJT = timezone(timedelta(hours=8))  # 北京时间

_TASK_SNAPSHOT_DOMAIN = {
    "quota": "qdii",
    "quota_gf": "qdii",
    "quota_bosera": "qdii",
    "quota_efunds": "qdii",
    "announcements": "qdii",
    "official_rules": "qdii",
    "etf_metadata": "etf",
    "etf_quotes": "etf",
    "etf_announcements": "etf",
}


def is_trade_time():
    return datetime.now(BJT).hour in TRADE_HOURS


def is_etf_trade_time(now=None):
    """沪深常规行情采集窗口，包含最终快照分钟。"""
    return quote_collection_allowed(now or datetime.now(BJT))


def _etf_count():
    with get_conn() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM etf_metadata WHERE active=1"
        ).fetchone()[0]


def _etf_candidate_count():
    with get_conn() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM funds WHERE active=1 AND trade_mode='exchange' AND is_qdii=1"
        ).fetchone()[0]


def _run_task(task, source, total, collect_fn, label):
    """执行一次限额采集并写 collect_log。

    collect_fn 接收 run_id，返回 (success, no_data, fail)。total 取候选数。
    """
    run_id, _ = start_run(task, source, total)
    log.info("开始%s, 共 %d 只", label, total)
    status, s, n, f, msg = "ok", 0, 0, 0, ""
    try:
        s, n, f = collect_fn(run_id)
        status = "ok" if f == 0 and n == 0 else "partial"
    except Exception as e:  # noqa: BLE001
        log.exception("%s失败", label)
        status, msg = "fail", str(e)
        f = max(f, total - s - n)
    domain = _TASK_SNAPSHOT_DOMAIN.get(task)
    if domain and status != "fail":
        try:
            snapshot_id = publish_snapshot(domain)
            log.info("%s发布快照: %s", label, snapshot_id)
        except Exception as exc:  # noqa: BLE001
            log.exception("%s快照发布失败", label)
            status = "fail"
            msg = f"采集完成但快照发布失败: {exc}"
    finish_run(run_id, status, s, n, f, msg)
    log.info("%s完成: 成功%d 无数据%d 失败%d", label, s, n, f)
    return s, n, f


def _run_fund_list():
    """执行基金清单更新并写 collect_log。返回 (total, qdii)。"""
    run_id, _ = start_run("fund_list", SOURCE_EASTMONEY, 1)
    log.info("开始更新基金清单...")
    status, total, qdii, msg = "ok", 0, 0, ""
    try:
        total, qdii = collect_fund_list()
        msg = f"共{total}只, QDII {qdii}只"
    except Exception as e:  # noqa: BLE001
        log.exception("基金清单更新失败")
        status, msg = "fail", str(e)
    if status != "fail":
        try:
            snapshot_id = publish_snapshot("qdii")
            log.info("基金清单发布快照: %s", snapshot_id)
        except Exception as exc:  # noqa: BLE001
            log.exception("基金清单快照发布失败")
            status = "fail"
            msg = f"清单采集完成但快照发布失败: {exc}"
    finish_run(run_id, status, qdii, 0, int(status == "fail"), msg, total=total)
    return total, qdii


def job_fund_list():
    _run_fund_list()


def job_quota():
    if not is_trade_time():
        log.info("非交易时段, 跳过限额采集")
        return
    codes = get_qdii_codes()
    _run_task("quota", SOURCE_EASTMONEY, len(codes),
              lambda run_id: collect_quota(codes, run_id=run_id), "限额采集")


def job_quota_gf():
    """广发官网公开个人限额采集。"""
    if not is_trade_time():
        log.info("非交易时段, 跳过广发限额采集")
        return
    codes = get_gf_codes()
    _run_task("quota_gf", SOURCE_GUANGFA, len(codes),
              lambda run_id: collect_gf(codes, run_id=run_id), "广发限额采集")


def job_quota_bosera():
    """博时官网公开限额采集(批量列表模式)。"""
    if not is_trade_time():
        log.info("非交易时段, 跳过博时限额采集")
        return
    codes = get_bosera_codes()
    _run_task("quota_bosera", SOURCE_BOSERA, len(codes),
              lambda run_id: collect_bosera(run_id=run_id), "博时限额采集")


def job_quota_efunds():
    """易方达官网个人直销限额采集(两步式日期驱动)。"""
    if not is_trade_time():
        log.info("非交易时段, 跳过易方达限额采集")
        return
    codes = get_efunds_codes()
    _run_task("quota_efunds", SOURCE_EFUNDS, len(codes),
              lambda run_id: collect_efunds(run_id=run_id), "易方达限额采集")


def job_announcements():
    codes = get_qdii_codes()
    _run_task("announcements", SOURCE_CSRC_EID, len(codes),
              lambda run_id: collect_announcements(codes, run_id=run_id),
              "官方公告采集")


def job_official_rules():
    """将已支持的官方公告正文解析为份额级额度规则。"""
    total = supported_announcement_count()
    _run_task(
        "official_rules", SOURCE_CSRC_EID, total,
        lambda run_id: sync_supported_official_rules(),
        "官方公告规则解析",
    )


def job_etf_metadata():
    total = _etf_candidate_count()
    _run_task(
        "etf_metadata", "sse_szse", total,
        lambda run_id: collect_etf_metadata(), "ETF 元数据采集",
    )


def job_etf_quotes():
    if not is_etf_trade_time():
        log.info("非 ETF 连续竞价时段, 跳过行情采集")
        return
    total = _etf_count()
    _run_task(
        "etf_quotes", "sse_szse", total,
        lambda run_id: collect_etf_quotes(), "ETF 行情采集",
    )


def job_etf_announcements():
    total = _etf_count()
    _run_task(
        "etf_announcements", "sse_szse", total,
        lambda run_id: collect_etf_announcements(), "ETF 官方公告采集",
    )


def job_maintenance():
    snapshots, logs = prune_history()
    qdii_snapshot = publish_snapshot("qdii")
    etf_snapshot = publish_snapshot("etf")
    log.info("历史清理完成: 快照%d 运行日志%d", snapshots, logs)
    log.info("清理后发布快照: qdii=%s etf=%s", qdii_snapshot, etf_snapshot)


def job_analytics_maintenance():
    details, daily, dimensions = prune_analytics(
        ANALYTICS_DETAIL_RETENTION_DAYS,
        ANALYTICS_AGGREGATE_RETENTION_DAYS,
    )
    log.info(
        "访问统计清理完成: 明细%d 日聚合%d 维度聚合%d",
        details, daily, dimensions,
    )


def start_scheduler():
    """启动定时调度(阻塞)"""
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    sched = BlockingScheduler(
        timezone="Asia/Shanghai",
        job_defaults={"coalesce": True, "max_instances": 1,
                      "misfire_grace_time": 1800},
    )
    # 每个交易日 9:30 更新基金清单
    sched.add_job(job_fund_list, CronTrigger(day_of_week="mon-fri", hour=9, minute=30))
    # 交易时段 10:00-15:00 每小时第5分钟采集限额
    sched.add_job(job_quota, CronTrigger(day_of_week="mon-fri", hour="10-15", minute=5))
    # 广发官网公开限额：交易时段每小时第35分钟，与代销源错开。
    sched.add_job(job_quota_gf, CronTrigger(day_of_week="mon-fri", hour="10-15", minute=35))
    # 博时官网公开限额(批量)：交易时段每小时第40分钟。
    sched.add_job(job_quota_bosera, CronTrigger(day_of_week="mon-fri", hour="10-15", minute=40))
    # 易方达官网直销限额(两步式)：交易时段每小时第45分钟。
    sched.add_job(job_quota_efunds, CronTrigger(day_of_week="mon-fri", hour="10-15", minute=45))
    # 官方公告元数据每日低频采集；访问明细每日清理，业务历史仍按周清理。
    sched.add_job(job_announcements, CronTrigger(day_of_week="mon-fri", hour=8, minute=35))
    sched.add_job(job_official_rules, CronTrigger(day_of_week="mon-fri", hour=8, minute=55))
    sched.add_job(job_etf_metadata, CronTrigger(day_of_week="mon-fri", hour=8, minute=20))
    sched.add_job(job_etf_announcements, CronTrigger(day_of_week="mon-fri", hour=8, minute=45))
    sched.add_job(job_etf_quotes, OrTrigger([
        CronTrigger(day_of_week="mon-fri", hour=clock.hour, minute=clock.minute)
        for clock in ETF_QUOTE_TIMES
    ]))
    sched.add_job(job_analytics_maintenance, CronTrigger(hour=3, minute=10))
    sched.add_job(job_maintenance, CronTrigger(day_of_week="sun", hour=3, minute=20))
    log.info("调度器已启动: ETF元数据8:20, ETF公告8:45, ETF行情%s",
             " / ".join(f"{clock:%H:%M}" for clock in ETF_QUOTE_TIMES))
    try:
        sched.start()
    except (KeyboardInterrupt, SystemExit):
        log.info("调度器已停止")


def run_once_quota(limit=None):
    codes = get_qdii_codes()
    if limit is not None:
        codes = codes[:limit]
    s, n, f = _run_task("quota", SOURCE_EASTMONEY, len(codes),
                        lambda run_id: collect_quota(codes, run_id=run_id), "限额采集")
    print(f"限额采集完成: 成功{s} 无数据{n} 失败{f} 共{len(codes)}")
    return s, n, f


def run_once_quota_gf(limit=None):
    codes = get_gf_codes()
    if limit is not None:
        codes = codes[:limit]
    s, n, f = _run_task("quota_gf", SOURCE_GUANGFA, len(codes),
                        lambda run_id: collect_gf(codes, run_id=run_id), "广发限额采集")
    print(f"广发限额采集完成: 成功{s} 无数据{n} 失败{f} 共{len(codes)}")
    return s, n, f


def run_once_quota_bosera():
    codes = get_bosera_codes()
    s, n, f = _run_task("quota_bosera", SOURCE_BOSERA, len(codes),
                        lambda run_id: collect_bosera(run_id=run_id), "博时限额采集")
    print(f"博时限额采集完成: 成功{s} 无数据{n} 失败{f} 共{len(codes)}")
    return s, n, f


def run_once_quota_efunds():
    codes = get_efunds_codes()
    s, n, f = _run_task("quota_efunds", SOURCE_EFUNDS, len(codes),
                        lambda run_id: collect_efunds(run_id=run_id), "易方达限额采集")
    print(f"易方达限额采集完成: 成功{s} 无数据{n} 失败{f} 共{len(codes)}")
    return s, n, f


def run_once_announcements(limit=None):
    codes = get_qdii_codes()
    if limit is not None:
        codes = codes[:limit]
    return _run_task(
        "announcements", SOURCE_CSRC_EID, len(codes),
        lambda run_id: collect_announcements(codes, run_id=run_id), "官方公告采集")


def run_once_official_rules():
    total = supported_announcement_count()
    return _run_task(
        "official_rules", SOURCE_CSRC_EID, total,
        lambda run_id: sync_supported_official_rules(),
        "官方公告规则解析",
    )


def run_once_fund_list():
    total, qdii = _run_fund_list()
    print(f"基金清单更新: 共{total}只, QDII {qdii}只")


def run_once_etf_metadata(limit=None):
    total = limit or _etf_candidate_count()
    s, n, f = _run_task(
        "etf_metadata", "sse_szse", total,
        lambda run_id: collect_etf_metadata(limit=limit), "ETF 元数据采集",
    )
    print(f"ETF 元数据采集完成: 成功{s} 无数据{n} 失败{f}")
    return s, n, f


def run_once_etf_quotes(limit=None):
    total = limit or _etf_count()
    s, n, f = _run_task(
        "etf_quotes", "sse_szse", total,
        lambda run_id: collect_etf_quotes(limit=limit), "ETF 行情采集",
    )
    print(f"ETF 行情采集完成: 成功{s} 无数据{n} 失败{f}")
    return s, n, f


def run_once_etf_announcements(limit=None):
    total = limit or _etf_count()
    s, n, f = _run_task(
        "etf_announcements", "sse_szse", total,
        lambda run_id: collect_etf_announcements(limit=limit), "ETF 官方公告采集",
    )
    print(f"ETF 官方公告采集完成: 成功{s} 无数据{n} 失败{f}")
    return s, n, f


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description="QDII额度调度器")
    p.add_argument("cmd", choices=["serve", "quota", "gfquota", "boseraquota", "efundsquota",
                                   "fundlist", "announcements", "officialrules", "etfmeta",
                                   "etfquotes", "etfannouncements", "maintenance"],
                   nargs="?", default="serve",
                   help="serve=启动定时; quota=代销; gfquota/boseraquota=官网公开限额; efundsquota=官网直销; fundlist=更新清单; announcements=官方公告; officialrules=解析已支持公告正文; maintenance=历史清理")
    p.add_argument("--limit", type=int, help="quota/gfquota/announcements 时仅处理前 N 只")
    args = p.parse_args()

    if args.cmd == "serve":
        start_scheduler()
    else:
        logging.basicConfig(level=logging.INFO,
                            format="%(asctime)s %(levelname)s %(message)s")
        if args.cmd == "quota":
            run_once_quota(args.limit)
        elif args.cmd == "gfquota":
            run_once_quota_gf(args.limit)
        elif args.cmd == "boseraquota":
            run_once_quota_bosera()
        elif args.cmd == "efundsquota":
            run_once_quota_efunds()
        elif args.cmd == "fundlist":
            run_once_fund_list()
        elif args.cmd == "announcements":
            run_once_announcements(args.limit)
        elif args.cmd == "officialrules":
            run_once_official_rules()
        elif args.cmd == "etfmeta":
            run_once_etf_metadata(args.limit)
        elif args.cmd == "etfquotes":
            run_once_etf_quotes(args.limit)
        elif args.cmd == "etfannouncements":
            run_once_etf_announcements(args.limit)
        elif args.cmd == "maintenance":
            job_maintenance()
