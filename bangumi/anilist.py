from __future__ import annotations

from collections.abc import Callable
from typing import Any

import requests

from .transport import (
    ApiError,
    HttpTransport,
    SessionPool,
    request,
    retry_after_seconds,
)

ANILIST_API_URL = "https://graphql.anilist.co"

SEARCH_ANIME_QUERY = """
query SearchAnime($search: String!, $page: Int!, $perPage: Int!) {
  Page(page: $page, perPage: $perPage) {
    pageInfo {
      total
      currentPage
      lastPage
      hasNextPage
    }
    media(search: $search, type: ANIME, sort: SEARCH_MATCH) {
      id
      type
      format
      status
      episodes
      season
      seasonYear
      startDate { year month day }
      title { romaji english native }
      nextAiringEpisode { episode airingAt }
    }
  }
}
""".strip()

ANIME_BY_ID_QUERY = """
query AnimeById($id: Int!) {
  Media(id: $id, type: ANIME) {
    id
    type
    format
    status
    episodes
    season
    seasonYear
    startDate { year month day }
    title { romaji english native }
    nextAiringEpisode { episode airingAt }
  }
}
""".strip()


class AniListApiError(ApiError):
    pass


class AniListNotFoundError(AniListApiError):
    pass


class AniListClient:
    def __init__(
        self,
        *,
        user_agent: str,
        token: str | None = None,
        token_provider: Callable[[], str | None] | None = None,
        session: HttpTransport | None = None,
    ) -> None:
        self._user_agent = user_agent
        self._token = token
        self._token_provider = token_provider
        self._session = session if session is not None else SessionPool()

    def _current_token(self) -> str | None:
        if self._token_provider is not None:
            return self._token_provider()
        return self._token

    def search_anime(self, search: str) -> list[dict[str, Any]]:
        clean = search.strip()
        if not clean:
            raise ValueError("AniList search 不能为空")
        data = self._graphql(
            "SearchAnime",
            SEARCH_ANIME_QUERY,
            {"search": clean, "page": 1, "perPage": 25},
        )
        page = _object(data.get("Page"), "Page")
        media = page.get("media")
        if not isinstance(media, list):
            raise AniListApiError("AniList Page.media 不是数组")
        return [_object(item, "media item") for item in media]

    def get_anime(self, media_id: int) -> dict[str, Any]:
        if isinstance(media_id, bool) or not isinstance(media_id, int) or media_id <= 0:
            raise ValueError("AniList media ID 必须是正整数")
        data = self._graphql(
            "AnimeById",
            ANIME_BY_ID_QUERY,
            {"id": media_id},
        )
        media = data.get("Media")
        if media is None:
            raise AniListNotFoundError("AniList Media 不存在")
        return _object(media, "Media")

    def _graphql(
        self,
        operation_name: str,
        query: str,
        variables: dict[str, object],
    ) -> dict[str, Any]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": self._user_agent,
        }
        token = self._current_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        response = request(
            self._session,
            AniListApiError,
            "AniList",
            "POST",
            ANILIST_API_URL,
            headers=headers,
            json={
                "operationName": operation_name,
                "query": query,
                "variables": variables,
            },
        )
        if response.status_code != 200:
            raise AniListApiError(
                f"AniList API 返回 HTTP {response.status_code}",
                status_code=response.status_code,
                retry_after_seconds=retry_after_seconds(response),
            )
        try:
            payload = response.json()
        except requests.JSONDecodeError:
            raise AniListApiError("AniList API 返回了无效 JSON") from None
        root = _object(payload, "response")
        errors = root.get("errors")
        if errors:
            raise AniListApiError("AniList GraphQL 返回 errors")
        return _object(root.get("data"), "data")


def _object(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise AniListApiError(f"AniList {label} 不是对象")
    return value
