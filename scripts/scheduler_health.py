#!/usr/bin/env python3
"""容器调度器健康检查：识别卡住批次和长期无成功运行。"""
from datetime import datetime, timedelta
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from db import get_conn


def healthy(now=None):
    now = now or datetime.now()
    with get_conn() as conn:
        running = conn.execute(
            "SELECT started_at FROM collect_log cl WHERE status='running' "
            "AND id=(SELECT MAX(id) FROM collect_log WHERE task=cl.task) "
            "ORDER BY started_at LIMIT 1"
        ).fetchone()
        if running and datetime.fromisoformat(running[0]) < now - timedelta(hours=2):
            return False
        latest = conn.execute(
            "SELECT finished_at FROM collect_log WHERE task='quota' AND status IN ('ok','partial') "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        etf_total = conn.execute(
            "SELECT COUNT(*) FROM etf_metadata WHERE active=1"
        ).fetchone()[0]
        latest_etf = conn.execute(
            "SELECT finished_at FROM collect_log WHERE task='etf_quotes' "
            "AND status IN ('ok','partial') ORDER BY id DESC LIMIT 1"
        ).fetchone()
    # 初次部署允许尚无运行记录；Web 会明确显示数据为空。
    quota_ok = not latest or datetime.fromisoformat(latest[0]) >= now - timedelta(days=4)
    etf_ok = (not etf_total or (latest_etf is not None
              and datetime.fromisoformat(latest_etf[0]) >= now - timedelta(days=4)))
    return quota_ok and etf_ok


if __name__ == "__main__":
    raise SystemExit(0 if healthy() else 1)
