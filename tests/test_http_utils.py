import unittest
from unittest.mock import Mock, patch

import requests

from collectors.http_utils import http_get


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


if __name__ == "__main__":
    unittest.main()
