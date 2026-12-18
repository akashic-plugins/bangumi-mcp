from __future__ import annotations

import json
from typing import Any

import pytest
import requests
from bangumi_test_plugin.bangumi.client import (
    API_BASE_URL,
    BangumiApiError,
    BangumiClient,
)
from bangumi_test_plugin.bangumi.settings import BangumiRuntimeConfig


class FakeResponse:
    """按真实 ``requests.Response`` 建模：payload 为 None 即空 body。

    空 body 时 ``json()`` 必须像真的一样抛 ``JSONDecodeError``——
    Bangumi 写接口线上实测返回 202 + content-length: 0，
    不用空 body 建模就测不出「202 被当 JSON 解析」这个 bug。
    """

    def __init__(
        self,
        status_code: int,
        payload: object = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self.content = (
            b"" if payload is None else json.dumps(payload).encode("utf-8")
        )

    def json(self) -> object:
        if not self.content:
            raise requests.JSONDecodeError("Expecting value", "", 0)
        return self._payload


class FakeSession:
    def __init__(self, *responses: FakeResponse) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        if not self.responses:
            raise AssertionError("unexpected request")
        return self.responses.pop(0)


def client(session: FakeSession, token: str = "secret-token") -> BangumiClient:
    return BangumiClient(
        BangumiRuntimeConfig(
            token_provider=lambda: token,
            user_agent="akashic-plugins/bangumi-mcp/0.5.0 (https://example.test)",
        ),
        session=session,
    )


def test_collection_list_reads_one_page_with_filters() -> None:
    payload = {
        "total": 21,
        "limit": 10,
        "offset": 10,
        "data": [{"subject_id": 42}],
    }
    session = FakeSession(FakeResponse(200, payload))

    result = client(session).list_collections(
        "tester/name",
        subject_type=2,
        collection_type=3,
        limit=10,
        offset=10,
    )

    assert result == payload
    assert session.calls[0]["method"] == "GET"
    assert session.calls[0]["url"].endswith(
        "/v0/users/tester%2Fname/collections"
    )
    assert session.calls[0]["params"] == {
        "subject_type": 2,
        "type": 3,
        "limit": 10,
        "offset": 10,
    }


def test_collection_list_omits_optional_filters() -> None:
    session = FakeSession(
        FakeResponse(
            200,
            {"total": 0, "limit": 10, "offset": 0, "data": []},
        )
    )

    client(session).list_collections("tester")

    assert session.calls[0]["params"] == {"limit": 10, "offset": 0}


def test_collection_list_accepts_empty_page_beyond_total() -> None:
    session = FakeSession(
        FakeResponse(
            200,
            {"total": 5, "limit": 10, "offset": 10, "data": []},
        )
    )

    result = client(session).list_collections("tester", offset=10)

    assert result["data"] == []


@pytest.mark.parametrize(
    "payload",
    [
        {"total": True, "limit": 10, "offset": 0, "data": []},
        {"total": 0, "limit": 51, "offset": 0, "data": []},
        {"total": 0, "limit": 10, "offset": -1, "data": []},
        {"total": 0, "limit": 10, "offset": 0, "data": {}},
        {"total": 1, "limit": 10, "offset": 0, "data": [1]},
        {"total": 0, "limit": 20, "offset": 0, "data": []},
    ],
)
def test_collection_list_rejects_invalid_pages(payload: object) -> None:
    session = FakeSession(FakeResponse(200, payload))

    with pytest.raises(BangumiApiError):
        client(session).list_collections("tester")


@pytest.mark.parametrize(
    ("limit", "offset"),
    [(0, 0), (51, 0), (True, 0), (10, -1), (10, False)],
)
def test_collection_list_rejects_invalid_request_pagination(
    limit: object,
    offset: object,
) -> None:
    session = FakeSession()

    with pytest.raises((TypeError, ValueError)):
        client(session).list_collections(  # type: ignore[arg-type]
            "tester",
            limit=limit,
            offset=offset,
        )
    assert session.calls == []


def test_status_write_only_sends_collection_type() -> None:
    session = FakeSession(FakeResponse(204))

    client(session).set_collection_type(42, 3)

    assert session.calls == [
        {
            "method": "POST",
            "url": f"{API_BASE_URL}/v0/users/-/collections/42",
            "headers": {
                "Accept": "application/json",
                "Authorization": "Bearer secret-token",
                "User-Agent": (
                    "akashic-plugins/bangumi-mcp/0.5.0 "
                    "(https://example.test)"
                ),
            },
            "params": None,
            "json": {"type": 3},
            "timeout": (12.0, 15.0),
            "allow_redirects": False,
        }
    ]
    assert "ep_status" not in session.calls[0]["json"]


def test_episode_write_uses_explicit_episode_ids() -> None:
    session = FakeSession(FakeResponse(204))

    client(session).set_episode_collections(42, [1001, 1002])

    assert session.calls[0]["method"] == "PATCH"
    assert session.calls[0]["url"].endswith(
        "/v0/users/-/collections/42/episodes"
    )
    assert session.calls[0]["json"] == {
        "episode_id": [1001, 1002],
        "type": 2,
    }


def test_status_write_accepts_202_with_empty_body() -> None:
    """线上实测写收藏返回 202 + content-length: 0，必须按成功处理。"""

    session = FakeSession(FakeResponse(202))

    assert client(session).set_collection_type(42, 3) is None


def test_episode_write_accepts_202_with_empty_body() -> None:
    """PATCH .../episodes 同样实测返回 202 空 body。"""

    session = FakeSession(FakeResponse(202))

    assert client(session).set_episode_collections(42, [1001, 1002]) is None


def test_status_write_error_still_raises_with_status_code() -> None:
    """防回归：非 2xx 依然抛 BangumiApiError 并携带 status_code。"""

    session = FakeSession(FakeResponse(400, {"title": "Validation Error"}))

    with pytest.raises(BangumiApiError) as caught:
        client(session).set_collection_type(42, 3)

    assert caught.value.status_code == 400
    assert "Validation Error" in str(caught.value)


def test_episode_write_error_still_raises_with_status_code() -> None:
    session = FakeSession(FakeResponse(400, {"title": "Validation Error"}))

    with pytest.raises(BangumiApiError) as caught:
        client(session).set_episode_collections(42, [1001])

    assert caught.value.status_code == 400


def test_episode_collections_are_fully_paginated() -> None:
    session = FakeSession(
        FakeResponse(200, {"total": 2, "data": [{"episode": {"id": 1}}]}),
        FakeResponse(200, {"total": 2, "data": [{"episode": {"id": 2}}]}),
    )

    result = client(session).list_episode_collections(42)

    assert [item["episode"]["id"] for item in result] == [1, 2]
    assert [call["params"]["offset"] for call in session.calls] == [0, 1]
    assert all(call["params"]["episode_type"] == 0 for call in session.calls)


def test_episode_catalog_is_fully_paginated() -> None:
    session = FakeSession(
        FakeResponse(
            200,
            {"total": 2, "limit": 100, "offset": 0, "data": [{"id": 1}]},
        ),
        FakeResponse(
            200,
            {"total": 2, "limit": 100, "offset": 1, "data": [{"id": 2}]},
        ),
    )

    result = client(session).list_episodes(42)

    assert [item["id"] for item in result] == [1, 2]
    assert all(call["url"].endswith("/v0/episodes") for call in session.calls)
    assert [call["params"]["offset"] for call in session.calls] == [0, 1]
    assert all(call["params"]["subject_id"] == 42 for call in session.calls)
    assert all(call["params"]["type"] == 0 for call in session.calls)


def test_single_episode_collection_uses_literal_hyphens() -> None:
    payload = {"episode": {"id": 1001}, "type": 2, "updated_at": 123}
    session = FakeSession(FakeResponse(200, payload))

    result = client(session).get_episode_collection(1001)

    assert result == payload
    assert session.calls[0]["url"].endswith(
        "/v0/users/-/collections/-/episodes/1001"
    )


def test_rate_limit_exposes_only_valid_retry_after() -> None:
    session = FakeSession(
        FakeResponse(429, {}, headers={"Retry-After": "120"})
    )

    with pytest.raises(BangumiApiError) as caught:
        client(session).get_me()

    assert caught.value.status_code == 429
    assert caught.value.retry_after_seconds == 120


def test_collection_404_is_a_distinct_not_collected_result() -> None:
    session = FakeSession(FakeResponse(404, {"title": "not found"}))

    assert client(session).get_collection("tester/name", 42) is None
    assert session.calls[0]["url"].endswith(
        "/v0/users/tester%2Fname/collections/42"
    )


def test_api_errors_redact_token_even_if_remote_echoes_it() -> None:
    token = "never-print-this-token"
    session = FakeSession(
        FakeResponse(
            401,
            {
                "title": "Unauthorized",
                "details": f"bad credential {token}",
            },
        )
    )

    with pytest.raises(BangumiApiError) as caught:
        client(session, token).get_me()

    assert token not in str(caught.value)
    assert "[REDACTED]" in str(caught.value)


@pytest.mark.parametrize("content", [b"", b"null"])
def test_empty_successful_read_is_not_mistaken_for_missing_collection(
    content: bytes,
) -> None:
    response = FakeResponse(200)
    response.content = content
    with pytest.raises(BangumiApiError):
        client(FakeSession(response)).get_collection("tester", 42)
