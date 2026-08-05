"""统一 HTTP 采集工具: 带退避重试的 GET。

仅对可恢复请求错误、429 和 5xx 重试，其他 4xx 立即放弃；
指数退避 + 抖动, 尊重 Retry-After。返回 response 或 None。

各采集器原先各自实现“固定 sleep(2) 重试 MAX_RETRY 次”, 存在两个问题:
1) 对 404 等不可恢复错误也重试, 浪费请求且拖慢采集;
2) 无退避抖动, 并发重试易形成同步风暴, 也未尊重 Retry-After。
本模块统一收敛上述行为。
"""
import logging
import random
import threading
import time

import requests

from config import UA, REQUEST_TIMEOUT, MAX_RETRY

log = logging.getLogger(__name__)


class RequestRateLimiter:
    """线程安全的聚合请求启动速率限制器，无初始突发容量。"""

    def __init__(self, requests_per_second, *, clock=time.monotonic,
                 sleeper=time.sleep):
        if requests_per_second <= 0:
            raise ValueError("requests_per_second 必须大于 0")
        self.requests_per_second = float(requests_per_second)
        self._interval = 1.0 / self.requests_per_second
        self._clock = clock
        self._sleep = sleeper
        self._lock = threading.Lock()
        self._next_allowed = 0.0
        self._attempts = 0
        self._retries = 0
        self._http_429 = 0

    def acquire(self):
        """分配下一个请求时隙；等待发生在锁外。"""
        with self._lock:
            now = self._clock()
            slot = max(now, self._next_allowed)
            self._next_allowed = slot + self._interval
            self._attempts += 1
        delay = slot - now
        if delay > 0:
            self._sleep(delay)

    def record_retry(self):
        with self._lock:
            self._retries += 1

    def record_429(self):
        with self._lock:
            self._http_429 += 1

    def snapshot(self):
        with self._lock:
            return {
                "attempts": self._attempts,
                "retries": self._retries,
                "http_429": self._http_429,
            }


def _backoff_seconds(attempt):
    """指数退避 + 抖动: 1, 2, 4, ... 秒 + [0, 1) 抖动"""
    return (1.0 * (2 ** attempt)) + random.uniform(0, 1.0)


def _retry_after_seconds(response):
    """解析 Retry-After 头(秒数形式); HTTP-date 形式或缺失返回 None"""
    ra = response.headers.get("Retry-After")
    if not ra:
        return None
    try:
        return float(ra)
    except ValueError:
        return None  # HTTP-date 形式不解析, 交由退避兜底


def _http_request(method, url, *, headers=None, params=None, data=None,
                  timeout=REQUEST_TIMEOUT, max_retry=MAX_RETRY, session=None,
                  rate_limiter=None):
    """带退避重试的公开 HTTP 请求。

    - requests 请求异常 / 429 / 5xx: 可恢复, 退避后重试(429/5xx 优先用 Retry-After)
    - 其他 4xx: 不可恢复, 立即返回 None
    - 2xx / 3xx: 返回 response
    重试耗尽返回 None。
    """
    sess = session or requests
    hdrs = {"User-Agent": UA, **(headers or {})}
    last_reason = None
    for i in range(max_retry + 1):
        retry_delay = None
        if rate_limiter is not None:
            if i > 0:
                rate_limiter.record_retry()
            rate_limiter.acquire()
        try:
            r = sess.request(method, url, headers=hdrs, params=params, data=data,
                             timeout=timeout)
        except requests.RequestException as e:
            last_reason = f"网络异常: {e!s}"
            retry_delay = _backoff_seconds(i)
        else:
            if 200 <= r.status_code < 400:
                return r
            if r.status_code == 429 or 500 <= r.status_code < 600:
                if r.status_code == 429 and rate_limiter is not None:
                    rate_limiter.record_429()
                last_reason = f"HTTP {r.status_code}"
                ra = _retry_after_seconds(r)
                retry_delay = (min(60.0, max(0.0, ra)) if ra is not None
                               else _backoff_seconds(i))
            else:
                log.warning("HTTP %d 不可恢复, 放弃 %s", r.status_code, url)
                return None
        if i < max_retry and retry_delay is not None:
            time.sleep(retry_delay)
    log.warning("请求最终失败(重试 %d 次) %s: %s", max_retry, url, last_reason)
    return None


def http_get(url, *, headers=None, params=None, timeout=REQUEST_TIMEOUT,
             max_retry=MAX_RETRY, session=None, rate_limiter=None):
    return _http_request("GET", url, headers=headers, params=params, timeout=timeout,
                         max_retry=max_retry, session=session,
                         rate_limiter=rate_limiter)


def http_post(url, *, headers=None, params=None, data=None, timeout=REQUEST_TIMEOUT,
              max_retry=MAX_RETRY, session=None, rate_limiter=None):
    return _http_request("POST", url, headers=headers, params=params, data=data,
                         timeout=timeout, max_retry=max_retry, session=session,
                         rate_limiter=rate_limiter)
