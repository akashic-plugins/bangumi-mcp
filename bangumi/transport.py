"""两个 API 共用的 HTTP 策略。每个并发请求独占会话，只复用空闲连接。"""

from __future__ import annotations

import asyncio
import math
import threading
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Protocol, TypeVar

import requests

T = TypeVar("T")

# requests 的连接超时也限制 TLS 握手。本机经系统网络握手实测需 6~8 秒。
REQUEST_TIMEOUT = (12.0, 15.0)
_MAX_IDLE_SESSIONS = 4
cancellation: ContextVar[threading.Event | None] = ContextVar(
    "bangumi_cancellation", default=None
)


async def run_sync_to_completion(method: Callable[[], T]) -> T:
    # create_task 捕获当前上下文，线程和本次任务共享同一个停止信号。
    stop = threading.Event()
    token = cancellation.set(stop)
    try:
        work = asyncio.create_task(asyncio.to_thread(method))
    finally:
        cancellation.reset(token)
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        # 线程不能被强制取消。阻止后续请求，并在释放租约前等当前请求退出。
        stop.set()
        drain = asyncio.gather(work, return_exceptions=True)
        while not drain.done():
            try:
                await asyncio.shield(drain)
            except asyncio.CancelledError:
                # 再次取消也不能让持有凭据的工作线程脱离任务。
                continue
        raise


class ApiError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
        network_error: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds
        self.network_error = network_error


class HttpTransport(Protocol):
    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response: ...


class SessionPool:
    """运行时持有连接，凭据和 Cookie 不随连接跨调用传递。"""

    def __init__(self) -> None:
        self._idle: list[requests.Session] = []
        self._lock = threading.Lock()
        self._closed = False

    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        with self._lock:
            if self._closed:
                raise RuntimeError("插件 HTTP 会话已关闭")
            session = self._idle.pop() if self._idle else requests.Session()
        try:
            # 显式 auth 阻止 requests 从 .netrc 覆盖本次租约的 Authorization。
            # 保留 trust_env，让环境代理和 CA 配置继续生效。
            return session.request(method, url, auth=lambda request: request, **kwargs)
        finally:
            session.cookies.clear()
            with self._lock:
                keep = not self._closed and len(self._idle) < _MAX_IDLE_SESSIONS
                if keep:
                    self._idle.append(session)
            if not keep:
                session.close()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            idle, self._idle = self._idle, []
        for session in idle:
            session.close()


def request(
    session: HttpTransport,
    error_type: type[ApiError],
    service: str,
    method: str,
    url: str,
    *,
    write: bool = False,
    **kwargs: Any,
) -> requests.Response:
    """只发送一次。连接中断也可能发生在写入完成后，禁止按异常类型重放。"""

    stop = cancellation.get()
    if stop is not None and stop.is_set():
        raise asyncio.CancelledError
    try:
        return session.request(
            method, url, timeout=REQUEST_TIMEOUT, allow_redirects=False, **kwargs
        )
    except requests.ConnectTimeout:
        code, message = "connect_timeout", "连接超时"
    except requests.Timeout:
        code, message = "timeout", "请求超时"
    except requests.exceptions.ProxyError:
        code, message = "proxy", "代理连接失败"
    except requests.exceptions.SSLError:
        code, message = "tls", "TLS 握手或证书校验失败"
    except requests.ConnectionError:
        code, message = "connection", "连接失败或中断"
    except (requests.RequestException, OSError):
        code, message = "request", "请求失败"
    # 不把原异常（可能含代理地址、请求头等）带入工具结果或日志。
    if write:
        message += "，远端结果未知，请先查询当前状态"
    raise error_type(f"{service} API {message}", network_error=code)


def retry_after_seconds(response: requests.Response) -> float | None:
    headers = getattr(response, "headers", {})
    value = headers.get("Retry-After") if isinstance(headers, Mapping) else None
    if not isinstance(value, str) or not value.strip():
        return None
    clean = value.strip()
    try:
        seconds = float(clean)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(clean)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            seconds = (retry_at - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    if not math.isfinite(seconds) or not 0 <= seconds <= 86_400:
        return None
    return seconds
