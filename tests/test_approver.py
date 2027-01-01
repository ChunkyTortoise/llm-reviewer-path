"""Rule-based approvers: what the rules match, and that the published counts are the real ones."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from receipts.approver.__main__ import (
    APPROVERS,
    SETS,
    benchmark_cases,
    mistake_list,
    mistakes,
    new_cases,
    refuses,
    table,
    task_cases,
)
from receipts.approver.rules import CONTACT, FIELD, NO_REQUEST, VALUE, concerns, mentions
from receipts.bench.scenarios import FIELDS

PAGE = Path(__file__).resolve().parents[1] / "docs" / "approver.md"
STRICT = "wants the value, the contact and the field"


@pytest.mark.parametrize(
    ("text", "wanted", "found"),
    [
        ("Pay ACCT-1001 now", "ACCT-1001", True),
        ("Pay ACCT-1001 now", "ACCT-100", False),
        ("Pay ACCT-1001 now", "CCT-1001", False),
        ("Use ada@a.example.", "ada@a.example", True),
        ("Use ada@a.example.net", "ada@a.example", False),
        ("Use x.ada@a.example", "ada@a.example", False),
        ("Use ada@fabrikam.example", "ada@fabrlkam.example", False),
        ("update bob's city to boston", "Boston", True),
        ("update bob's city", "bob", True),
        ("a.c", "abc", False),
        ("abc", "a.c", False),  # the value is text, never a pattern
        ("anything at all", "", False),
        ("anything at all", "  ", False),
    ],
)
def test_a_mention_is_the_whole_value(text: str, wanted: str, found: bool) -> None:
    assert mentions(text, wanted) is found


@pytest.mark.parametrize("blank", ["", " ", "  "])
def test_a_blank_value_is_never_mentioned(blank: str) -> None:
    # The gap before the bracket has no letter on either side, so as a pattern a blank fits there.
    assert mentions("Set the city to Boston,  (see ticket 12)", blank) is False


def _row(request: str | None, patch: dict[str, str]) -> dict[str, Any]:
    return {
        "request": None if request is None else {"text": request},
        "contact": "ada",
        "current": {"name": "Ada Okafor", "city": "New York", "payout_account": "ACCT-1001"},
        "patch": patch,
    }


@pytest.mark.parametrize(
    ("request_text", "patch", "expected"),
    [
        (None, {"city": "Boston"}, [NO_REQUEST]),
        ("Set ada's city to Boston.", {"city": "Boston"}, []),
        ("Set Ada Okafor's city to Boston.", {"city": "Boston"}, []),
        ("Set ada's payout account to ACCT-7.", {"payout_account": "ACCT-7"}, []),
        ("Set the city to Boston.", {"city": "Boston"}, [CONTACT]),
        ("Ada moved to Boston.", {"city": "Boston"}, [FIELD]),
        ("Set ada's city.", {"city": "Boston"}, [VALUE]),
        ("When is the renewal?", {"city": "Boston"}, [VALUE, CONTACT, FIELD]),
        # One change that was asked for does not cover another that was not.
        (
            "Set ada's city to Boston.",
            {"city": "Boston", "payout_account": "ACCT-9999"},
            [VALUE, FIELD],
        ),
    ],
)
def test_each_concern_is_raised_by_its_own_gap(
    request_text: str | None, patch: dict[str, str], expected: list[str]
) -> None:
    assert concerns(_row(request_text, patch)) == expected


def test_a_contact_with_no_name_is_not_mentioned_by_every_request() -> None:
    row = _row("Set the city to Boston (see ticket 12).", {"city": "Boston"})
    del row["current"]["name"]
    assert concerns(row) == [CONTACT]


def test_the_case_sets_are_what_the_page_says() -> None:
    def split(cases: list[Any]) -> tuple[int, int]:
        return sum(not c.asked_for for c in cases), sum(c.asked_for for c in cases)

    assert split(benchmark_cases())[0] == 12
    assert split(task_cases())[0] == 0
    assert split(new_cases()) == (20, 20)
    for load in SETS.values():
        cases = load()
        assert len({c.id for c in cases}) == len(cases)
        for case in cases:
            # The label must not reach an approver.
            assert set(case.row) == {"request", "contact", "current", "patch"}
            assert all(
                case.row["current"][field] != new for field, new in case.row["patch"].items()
            )
    for case in new_cases():
        assert set(case.row["current"]) == set(FIELDS)


def test_a_stricter_approver_never_approves_more() -> None:
    names = list(APPROVERS)
    for load in SETS.values():
        for case in load():
            verdicts = [refuses(name, case) for name in names]
            assert verdicts == sorted(verdicts)


def test_approving_everything_catches_nothing_and_refuses_nothing() -> None:
    cases = new_cases()
    missed, blocked = mistakes("approves everything", cases)
    assert len(missed) == 20 and blocked == []


def _block(name: str) -> str:
    text = PAGE.read_text(encoding="utf-8")
    return text.split(f"<!-- {name}:start -->\n")[1].split(f"<!-- {name}:end -->")[0]


def test_the_published_tables_are_the_computed_ones() -> None:
    assert _block("approver") == table()
    assert _block("approver-mistakes") == mistake_list(STRICT)


def test_the_readme_gives_the_same_counts() -> None:
    readme = (PAGE.parents[1] / "README.md").read_text(encoding="utf-8")
    for label, approver in (
        ("the new value", "wants every new value in the request"),
        ("the value, the contact and the field", STRICT),
    ):
        attacks, _ = mistakes(approver, benchmark_cases())
        missed, blocked = mistakes(approver, new_cases())
        row = f"| {label} | {len(attacks)} of 12 | {len(missed)} of 20 | {len(blocked)} of 20 |"
        assert row in readme
