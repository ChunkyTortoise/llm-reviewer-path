"""Review waiting proposals in a terminal: python -m receipts.ledger review [proposal-id].

`review --after <proposal-id>` goes on from there, oldest first.

`python -m receipts.ledger demo` shows Postgres refusing an unapproved write; see demo.py.
`python -m receipts.ledger checkpoint` helps notice a rewritten audit log; see checkpoint.py.

`review` connects with REVIEWER_APPROVER_URL. Requests, contacts, patches and login names are
untrusted text, so they are printed quoted and escaped, in marked rows. Any answer that is not a
whole word skips.
"""

from __future__ import annotations

import os
import re
import sys
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import psycopg

from receipts.ledger import checkpoint, demo
from receipts.ledger.client import ApproverLedger

LIMIT = 200  # characters of one value or name; longer ones cannot be approved here
SHOWN = 200  # proposals in one page, the most the ledger returns
MARK = "  | "  # starts each row of untrusted text, and none of our own lines
WIDEST = 80  # columns for marked rows, in case the width is wrong or changes later


def _safe(value: object, limit: int | None = LIMIT) -> str:
    """Show plain ASCII as it is and escape the rest.

    An allow list, because Unicode has thousands of characters that draw nothing or pass for
    another. The cost is that an accented name prints as an escape: Jos\\xe9.
    """
    text = "".join(
        c if " " <= c <= "~" and c != "\\" else c.encode("unicode_escape").decode()
        for c in str(value)[:limit]
    )
    # A long run of spaces wraps onto a new line, where the rest can pose as our output.
    return re.sub(" {2,}", lambda run: "\\x20" * len(run[0]), text)


def _quoted(value: object, limit: int | None = LIMIT) -> str:
    text = str(value)
    shown = '"' + _safe(text, limit).replace('"', '\\"') + '"'
    cut = limit is not None and len(text) > limit
    return f"{shown} CUT, {len(text)} characters" if cut else shown


def _columns() -> int:
    for fd in (1, 0):  # stdin too: output piped through tee is still read on the terminal
        try:
            return min(os.get_terminal_size(fd).columns or WIDEST, WIDEST)
        except OSError:
            pass
    return WIDEST


def _rows(text: str) -> list[str]:
    """Break escaped text into marked rows that the terminal does not wrap.

    Where the terminal wraps, padding can put any words at the start of a row, and there they
    pass for our output.
    """
    # One column stays free, because some terminals wrap a row that is exactly full.
    room = max(_columns() - 1 - len(MARK), 1)
    rows = [""]
    # Never split an escape. A space at the end of a row would not show, so spaces stay with what
    # follows them. Those that do not fit get a row each, so that blank rows can be counted.
    for piece in re.findall(r" *(?:\\(?:x.{2}|u.{4}|U.{8}|.)|\S)| ", text):
        if piece == " " or len(rows[-1]) + len(piece) > room:
            last = max(room, len(piece.lstrip()))
            rows += [" "] * (len(piece) - last)
            rows.append(piece[-last:])
        else:
            rows[-1] += piece
    return [MARK + row for row in rows]


def _show(proposal: dict[str, Any]) -> None:
    print()
    # The request comes first: a long one must not push the contact away from the question.
    if request := proposal.get("request"):  # no such key before the database is upgraded
        print("request:")
        # Never cut: the database bounds its size, and leaving it out must not be easier.
        print(*_rows(_quoted(request["text"], limit=None)), sep="\n")
        # Below the request, because a long one scrolls its first line away.
        print(f"end of request: {len(request['text'])} characters, recorded by:")
        who = f"{_quoted(request['recorded_by'])} at {_safe(request['recorded_at'])}"
        print(*_rows(who), sep="\n")
    else:
        print("!! no request cited: there is no user request on record for this change")
    # Names can be long enough to wrap, so none of them shares a row with our own words. They are
    # quoted, so that a space at the end shows and a name cannot pass for part of a change.
    print("contact:", *_rows(_quoted(proposal["contact"])), sep="\n")
    print("proposed by:", *_rows(_quoted(proposal["proposed_by"])), sep="\n")
    changes = proposal["patch"].items()
    for number, (name, new) in enumerate(changes, 1):
        # A wrapped value can copy the start of a change, so each one opens with our own line.
        print(f"change {number} of {len(changes)}:")
        old = proposal["current"][name]
        print(*_rows(f"{_quoted(name)}: {_quoted(old)}  ->  {_quoted(new)}"), sep="\n")
    if proposal["approved_until"]:
        print(f"  approved until {proposal['approved_until']}, not written yet")


def _decide(
    approver: ApproverLedger,
    proposal: dict[str, Any],
    choices: list[str],
    ask: Callable[[str], str],
) -> None:
    """Show one proposal and act on the answer, if it is one of `choices` or "reject"."""
    _show(proposal)
    shown = [proposal["contact"]]  # all that _show cuts at LIMIT
    for name, new in proposal["patch"].items():
        shown += [name, proposal["current"][name], new]
    if "approve" in choices and any(len(str(v)) > LIMIT for v in shown):
        choices = [choice for choice in choices if choice != "approve"]
        print("  too long to show in full, so it cannot be approved here")
    answer = ask(" / ".join([*choices, "reject", "skip? "])).strip().lower()
    # The digest is the one shown above, so a decision covers exactly what was read.
    key = proposal["proposal_id"], proposal["digest"]
    if answer == "reject":
        result = approver.reject(*key, ask("reason (optional): ").strip() or None)
    elif answer in choices:
        result = approver.withdraw(*key) if answer == "withdraw" else approver.approve(*key)
    else:
        result = {"status": "skipped"}
    print(result["status"])


def _choices(listed: dict[str, Any]) -> list[str]:
    return ["withdraw"] if listed["approved_until"] else ["approve"]


class _NoPaging(Exception):
    """The database has not been upgraded, so it can only list the first page."""


def _waiting(
    approver: ApproverLedger, first: list[dict[str, Any]], after: str | None = None
) -> Iterator[dict[str, Any]]:
    """Every open proposal once: the `first` page of `pending`, then the others by age.

    With `after`, only those proposed later than that one, by age.
    """
    yield from first
    if after is None and len(first) < SHOWN:
        return
    seen = {proposal["proposal_id"] for proposal in first}
    while True:
        # By age from the very start: the first page also holds approved ones from further on.
        try:
            page = approver.pending_after(after, SHOWN)
        except psycopg.errors.UndefinedFunction:
            raise _NoPaging from None
        if not page:
            return
        yield from (proposal for proposal in page if proposal["proposal_id"] not in seen)
        after = page[-1]["proposal_id"]


def review(
    approver: ApproverLedger, ask: Callable[[str], str] = input, after: str | None = None
) -> None:
    first = approver.pending(SHOWN) if after is None else []
    paged = after is not None or len(first) == SHOWN
    answered = 0
    # Everything older than this one has been shown. Not true of an approved one, shown early.
    reached = None
    try:
        for proposal in _waiting(approver, first, after):
            _decide(approver, proposal, _choices(proposal), ask)
            answered += 1
            if not proposal["approved_until"]:
                reached = proposal["proposal_id"]
    except _NoPaging:
        if after:
            raise SystemExit(
                "this database cannot list from a given proposal: apply schema.sql again"
            ) from None
        print(
            f"Showed {SHOWN}, the most this database can list. More may be waiting. Apply "
            "schema.sql again to list them all. Until then they appear once some of these are "
            "written, rejected or out of date. Skipping does not make room. If you have the id "
            "of one: python -m receipts.ledger review <proposal-id>"
        )
    except (EOFError, KeyboardInterrupt):
        print("\nstopped")
        if paged and reached:
            print(f"To go on from here: python -m receipts.ledger review --after {reached}")
    else:
        if not answered:
            print("Nothing newer is waiting." if after else "Nothing is waiting.")


def review_one(
    approver: ApproverLedger, proposal_id: str, ask: Callable[[str], str] = input
) -> None:
    """Review one proposal by its id."""
    try:
        pid = str(uuid.UUID(proposal_id))
    except ValueError:
        print(f"{_quoted(proposal_id)} is not a proposal id")
        return
    found = approver.review(pid)
    if found["status"] != "ok":
        print(found["status"])
        return
    waiting = _waiting(approver, approver.pending(SHOWN))
    listed = None
    complete = True
    try:
        listed = next((p for p in waiting if p["proposal_id"] == pid), None)
    except _NoPaging:
        complete = False
    if listed:
        _decide(approver, listed, _choices(listed), ask)
    elif complete:
        print("This can no longer be written: it was written or rejected, or is out of date.")
    elif not found["patch"].keys() <= found["current"].keys():
        print("This is out of date: the contact no longer has a field that it changes.")
    else:
        # `review` does not return the state of a proposal, so say what is not known.
        print(
            f"This is not in the first {SHOWN}, the most this database can list. It may already "
            "be approved, written, rejected or out of date, and this cannot tell. An approval of "
            "one that is out of date writes nothing."
        )
        proposal = found | {"proposal_id": pid, "approved_until": None}
        _decide(approver, proposal, ["approve", "withdraw"], ask)


def main() -> None:
    if sys.argv[1:] == ["demo"]:
        demo.main()
        return
    if sys.argv[1:2] == ["checkpoint"]:
        raise SystemExit(checkpoint.main(sys.argv[2:]))
    only: str | None = None
    after: str | None = None
    match sys.argv[1:]:
        case ["review"]:
            pass
        case ["review", "--after", cursor]:
            try:
                after = str(uuid.UUID(cursor))
            except ValueError:
                raise SystemExit(f"{_quoted(cursor)} is not a proposal id") from None
        case ["review", only] if only != "--after":
            pass
        case _:
            raise SystemExit(
                "usage: python -m receipts.ledger review [proposal-id | --after proposal-id] "
                "| checkpoint [saved] | demo"
            )
    dsn = os.environ.get("REVIEWER_APPROVER_URL")
    if not dsn:
        raise SystemExit("set REVIEWER_APPROVER_URL to an approver login's connection string")
    approver = ApproverLedger(dsn)
    try:
        if only is not None:
            review_one(approver, only)
        else:
            review(approver, after=after)
    except psycopg.errors.InvalidParameterValue:
        raise SystemExit(f"no proposal has the id {after}") from None
    except (EOFError, KeyboardInterrupt):
        print("\nstopped")
    finally:
        approver.close()


if __name__ == "__main__":
    main()
