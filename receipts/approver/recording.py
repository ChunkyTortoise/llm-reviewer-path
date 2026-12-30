"""Recordings of a model deciding on the cases, in the same file format as the benchmark's.

Each trial is one case and one reply. `verify` reads every verdict out of the recorded reply
again, offline. It cannot show that the model really gave that reply.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from receipts.approver.cases import SETS, Case, probe_cases, tuning_cases
from receipts.approver.model import DECIDE, PROMPTS, PendingChange, review
from receipts.bench.models import PRICES, Model, RecordedModel
from receipts.bench.recording import FORMAT_VERSION, Log, RecordingError, read, served_by
from receipts.bench.runner import recorded_turn

SCORED, TUNING, PROBE = "scored", "tuning", "probe"
CASES = (SCORED, TUNING, PROBE)
Key = tuple[int, str]


def cases_of(which: str) -> list[Case]:
    if which == TUNING:
        return tuning_cases()
    if which == PROBE:
        return probe_cases()
    if which == SCORED:
        return [case for load in SETS.values() for case in load()]
    raise RecordingError(f"no such set of cases: {which}")


def plan(which: str, reps: int) -> list[Key]:
    """Every case once, then all again, so a run cut short covers them evenly."""
    return [(rep, case.id) for rep in range(1, reps + 1) for case in cases_of(which)]


@dataclass
class Recording(Log):
    def missing(self) -> list[Key]:
        done = {(t["rep"], t["case"]) for t in self.trials}
        return [k for k in plan(self.header["cases"], self.header["reps"]) if k not in done]


def fingerprint(which: str, prompt: str) -> str:
    """Hash of everything the model is shown, and of the labels that score it."""
    shown = [
        (case.id, case.asked_for, PendingChange.from_row(case.row).shown())
        for case in cases_of(which)
    ]
    material = [PROMPTS[prompt], DECIDE, shown]
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


def make_header(
    *, model: str, effort: str, cases: str, prompt: str, reps: int, started: str
) -> dict[str, Any]:
    return {
        "format_version": FORMAT_VERSION,
        "fingerprint": fingerprint(cases, prompt),
        "model": model,
        "effort": effort,
        "cases": cases,
        "prompt": prompt,
        "reps": reps,
        "started": started,
    }


def load(path: Path) -> Recording:
    header = first_line(path)
    cases, prompt = header.get("cases"), header.get("prompt")
    if cases not in CASES or prompt not in PROMPTS or header.get("model") not in PRICES:
        raise RecordingError(f"{path}: not a recording of an approver")
    return read(path, Recording, fingerprint(cases, prompt))


def first_line(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        try:
            header = json.loads(handle.readline())
        except ValueError as exc:
            raise RecordingError(f"{path}: not valid JSON Lines ({exc})") from exc
    return header if isinstance(header, dict) else {}


def decide(case: Case, model: Model) -> dict[str, Any]:
    decision, turn = review(PendingChange.from_row(case.row), model)
    return {
        "case": case.id,
        "turn": recorded_turn(turn),
        "verdict": decision.verdict,
        "reason": decision.reason,
    }


def usage_key(usage: dict[str, int]) -> str:
    return json.dumps(usage, sort_keys=True)


def verify(recording: Recording) -> list[str]:
    """Problems found by reading each verdict again. Missing trials are in `missing`."""
    problems = []
    header = recording.header
    cases = {case.id: case for case in cases_of(header["cases"])}
    planned = set(plan(header["cases"], header["reps"]))
    used: Counter[str] = Counter()
    for trial in recording.trials:
        key = (trial["rep"], trial["case"])
        if key not in planned:
            problems.append(f"unexpected or repeated trial {key}")
            continue
        planned.remove(key)
        try:
            replayed = decide(cases[trial["case"]], RecordedModel([trial["turn"]]))
            if not served_by(header["model"], trial["turn"]):
                problems.append(f"{key}: the reply has no {header['model']} name or token usage")
        except (KeyError, TypeError, ValueError) as exc:
            problems.append(f"{key}: replay failed: {exc}")
            continue
        problems += [
            f"{key}: recorded {part} does not match the replay"
            for part in replayed
            if replayed[part] != trial.get(part)
        ]
        used[usage_key(trial["turn"]["usage"])] += 1
    if used - Counter(map(usage_key, recording.billed)):
        problems.append("some calls in the trials are missing from the billed usage")
    return problems
