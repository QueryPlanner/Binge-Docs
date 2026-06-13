"""Documentation source loading, normalization, and caching."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Protocol
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from platformdirs import user_cache_path

from binge_docs.errors import CatalogError, PageError
from binge_docs.narration import extract_narration

DEFAULT_CACHE_TTL_SECONDS = 24 * 60 * 60
DEFAULT_NAVIGATION_SELECTOR = "nav.md-nav--primary"
DEFAULT_ARTICLE_SELECTOR = "article.md-content__inner"

FetchBytes = Callable[[str], bytes]


@dataclass(frozen=True)
class DocumentationPage:
    """A selectable documentation page."""

    title: str
    slug: str
    url: str
    section: str
    section_title: str


@dataclass(frozen=True)
class CachedContent:
    """Content loaded from the network or local cache."""

    content: bytes
    used_stale_cache: bool


@dataclass(frozen=True)
class CatalogResult:
    """Documentation catalog and cache status."""

    pages: tuple[DocumentationPage, ...]
    used_stale_cache: bool


@dataclass(frozen=True)
class PageResult:
    """Selected page HTML and cache status."""

    page: DocumentationPage
    html: str
    used_stale_cache: bool


@dataclass(frozen=True)
class MkDocsSourceDefinition:
    """Declarative configuration for one built-in MkDocs documentation site."""

    key: str
    display_name: str
    base_url: str
    allowed_host: str
    cache_namespace: str
    navigation_selector: str = DEFAULT_NAVIGATION_SELECTOR
    article_selector: str = DEFAULT_ARTICLE_SELECTOR
    section_titles: dict[str, str] = field(default_factory=dict)
    root_page_sections: dict[str, str] = field(default_factory=dict)


class DocumentationSource(Protocol):
    """Small contract for a documentation source."""

    key: str
    display_name: str

    def load_catalog(self) -> CatalogResult:
        """Load the published catalog for this source."""

    def load_page(
        self,
        page_reference: str,
        pages: tuple[DocumentationPage, ...],
    ) -> PageResult:
        """Resolve and load one page from the known catalog."""

    def extract_narration(self, html: str) -> str:
        """Extract narratable prose from one rendered page."""


def fetch_bytes(url: str) -> bytes:
    """Fetch a URL using bounded timeouts and redirects."""

    timeout = httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=10.0)
    with httpx.Client(follow_redirects=True, timeout=timeout) as client:
        response = client.get(url)
        response.raise_for_status()
        return response.content


class WebCache:
    """Small file cache with stale-on-network-failure behavior."""

    def __init__(
        self,
        cache_dir: Path | None = None,
        ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
        fetcher: FetchBytes = fetch_bytes,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.cache_dir = cache_dir or user_cache_path("binge-docs")
        self.ttl_seconds = ttl_seconds
        self.fetcher = fetcher
        self.clock = clock

    def get(self, url: str, cache_key: str) -> CachedContent:
        """Return fresh content, refreshing stale entries when possible."""

        cache_path = self.cache_dir / cache_key
        cached_content = self._read(cache_path)
        cache_is_fresh = cached_content is not None and self._is_fresh(cache_path)

        if cache_is_fresh:
            return CachedContent(cached_content, used_stale_cache=False)

        try:
            content = self.fetcher(url)
        except Exception as error:
            if cached_content is not None:
                return CachedContent(cached_content, used_stale_cache=True)
            raise OSError(f"Could not download {url}") from error

        self._write_atomically(cache_path, content)
        return CachedContent(content, used_stale_cache=False)

    def _is_fresh(self, cache_path: Path) -> bool:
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


class MkDocsDocumentationSource:
    """Load a published MkDocs documentation catalog and its pages."""

    def __init__(
        self,
        definition: MkDocsSourceDefinition,
        cache: WebCache | None = None,
    ) -> None:
        self.definition = definition
        self.cache = cache or WebCache()
        self.key = definition.key
        self.display_name = definition.display_name

    def load_catalog(self) -> CatalogResult:
        """Load and parse the source's published navigation."""

        catalog_cache_path = self._catalog_snapshot_path()
        html_result = self._load_catalog_html()

        try:
            html = html_result.content.decode("utf-8")
            pages = parse_mkdocs_catalog(html, self.definition)
        except (UnicodeDecodeError, ValueError) as error:
            cached_pages = self._read_catalog_snapshot(catalog_cache_path)
            if cached_pages:
                return CatalogResult(cached_pages, used_stale_cache=True)
            raise CatalogError(
                f"{self.display_name}'s documentation catalog could not be understood."
            ) from error

        self._write_catalog_snapshot(catalog_cache_path, pages)
        return CatalogResult(pages, html_result.used_stale_cache)

    def load_page(
        self,
        page_reference: str,
        pages: tuple[DocumentationPage, ...],
    ) -> PageResult:
        """Resolve and load one page from the known catalog."""

        slug = normalize_page_reference(page_reference, self.definition)
        page = next((candidate for candidate in pages if candidate.slug == slug), None)
        if page is None:
            raise PageError(
                f"Unknown {self.display_name} documentation page '{page_reference}'. "
                f"Run 'binge-docs {self.key}' to choose an available page."
            )

        cache_name = hashlib.sha256(page.url.encode("utf-8")).hexdigest() + ".html"
        cache_key = f"{self.definition.cache_namespace}/pages/{cache_name}"

        try:
            result = self.cache.get(page.url, cache_key)
        except OSError as error:
            raise PageError(
                "This page is not cached and could not be downloaded. "
                "Check your internet connection and try again."
            ) from error

        try:
            html = result.content.decode("utf-8")
        except UnicodeDecodeError as error:
            raise PageError("The downloaded documentation page is not valid UTF-8.") from error

        return PageResult(page, html, result.used_stale_cache)

    def extract_narration(self, html: str) -> str:
        """Extract narratable prose from one rendered page."""

        return extract_narration(
            html,
            article_selector=self.definition.article_selector,
            source_display_name=self.display_name,
        )

    def _catalog_snapshot_path(self) -> Path:
        cache_dir = self.cache.cache_dir
        namespace = self.definition.cache_namespace
        return cache_dir / namespace / "catalog.json"

    def _load_catalog_html(self) -> CachedContent:
        cache_key = f"{self.definition.cache_namespace}/catalog-source.html"
        try:
            return self.cache.get(self.definition.base_url, cache_key)
        except OSError as error:
            raise CatalogError(
                f"The {self.display_name} catalog is not cached and could not be downloaded. "
                "Check your internet connection and try again."
            ) from error

    @staticmethod
    def _read_catalog_snapshot(
        snapshot_path: Path,
    ) -> tuple[DocumentationPage, ...] | None:
        try:
            raw_pages = json.loads(snapshot_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return None

        try:
            return tuple(DocumentationPage(**raw_page) for raw_page in raw_pages)
        except (TypeError, KeyError):
            return None

    @staticmethod
    def _write_catalog_snapshot(
        snapshot_path: Path,
        pages: tuple[DocumentationPage, ...],
    ) -> None:
        serialized_pages = json.dumps([asdict(page) for page in pages], indent=2)
        WebCache._write_atomically(snapshot_path, serialized_pages.encode("utf-8"))


def parse_mkdocs_catalog(
    html: str,
    definition: MkDocsSourceDefinition,
) -> tuple[DocumentationPage, ...]:
    """Extract ordered documentation pages from an MkDocs primary navigation."""

    soup = BeautifulSoup(html, "html.parser")
    navigation = soup.select_one(definition.navigation_selector)
    if navigation is None:
        raise ValueError("Primary documentation navigation was not found.")

    pages: list[DocumentationPage] = []
    seen_slugs: set[str] = set()

    for link in navigation.select("a.md-nav__link[href]"):
        href = link.get("href", "").strip()
        if not href or href.startswith("#"):
            continue

        absolute_url = urljoin(definition.base_url, href)
        try:
            slug = normalize_page_reference(absolute_url, definition)
        except PageError:
            continue

        if not slug or slug in seen_slugs:
            continue

        title = " ".join(link.get_text(" ", strip=True).split())
        if not title:
            continue

        section = section_for_slug(slug, definition)
        section_title = definition.section_titles.get(
            section,
            section.replace("-", " ").title(),
        )
        pages.append(
            DocumentationPage(
                title=title,
                slug=slug,
                url=urljoin(definition.base_url, f"{slug}/"),
                section=section,
                section_title=section_title,
            )
        )
        seen_slugs.add(slug)

    if not pages:
        raise ValueError("No documentation pages were found.")

    return tuple(pages)


def normalize_page_reference(
    page_reference: str,
    definition: MkDocsSourceDefinition,
) -> str:
    """Normalize a source URL or page slug to a canonical slug."""

    reference = page_reference.strip()
    if not reference:
        raise PageError(f"A {definition.display_name} documentation page is required.")

    parsed = urlparse(reference)
    is_url = bool(parsed.scheme or parsed.netloc)

    if is_url:
        is_https = parsed.scheme == "https"
        is_allowed_host = parsed.netloc == definition.allowed_host
        if not is_https or not is_allowed_host:
            raise PageError(f"Only {definition.base_url} pages are supported.")
        path = parsed.path
    else:
        path = reference

    normalized_path = str(PurePosixPath("/" + path.strip("/")))
    slug = normalized_path.strip("/")

    if slug in {"", "."}:
        raise PageError(
            f"The {definition.display_name} home page is not a selectable documentation page."
        )

    return slug


def section_for_slug(slug: str, definition: MkDocsSourceDefinition) -> str:
    """Return the user-facing catalog section for a page slug."""

    first_segment = slug.split("/", maxsplit=1)[0]
    return definition.root_page_sections.get(first_segment, first_segment)


FASTAPI_SOURCE = MkDocsDocumentationSource(
    MkDocsSourceDefinition(
        key="fastapi",
        display_name="FastAPI",
        base_url="https://fastapi.tiangolo.com/",
        allowed_host="fastapi.tiangolo.com",
        cache_namespace="fastapi",
        section_titles={
            "overview": "Overview",
            "learn": "Learn",
            "tutorial": "Tutorial",
            "advanced": "Advanced",
            "fastapi-cli": "FastAPI CLI",
            "editor-support": "Editor Support",
            "deployment": "Deployment",
            "how-to": "How-To",
            "reference": "Reference",
            "resources": "Resources",
            "about": "About",
            "release-notes": "Release Notes",
        },
        root_page_sections={
            "features": "overview",
            "learn": "learn",
            "python-types": "learn",
            "async": "learn",
            "environment-variables": "learn",
            "virtual-environments": "learn",
            "fastapi-cli": "fastapi-cli",
            "editor-support": "editor-support",
            "fastapi-people": "resources",
            "help-fastapi": "resources",
            "contributing": "resources",
            "translations": "resources",
            "project-generation": "resources",
            "external-links": "resources",
            "newsletter": "resources",
            "alternatives": "about",
            "history-design-future": "about",
            "benchmarks": "about",
            "management": "about",
            "release-notes": "release-notes",
        },
    )
)


TYPER_SOURCE = MkDocsDocumentationSource(
    MkDocsSourceDefinition(
        key="typer",
        display_name="Typer",
        base_url="https://typer.tiangolo.com/",
        allowed_host="typer.tiangolo.com",
        cache_namespace="typer",
        section_titles={
            "features": "Features",
            "learn": "Learn",
            "reference": "Reference",
            "resources": "Resources",
            "about": "About",
            "release-notes": "Release Notes",
        },
        root_page_sections={
            "features": "features",
            "tutorial": "learn",
            "environment-variables": "learn",
            "virtual-environments": "learn",
            "reference": "reference",
            "resources": "resources",
            "help-typer": "resources",
            "contributing": "resources",
            "about": "about",
            "alternatives": "about",
            "management": "about",
            "release-notes": "release-notes",
        },
    )
)
