"""Secure fetching and caching for documentation content."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import httpx
from platformdirs import user_cache_path

DEFAULT_CACHE_TTL_SECONDS = 24 * 60 * 60
DEFAULT_MAX_RESPONSE_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_REDIRECTS = 5


@dataclass(frozen=True)
class CachedContent:
    """Content loaded from the network or a stale local cache."""

    content: bytes
    used_stale_cache: bool


@dataclass(frozen=True)
class FetchedDocument:
    """Fetched bytes and the validated URL that produced them."""

    content: bytes
    final_url: str


@dataclass(frozen=True)
class URLPolicy:
    """Restrict which documentation URLs can be fetched."""

    allowed_origins: tuple[str, ...]
    allowed_path_prefixes: tuple[str, ...] = ("/",)

    def validate_url(self, url: str) -> str:
        """Return a normalized URL if it satisfies the policy."""

        parsed = urlparse(url)
        if parsed.scheme != "https":
            raise ValueError("Only HTTPS documentation pages are supported.")

        if parsed.username or parsed.password:
            raise ValueError("Documentation URLs cannot include user credentials.")

        if parsed.port not in (None, 443):
            raise ValueError("Documentation URLs cannot include a custom port.")

        if parsed.query:
            raise ValueError("Documentation URLs cannot include a query string.")

        if parsed.fragment:
            raise ValueError("Documentation URLs cannot include a fragment.")

        origin = f"{parsed.scheme}://{parsed.hostname}"
        if origin not in self.allowed_origins:
            raise ValueError("This documentation URL is outside the allowed source origin.")

        normalized_path = normalize_path(parsed.path or "/")
        if not path_matches_prefix(normalized_path, self.allowed_path_prefixes):
            raise ValueError("This documentation URL is outside the allowed source path.")

        return f"{origin}{normalized_path}"


class SecureWebFetcher:
    """Fetch remote content with explicit URL validation and redirect handling."""

    def __init__(
        self,
        *,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        timeout: httpx.Timeout | None = None,
        client_factory: type[httpx.Client] = httpx.Client,
    ) -> None:
        self.max_response_bytes = max_response_bytes
        self.max_redirects = max_redirects
        self.timeout = timeout or httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=10.0)
        self.client_factory = client_factory

    def fetch_bytes(self, url: str, policy: URLPolicy) -> FetchedDocument:
        """Fetch one validated document without following unsafe redirects."""

        current_url = policy.validate_url(url)
        redirect_count = 0

        with self.client_factory(follow_redirects=False, timeout=self.timeout) as client:
            while True:
                try:
                    with client.stream("GET", current_url) as response:
                        if response.status_code in {301, 302, 303, 307, 308}:
                            location = response.headers.get("location")
                            if not location:
                                raise OSError("Redirect response did not include a location.")

                            redirect_count += 1
                            if redirect_count > self.max_redirects:
                                raise OSError("Too many redirects while fetching documentation.")

                            next_url = urljoin(current_url, location)
                            current_url = policy.validate_url(next_url)
                            continue

                        response.raise_for_status()
                        return FetchedDocument(
                            content=read_bounded_response(
                                response,
                                max_response_bytes=self.max_response_bytes,
                            ),
                            final_url=current_url,
                        )
                except httpx.HTTPError as error:
                    raise OSError(f"Could not download {current_url}") from error


class WebCache:
    """Small file cache with stale-on-network-failure behavior."""

    def __init__(
        self,
        cache_dir: Path | None = None,
        ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.cache_dir = cache_dir or user_cache_path("binge-docs")
        self.ttl_seconds = ttl_seconds
        self.clock = clock

    def get(self, url: str, cache_key: str, fetcher: Callable[[str], bytes]) -> CachedContent:
        """Return fresh content, using stale cache only for download failures."""

        cache_path = self.cache_dir / cache_key
        cached_content = self._read(cache_path)
        cache_is_fresh = cached_content is not None and self.is_fresh(cache_path)

        if cache_is_fresh:
            return CachedContent(cached_content, used_stale_cache=False)

        try:
            content = fetcher(url)
        except OSError as error:
            if cached_content is not None:
                return CachedContent(cached_content, used_stale_cache=True)
            raise OSError(f"Could not download {url}") from error

        self._write_atomically(cache_path, content)
        return CachedContent(content, used_stale_cache=False)

    def is_fresh(self, cache_path: Path) -> bool:
        """Return whether a file is younger than the cache TTL."""

        age_seconds = self.clock() - cache_path.stat().st_mtime
        return age_seconds < self.ttl_seconds

    @staticmethod
    def _read(cache_path: Path) -> bytes | None:
        try:
            return cache_path.read_bytes()
        except FileNotFoundError:
            return None

    @staticmethod
    def _write_atomically(cache_path: Path, content: bytes) -> None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = cache_path.with_suffix(f"{cache_path.suffix}.tmp")
        try:
            temporary_path.write_bytes(content)
            temporary_path.replace(cache_path)
        finally:
            temporary_path.unlink(missing_ok=True)


def read_bounded_response(response: httpx.Response, *, max_response_bytes: int) -> bytes:
    """Read a response body while enforcing a decoded size limit."""

    total_bytes = 0
    chunks: list[bytes] = []

    for chunk in response.iter_bytes():
        total_bytes += len(chunk)
        if total_bytes > max_response_bytes:
            raise OSError("Documentation content exceeded the maximum supported size.")
        chunks.append(chunk)

    return b"".join(chunks)


def normalize_path(path: str) -> str:
    """Normalize a path and reject traversal or dot segments."""

    decoded_path = unquote(path or "/")
    if "\\" in decoded_path:
        raise ValueError("Documentation paths cannot contain backslashes.")
    if not decoded_path.startswith("/"):
        decoded_path = f"/{decoded_path}"

    had_trailing_slash = decoded_path.endswith("/")
    raw_segments = decoded_path.split("/")
    segments: list[str] = []

    for segment in raw_segments:
        if not segment:
            continue
        if segment in {".", ".."}:
            raise ValueError("Documentation paths cannot contain traversal segments.")
        segments.append(segment)

    normalized_path = "/" + "/".join(segments)
    if normalized_path != "/" and had_trailing_slash:
        normalized_path = f"{normalized_path}/"
    return normalized_path


def normalize_path_prefix(prefix: str) -> str:
    """Normalize an allowed path prefix."""

    normalized_prefix = normalize_path(prefix or "/")
    if normalized_prefix != "/" and not normalized_prefix.endswith("/"):
        normalized_prefix = f"{normalized_prefix}/"
    return normalized_prefix


def path_matches_prefix(path: str, allowed_prefixes: tuple[str, ...]) -> bool:
    """Return whether a normalized path is inside one allowed prefix."""

    normalized_path = normalize_path(path)

    for prefix in allowed_prefixes:
        normalized_prefix = normalize_path_prefix(prefix)
        if normalized_prefix == "/":
            return True

        if normalized_path == normalized_prefix[:-1]:
            return True

        if normalized_path.startswith(normalized_prefix):
            return True

    return False
