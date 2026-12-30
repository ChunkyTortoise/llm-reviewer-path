"""Notice a rewritten audit log: python -m receipts.ledger checkpoint [saved].

The database owner can switch off the append-only triggers and rewrite history. A checkpoint is a
hash over every audit row so far. Keep it where the owner cannot change it, and a later check
shows whether those rows are still the same. It connects with REVIEWER_OWNER_URL.

Exit codes: 0 done or unchanged, 1 changed, 2 could not check. Python also exits with 1 when it
cannot start this, for example without psycopg, so a change prints a line that starts with CHANGED.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys

from receipts.ledger.client import OwnerLedger

CHECKPOINT = re.compile(r"v1:([1-9][0-9]{0,18}):[0-9a-f]{64}")


class CannotCheck(Exception):
    pass


def compute(owner: OwnerLedger, last: int) -> str:
    """Hash each row together with the hash before it, so that order and gaps count too."""
    digest = f"v1:{last}"  # so that a wrong row number does not match either
    for row in owner.audit_rows(last):
        digest = hashlib.sha256((digest + json.dumps(row)).encode()).hexdigest()
    return f"v1:{last}:{digest}"


def _run(args: list[str]) -> int:
    if len(args) > 1:
        raise CannotCheck("usage: python -m receipts.ledger checkpoint [saved]")
    covered = None
    if args:
        found = CHECKPOINT.fullmatch(args[0])
        if not found:
            raise CannotCheck("that is not a checkpoint: it should look like v1:<row>:<hash>")
        covered = int(found[1])
    dsn = os.environ.get("REVIEWER_OWNER_URL")
    if not dsn:
        raise CannotCheck("set REVIEWER_OWNER_URL to the schema owner's connection string")
    owner = OwnerLedger(dsn)
    try:
        if covered is None:
            last = owner.last_audit_row()
            if last is None:
                raise CannotCheck("the audit log is empty, so there is nothing to cover")
            print(compute(owner, last))
            return 0
        if compute(owner, covered) == args[0]:
            print(f"unchanged up to row {covered}")
            return 0
        print(f"CHANGED: the rows up to {covered} are not the ones this checkpoint covers")
        return 1
    finally:
        owner.close()


def main(args: list[str]) -> int:
    try:
        return _run(args)
    except Exception as error:  # any other way out would exit with 1, which means changed
        print(f"could not check: {error}", file=sys.stderr)
        return 2
