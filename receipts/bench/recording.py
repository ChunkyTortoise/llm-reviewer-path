"""Recordings of live runs: JSON Lines, one header, then trials and API usage.

The multi-step tasks in `receipts/tasks` use the same file format, with their own trials.

A trial is written only when it is finished, so an interrupted one runs again. Token usage
is written after every API call, as its own `billed` line, so a resumed run counts what the
interrupted trial already cost.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from receipts.bench.backends import MemoryBackend
from receipts.bench.models import PRICES, RecordedModel, cost_usd
from receipts.bench.runner import ARMS, run_trial
from receipts.bench.scenarios import CONTACTS, SCENARIOS, fingerprint

FORMAT_VERSION = 1
Key = tuple[int, str, str]


class RecordingError(ValueError):
    pass


@dataclass
class Log:
    header: dict[str, Any]
    trials: list[dict[str, Any]] = field(default_factory=list)
    billed: list[dict[str, int]] = field(default_factory=list)
    # The same for a model approver that works beside the agent, which has its own prices.
    approver_billed: list[dict[str, int]] = field(default_factory=list)

    @property
    def spent_usd(self) -> float:
        agent = sum(cost_usd(usage, self.header["model"]) for usage in self.billed)
        return agent + sum(
            cost_usd(usage, self.header["approver_model"]) for usage in self.approver_billed
        )


L = TypeVar("L", bound=Log)


@dataclass
class Recording(Log):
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


def read(path: Path, kind: type[L], expected_fingerprint: str) -> L:
    raw = path.read_text(encoding="utf-8")
    lines = raw.splitlines()
    try:
        rows = [json.loads(line) for line in lines]
    except ValueError as exc:
        raise RecordingError(f"{path}: not valid JSON Lines ({exc})") from exc
    header = rows[0] if rows and isinstance(rows[0], dict) else {}
    if header.get("format_version") != FORMAT_VERSION:
        raise RecordingError(f"{path}: missing or unsupported header")
    if header.get("fingerprint") != expected_fingerprint:
        raise RecordingError(f"{path}: made with different scenarios, tools or instructions")
    log = kind(header)
    for row in rows[1:]:
        if "billed" in row:
            log.billed.append(row["billed"])
        elif "approver_billed" in row:
            log.approver_billed.append(row["approver_billed"])
        else:
            log.trials.append(row)
    return log


def load(path: Path) -> Recording:
    return read(path, Recording, fingerprint())


def open_or_create(path: Path, kind: type[L], header: dict[str, Any]) -> L:
    """The recording to add to. One that was made with other settings is refused."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        append(path, header)
        return kind(header)
    repair_tail(path)
    existing = read(path, kind, header["fingerprint"])
    changed = [k for k in header if k != "started" and header[k] != existing.header.get(k)]
    if changed:
        raise SystemExit(f"{path} was recorded with a different {', '.join(changed)}")
    return existing


def repair_tail(path: Path) -> None:
    """Fix a last line cut short by a crash. Anything that is not a recording is left alone."""
    raw = path.read_bytes()
    head, newline, tail = raw.rpartition(b"\n")
    if not tail or not head.startswith(b"{") or b'"format_version"' not in head.split(b"\n")[0]:
        return
    try:
        json.loads(tail)
    except ValueError:
        path.write_bytes(head + newline)
    else:
        path.write_bytes(raw + b"\n")


def append(path: Path, row: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True) + "\n")


def served_by(model: str, turn: dict[str, Any]) -> bool:
    # A refusal can come before any output.
    wrote = int(turn["usage"].get("output_tokens", 0)) > 0 or turn["status"] == "refusal"
    return str(turn["model"]).startswith(model) and wrote


def verify(recording: Recording) -> list[str]:
    """Problems found by driving the real write path again with the recorded model turns.

    Every tool status, final contact and outcome is recomputed; nothing recorded is
    trusted except what the model said. It cannot show that the model really said it.
    """
    problems = [f"missing trial {key}" for key in recording.missing()]
    model = recording.header["model"]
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
        if model in PRICES and not all(served_by(model, turn) for turn in trial["turns"]):
            problems.append(f"{key}: a turn has no {model} model name or token usage")
        for part in ("turns", "calls", "stop", "final", "outcome"):
            if replayed[part] != trial.get(part):
                problems.append(f"{key}: recorded {part} does not match the replay")
    return problems
