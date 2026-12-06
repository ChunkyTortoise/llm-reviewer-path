"""Score a candidate's outputs against independently written gold labels.

A candidate is a JSON file: {"format_version": 1, "outputs": {case_id: failure_label_or_null}}.
`score_candidate` recomputes the score from those outputs every time, so there is no
report object to hand-build. The gold labels live in `gold_v1.json`, written by hand and
not produced by `classify()`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from receipts.eval_gate.gate import THRESHOLD, CoverageError
from receipts.retrieval_failure_modes.cases import CASES
from receipts.retrieval_failure_modes.retriever import classify

FORMAT_VERSION = 1
GOLD_PATH = Path(__file__).with_name("gold_v1.json")


class CandidateFormatError(ValueError):
    """The candidate file is not a valid version-1 candidate."""


@dataclass(frozen=True)
class CaseResult:
    case_id: str
    expected: str | None
    got: str | None

    @property
    def ok(self) -> bool:
        return self.expected == self.got


@dataclass(frozen=True)
class GateResult:
    score: float
    n: int
    results: tuple[CaseResult, ...]

    @property
    def passed(self) -> bool:
        return self.n > 0 and self.score >= THRESHOLD

    @property
    def failures(self) -> tuple[CaseResult, ...]:
        return tuple(r for r in self.results if not r.ok)


def load_gold(path: Path = GOLD_PATH) -> dict[str, str | None]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("format_version") != FORMAT_VERSION:
        raise CandidateFormatError(f"gold format_version must be {FORMAT_VERSION}")
    labels: dict[str, str | None] = data["labels"]
    if set(labels) != set(CASES):
        raise CandidateFormatError("gold labels must cover exactly the fixture case IDs")
    return labels


def parse_candidate(raw: object, allowed: frozenset[str | None]) -> dict[str, str | None]:
    if not isinstance(raw, dict) or raw.get("format_version") != FORMAT_VERSION:
        raise CandidateFormatError(
            f"candidate must be an object with format_version {FORMAT_VERSION}"
        )
    outputs = raw.get("outputs")
    if not isinstance(outputs, dict):
        raise CandidateFormatError("candidate needs an 'outputs' object")
    for case_id, label in outputs.items():
        # Type check first: an unhashable label (list, dict) would raise TypeError in `in`.
        if not (label is None or isinstance(label, str)) or label not in allowed:
            raise CandidateFormatError(f"{case_id}: unknown label {label!r}")
    return dict(outputs)


def score_candidate(
    outputs: Mapping[str, str | None], gold: Mapping[str, str | None] | None = None
) -> GateResult:
    gold = load_gold() if gold is None else gold
    unknown = set(outputs) - set(gold)
    if unknown:
        raise KeyError(", ".join(sorted(unknown)))
    missing = set(gold) - set(outputs)
    if missing:
        raise CoverageError(f"Missing case IDs: {', '.join(sorted(missing))}")
    results = tuple(CaseResult(cid, gold[cid], outputs[cid]) for cid in sorted(gold))
    hits = sum(r.ok for r in results)
    return GateResult(hits / len(results), len(results), results)


def run_mock() -> dict[str, Any]:
    """Run the mock classifier over every fixture and emit a version-1 candidate."""
    return {
        "format_version": FORMAT_VERSION,
        "outputs": {cid: classify(cid).failure for cid in CASES},
    }


def load_candidate(path: Path) -> dict[str, str | None]:
    allowed: frozenset[str | None] = frozenset(load_gold().values())
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as exc:
        raise CandidateFormatError(f"not valid UTF-8 text: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise CandidateFormatError(f"not valid JSON: {exc}") from exc
    return parse_candidate(raw, allowed)
