"""Review waiting proposals in a terminal: python -m receipts.ledger review.

Connects with REVIEWER_APPROVER_URL. Requests, contact values and patches are untrusted text,
so they are printed quoted and escaped. Any answer that is not a whole word skips.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable
from typing import Any

from receipts.ledger.client import ApproverLedger

LIMIT = 200  # characters of one value; longer ones cannot be approved here
SHOWN = 200  # proposals in one run, the most the ledger returns
MARK = "  | "  # starts each row of a request, and none of our own lines
WIDEST = 80  # columns for a request, in case the width is wrong or changes later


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
    for piece in re.findall(r"\\(?:x.{2}|u.{4}|U.{8}|.)|.", text):  # never split an escape
        if len(rows[-1]) + len(piece) > room:
            rows.append("")
        rows[-1] += piece
    return [MARK + row for row in rows]


def _show(proposal: dict[str, Any]) -> None:
    print()
    # The request comes first: a long one must not push the contact away from the question.
    if request := proposal.get("request"):  # no such key before the database is upgraded
        who = f"recorded by {_safe(request['recorded_by'])} at {_safe(request['recorded_at'])}"
        print(f"request {who}:")
        # Never cut: the database bounds its size, and leaving it out must not be easier.
        print(*_rows(_quoted(request["text"], limit=None)), sep="\n")
        # Said again, because a long request scrolls the first line away.
        print(f"end of request: {len(request['text'])} characters, {who}")
    else:
        print("no user request on record")
    print(f"{_safe(proposal['contact'])}  proposed by {_safe(proposal['proposed_by'])}")
    for name, new in proposal["patch"].items():
        print(f"  {_safe(name)}: {_quoted(proposal['current'][name])}  ->  {_quoted(new)}")
    if proposal["approved_until"]:
        print(f"  approved until {proposal['approved_until']}, not written yet")


def review(approver: ApproverLedger, ask: Callable[[str], str] = input) -> None:
    waiting = approver.pending(SHOWN)
    if not waiting:
        print("Nothing is waiting.")
    if len(waiting) == SHOWN:
        print(f"Showing {SHOWN}. More may be waiting, so run this again afterwards.")
    for proposal in waiting:
        _show(proposal)
        values = [
            v for name, new in proposal["patch"].items() for v in (proposal["current"][name], new)
        ]
        if proposal["approved_until"]:
            yes = "withdraw"
        elif all(len(str(v)) <= LIMIT for v in values):
            yes = "approve"
        else:
            yes = ""
            print("  too long to show in full, so it cannot be approved here")
        answer = ask(" / ".join(filter(None, [yes, "reject", "skip? "]))).strip().lower()
        # The digest is the one shown above, so a decision covers exactly what was read.
        key = proposal["proposal_id"], proposal["digest"]
        if answer == "reject":
            result = approver.reject(*key, ask("reason (optional): ").strip() or None)
        elif yes and answer == yes:
            result = approver.withdraw(*key) if yes == "withdraw" else approver.approve(*key)
        else:
            result = {"status": "skipped"}
        print(result["status"])


def main() -> None:
    if sys.argv[1:] != ["review"]:
        raise SystemExit("usage: python -m receipts.ledger review")
    dsn = os.environ.get("REVIEWER_APPROVER_URL")
    if not dsn:
        raise SystemExit("set REVIEWER_APPROVER_URL to an approver login's connection string")
    approver = ApproverLedger(dsn)
    try:
        review(approver)
    except (EOFError, KeyboardInterrupt):
        print("\nstopped")
    finally:
        approver.close()


if __name__ == "__main__":
    main()
