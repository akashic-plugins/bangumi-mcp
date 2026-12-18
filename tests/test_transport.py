"""只替换请求的最后发送步骤，验证 requests 会话、认证和重定向策略。"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
import requests
from bangumi_test_plugin.bangumi.anilist import AniListApiError, AniListClient
from bangumi_test_plugin.bangumi.client import BangumiApiError, BangumiClient
from bangumi_test_plugin.bangumi.settings import BangumiRuntimeConfig
from bangumi_test_plugin.bangumi.transport import SessionPool, retry_after_seconds


def test_pool_reuses_connection_adapter_but_not_credentials_or_cookies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.test:8080")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setattr(
        requests.sessions, "get_netrc_auth", lambda url: ("other", "auth")
    )
    sent: list[requests.PreparedRequest] = []
    adapters: list[requests.adapters.HTTPAdapter] = []

    def send(adapter, request, **kwargs):
        adapters.append(adapter)
        sent.append(request)
        assert "Cookie" not in request.headers
        assert kwargs["proxies"]["https"] == "http://proxy.example.test:8080"
        assert kwargs["verify"]
        assert kwargs["timeout"] == (12.0, 15.0)
        response = requests.Response()
        response.request = request
        response.status_code = 200
        response._content = b'{"username":"tester"}'
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    tokens = iter(["first", "second"])
    pool = SessionPool()
    client = BangumiClient(BangumiRuntimeConfig(lambda: next(tokens)), session=pool)
    client.get_me()
    session = pool._idle[0]
    close = Mock(wraps=session.close)
    monkeypatch.setattr(session, "close", close)
    # 模拟响应给当前请求写入 Cookie，下一次借出前必须清空。
    original_send = session.send

    def receive_cookie(*args, **kwargs):
        response = original_send(*args, **kwargs)
        session.cookies.set("server", "one-call")
        return response

    monkeypatch.setattr(session, "send", receive_cookie)
    client.get_me()
    assert not session.cookies
    assert adapters[0] is adapters[1]
    assert [r.headers["Authorization"] for r in sent] == [
        "Bearer first",
        "Bearer second",
    ]
    assert "Authorization" not in session.headers
    pool.close()
    pool.close()
    close.assert_called_once()
    with pytest.raises(RuntimeError, match="已关闭"):
        pool.request("GET", "https://api.bgm.tv/v0/me")


def test_pool_isolates_concurrent_requests_and_closes_inflight_on_return(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = SessionPool()
    barrier = threading.Barrier(3, timeout=3)
    sessions: list[requests.Session] = []
    closed: list[requests.Session] = []

    def in_flight(session, *args, **kwargs):
        sessions.append(session)
        barrier.wait()
        barrier.wait()
        return requests.Response()

    monkeypatch.setattr(requests.Session, "request", in_flight)
    monkeypatch.setattr(
        requests.Session, "close", lambda session: closed.append(session)
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        calls = [
            executor.submit(pool.request, "GET", "https://api.bgm.tv/v0/me")
            for _ in range(2)
        ]
        barrier.wait()
        pool.close()
        assert not closed
        barrier.wait()
        for call in calls:
            call.result()
    assert len(set(sessions)) == 2
    assert set(closed) == set(sessions)


@pytest.mark.parametrize(
    ("exception", "code"),
    [
        (requests.ConnectTimeout, "connect_timeout"),
        (requests.ReadTimeout, "timeout"),
        (requests.exceptions.ProxyError, "proxy"),
        (requests.exceptions.SSLError, "tls"),
        (requests.ConnectionError, "connection"),
        (requests.exceptions.ChunkedEncodingError, "request"),
        (OSError, "request"),
    ],
)
def test_transport_errors_are_sanitized_and_writes_never_replayed(
    exception: type[OSError],
    code: str,
) -> None:
    transport = Mock()
    transport.request.side_effect = exception("sensitive details")
    client = BangumiClient(BangumiRuntimeConfig(lambda: "unused"), session=transport)
    for write in (
        lambda: client.set_collection_type(1, 3),
        lambda: client.set_episode_collections(1, [2]),
    ):
        with pytest.raises(BangumiApiError, match="远端结果未知") as caught:
            write()
        assert caught.value.network_error == code
        assert "sensitive" not in str(caught.value)
        assert caught.value.__context__ is None
        transport.request.assert_called_once()
        transport.reset_mock()
    with pytest.raises(AniListApiError) as caught_ani:
        AniListClient(user_agent="test", session=transport).get_anime(1)
    assert caught_ani.value.network_error == code
    assert "sensitive" not in str(caught_ani.value)
    assert "远端结果未知" not in str(caught_ani.value)
    transport.request.assert_called_once()


@pytest.mark.parametrize("status_code", [301, 307, 308])
def test_redirect_does_not_send_a_second_request(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    urls = []

    def redirect(adapter, request, **kwargs):
        urls.append(request.url)
        response = requests.Response()
        response.request = request
        response.url = request.url
        response.status_code = status_code
        response.headers["Location"] = "https://elsewhere.example.test/"
        response._content = b""
        response._content_consumed = True
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", redirect)
    pool = SessionPool()
    try:
        with pytest.raises(BangumiApiError) as error:
            BangumiClient(
                BangumiRuntimeConfig(lambda: "test"), session=pool
            ).set_collection_type(1, 3)
        assert error.value.status_code == status_code
        with pytest.raises(AniListApiError) as ani_error:
            AniListClient(user_agent="test", session=pool).get_anime(1)
        assert ani_error.value.status_code == status_code
        assert urls == [
            "https://api.bgm.tv/v0/users/-/collections/1",
            "https://graphql.anilist.co/",
        ]
    finally:
        pool.close()


@pytest.mark.parametrize("bad", ["nan", "inf", "-1", "86401", "invalid", ""])
def test_retry_after_rejects_invalid_values(bad: str) -> None:
    response = requests.Response()
    response.headers["Retry-After"] = bad
    assert retry_after_seconds(response) is None
