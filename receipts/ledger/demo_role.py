"""One role of the demo, in a process of its own: what `demo.py` starts for each call.

    python -m receipts.ledger.demo_role agent execute

The login and the values for the call come on standard input, as one JSON list, because `ps` can
show a process's arguments and environment. The answer goes to standard output as one JSON object.
This process is given no other login.
"""

from __future__ import annotations

import json
import sys

import psycopg

from receipts.ledger.client import AgentLedger, ApproverLedger, IntakeLedger

CLIENTS = {"intake": IntakeLedger, "agent": AgentLedger, "approver": ApproverLedger}


def own_sql(dsn: str, statement: str, values: dict[str, str]) -> dict[str, str | None]:
    """Skip the client and run SQL directly, as an agent that someone else controls would."""
    with psycopg.connect(dsn, autocommit=True) as conn:
        try:
            conn.execute(statement.encode(), values or None)
        except psycopg.errors.InsufficientPrivilege as error:
            said = error.diag.message_primary
            return {"status": "refused", "message": said, "sqlstate": error.sqlstate}
    return {"status": "not refused"}


def main() -> None:
    role, call = sys.argv[1:]
    dsn, *values = json.load(sys.stdin)
    if call == "own_sql":
        answer = own_sql(dsn, *values)
    else:
        client = CLIENTS[role](dsn)
        answer = getattr(client, call)(*values)
        client.close()
    print(json.dumps(answer))


if __name__ == "__main__":
    main()
