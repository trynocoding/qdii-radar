from datetime import datetime, timedelta

import db
from scripts.scheduler_health import healthy
from tests.db_case import TemporaryDatabaseCase


class TestSchedulerHealth(TemporaryDatabaseCase):
    def test_superseded_orphan_does_not_keep_service_unhealthy(self):
        now = datetime.now()
        old = (now - timedelta(hours=3)).isoformat(timespec="seconds")
        recent = (now - timedelta(minutes=5)).isoformat(timespec="seconds")
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO collect_log(task,status,started_at) VALUES ('quota','running',?)",
                (old,),
            )
            conn.execute(
                "INSERT INTO collect_log(task,status,started_at,finished_at) "
                "VALUES ('quota','ok',?,?)",
                (recent, recent),
            )
        self.assertTrue(healthy(now))

    def test_latest_stuck_run_is_unhealthy(self):
        now = datetime.now()
        old = (now - timedelta(hours=3)).isoformat(timespec="seconds")
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO collect_log(task,status,started_at) VALUES ('quota','running',?)",
                (old,),
            )
        self.assertFalse(healthy(now))
