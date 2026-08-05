#!/usr/bin/env python3
"""使用 SQLite Online Backup API 创建一致性备份并执行保留策略。"""
import argparse
import os
import sqlite3
import sys
from contextlib import ExitStack, closing
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from config import DB_PATH


def backup_database(source, output_dir, keep_days=14):
    source = Path(source)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = output_dir / f"qdii-radar-{stamp}.db"
    temporary = target.with_suffix(".db.tmp")

    try:
        with ExitStack() as stack:
            src = stack.enter_context(closing(
                sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
            ))
            dst = stack.enter_context(closing(sqlite3.connect(temporary)))
            src.backup(dst)
            check = dst.execute("PRAGMA quick_check").fetchone()[0]
            if check != "ok":
                raise RuntimeError(f"备份完整性检查失败: {check}")
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    os.replace(temporary, target)

    cutoff = datetime.now() - timedelta(days=keep_days)
    for old in output_dir.glob("qdii-radar-*.db"):
        if old != target and datetime.fromtimestamp(old.stat().st_mtime) < cutoff:
            old.unlink()
    return target


def main():
    parser = argparse.ArgumentParser(description="备份 QDII Radar SQLite 数据库")
    parser.add_argument("--source", default=str(DB_PATH))
    parser.add_argument("--output-dir", default="backups")
    parser.add_argument("--keep-days", type=int, default=14)
    args = parser.parse_args()
    print(backup_database(args.source, args.output_dir, args.keep_days))


if __name__ == "__main__":
    main()
