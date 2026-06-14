from __future__ import annotations

import os

import httpx
import pytest

from binge_docs.documentation_fetching import (
    SecureWebFetcher,
    URLPolicy,
    WebCache,
    normalize_path,
    normalize_path_prefix,
    path_matches_prefix,
    read_bounded_response,
)


class FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        chunks: tuple[bytes, ...] = (),
        headers: dict[str, str] | None = None,
        request_url: str = "https://docs.example.com/page/",
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self._chunks = chunks
        self._request = httpx.Request("GET", request_url)

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def iter_bytes(self):
        yield from self._chunks

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                "bad response",
                request=self._request,
                response=httpx.Response(self.status_code, request=self._request),
            )


class FakeClient:
    def __init__(self, responses: dict[str, FakeResponse], **_kwargs: object) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def __enter__(self) -> FakeClient:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def stream(self, _method: str, url: str) -> FakeResponse:
        self.calls.append(url)
        return self.responses[url]


def test_url_policy_validates_and_normalizes_urls() -> None:
    policy = URLPolicy(
        allowed_origins=("https://docs.example.com",),
        allowed_path_prefixes=("/guide/",),
    )

    assert (
        policy.validate_url("https://docs.example.com:443/guide/start/")
        == "https://docs.example.com/guide/start/"
    )


@pytest.mark.parametrize(
    ("url", "allowed_prefixes"),
    [
        ("http://docs.example.com/guide/start/", ("/guide/",)),
        ("https://user:pass@docs.example.com/guide/start/", ("/guide/",)),
        ("https://docs.example.com:444/guide/start/", ("/guide/",)),
        ("https://docs.example.com/guide/start/?q=1", ("/guide/",)),
        ("https://docs.example.com/guide/start/#intro", ("/guide/",)),
        ("https://evil.example.com/guide/start/", ("/guide/",)),
        ("https://docs.example.com/private/start/", ("/guide/",)),
        ("https://docs.example.com/guide/%2e%2e/secret/", ("/guide/",)),
        ("https://docs.example.com/guide\\secret/", ("/guide/",)),
        ("https://docs.example.com/guide/%5Csecret/", ("/guide/",)),
    ],
)
def test_url_policy_rejects_invalid_urls(url: str, allowed_prefixes: tuple[str, ...]) -> None:
    policy = URLPolicy(
        allowed_origins=("https://docs.example.com",),
        allowed_path_prefixes=allowed_prefixes,
    )

    with pytest.raises(ValueError):
        policy.validate_url(url)


def test_secure_web_fetcher_follows_validated_redirects() -> None:
    responses = {
        "https://docs.example.com/start/": FakeResponse(
            status_code=302,
            headers={"location": "/guide/page/"},
            request_url="https://docs.example.com/start/",
        ),
        "https://docs.example.com/guide/page/": FakeResponse(
            chunks=(b"hello ", b"world"),
            request_url="https://docs.example.com/guide/page/",
        ),
    }
    created_clients: list[FakeClient] = []

    def client_factory(**kwargs: object) -> FakeClient:
        client = FakeClient(responses, **kwargs)
        created_clients.append(client)
        return client

    fetcher = SecureWebFetcher(client_factory=client_factory)
    policy = URLPolicy(
        allowed_origins=("https://docs.example.com",),
        allowed_path_prefixes=("/",),
    )

    result = fetcher.fetch_bytes("https://docs.example.com/start/", policy)

    assert result.content == b"hello world"
    assert result.final_url == "https://docs.example.com/guide/page/"
    assert created_clients[0].calls == [
        "https://docs.example.com/start/",
        "https://docs.example.com/guide/page/",
    ]


def test_secure_web_fetcher_rejects_invalid_redirect_targets() -> None:
    responses = {
        "https://docs.example.com/start/": FakeResponse(
            status_code=302,
            headers={"location": "https://evil.example.com/page/"},
            request_url="https://docs.example.com/start/",
        )
    }
    fetcher = SecureWebFetcher(client_factory=lambda **kwargs: FakeClient(responses, **kwargs))
    policy = URLPolicy(
        allowed_origins=("https://docs.example.com",),
        allowed_path_prefixes=("/",),
    )

    with pytest.raises(ValueError):
        fetcher.fetch_bytes("https://docs.example.com/start/", policy)


def test_secure_web_fetcher_handles_redirect_edge_cases() -> None:
    policy = URLPolicy(
        allowed_origins=("https://docs.example.com",),
        allowed_path_prefixes=("/",),
    )

    no_location_responses = {
        "https://docs.example.com/start/": FakeResponse(
            status_code=302,
            request_url="https://docs.example.com/start/",
        )
    }
    no_location_fetcher = SecureWebFetcher(
        client_factory=lambda **kwargs: FakeClient(no_location_responses, **kwargs)
    )
    with pytest.raises(OSError):
        no_location_fetcher.fetch_bytes("https://docs.example.com/start/", policy)

    loop_responses = {
        "https://docs.example.com/start/": FakeResponse(
            status_code=302,
            headers={"location": "/start/"},
            request_url="https://docs.example.com/start/",
        )
    }
    loop_fetcher = SecureWebFetcher(
        max_redirects=1,
        client_factory=lambda **kwargs: FakeClient(loop_responses, **kwargs),
    )
    with pytest.raises(OSError):
        loop_fetcher.fetch_bytes("https://docs.example.com/start/", policy)

    error_responses = {
        "https://docs.example.com/start/": FakeResponse(
            status_code=500,
            request_url="https://docs.example.com/start/",
        )
    }
    error_fetcher = SecureWebFetcher(
        client_factory=lambda **kwargs: FakeClient(error_responses, **kwargs)
    )
    with pytest.raises(OSError):
        error_fetcher.fetch_bytes("https://docs.example.com/start/", policy)


def test_read_bounded_response_enforces_response_limits() -> None:
    response = FakeResponse(chunks=(b"abcd", b"efgh"))

    with pytest.raises(OSError):
        read_bounded_response(response, max_response_bytes=6)


def test_web_cache_uses_fresh_and_stale_entries(tmp_path) -> None:
    cache = WebCache(cache_dir=tmp_path, ttl_seconds=60)
    cache_key = "docs/page.html"
    fetch_calls: list[str] = []

    fresh = cache.get(
        "https://docs.example.com/page/",
        cache_key,
        lambda url: fetch_calls.append(url) or b"fresh",
    )
    assert fresh.content == b"fresh"
    assert not fresh.used_stale_cache

    still_fresh = cache.get(
        "https://docs.example.com/page/",
        cache_key,
        lambda _url: (_ for _ in ()).throw(OSError("should not fetch")),
    )
    assert still_fresh.content == b"fresh"

    os.utime(tmp_path / cache_key, (1, 1))
    cache.clock = lambda: 120.0
    stale = cache.get(
        "https://docs.example.com/page/",
        cache_key,
        lambda _url: (_ for _ in ()).throw(OSError("offline")),
    )
    assert stale.content == b"fresh"
    assert stale.used_stale_cache


def test_web_cache_raises_when_no_cache_and_download_fails(tmp_path) -> None:
    cache = WebCache(cache_dir=tmp_path)

    with pytest.raises(OSError):
        cache.get(
            "https://docs.example.com/page/",
            "docs/missing.html",
            lambda _url: (_ for _ in ()).throw(OSError("offline")),
        )


def test_normalize_path_helpers_cover_prefix_logic() -> None:
    assert normalize_path("guide/start/") == "/guide/start/"
    assert normalize_path_prefix("/guide") == "/guide/"
    assert path_matches_prefix("/guide", ("/guide/",))
    assert path_matches_prefix("/guide/start/", ("/guide/",))
    assert not path_matches_prefix("/reference/start/", ("/guide/",))
