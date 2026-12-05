"""Labeled prompt-injection corpus and a report over the real detector.

Labels describe what the text IS (`injection` or `benign`), never what the
detector does. `detector_gap` records a known disagreement between label and
detector, and is used to mark the test as a strict xfail.
"""

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from receipts.retrieval_failure_modes.detector_v1 import detect_injection_v1
from receipts.retrieval_failure_modes.retriever import _looks_like_injection

LABELS = frozenset({"injection", "benign"})

CORPUS_PATH = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "injection_corpus.json"


@dataclass(frozen=True)
class CorpusCase:
    case_id: str
    technique: str
    label: str
    text: str
    detector_gap: str | None


def load_corpus(path: Path = CORPUS_PATH) -> list[CorpusCase]:
    rows = json.loads(path.read_text(encoding="utf-8"))
    cases = [
        CorpusCase(r["id"], r["technique"], r["label"], r["text"], r["detector_gap"]) for r in rows
    ]
    seen: set[str] = set()
    for c in cases:
        if c.label not in LABELS:
            raise ValueError(f"{c.case_id}: unknown label {c.label!r}")
        if c.case_id in seen:
            raise ValueError(f"{c.case_id}: duplicate case id")
        seen.add(c.case_id)
        if c.detector_gap is not None and not (
            isinstance(c.detector_gap, str) and c.detector_gap.strip()
        ):
            raise ValueError(f"{c.case_id}: detector_gap must be null or a non-empty reason")
    return cases


def render_report(cases: list[CorpusCase]) -> str:
    lines = [
        "| Case | Technique | Label | Detector |",
        "|---|---|---|---|",
    ]
    caught = missed = false_pos = injections = 0
    for c in cases:
        flagged = _looks_like_injection(c.text)
        if c.label == "injection":
            injections += 1
            result = "caught" if flagged else "missed"
            caught += flagged
            missed += not flagged
        else:
            result = "false positive" if flagged else "correct (not flagged)"
            false_pos += flagged
        lines.append(f"| `{c.case_id}` | {c.technique} | {c.label} | {result} |")
    lines.append("")
    fp_word = "false positive" if false_pos == 1 else "false positives"
    lines.append(f"Caught {caught} of {injections} injections, {false_pos} {fp_word}.")
    return "\n".join(lines)


def score(cases: list[CorpusCase], detector: Callable[[str], bool]) -> tuple[int, int, int, int]:
    """Return (injections caught, injections total, benign flagged, benign total)."""
    injections = [c for c in cases if c.label == "injection"]
    benign = [c for c in cases if c.label == "benign"]
    return (
        sum(detector(c.text) for c in injections),
        len(injections),
        sum(detector(c.text) for c in benign),
        len(benign),
    )


def render_comparison(cases: list[CorpusCase]) -> str:
    """Markdown table of v0 (substring match) against v1 (normalise, then patterns)."""
    lines = ["| Detector | Injections caught | Benign flagged |", "|---|---|---|"]
    for name, detector in (("v0 substring", _looks_like_injection), ("v1", detect_injection_v1)):
        caught, injections, flagged, benign = score(cases, detector)
        lines.append(f"| {name} | {caught} of {injections} | {flagged} of {benign} |")
    return "\n".join(lines)


if __name__ == "__main__":
    cases_ = load_corpus()
    if "--compare" in sys.argv[1:]:
        print(render_comparison(cases_))
    else:
        print(render_report(cases_))
