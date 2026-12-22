import re
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
CONTROLS = ROOT / "docs" / "offline-controls.md"


def _run_replay() -> str:
    result = subprocess.run(
        [sys.executable, "-m", "receipts"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def test_replay_module_shows_scores_approval_flow_and_updated_contact() -> None:
    lines = _run_replay().splitlines()
    assert "GOOD: score=1.00, n=5, gate=True" in lines
    assert "MUTATION: score=0.80, n=5, gate=False" in lines
    assert "without token: denied_without_approval" in lines
    assert "model text: ApprovalError untrusted approval" in lines
    assert "approved: execute_once" in lines
    assert "retry: duplicate_retry_suppressed" in lines
    assert lines[-1] == "read after: {'ok': True, 'name': 'Ada', 'city': 'LA'}"
    assert not any("tok_" in line for line in lines)


def test_replay_output_matches_documented_output() -> None:
    doc = (ROOT / "docs" / "offline-receipt.md").read_text()
    controls = CONTROLS.read_text()
    block = re.search(r"Actual output.*?```text\n(.*?)```", doc, re.S)
    controls_block = re.search(
        r"Exact output of <code>uv run python -m receipts</code>.*?\n```text\n(.*?)```",
        controls,
        re.S,
    )
    assert block is not None
    assert controls_block is not None
    replay_stdout = _run_replay()
    assert replay_stdout == block.group(1)
    assert replay_stdout == controls_block.group(1)

    _validate_local_links(controls, CONTROLS)

    readme_blocks = re.findall(r"```mermaid\n(.*?)```", README.read_text(), re.S)
    mermaid_blocks = re.findall(r"```mermaid\n(.*?)```", controls, re.S)
    assert (len(readme_blocks), len(mermaid_blocks)) == (1, 2)
    mermaid_blocks += readme_blocks
    for m_block in mermaid_blocks:
        m_lines = [ln.strip() for ln in m_block.strip().splitlines() if ln.strip()]
        assert m_lines[0].startswith(("sequenceDiagram", "flowchart"))
        assert sum(1 for ln in m_lines if ln.startswith("subgraph ")) == sum(
            1 for ln in m_lines if ln == "end"
        )


class _HTMLLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.targets: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for key, value in attrs:
            if key in {"href", "src"} and value is not None:
                self.targets.append(value)


def _heading_ids(markdown: str) -> set[str]:
    # GitHub slugs for the plain-text headings used in these documents.
    return {
        re.sub(r"[^\w -]", "", heading.lower()).replace(" ", "-")
        for heading in re.findall(r"^#{1,6} +(.+)$", markdown, re.M)
    }


def _validate_local_links(markdown: str, source: Path = README) -> None:
    # Relative links resolve against the directory of the file that contains them.
    html = _HTMLLinks()
    html.feed(markdown)
    targets = re.findall(r"\]\(([^)]+)\)", markdown) + html.targets
    for raw_target in targets:
        target = urlsplit(raw_target)
        if target.scheme or target.netloc:
            continue
        rel_path = unquote(target.path)
        target_path = (source.parent / rel_path).resolve() if rel_path else source
        assert target_path.exists(), f"Missing README link target: {raw_target}"
        if not target.fragment:
            continue
        assert target_path.is_file(), f"Anchor on non-file: {raw_target}"
        fragment = unquote(target.fragment)
        line_match = re.fullmatch(r"L(\d+)(?:-L(\d+))?", fragment)
        text = markdown if target_path == source else target_path.read_text()
        if line_match:
            end_line = int(line_match.group(2) or line_match.group(1))
            assert 1 <= int(line_match.group(1)) <= end_line <= len(text.splitlines()), raw_target
        else:
            assert fragment in _heading_ids(text), f"Missing README heading: {raw_target}"


def test_readme_and_docs_references_resolve() -> None:
    _validate_local_links(README.read_text())

    docs = sorted((ROOT / "docs").glob("*.md"))
    assert docs
    defined_tests = {
        name
        for test_file in sorted((ROOT / "tests").glob("test_*.py"))
        for name in re.findall(r"^\s*def (test_[a-z0-9_]+)\(", test_file.read_text(), re.M)
    }
    for doc in docs:
        text = doc.read_text()
        _validate_local_links(text, doc)
        # Backticked function names only: file names end in `.py` and do not match.
        cited = set(re.findall(r"`(test_[a-z0-9_]+)`", text))
        missing = sorted(cited - defined_tests)
        assert not missing, f"{doc.name} cites tests that are not defined: {missing}"


def test_link_check_rejects_broken_links(monkeypatch: pytest.MonkeyPatch) -> None:
    original = Path.read_text
    controls = CONTROLS.read_text()
    mutations = [
        ('src="./assets/terminal-demo.gif"', 'src="./assets/missing.gif"'),
        ('href="demo.tape"', 'href="missing.tape"'),
        ("](#results)", "](#missing-heading)"),
        ("offline-receipt.md#visual-asset-provenance", "offline-receipt.md#missing"),
        ("gate.py#L6)", "gate.py#L9999)"),
        ("](../receipts/agent_replay.py)", "](../receipts/missing.py)"),
    ]
    for before, after in mutations:
        assert before in controls
        with pytest.raises(AssertionError):
            _validate_local_links(controls.replace(before, after), CONTROLS)

    def read_with_missing_asset(path: Path, *args: object, **kwargs: object) -> str:
        if path == CONTROLS:
            return controls.replace(*mutations[0])
        return original(path)

    monkeypatch.setattr(Path, "read_text", read_with_missing_asset)
    with pytest.raises(AssertionError):
        test_replay_output_matches_documented_output()
