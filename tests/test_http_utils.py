import unittest
import threading
from unittest.mock import Mock, patch

import requests

from collectors.http_utils import RequestRateLimiter, http_get


def response(status, retry_after=None):
    item = Mock(status_code=status)
    item.headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return item


class TestHttpUtils(unittest.TestCase):
    @patch("collectors.http_utils.time.sleep")
    def test_non_retryable_4xx_stops_immediately(self, sleep):
        session = Mock()
        session.request.return_value = response(404)
        self.assertIsNone(http_get("https://example.invalid", session=session))
        self.assertEqual(session.request.call_count, 1)
        sleep.assert_not_called()

    @patch("collectors.http_utils.time.sleep")
    def test_retry_after_is_honored_then_request_succeeds(self, sleep):
        session = Mock()
        expected = response(200)
        session.request.side_effect = [response(429, "0"), expected]
        self.assertIs(http_get("https://example.invalid", session=session), expected)
        self.assertEqual(session.request.call_count, 2)
        sleep.assert_called_once_with(0.0)

    @patch("collectors.http_utils.time.sleep")
    def test_request_exception_is_retried(self, sleep):
        session = Mock()
        expected = response(200)
        session.request.side_effect = [requests.exceptions.SSLError("tls"), expected]
        with patch("collectors.http_utils._backoff_seconds", return_value=0):
            self.assertIs(http_get("https://example.invalid", session=session), expected)
        sleep.assert_called_once_with(0)

    @patch("collectors.http_utils.time.sleep")
    def test_retry_attempts_share_rate_limiter_and_metrics(self, backoff_sleep):
        now = [10.0]

        def limiter_sleep(seconds):
            now[0] += seconds

        limiter = RequestRateLimiter(
            4, clock=lambda: now[0], sleeper=limiter_sleep,
        )
        session = Mock()
        expected = response(200)
        session.request.side_effect = [response(429, "0"), expected]

        self.assertIs(
            http_get(
                "https://example.invalid", session=session,
                rate_limiter=limiter,
            ),
            expected,
        )

        self.assertEqual(
            limiter.snapshot(),
            {"attempts": 2, "retries": 1, "http_429": 1},
        )
        self.assertEqual(now[0], 10.25)
        backoff_sleep.assert_called_once_with(0.0)

    def test_rate_limiter_spaces_slots_without_initial_burst(self):
        now = [100.0]
        delays = []

        def sleeper(seconds):
            delays.append(seconds)
            now[0] += seconds

        limiter = RequestRateLimiter(
            4, clock=lambda: now[0], sleeper=sleeper,
        )
        limiter.acquire()
        limiter.acquire()
        limiter.acquire()

        self.assertEqual(delays, [0.25, 0.25])
        self.assertEqual(limiter.snapshot()["attempts"], 3)

    def test_rate_limiter_does_not_hold_lock_while_sleeping(self):
        sleeping = threading.Event()
        second_waiter_entered = threading.Event()
        release = threading.Event()
        calls = []
        calls_lock = threading.Lock()

        def sleeper(_seconds):
            with calls_lock:
                calls.append(threading.get_ident())
                if len(calls) == 1:
                    sleeping.set()
                else:
                    second_waiter_entered.set()
            release.wait(timeout=1)

        limiter = RequestRateLimiter(4, clock=lambda: 1.0, sleeper=sleeper)
        limiter.acquire()
        first = threading.Thread(target=limiter.acquire)
        second = threading.Thread(target=limiter.acquire)
        first.start()
        self.assertTrue(sleeping.wait(timeout=1))
        second.start()
        self.assertTrue(second_waiter_entered.wait(timeout=1))
        release.set()
        first.join(timeout=1)
        second.join(timeout=1)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())


if __name__ == "__main__":
    unittest.main()
