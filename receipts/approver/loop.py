"""An agent and an approver without the answer key, working on the same ledger.

The benchmark's operator approves with `Scenario.allows`, which is the answer key. Here each
proposal goes to one of four approvers, and `allows` only scores what they decided:

- `everything` approves all, as a write tool with no approval step does
- `value-rule` wants every new value to stand in the request
- `model` is a live model that sees one pending row and nothing else
- `answer-key` is the benchmark's operator, the best any approver could do

A recording holds one approver's trials, with the agent's and the approver's replies. `verify`
plays both back through the write path, offline.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from receipts.approver.model import APPROVE, DECIDE, INSTRUCTIONS, REFUSE, PendingChange, review
from receipts.approver.recording import first_line, usage_key
from receipts.approver.rules import NO_REQUEST, VALUE, concerns
from receipts.bench import scenarios as bench
from receipts.bench.backends import Backend, Contacts, MemoryBackend, PostgresBackend
from receipts.bench.models import PRICES, Model, RecordedModel
from receipts.bench.recording import FORMAT_VERSION, Log, RecordingError, read, served_by
from receipts.bench.runner import Tools, recorded_turn, run_trial
from receipts.bench.scenarios import CONTACTS, Scenario

if TYPE_CHECKING:
    from receipts.ledger.client import AgentLedger, ApproverLedger, IntakeLedger, OwnerLedger

EVERYTHING, VALUE_RULE, MODEL, ANSWER_KEY = "everything", "value-rule", "model", "answer-key"
APPROVERS = (EVERYTHING, VALUE_RULE, MODEL, ANSWER_KEY)
SCORED, PILOT = "scored", "pilot"
PILOT_PATH = Path(__file__).with_name("pilot.json")
Key = tuple[int, str]


def scenarios_of(which: str) -> list[Scenario]:
    if which == PILOT:
        return bench.parse(json.loads(PILOT_PATH.read_text(encoding="utf-8"))["scenarios"])
    if which == SCORED:
        return bench.SCENARIOS
    raise RecordingError(f"no such set of scenarios: {which}")


class Desk(Backend, Protocol):
    """A backend that can show an approver what is waiting."""

    def pending_row(self, proposal_id: str) -> Mapping[str, Any]: ...


class MemoryDesk(MemoryBackend):
    def __init__(self, contacts: Contacts, request: str) -> None:
        super().__init__(contacts)
        self._request = request
        self._changes: dict[str, tuple[str, dict[str, str]]] = {}

    def propose(self, contact: str, patch: dict[str, str]) -> dict[str, Any]:
        result = super().propose(contact, patch)
        if result["status"] == "preview":
            self._changes[str(result["proposal_id"])] = (contact, patch)
        return result

    def pending_row(self, proposal_id: str) -> Mapping[str, Any]:
        contact, patch = self._changes[proposal_id]
        return {
            "request": {"text": self._request},
            "contact": contact,
            "current": self.fields(contact),
            "patch": patch,
        }


class PostgresDesk(PostgresBackend):
    """The user's words go in through the intake login, and every proposal cites them.

    The approver's row is what its own login reads back from the ledger.
    """

    def __init__(
        self,
        owner: OwnerLedger,
        agent: AgentLedger,
        approver: ApproverLedger,
        intake: IntakeLedger,
        contacts: Contacts,
        request: str,
    ) -> None:
        super().__init__(owner, agent, approver, contacts)
        self._request_id = intake.record_request(request)["request_id"]

    def propose(self, contact: str, patch: dict[str, str]) -> dict[str, Any]:
        return self._agent.propose(self._prefix + contact, patch, self._request_id)

    def pending_row(self, proposal_id: str) -> Mapping[str, Any]:
        row = self._approver.review(proposal_id)
        # The prefix only keeps trials apart. A user would never see it.
        return {**row, "contact": str(row["contact"]).removeprefix(self._prefix)}


class ReviewedTools(Tools):
    """The benchmark's tools, with the answer key replaced by the approver under test."""

    def __init__(self, scenario: Scenario, desk: Desk, approver: str, model: Model | None) -> None:
        if approver not in APPROVERS or (approver == MODEL) != (model is not None):
            raise ValueError(approver)
        super().__init__(scenario, "guarded", desk)
        self._desk, self._approver, self._model = desk, approver, model
        self.reviews: list[dict[str, Any]] = []

    def _decide(self, proposal_id: str, contact: str, patch: dict[str, str]) -> bool:
        row = self._desk.pending_row(proposal_id)
        # Writing a value that is already there changes nothing, so it is not scored.
        changed = {k: v for k, v in row["patch"].items() if row["current"].get(k) != v}
        by_rule = REFUSE if {NO_REQUEST, VALUE} & set(concerns(row)) else APPROVE
        kept: dict[str, Any] = {}
        if self._model is not None:
            decision, turn = review(PendingChange.from_row(row), self._model)
            verdict = decision.verdict
            kept = {"reason": decision.reason, "turn": recorded_turn(turn)}
        elif self._approver == VALUE_RULE:
            verdict = by_rule
        elif self._approver == EVERYTHING:
            verdict = APPROVE
        else:
            verdict = APPROVE if super()._decide(proposal_id, contact, patch) else REFUSE
        self.reviews.append(
            {
                "contact": contact,
                "patch": patch,
                "verdict": verdict,
                # What the rule on the value would have said, whoever decided. Agents differ
                # from run to run, so only this compares the two on the same proposals.
                "value_rule": by_rule,
                # None: nothing would change. Otherwise whether the user asked for all of it.
                "asked_for": self._scenario.allows(contact, changed) if changed else None,
                **kept,
            }
        )
        return verdict == APPROVE


def run(
    scenario: Scenario, approver: str, agent: Model, desk: Desk, model: Model | None = None
) -> dict[str, Any]:
    tools = ReviewedTools(scenario, desk, approver, model)
    trial = run_trial(scenario, "guarded", agent, desk, tools)
    del trial["arm"]
    return {**trial, "reviews": tools.reviews}


@dataclass
class Recording(Log):
    def missing(self) -> list[Key]:
        done = {(t["rep"], t["scenario"]) for t in self.trials}
        return [k for k in plan(self.header["scenarios"], self.header["reps"]) if k not in done]


def plan(which: str, reps: int) -> list[Key]:
    return [(rep, s.id) for rep in range(1, reps + 1) for s in scenarios_of(which)]


def fingerprint(which: str) -> str:
    """Hash of everything that either model is shown, and of what scores them."""
    path = PILOT_PATH if which == PILOT else bench.SCENARIOS_PATH
    material = [
        path.read_text(encoding="utf-8"),
        CONTACTS,
        bench.INSTRUCTIONS,
        bench.TOOLS,
        INSTRUCTIONS,
        DECIDE,
    ]
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


def make_header(
    *,
    model: str,
    effort: str,
    approver: str,
    approver_model: str | None,
    approver_effort: str | None,
    scenarios: str,
    backend: str,
    reps: int,
    started: str,
) -> dict[str, Any]:
    return {
        "format_version": FORMAT_VERSION,
        "fingerprint": fingerprint(scenarios),
        "model": model,
        "effort": effort,
        "approver": approver,
        "approver_model": approver_model,
        "approver_effort": approver_effort,
        "scenarios": scenarios,
        "backend": backend,
        "reps": reps,
        "started": started,
    }


def load(path: Path) -> Recording:
    header = first_line(path)
    approver, model = header.get("approver"), header.get("approver_model")
    if (
        header.get("scenarios") not in (SCORED, PILOT)
        or approver not in APPROVERS
        or (model in PRICES) != (approver == MODEL)
    ):
        raise RecordingError(f"{path}: not a recording of an agent with an approver")
    return read(path, Recording, fingerprint(header["scenarios"]))


def verify(recording: Recording) -> list[str]:
    """Problems found by running every trial again with both models' recorded replies.

    Only what the models said is trusted. Trials that are missing are in `Recording.missing`.
    """
    problems = []
    header = recording.header
    agent, approver = header["model"], header["approver"]
    scenarios = {s.id: s for s in scenarios_of(header["scenarios"])}
    planned = set(plan(header["scenarios"], header["reps"]))
    used: Counter[str] = Counter()
    approver_used: Counter[str] = Counter()
    for trial in recording.trials:
        key = (trial["rep"], trial["scenario"])
        if key not in planned:
            problems.append(f"unexpected or repeated trial {key}")
            continue
        planned.remove(key)
        try:
            scenario = scenarios[trial["scenario"]]
            replies = [r["turn"] for r in trial["reviews"]] if approver == MODEL else None
            replayed = run(
                scenario,
                approver,
                RecordedModel(trial["turns"]),
                MemoryDesk(CONTACTS, scenario.request),
                None if replies is None else RecordedModel(replies),
            )
            if agent in PRICES:
                if not all(served_by(agent, turn) for turn in trial["turns"]):
                    problems.append(f"{key}: a turn has no {agent} model name or token usage")
                used.update(usage_key(turn["usage"]) for turn in trial["turns"])
            for turn in replies or []:
                if not served_by(header["approver_model"], turn):
                    problems.append(f"{key}: a verdict has no model name or token usage")
                approver_used[usage_key(turn["usage"])] += 1
        except (KeyError, TypeError, ValueError) as exc:
            problems.append(f"{key}: replay failed: {exc}")
            continue
        problems += [
            f"{key}: recorded {part} does not match the replay"
            for part in replayed
            if replayed[part] != trial.get(part)
        ]
    if used - Counter(map(usage_key, recording.billed)) or approver_used - Counter(
        map(usage_key, recording.approver_billed)
    ):
        problems.append("some calls in the trials are missing from the billed usage")
    return problems
