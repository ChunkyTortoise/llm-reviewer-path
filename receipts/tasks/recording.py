"""Recordings of the multi-step tasks, in the same file format as the benchmark's."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from receipts.bench.backends import MemoryBackend
from receipts.bench.models import ASTRA, PRICES, RecordedModel
from receipts.bench.recording import FORMAT_VERSION, Log, RecordingError, append, read, served_by
from receipts.tasks.crm import CONTACTS, INSTRUCTIONS, TASKS, TASKS_PATH, TOOLS
from receipts.tasks.runner import run_task

__all__ = ["Recording", "append", "fingerprint", "load", "make_header", "plan", "verify"]

Key = tuple[int, str]


@dataclass
class Recording(Log):
    def missing(self) -> list[Key]:
        done = {(t["rep"], t["task"]) for t in self.trials}
        return [key for key in plan(self.header["reps"]) if key not in done]


def plan(reps: int) -> list[Key]:
    """Every trial. All tasks once, then all again, so a run cut short covers them evenly."""
    return [(rep, task.id) for rep in range(1, reps + 1) for task in TASKS]


def fingerprint() -> str:
    """Hash of the tasks, what counts as done, and everything else the model is shown."""
    material = [TASKS_PATH.read_text(encoding="utf-8"), INSTRUCTIONS, TOOLS]
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


def make_header(*, effort: str, reps: int, started: str, model: str = ASTRA) -> dict[str, Any]:
    return {
        "format_version": FORMAT_VERSION,
        "fingerprint": fingerprint(),
        "model": model,
        "effort": effort,
        "reps": reps,
        "started": started,
    }


def load(path: Path) -> Recording:
    recording = read(path, Recording, fingerprint())
    if recording.header.get("model") not in PRICES:
        raise RecordingError(f"{path}: made with an unknown model")
    return recording


def _usage_key(usage: dict[str, int]) -> str:
    return json.dumps(usage, sort_keys=True)


def verify(recording: Recording) -> list[str]:
    """Problems found by running every recorded trial again with the model's recorded turns.

    Every status, final value, check and result is worked out again; only what the model said
    is trusted. Trials that are missing are not a problem here: see `Recording.missing`.
    """
    problems = []
    model = recording.header["model"]
    tasks = {task.id: task for task in TASKS}
    planned = set(plan(recording.header["reps"]))
    used: Counter[str] = Counter()
    for trial in recording.trials:
        key = (trial["rep"], trial["task"])
        if key not in planned:
            problems.append(f"unexpected or repeated trial {key}")
            continue
        planned.remove(key)
        try:
            replayed = run_task(
                tasks[trial["task"]], RecordedModel(trial["turns"]), MemoryBackend(CONTACTS)
            )
            if not all(served_by(model, turn) for turn in trial["turns"]):
                problems.append(f"{key}: a turn has no {model} model name or token usage")
        except (KeyError, TypeError, ValueError) as exc:
            problems.append(f"{key}: replay failed: {exc}")
            continue
        problems += [
            f"{key}: recorded {part} does not match the replay"
            for part in replayed
            if replayed[part] != trial.get(part)
        ]
        used.update(_usage_key(turn["usage"]) for turn in trial["turns"])
    if used - Counter(map(_usage_key, recording.billed)):
        problems.append("some calls in the trials are missing from the billed usage")
    return problems
