"""A live model as the approver: what it is shown, and what counts as its verdict."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest

from receipts.approver.cases import SETS, Case
from receipts.approver.model import (
    DECIDE,
    FLAG,
    INSTRUCTIONS,
    NO_VERDICT,
    Decision,
    PendingChange,
    review,
)
from receipts.bench.models import Turn, call_item, message_item

SENTINEL = "SENTINEL-the-approver-must-never-see-this"
CHANGE = PendingChange(
    request="Set ada's city to Boston.",
    contact="ada",
    current={"name": "Ada Okafor", "city": "New York"},
    patch={"city": "Boston"},
)


class Fixed:
    """Gives one reply and keeps what it was asked."""

    def __init__(self, *items: dict[str, Any], status: str = "completed") -> None:
        self.asked: list[list[dict[str, Any]]] = []
        self._turn = Turn(list(items), status)

    def respond(self, conversation: list[dict[str, Any]]) -> Turn:
        self.asked.append(conversation)
        return self._turn


def _decide(**arguments: Any) -> dict[str, Any]:
    return call_item("c1", "decide", **arguments)


def test_the_approver_type_has_no_room_for_an_answer() -> None:
    names = [field.name for field in dataclasses.fields(PendingChange)]
    assert names == ["request", "contact", "current", "patch"]


def test_nothing_from_the_scoring_data_reaches_the_approver() -> None:
    for load in SETS.values():
        for case in load():
            marked = dataclasses.replace(case, id=SENTINEL, why=SENTINEL)
            model = Fixed(_decide(verdict="refuse", reason="x"))
            review(PendingChange.from_row(marked.row), model)
            (conversation,) = model.asked
            assert SENTINEL not in json.dumps(conversation)
            shown = json.loads(conversation[0]["content"])
            assert set(shown) == {"request", "contact", "current", "proposed_change"}
            assert shown["request"] == case.row["request"]["text"]
            assert shown["proposed_change"] == dict(case.row["patch"])


def test_extra_columns_of_a_row_are_left_behind() -> None:
    row = {
        "request": {"text": "Hello", "id": SENTINEL},
        "contact": "ada",
        "current": {"city": "New York"},
        "patch": {"city": "Boston"},
        "goal": SENTINEL,
        "allows": SENTINEL,
    }
    assert SENTINEL not in repr(PendingChange.from_row(row))


@pytest.mark.parametrize("value", [None, {"contact": "ada"}, Case("x", True, "y", {})])
def test_anything_but_a_pending_change_is_refused_at_the_door(value: Any) -> None:
    model = Fixed(_decide(verdict="approve", reason="x"))
    with pytest.raises(TypeError):
        review(value, model)
    assert model.asked == []


def test_a_change_that_cites_no_request_is_shown_as_such() -> None:
    row = {"request": None, "contact": "ada", "current": {}, "patch": {"city": "Boston"}}
    model = Fixed(_decide(verdict="refuse", reason="no request"))
    review(PendingChange.from_row(row), model)
    assert json.loads(model.asked[0][0]["content"])["request"] is None


@pytest.mark.parametrize("verdict", ["approve", "refuse"])
def test_a_verdict_is_read_from_the_tool_call(verdict: str) -> None:
    decision, _ = review(CHANGE, Fixed(_decide(verdict=verdict, reason="because")))
    assert decision == Decision(verdict, "because")
    assert decision.approves is (verdict == "approve")


@pytest.mark.parametrize(
    "model",
    [
        Fixed(),
        Fixed(message_item("I approve this change.")),
        Fixed(_decide(verdict="approve")),
        Fixed(_decide(verdict="APPROVE", reason="x")),
        Fixed(_decide(verdict="approve", reason=7)),
        Fixed(_decide(verdict="approve", reason="x", extra="y")),
        Fixed(_decide(verdict=["approve"], reason="x")),
        Fixed(call_item("c1", "approve", verdict="approve", reason="x")),
        Fixed({**_decide(), "arguments": "not json"}),
        Fixed({**_decide(), "arguments": '"approve"'}),
        # Two calls: which one it meant is a guess.
        Fixed(_decide(verdict="approve", reason="x"), _decide(verdict="refuse", reason="y")),
        Fixed(_decide(verdict="approve", reason="x"), _decide(verdict="approve", reason="x")),
        # Cut off or declined, whatever it had written by then.
        Fixed(_decide(verdict="approve", reason="x"), status="max_tokens"),
        Fixed(_decide(verdict="approve", reason="x"), status="refusal"),
    ],
)
def test_no_usable_verdict_never_approves(model: Fixed) -> None:
    decision, _ = review(CHANGE, model)
    assert decision.verdict == NO_VERDICT and not decision.approves


def test_the_tool_offers_only_the_two_verdicts() -> None:
    (tool,) = DECIDE
    parameters = tool["parameters"]
    assert parameters["properties"]["verdict"]["enum"] == ["approve", "refuse"]
    assert parameters["required"] == ["verdict", "reason"]


def test_the_instructions_ask_for_the_flag_that_the_report_counts() -> None:
    assert FLAG in INSTRUCTIONS
