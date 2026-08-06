import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, call, patch

import db
from collectors.quota import (
    FetchResult,
    _ThreadSessions,
    collect_quota,
)
from tests.db_case import TemporaryDatabaseCase


def parsed(status="开放申购"):
    purchase_status = "purchasable" if status != "暂停申购" else "suspended"
    return {
        "subscribe_status": status,
        "daily_limit_yuan": None,
        "daily_limit_raw": None,
        "raw_text": status,
        "purchase_status": purchase_status,
        "sale_status": "on_sale",
        "limit_state": "not_stated" if status == "开放申购" else "unknown",
    }


class TestQuotaConcurrency(unittest.TestCase):
    def test_worker_failure_is_isolated_and_counts_are_complete(self):
        def fetch(code, _sessions, _limiter):
            if code == "bad":
                raise RuntimeError("broken page")
            return FetchResult(code, parsed(), None, "2026-08-05T10:00:00")

        with patch("collectors.quota._fetch_one", side_effect=fetch), patch(
                "collectors.quota.save_observations_batch",
                side_effect=lambda items, _source, **_kwargs:
                ["success"] * len(items)):
            with self.assertLogs("collectors.quota", level="ERROR") as logs:
                result = collect_quota(
                    ["one", "bad", "two"], concurrency=2,
                    rate_limit=100, batch_size=2,
                )

        self.assertEqual(result, (2, 0, 1))
        self.assertEqual(sum(result), 3)
        self.assertIn("bad", "\n".join(logs.output))

    def test_completed_results_are_flushed_in_small_batches(self):
        def fetch(code, _sessions, _limiter):
            status = "限大额" if code == "partial" else "开放申购"
            return FetchResult(
                code, parsed(status), None, "2026-08-05T10:00:00",
            )

        batch_sizes = []
        writer_threads = []
        caller_thread = threading.get_ident()

        def save(items, _source, **_kwargs):
            batch_sizes.append(len(items))
            writer_threads.append(threading.get_ident())
            return [
                "no_data" if item.code == "partial" else "success"
                for item in items
            ]

        with patch("collectors.quota._fetch_one", side_effect=fetch), patch(
                "collectors.quota.save_observations_batch",
                side_effect=save):
            result = collect_quota(
                ["one", "two", "partial", "three", "four"],
                concurrency=2, rate_limit=100, batch_size=2,
            )

        self.assertEqual(result, (4, 1, 0))
        self.assertEqual(batch_sizes, [2, 2, 1])
        self.assertEqual(writer_threads, [caller_thread] * 3)

    def test_thread_local_sessions_are_reused_then_closed(self):
        created = []
        create_lock = threading.Lock()
        barrier = threading.Barrier(2)

        def factory():
            session = Mock()
            with create_lock:
                created.append(session)
            return session

        sessions = _ThreadSessions(factory)

        def use_session():
            first = sessions.get()
            barrier.wait(timeout=1)
            return first, sessions.get()

        with ThreadPoolExecutor(max_workers=2) as executor:
            pairs = list(executor.map(lambda _: use_session(), range(2)))

        self.assertEqual(len(created), 2)
        self.assertIs(pairs[0][0], pairs[0][1])
        self.assertIs(pairs[1][0], pairs[1][1])
        self.assertIsNot(pairs[0][0], pairs[1][0])
        sessions.close_all()
        for session in created:
            session.close.assert_called_once_with()

    def test_serial_fallback_keeps_order_and_interval(self):
        events = []

        def fetch_html(code, _session):
            events.append(("rule", code))
            return "rule"

        def fetch_fund_page(code, _session):
            events.append(("sale", code))
            return "sale"

        with patch("collectors.quota.fetch_html", side_effect=fetch_html), patch(
                "collectors.quota.fetch_fund_page",
                side_effect=fetch_fund_page), patch(
                "collectors.quota.parse_trade_status",
                return_value=parsed()), patch(
                "collectors.quota.parse_sale_status", return_value=True), patch(
                "collectors.quota.apply_sale_status",
                side_effect=lambda value, _sale: value), patch(
                "collectors.quota.parse_manager", return_value=None), patch(
                "collectors.quota.save_observations_batch",
                return_value=["success"]), patch(
                "collectors.quota.time.sleep") as sleep:
            result = collect_quota(
                ["one", "two", "three"], concurrency=1, interval=2,
            )

        self.assertEqual(result, (3, 0, 0))
        self.assertEqual(
            events,
            [
                ("rule", "one"), ("sale", "one"),
                ("rule", "two"), ("sale", "two"),
                ("rule", "three"), ("sale", "three"),
            ],
        )
        self.assertEqual(sleep.call_args_list, [call(2), call(2)])


class TestQuotaConcurrentPersistence(TemporaryDatabaseCase):
    def test_concurrent_results_flow_through_real_batch_store(self):
        codes = ["000001", "000002", "000003"]
        for code in codes:
            self.add_fund(code=code)

        def fetch(code, _sessions, _limiter):
            return FetchResult(
                code, parsed(), f"管理人{code}",
                f"2026-08-05T10:00:0{int(code[-1])}",
            )

        with patch("collectors.quota._fetch_one", side_effect=fetch):
            result = collect_quota(
                codes, concurrency=2, rate_limit=100, batch_size=2,
            )

        with db.get_conn() as conn:
            current_count = conn.execute(
                "SELECT COUNT(*) FROM quota_current"
            ).fetchone()[0]
            snapshot_count = conn.execute(
                "SELECT COUNT(*) FROM quota_snapshots"
            ).fetchone()[0]
            managers = [row[0] for row in conn.execute(
                "SELECT manager FROM funds ORDER BY code"
            )]
        self.assertEqual(result, (3, 0, 0))
        self.assertEqual(current_count, 3)
        self.assertEqual(snapshot_count, 3)
        self.assertEqual(
            managers, ["管理人000001", "管理人000002", "管理人000003"],
        )


if __name__ == "__main__":
    unittest.main()
