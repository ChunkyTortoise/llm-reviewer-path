"""Every local link in the README and docs/ must point at a file and heading that exist."""

import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from receipts.bench.models import LiveModel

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


def test_the_readme_names_every_model_client() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    row = next(line for line in readme.splitlines() if line.startswith("| [`receipts/bench/`]"))
    names = [client.__name__.removesuffix("Model") for client in LiveModel.__subclasses__()]
    assert len(names) >= 2
    assert [name for name in names if name not in row] == []


def test_the_first_paragraph_names_the_postgres_version_that_ci_runs() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    versions = re.findall(r"image: postgres:(\d+)", workflow)
    assert len(versions) == 1
    first = next(line for line in readme.splitlines() if line.startswith("This is "))
    assert f"tested on Postgres {versions[0]}" in first


def test_every_test_named_for_a_threat_exists() -> None:
    page = ROOT / "docs" / "threats.md"
    tested = page.read_text(encoding="utf-8").split("## Tested")[1].split("\n## ")[0]
    rows = [line for line in tested.splitlines() if line.startswith("| ")][1:]
    assert rows
    for row in rows:
        cited = re.findall(r"\]\((\.\./tests/[^)]+)\): ((?:`test_\w+`(?:, )?)+)", row)
        assert cited, f"no test named: {row}"
        for path, names in cited:
            source = (page.parent / path).read_text(encoding="utf-8")
            for name in re.findall(r"`(\w+)`", names):
                assert f"def {name}(" in source, f"{name} is not in {path}"


def test_every_test_named_for_a_known_limit_exists() -> None:
    page = ROOT / "docs" / "threats.md"
    limits = page.read_text(encoding="utf-8").split("## Not stopped, or not tested")[1]
    cited = re.findall(r"\]\((\.\./tests/[^)]+)\): `(test_\w+)`", limits)
    assert cited
    for path, name in cited:
        source = (page.parent / path).read_text(encoding="utf-8")
        assert f"def {name}(" in source, f"{name} is not in {path}"
