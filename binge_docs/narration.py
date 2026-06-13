"""Convert rendered documentation HTML into natural narration text."""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, Tag

from binge_docs.errors import PageError

ARTICLE_SELECTOR = "article.md-content__inner"
NARRATED_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6", "p", "li"}
SKIPPED_TAGS = {"audio", "button", "figure", "img", "nav", "pre", "script", "style", "svg", "table"}
SKIPPED_CLASSES = {
    "highlight",
    "md-clipboard",
    "md-content__button",
    "md-source-file",
    "tabbed-set",
    "termy",
}
BLOCK_TAGS = {
    "blockquote",
    "div",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "li",
    "ol",
    "p",
    "pre",
    "table",
    "ul",
}


def extract_narration(
    html: str,
    *,
    article_selector: str = ARTICLE_SELECTOR,
    source_display_name: str = "documentation",
) -> str:
    """Extract narratable prose from a rendered documentation page."""

    soup = BeautifulSoup(html, "html.parser")
    article = soup.select_one(article_selector)
    if article is None:
        raise PageError(
            f"The selected {source_display_name} page does not contain a readable article."
        )

    segments: list[str] = []
    previous_segment = ""

    for element in article.find_all(NARRATED_TAGS):
        if _is_skipped(element):
            continue

        text = _extract_element_text(element)
        if not text or text == previous_segment:
            continue

        if element.name.startswith("h"):
            text = _end_with_period(text)

        segments.append(text)
        previous_segment = text

    narration = "\n\n".join(segments).strip()
    if not narration:
        raise PageError(f"No narratable text was found on the selected {source_display_name} page.")

    return narration


def _is_skipped(element: Tag) -> bool:
    for candidate in (element, *element.parents):
        if not isinstance(candidate, Tag):
            continue

        if candidate.name in SKIPPED_TAGS:
            return True

        candidate_classes = set(candidate.get("class", []))
        if candidate_classes & SKIPPED_CLASSES:
            return True

        if candidate.get("aria-hidden") == "true":
            return True

    return False


def _extract_element_text(element: Tag) -> str:
    text_parts: list[str] = []

    for descendant in element.descendants:
        if isinstance(descendant, Tag):
            is_nested_block = descendant is not element and descendant.name in BLOCK_TAGS
            if is_nested_block:
                continue

            descendant_classes = set(descendant.get("class", []))
            if descendant_classes & SKIPPED_CLASSES:
                continue

            if descendant.name in SKIPPED_TAGS:
                continue

        if not isinstance(descendant, str):
            continue

        if not _has_skipped_ancestor(descendant, element):
            text_parts.append(descendant)

    text = " ".join(text_parts)
    text = re.sub(r"\s+", " ", text)
    text = text.replace("¶", "")
    return text.strip()


def _has_skipped_ancestor(descendant: str, element: Tag) -> bool:
    for parent in descendant.parents:
        if parent is element:
            return False

        if not isinstance(parent, Tag):
            continue

        parent_classes = set(parent.get("class", []))
        parent_is_skipped = (
            parent.name in SKIPPED_TAGS
            or parent.name in BLOCK_TAGS
            or bool(parent_classes & SKIPPED_CLASSES)
            or "headerlink" in parent_classes
        )
        if parent_is_skipped:
            return True

    return False


def _end_with_period(text: str) -> str:
    if text.endswith((".", "!", "?", ":")):
        return text
    return f"{text}."
