"""Load and cache documentation from a deployed MkDocs site."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urljoin, urlparse
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from binge_docs.documentation_fetching import SecureWebFetcher, URLPolicy, WebCache, normalize_path
from binge_docs.errors import CatalogError, PageError, SourceError
from binge_docs.narration import extract_narration

CATALOG_SNAPSHOT_VERSION = 4
ARTICLE_SELECTORS = (
    "article.md-content__inner",
    '[role="main"]',
    "main",
    "article",
)


@dataclass(frozen=True)
class DocumentationPage:
    """A selectable documentation page."""

    title: str
    slug: str
    url: str
    section: str
    section_title: str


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


class MkDocsSource:
    """Discover and load one deployed MkDocs documentation site."""

    def __init__(
        self,
        base_url: str,
        *,
        cache: WebCache | None = None,
        fetcher: SecureWebFetcher | None = None,
    ) -> None:
        self.base_url = normalize_base_url(base_url)
        parsed = urlparse(self.base_url)
        self.display_name = f"{parsed.hostname}{parsed.path}".rstrip("/")
        self.url_policy = URLPolicy(
            allowed_origins=(f"https://{parsed.hostname}",),
            allowed_path_prefixes=(parsed.path,),
        )
        self.cache = cache or WebCache()
        self.fetcher = fetcher or SecureWebFetcher()
        self.cache_namespace = hashlib.sha256(self.base_url.encode("utf-8")).hexdigest()[:16]

    def load_catalog(self) -> CatalogResult:
        """Load the cached or published MkDocs sitemap."""

        snapshot_path = self._catalog_snapshot_path()
        cached_pages = self._read_catalog_snapshot(snapshot_path)
        if cached_pages is not None and self.cache.is_fresh(snapshot_path):
            return CatalogResult(cached_pages, used_stale_cache=False)

        sitemap_url = urljoin(self.base_url, "sitemap.xml")
        try:
            fetched_sitemap = self.fetcher.fetch_bytes(sitemap_url, self.url_policy)
        except OSError as error:
            if cached_pages is not None:
                return CatalogResult(cached_pages, used_stale_cache=True)
            raise CatalogError(
                f"The MkDocs sitemap at {sitemap_url} could not be downloaded. "
                "Check the URL and your internet connection."
            ) from error

        try:
            pages = parse_sitemap(fetched_sitemap.content, self.base_url, self.url_policy)
        except (ElementTree.ParseError, LookupError, ValueError) as error:
            if cached_pages is not None:
                return CatalogResult(cached_pages, used_stale_cache=True)
            raise CatalogError(
                f"The sitemap at {sitemap_url} could not be understood."
            ) from error

        self._write_catalog_snapshot(snapshot_path, pages)
        return CatalogResult(pages, used_stale_cache=False)

    def load_page(
        self,
        page_reference: str,
        pages: tuple[DocumentationPage, ...],
    ) -> PageResult:
        """Resolve and load one page from the sitemap."""

        page_slug = resolve_page_slug(page_reference, self.base_url, self.url_policy)
        page = next((candidate for candidate in pages if candidate.slug == page_slug), None)
        if page is None:
            raise PageError(
                f"Unknown MkDocs page '{page_reference}'. "
                f"Run 'binge-docs listen {self.base_url}' to choose an available page."
            )

        cache_name = hashlib.sha256(page.url.encode("utf-8")).hexdigest() + ".html"
        cache_key = (
            f"mkdocs/{self.cache_namespace}/v{CATALOG_SNAPSHOT_VERSION}/pages/{cache_name}"
        )
        try:
            result = self.cache.get(
                page.url,
                cache_key,
                lambda url: self.fetcher.fetch_bytes(url, self.url_policy).content,
            )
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
        """Extract prose from the first recognized MkDocs content root."""

        soup = BeautifulSoup(html, "html.parser")
        for selector in ARTICLE_SELECTORS:
            if soup.select_one(selector) is not None:
                return extract_narration(
                    html,
                    article_selector=selector,
                    source_display_name=self.display_name,
                )
        raise PageError(
            f"The selected {self.display_name} page does not contain a readable article."
        )

    def _catalog_snapshot_path(self) -> Path:
        return self.cache.cache_dir / "mkdocs" / self.cache_namespace / "catalog.json"

    def _read_catalog_snapshot(self, snapshot_path: Path) -> tuple[DocumentationPage, ...] | None:
        try:
            snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return None

        if (
            snapshot.get("version") != CATALOG_SNAPSHOT_VERSION
            or snapshot.get("base_url") != self.base_url
        ):
            return None

        raw_pages = snapshot.get("pages")
        if not isinstance(raw_pages, list):
            return None

        try:
            return tuple(DocumentationPage(**raw_page) for raw_page in raw_pages)
        except TypeError:
            return None

    def _write_catalog_snapshot(
        self,
        snapshot_path: Path,
        pages: tuple[DocumentationPage, ...],
    ) -> None:
        snapshot = json.dumps(
            {
                "version": CATALOG_SNAPSHOT_VERSION,
                "base_url": self.base_url,
                "pages": [asdict(page) for page in pages],
            },
            indent=2,
            sort_keys=True,
        )
        WebCache._write_atomically(snapshot_path, snapshot.encode("utf-8"))


def normalize_base_url(url: str) -> str:
    """Validate and normalize a deployed MkDocs root URL."""

    parsed = urlparse(url.strip())
    try:
        port = parsed.port
    except ValueError as error:
        raise SourceError("The MkDocs URL contains an invalid port.") from error

    if parsed.scheme != "https":
        raise SourceError("The MkDocs URL must use HTTPS.")
    if not parsed.hostname:
        raise SourceError("The MkDocs URL must include a hostname.")
    if parsed.username or parsed.password:
        raise SourceError("The MkDocs URL cannot include user credentials.")
    if port not in (None, 443):
        raise SourceError("The MkDocs URL cannot include a custom port.")
    if parsed.query or parsed.fragment:
        raise SourceError("The MkDocs URL cannot include a query string or fragment.")

    try:
        path = normalize_path(parsed.path or "/")
    except ValueError as error:
        raise SourceError("The MkDocs URL cannot contain traversal segments.") from error
    if not path.endswith("/"):
        path = f"{path}/"

    return f"https://{parsed.hostname}{path}"


def parse_sitemap(
    content: bytes,
    base_url: str,
    policy: URLPolicy,
) -> tuple[DocumentationPage, ...]:
    """Parse canonical pages from a MkDocs sitemap."""

    root = ElementTree.fromstring(content)
    pages: list[DocumentationPage] = []
    seen_urls: set[str] = set()

    for location in root.findall(".//{*}loc"):
        if location.text is None:
            continue
        try:
            page_url = policy.validate_url(location.text.strip())
        except ValueError:
            continue
        if page_url in seen_urls:
            continue

        try:
            relative_path = relative_page_path(page_url, base_url)
        except ValueError:
            continue
        pages.append(page_from_url(page_url, relative_path))
        seen_urls.add(page_url)

    if not pages:
        raise ValueError("The sitemap does not contain pages for this documentation site.")
    return tuple(pages)


def relative_page_path(page_url: str, base_url: str) -> str:
    """Return a page path relative to the documentation root."""

    page_path = urlparse(page_url).path
    base_path = urlparse(base_url).path
    if page_path == base_path.rstrip("/"):
        return ""
    if not page_path.startswith(base_path):
        raise ValueError("The page URL is outside the documentation root.")
    return page_path[len(base_path) :].strip("/")


def page_from_url(page_url: str, relative_path: str) -> DocumentationPage:
    """Create display metadata from a sitemap URL."""

    if not relative_path:
        return DocumentationPage(
            title="Home",
            slug="/",
            url=page_url,
            section="home",
            section_title="Home",
        )

    segments = relative_path.split("/")
    title = title_from_segment(segments[-1])
    section = segments[0]
    return DocumentationPage(
        title=title,
        slug=relative_path,
        url=page_url,
        section=section,
        section_title=title_from_segment(section),
    )


def title_from_segment(segment: str) -> str:
    """Convert one URL path segment into a display label."""

    label = segment.removesuffix(".html").replace("-", " ").replace("_", " ")
    return label.title()


def resolve_page_slug(page_reference: str, base_url: str, policy: URLPolicy) -> str:
    """Resolve a relative path or full URL to a sitemap slug."""

    reference = page_reference.strip()
    if not reference:
        raise PageError("A MkDocs page is required.")

    if reference == "/":
        candidate = base_url
    else:
        parsed_reference = urlparse(reference)
        if parsed_reference.scheme or parsed_reference.netloc:
            candidate = reference
        else:
            candidate = urljoin(base_url, reference.lstrip("/"))
    try:
        page_url = policy.validate_url(candidate)
    except ValueError as error:
        raise PageError(f"Only pages within {base_url} are supported.") from error

    relative_path = relative_page_path(page_url, base_url).removesuffix("/")
    return relative_path or "/"
