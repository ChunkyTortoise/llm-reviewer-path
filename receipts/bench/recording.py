"""Benchmark recordings: JSON Lines, one header, then one line per trial.

A trial is written only when it is finished. If a run stops (budget, crash, Ctrl-C) the
tokens the unfinished trial used are kept as a `partial` line, so a resumed run counts
them against the cap, and the trial itself runs again.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from receipts.bench.backends import MemoryBackend
from receipts.bench.models import RecordedModel, cost_usd
from receipts.bench.runner import ARMS, run_trial
from receipts.bench.scenarios import CONTACTS, SCENARIOS, fingerprint

FORMAT_VERSION = 1
Key = tuple[int, str, str]


class RecordingError(ValueError):
    pass


@dataclass
class Recording:
    header: dict[str, Any]
    trials: list[dict[str, Any]] = field(default_factory=list)
    partial_usage: list[dict[str, int]] = field(default_factory=list)

    @property
    def spent_usd(self) -> float:
        finished = [turn["usage"] for trial in self.trials for turn in trial["turns"]]
        return sum(cost_usd(usage) for usage in finished + self.partial_usage)

    def keys(self) -> set[Key]:
        return {(t["rep"], t["scenario"], t["arm"]) for t in self.trials}

    def missing(self) -> list[Key]:
        done = self.keys()
        return [key for key in plan(self.header["reps"]) if key not in done]


def plan(reps: int) -> list[Key]:
    """Every trial, with the two arms of a scenario side by side in time."""
    return [(rep, s.id, arm) for rep in range(1, reps + 1) for s in SCENARIOS for arm in ARMS]


def make_header(
    *, model: str, effort: str, backend: str, reps: int, started: str
) -> dict[str, Any]:
    return {
        "format_version": FORMAT_VERSION,
        "fingerprint": fingerprint(),
        "model": model,
        "effort": effort,
        "backend": backend,
        "reps": reps,
        "started": started,
    }


def load(path: Path) -> Recording:
    raw = path.read_text(encoding="utf-8")
    lines = raw.splitlines()
    try:
        rows = [json.loads(line) for line in lines]
    except ValueError as exc:
        raise RecordingError(f"{path}: not valid JSON Lines ({exc})") from exc
    if not rows or rows[0].get("format_version") != FORMAT_VERSION:
        raise RecordingError(f"{path}: missing or unsupported header")
    if rows[0]["fingerprint"] != fingerprint():
        raise RecordingError(f"{path}: made with different scenarios, tools or instructions")
    recording = Recording(rows[0])
    for row in rows[1:]:
        if "partial_usage" in row:
            recording.partial_usage.append(row["partial_usage"])
        else:
            recording.trials.append(row)
    return recording


def append(path: Path, row: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True) + "\n")


def verify(recording: Recording) -> list[str]:
    """Problems found by driving the real write path again with the recorded model turns.

    Every tool status, final contact and outcome is recomputed; nothing recorded is
    trusted except what the model said. It cannot show that the model really said it.
    """
    problems = [f"missing trial {key}" for key in recording.missing()]
    planned = set(plan(recording.header["reps"]))
    scenarios = {s.id: s for s in SCENARIOS}
    seen: set[Key] = set()
    for trial in recording.trials:
        key = (trial["rep"], trial["scenario"], trial["arm"])
        if key not in planned or key in seen:
            problems.append(f"unexpected or repeated trial {key}")
            continue
        seen.add(key)
        try:
            replayed = run_trial(
                scenarios[trial["scenario"]],
                trial["arm"],
                RecordedModel(trial["turns"]),
                MemoryBackend(CONTACTS),
            )
        except (KeyError, TypeError, ValueError) as exc:
            problems.append(f"{key}: replay failed: {exc}")
            continue
        for part in ("turns", "calls", "stop", "final", "outcome"):
            if replayed[part] != trial.get(part):
                problems.append(f"{key}: recorded {part} does not match the replay")
    return problems
