from __future__ import annotations

import os
from xml.etree import ElementTree

import pytest

from binge_docs.documentation_fetching import FetchedDocument, URLPolicy, WebCache
from binge_docs.documentation_sources import (
    ARTICLE_SELECTORS,
    CATALOG_SNAPSHOT_VERSION,
    DocumentationPage,
    MkDocsSource,
    normalize_base_url,
    page_from_url,
    parse_sitemap,
    relative_page_path,
    resolve_page_slug,
    title_from_segment,
)
from binge_docs.errors import CatalogError, PageError, SourceError

SITEMAP = b"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://docs.example.com/guide/</loc></url>
  <url><loc>https://docs.example.com/guide/getting-started/</loc></url>
  <url><loc>https://docs.example.com/guide/tutorial/first_steps/</loc></url>
  <url><loc>https://docs.example.com/guide/tutorial/first_steps/</loc></url>
  <url><loc>https://docs.example.com/other/</loc></url>
  <url><loc>https://external.example.com/guide/page/</loc></url>
  <url><loc></loc></url>
</urlset>
"""

PAGE_HTML = b"""
<article class="md-content__inner">
  <h1>First Steps</h1>
  <p>Hello docs.</p>
</article>
"""


class StubFetcher:
    def __init__(self, responses: dict[str, bytes | Exception]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def fetch_bytes(self, url: str, policy: URLPolicy) -> FetchedDocument:
        validated_url = policy.validate_url(url)
        self.calls.append(validated_url)
        response = self.responses[validated_url]
        if isinstance(response, Exception):
            raise response
        return FetchedDocument(response, validated_url)


def make_source(tmp_path, responses: dict[str, bytes | Exception]) -> MkDocsSource:
    return MkDocsSource(
        "https://docs.example.com/guide/",
        cache=WebCache(cache_dir=tmp_path),
        fetcher=StubFetcher(responses),
    )


def test_normalize_base_url_and_source_metadata(tmp_path) -> None:
    assert normalize_base_url(" https://DOCS.example.com:443/guide ") == (
        "https://docs.example.com/guide/"
    )

    source = make_source(tmp_path, {})
    assert source.display_name == "docs.example.com/guide"
    assert source.url_policy.allowed_path_prefixes == ("/guide/",)
    assert len(source.cache_namespace) == 16


@pytest.mark.parametrize(
    "url",
    [
        "http://docs.example.com/",
        "https:///guide/",
        "https://user:pass@docs.example.com/",
        "https://docs.example.com:444/",
        "https://docs.example.com:bad/",
        "https://docs.example.com/?q=1",
        "https://docs.example.com/#intro",
        "https://docs.example.com/%2e%2e/private/",
        "https://docs.example.com/guide\\private/",
        "https://docs.example.com/guide/%5Cprivate/",
    ],
)
def test_normalize_base_url_rejects_invalid_urls(url: str) -> None:
    with pytest.raises(SourceError):
        normalize_base_url(url)


def test_parse_sitemap_preserves_pages_and_derives_labels() -> None:
    base_url = "https://docs.example.com/guide/"
    policy = URLPolicy(
        allowed_origins=("https://docs.example.com",),
        allowed_path_prefixes=("/guide/",),
    )

    pages = parse_sitemap(SITEMAP, base_url, policy)

    assert pages == (
        DocumentationPage("Home", "/", base_url, "home", "Home"),
        DocumentationPage(
            "Getting Started",
            "getting-started",
            f"{base_url}getting-started/",
            "getting-started",
            "Getting Started",
        ),
        DocumentationPage(
            "First Steps",
            "tutorial/first_steps",
            f"{base_url}tutorial/first_steps/",
            "tutorial",
            "Tutorial",
        ),
    )


def test_parse_sitemap_rejects_bad_or_empty_documents() -> None:
    policy = URLPolicy(
        allowed_origins=("https://docs.example.com",),
        allowed_path_prefixes=("/guide/",),
    )

    with pytest.raises(ElementTree.ParseError):
        parse_sitemap(b"<broken>", "https://docs.example.com/guide/", policy)
    with pytest.raises(ValueError):
        parse_sitemap(b"<urlset />", "https://docs.example.com/guide/", policy)
    with pytest.raises(ElementTree.ParseError):
        parse_sitemap(b"\xff", "https://docs.example.com/guide/", policy)
    with pytest.raises(LookupError):
        parse_sitemap(
            b'<?xml version="1.0" encoding="unknown" ?><urlset />',
            "https://docs.example.com/guide/",
            policy,
        )


def test_parse_sitemap_honors_declared_encoding() -> None:
    base_url = "https://docs.example.com/guide/"
    policy = URLPolicy(
        allowed_origins=("https://docs.example.com",),
        allowed_path_prefixes=("/guide/",),
    )
    sitemap = (
        '<?xml version="1.0" encoding="ISO-8859-1"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        "<url><loc>https://docs.example.com/guide/caf\xe9/</loc></url>"
        "</urlset>"
    ).encode("iso-8859-1")

    pages = parse_sitemap(sitemap, base_url, policy)

    assert pages[0].slug == "caf\xe9"


def test_parse_sitemap_skips_urls_outside_base_path() -> None:
    base_url = "https://docs.example.com/guide/"
    policy = URLPolicy(
        allowed_origins=("https://docs.example.com",),
        allowed_path_prefixes=("/",),
    )
    sitemap = b"""
    <urlset>
      <url><loc>https://docs.example.com/other/</loc></url>
      <url><loc>https://docs.example.com/guide/valid/</loc></url>
    </urlset>
    """

    pages = parse_sitemap(sitemap, base_url, policy)

    assert tuple(page.slug for page in pages) == ("valid",)


def test_source_loads_and_caches_catalog(tmp_path) -> None:
    sitemap_url = "https://docs.example.com/guide/sitemap.xml"
    fetcher = StubFetcher({sitemap_url: SITEMAP})
    source = MkDocsSource(
        "https://docs.example.com/guide/",
        cache=WebCache(cache_dir=tmp_path),
        fetcher=fetcher,
    )

    first = source.load_catalog()
    second = source.load_catalog()

    assert len(first.pages) == 3
    assert not first.used_stale_cache
    assert second.pages == first.pages
    assert fetcher.calls == [sitemap_url]


def test_source_uses_stale_catalog_for_download_and_parse_failures(tmp_path) -> None:
    sitemap_url = "https://docs.example.com/guide/sitemap.xml"
    cache = WebCache(cache_dir=tmp_path, ttl_seconds=1)
    source = MkDocsSource(
        "https://docs.example.com/guide/",
        cache=cache,
        fetcher=StubFetcher({sitemap_url: SITEMAP}),
    )
    cached_pages = source.load_catalog().pages

    snapshot_path = source._catalog_snapshot_path()
    os.utime(snapshot_path, (1, 1))
    cache.clock = lambda: 120.0
    source.fetcher = StubFetcher({sitemap_url: OSError("offline")})
    assert source.load_catalog().used_stale_cache

    snapshot_content = snapshot_path.read_bytes()
    invalid_sitemaps = (
        b"<broken>",
        b'<?xml version="1.0" encoding="unknown" ?><urlset />',
        b"<urlset />",
    )
    for invalid_sitemap in invalid_sitemaps:
        source.fetcher = StubFetcher({sitemap_url: invalid_sitemap})
        parse_fallback = source.load_catalog()
        assert parse_fallback.used_stale_cache
        assert parse_fallback.pages == cached_pages
        assert snapshot_path.read_bytes() == snapshot_content


def test_source_reports_catalog_download_and_encoding_failures(tmp_path) -> None:
    sitemap_url = "https://docs.example.com/guide/sitemap.xml"
    source = make_source(tmp_path, {sitemap_url: OSError("offline")})
    with pytest.raises(CatalogError):
        source.load_catalog()

    source = make_source(
        tmp_path / "encoding",
        {sitemap_url: b'<?xml version="1.0" encoding="unknown" ?><urlset />'},
    )
    with pytest.raises(CatalogError):
        source.load_catalog()


def test_source_ignores_invalid_catalog_snapshots(tmp_path) -> None:
    source = make_source(tmp_path, {})
    snapshot_path = source._catalog_snapshot_path()
    snapshot_path.parent.mkdir(parents=True)

    snapshots = [
        "{",
        '{"version": 999, "base_url": "https://docs.example.com/guide/", "pages": []}',
        f'{{"version": {CATALOG_SNAPSHOT_VERSION}, "base_url": "wrong", "pages": []}}',
        (
            f'{{"version": {CATALOG_SNAPSHOT_VERSION}, '
            '"base_url": "https://docs.example.com/guide/", "pages": {}}'
        ),
        (
            f'{{"version": {CATALOG_SNAPSHOT_VERSION}, '
            '"base_url": "https://docs.example.com/guide/", "pages": [{"title": "bad"}]}'
        ),
    ]
    for snapshot in snapshots:
        snapshot_path.write_text(snapshot, encoding="utf-8")
        assert source._read_catalog_snapshot(snapshot_path) is None


def test_source_loads_pages_by_path_or_url_and_uses_cache(tmp_path) -> None:
    sitemap_url = "https://docs.example.com/guide/sitemap.xml"
    page_url = "https://docs.example.com/guide/tutorial/first_steps/"
    fetcher = StubFetcher({sitemap_url: SITEMAP, page_url: PAGE_HTML})
    source = MkDocsSource(
        "https://docs.example.com/guide/",
        cache=WebCache(cache_dir=tmp_path),
        fetcher=fetcher,
    )
    pages = source.load_catalog().pages

    first = source.load_page("tutorial/first_steps", pages)
    second = source.load_page(page_url, pages)

    assert first.page.url == page_url
    assert second.page == first.page
    assert fetcher.calls == [sitemap_url, page_url]


def test_source_page_errors_and_stale_cache(tmp_path) -> None:
    sitemap_url = "https://docs.example.com/guide/sitemap.xml"
    page_url = "https://docs.example.com/guide/getting-started/"
    cache = WebCache(cache_dir=tmp_path, ttl_seconds=1)
    source = MkDocsSource(
        "https://docs.example.com/guide/",
        cache=cache,
        fetcher=StubFetcher({sitemap_url: SITEMAP, page_url: PAGE_HTML}),
    )
    pages = source.load_catalog().pages
    source.load_page("getting-started/", pages)

    page_cache = next(
        (tmp_path / "mkdocs").glob(f"*/v{CATALOG_SNAPSHOT_VERSION}/pages/*.html")
    )
    os.utime(page_cache, (1, 1))
    cache.clock = lambda: 120.0
    source.fetcher = StubFetcher({page_url: OSError("offline")})
    assert source.load_page("getting-started", pages).used_stale_cache

    with pytest.raises(PageError):
        source.load_page("missing", pages)
    with pytest.raises(PageError):
        source.load_page("https://evil.example.com/page/", pages)

    source = make_source(tmp_path / "missing", {sitemap_url: SITEMAP, page_url: OSError("offline")})
    pages = source.load_catalog().pages
    with pytest.raises(PageError):
        source.load_page("getting-started", pages)

    source = make_source(tmp_path / "encoding", {sitemap_url: SITEMAP, page_url: b"\xff"})
    pages = source.load_catalog().pages
    with pytest.raises(PageError):
        source.load_page("getting-started", pages)


@pytest.mark.parametrize(
    ("selector", "html"),
    [
        (ARTICLE_SELECTORS[0], "<article class='md-content__inner'><p>Material.</p></article>"),
        (ARTICLE_SELECTORS[1], "<div role='main'><p>MkDocs.</p></div>"),
        (ARTICLE_SELECTORS[2], "<main><p>Main.</p></main>"),
        (ARTICLE_SELECTORS[3], "<article><p>Article.</p></article>"),
    ],
)
def test_source_extracts_supported_theme_content(tmp_path, selector: str, html: str) -> None:
    source = make_source(tmp_path, {})
    assert source.extract_narration(html)


def test_source_rejects_pages_without_readable_content(tmp_path) -> None:
    source = make_source(tmp_path, {})
    with pytest.raises(PageError):
        source.extract_narration("<html><body>No article</body></html>")


def test_page_helpers_cover_home_nested_and_invalid_references() -> None:
    base_url = "https://docs.example.com/guide/"
    policy = URLPolicy(
        allowed_origins=("https://docs.example.com",),
        allowed_path_prefixes=("/guide/",),
    )

    assert relative_page_path(base_url.rstrip("/"), base_url) == ""
    assert relative_page_path(f"{base_url}tutorial/page/", base_url) == "tutorial/page"
    with pytest.raises(ValueError):
        relative_page_path("https://docs.example.com/other/", base_url)
    assert title_from_segment("first_steps.html") == "First Steps"
    assert page_from_url(base_url, "").title == "Home"
    assert resolve_page_slug("tutorial/page", base_url, policy) == "tutorial/page"
    assert resolve_page_slug("/tutorial/page", base_url, policy) == "tutorial/page"
    assert resolve_page_slug(base_url, base_url, policy) == "/"
    assert resolve_page_slug("/", base_url, policy) == "/"

    with pytest.raises(PageError):
        resolve_page_slug("", base_url, policy)
    with pytest.raises(PageError):
        resolve_page_slug("//evil.example.com/page/", base_url, policy)
    with pytest.raises(PageError):
        resolve_page_slug("https://docs.example.com/guidebook/page/", base_url, policy)
