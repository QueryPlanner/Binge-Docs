from __future__ import annotations

import pytest
from bs4 import BeautifulSoup

from binge_docs.errors import PageError
from binge_docs.narration import (
    _end_with_period,
    _extract_element_text,
    _has_skipped_ancestor,
    _is_skipped,
    extract_narration,
)


class FakeElement:
    def __init__(self, name: str, parents: list[object]) -> None:
        self.name = name
        self.parents = parents

    def get(self, _key: str, default=None):
        return default


class FakeDescendant(str):
    def __new__(cls, value: str, parents: list[object]):
        instance = str.__new__(cls, value)
        instance.parents = parents
        return instance


def test_extract_narration_reads_content_and_skips_visual_noise() -> None:
    html = """
    <article class="md-content__inner">
      <h1>Heading</h1>
      <p>Hello <span>world</span><a class="headerlink">¶</a></p>
      <p>Hello world</p>
      <p><div>Nested block</div><span>Tail</span></p>
      <p><span class="md-content__button">skip class</span>Keep</p>
      <p><audio>skip tag</audio>Voice</p>
      <div class="termy"><p>skip me</p></div>
      <pre>code</pre>
      <ul><li>Bullet</li></ul>
    </article>
    """

    narration = extract_narration(html, source_display_name="Stub Docs")

    assert narration == "Heading.\n\nHello world\n\nTail\n\nKeep\n\nVoice\n\nBullet"


def test_extract_narration_raises_for_missing_or_empty_articles() -> None:
    with pytest.raises(PageError):
        extract_narration("<main></main>")

    empty_html = '<article class="md-content__inner"><pre>code</pre></article>'
    with pytest.raises(PageError):
        extract_narration(empty_html)


def test_narration_helpers_cover_skipped_elements() -> None:
    soup = BeautifulSoup(
        """
        <article class="md-content__inner">
          <p aria-hidden="true">Hidden</p>
          <p>Hello <span>world</span><a class="headerlink">¶</a></p>
        </article>
        """,
        "html.parser",
    )
    hidden = soup.find_all("p")[0]
    visible = soup.find_all("p")[1]
    headerlink_text = visible.find("a").string
    skipped_tag = BeautifulSoup("<pre>code</pre>", "html.parser").pre

    assert _is_skipped(hidden)
    assert not _is_skipped(FakeElement("p", [object()]))
    assert _is_skipped(skipped_tag)
    assert _extract_element_text(visible) == "Hello world"
    assert _has_skipped_ancestor(headerlink_text, visible)
    assert not _has_skipped_ancestor(visible.find("span").string, visible)
    assert not _has_skipped_ancestor(FakeDescendant("text", [object(), visible]), visible)
    assert not _has_skipped_ancestor(FakeDescendant("text", [object()]), visible)
    assert _end_with_period("Hello") == "Hello."
    assert _end_with_period("Hello!") == "Hello!"
