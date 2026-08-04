"""调度器：交易时段每小时采集限额，每日更新基金清单"""
import os
import sys
import logging
from datetime import datetime, timezone, timedelta

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from collectors.fund_list import collect_fund_list, get_qdii_codes  # noqa: E402
from collectors.quota import collect_quota  # noqa: E402
from collectors.guangfa import collect_gf, get_gf_codes  # noqa: E402
from collectors.bosera import collect_bosera, get_bosera_codes  # noqa: E402
from collectors.efunds import collect_efunds, get_efunds_codes  # noqa: E402
from db import get_conn  # noqa: E402
from config import TRADE_HOURS  # noqa: E402

log = logging.getLogger(__name__)
BJT = timezone(timedelta(hours=8))  # 北京时间


def is_trade_time():
    return datetime.now(BJT).hour in TRADE_HOURS


def job_fund_list():
    log.info("开始更新基金清单...")
    started = datetime.now(BJT).isoformat(timespec="seconds")
    try:
        total, qdii = collect_fund_list()
        status = "ok"
        msg = f"共{total}只, QDII {qdii}只"
    except Exception as e:  # noqa: BLE001
        log.exception("基金清单更新失败")
        total = qdii = 0
        status, msg = "fail", str(e)
    finished = datetime.now(BJT).isoformat(timespec="seconds")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO collect_log(task,status,total,success,fail,started_at,finished_at,message) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("fund_list", status, total, qdii, 0, started, finished, msg))


def job_quota():
    if not is_trade_time():
        log.info("非交易时段, 跳过限额采集")
        return
    started = datetime.now(BJT).isoformat(timespec="seconds")
    codes = get_qdii_codes()
    log.info("开始限额采集, 共 %d 只", len(codes))
    s, f = collect_quota(codes)
    finished = datetime.now(BJT).isoformat(timespec="seconds")
    status = "ok" if f == 0 else "partial"
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO collect_log(task,status,total,success,fail,started_at,finished_at,message) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("quota", status, len(codes), s, f, started, finished, ""))
    log.info("限额采集完成: 成功%d 失败%d", s, f)


def job_quota_gf():
    """广发官网直销限额采集(独立校验源)"""
    if not is_trade_time():
        log.info("非交易时段, 跳过广发限额采集")
        return
    started = datetime.now(BJT).isoformat(timespec="seconds")
    codes = get_gf_codes()
    log.info("开始广发限额采集, 共 %d 只", len(codes))
    s, f = collect_gf(codes)
    finished = datetime.now(BJT).isoformat(timespec="seconds")
    status = "ok" if f == 0 else "partial"
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO collect_log(task,status,total,success,fail,started_at,finished_at,message) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("quota_gf", status, len(codes), s, f, started, finished, ""))
    log.info("广发限额采集完成: 成功%d 失败%d", s, f)


def job_quota_bosera():
    """博时官网直销限额采集(批量列表模式, 独立校验源)"""
    if not is_trade_time():
        log.info("非交易时段, 跳过博时限额采集")
        return
    started = datetime.now(BJT).isoformat(timespec="seconds")
    codes = get_bosera_codes()
    log.info("开始博时限额采集, 共 %d 只", len(codes))
    s, f = collect_bosera()
    finished = datetime.now(BJT).isoformat(timespec="seconds")
    status = "ok" if f == 0 else "partial"
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO collect_log(task,status,total,success,fail,started_at,finished_at,message) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("quota_bosera", status, len(codes), s, f, started, finished, ""))
    log.info("博时限额采集完成: 成功%d 失败%d", s, f)


def job_quota_efunds():
    """易方达官网直销限额采集(两步式日期驱动, 独立校验源)"""
    if not is_trade_time():
        log.info("非交易时段, 跳过易方达限额采集")
        return
    started = datetime.now(BJT).isoformat(timespec="seconds")
    codes = get_efunds_codes()
    log.info("开始易方达限额采集, 共 %d 只", len(codes))
    s, f = collect_efunds()
    finished = datetime.now(BJT).isoformat(timespec="seconds")
    status = "ok" if f == 0 else "partial"
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO collect_log(task,status,total,success,fail,started_at,finished_at,message) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("quota_efunds", status, len(codes), s, f, started, finished, ""))
    log.info("易方达限额采集完成: 成功%d 失败%d", s, f)


def start_scheduler():
    """启动定时调度(阻塞)"""
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    sched = BlockingScheduler(timezone="Asia/Shanghai")
    # 每个交易日 9:30 更新基金清单
    sched.add_job(job_fund_list, CronTrigger(day_of_week="mon-fri", hour=9, minute=30))
    # 交易时段 10:00-15:00 每小时第5分钟采集限额
    sched.add_job(job_quota, CronTrigger(day_of_week="mon-fri", hour="10-15", minute=5))
    # 广发官网直销限额(校验源): 交易时段每小时第35分钟, 与代销源错开
    sched.add_job(job_quota_gf, CronTrigger(day_of_week="mon-fri", hour="10-15", minute=35))
    # 博时官网直销限额(校验源, 批量): 交易时段每小时第40分钟
    sched.add_job(job_quota_bosera, CronTrigger(day_of_week="mon-fri", hour="10-15", minute=40))
    # 易方达官网直销限额(校验源, 两步式): 交易时段每小时第45分钟
    sched.add_job(job_quota_efunds, CronTrigger(day_of_week="mon-fri", hour="10-15", minute=45))
    log.info("调度器已启动: 清单每日9:30, 限额10:05, 广发10:35, 博时10:40, 易方达10:45")
    try:
        sched.start()
    except (KeyboardInterrupt, SystemExit):
        log.info("调度器已停止")


def run_once_quota(limit=None):
    codes = get_qdii_codes()
    if limit:
        codes = codes[:limit]
    s, f = collect_quota(codes)
    print(f"限额采集完成: 成功{s} 失败{f} 共{len(codes)}")
    return s, f


def run_once_quota_gf(limit=None):
    codes = get_gf_codes()
    if limit:
        codes = codes[:limit]
    s, f = collect_gf(codes)
    print(f"广发限额采集完成: 成功{s} 失败{f} 共{len(codes)}")
    return s, f


def run_once_quota_bosera():
    codes = get_bosera_codes()
    s, f = collect_bosera()
    print(f"博时限额采集完成: 成功{s} 失败{f} 共{len(codes)}")
    return s, f


def run_once_quota_efunds():
    codes = get_efunds_codes()
    s, f = collect_efunds()
    print(f"易方达限额采集完成: 成功{s} 失败{f} 共{len(codes)}")
    return s, f


def run_once_fund_list():
    total, qdii = collect_fund_list()
    print(f"基金清单更新: 共{total}只, QDII {qdii}只")


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description="QDII额度调度器")
    p.add_argument("cmd", choices=["serve", "quota", "gfquota", "boseraquota", "efundsquota", "fundlist"],
                   nargs="?", default="serve",
                   help="serve=启动定时; quota=代销; gfquota=广发; boseraquota=博时; efundsquota=易方达; fundlist=更新清单")
    p.add_argument("--limit", type=int, help="quota/gfquota时仅采集前N只(测试用)")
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
