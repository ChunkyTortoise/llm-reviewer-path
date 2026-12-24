"""Review waiting proposals in a terminal: python -m receipts.ledger review.

Connects with REVIEWER_APPROVER_URL. Contact values and patches are untrusted text, so
control characters are printed escaped, and any answer that is not a whole word skips.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from typing import Any

from receipts.ledger.client import ApproverLedger


def _safe(value: object) -> str:
    """Escape what could move the cursor, reorder text or fake a line of output."""
    return "".join(
        c if c.isprintable() and c != "\\" else c.encode("unicode_escape").decode()
        for c in str(value)
    )


def _show(proposal: dict[str, Any]) -> None:
    print(f"\n{_safe(proposal['contact'])}  proposed by {_safe(proposal['proposed_by'])}")
    for name, new in proposal["patch"].items():
        print(f"  {_safe(name)}: {_safe(proposal['current'][name])}  ->  {_safe(new)}")
    if proposal["approved_until"]:
        print(f"  approved until {proposal['approved_until']}, not written yet")


def review(approver: ApproverLedger, ask: Callable[[str], str] = input) -> None:
    waiting = approver.pending()
    if not waiting:
        print("Nothing is waiting.")
    for proposal in waiting:
        _show(proposal)
        yes = "withdraw" if proposal["approved_until"] else "approve"
        answer = ask(f"{yes} / reject / skip? ").strip().lower()
        # The digest is the one shown above, so a decision covers exactly what was read.
        key = proposal["proposal_id"], proposal["digest"]
        if answer == "reject":
            result = approver.reject(*key, ask("reason (optional): ").strip() or None)
        elif answer == yes:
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
