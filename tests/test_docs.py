"""Every local link in the README and docs/ must point at a file and heading that exist."""

import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
PAGES = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]


class _HTMLLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.targets: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.targets += [
            value for key, value in attrs if key in {"href", "src", "srcset"} and value
        ]


def _heading_ids(markdown: str) -> set[str]:
    # GitHub slugs for the plain-text headings used in these documents.
    return {
        re.sub(r"[^\w -]", "", heading.lower()).replace(" ", "-")
        for heading in re.findall(r"^#{1,6} +(.+)$", markdown, re.M)
    }


@pytest.mark.parametrize("page", PAGES, ids=lambda page: page.name)
def test_local_links_resolve(page: Path) -> None:
    text = page.read_text(encoding="utf-8")
    html = _HTMLLinks()
    html.feed(text)
    for raw in re.findall(r"\]\(([^)]+)\)", text) + html.targets:
        link = urlsplit(raw)
        if link.scheme or link.netloc:
            continue
        target = (page.parent / unquote(link.path)).resolve() if link.path else page
        assert target.exists(), raw
        if link.fragment:
            assert unquote(link.fragment) in _heading_ids(target.read_text(encoding="utf-8")), raw
