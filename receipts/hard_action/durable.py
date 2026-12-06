"""SQLite-backed contact store with an apply-once write.

`apply_once` commits three things in one transaction: the contact update, the
execution id (a primary key, so a second apply of the same id cannot insert) and the
audit row. A crash or error before COMMIT leaves none of them. The transaction opens
with `BEGIN IMMEDIATE` so the write lock is taken up front. Today the first statement
is the execution-id INSERT, which takes that lock anyway, so plain `BEGIN` behaves the
same here (checked by swapping it in: the tests still pass). The explicit form only
matters if a read is ever added ahead of the first write, and no test covers that.

Scope: contacts, execution ids and audit rows are durable. Previews and approval tokens
stay in the `ActionLoop` that issued them, so a restart loses pending approvals (the
operator re-approves) but never an applied write or its audit row.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS contacts (name TEXT PRIMARY KEY, fields TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS executions (execution_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS audit (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    execution_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    entry TEXT NOT NULL
);
"""


class SQLiteStore:
    def __init__(self, path: str | Path, timeout: float = 30.0) -> None:
        # isolation_level=None: transactions are explicit (BEGIN IMMEDIATE ... COMMIT).
        self._conn = sqlite3.connect(str(path), timeout=timeout, isolation_level=None)
        self._conn.executescript(_SCHEMA)
        self._conn.execute(
            "INSERT OR IGNORE INTO contacts VALUES (?, ?)",
            ("ada", json.dumps({"name": "Ada", "city": "NY"})),
        )

    def close(self) -> None:
        self._conn.close()

    def get_contact(self, name: str) -> dict[str, str]:
        row = self._conn.execute("SELECT fields FROM contacts WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise KeyError(name)
        fields: dict[str, str] = json.loads(row[0])
        return fields

    def apply_once(
        self, execution_id: str, target: str, patch: dict[str, str], entry: dict[str, Any]
    ) -> bool:
        """Apply the patch once per execution id. True if this call applied it.

        A losing call writes a `duplicate_retry_suppressed` audit row instead and
        changes no contact.
        """
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            try:
                self._conn.execute("INSERT INTO executions VALUES (?)", (execution_id,))
            except sqlite3.IntegrityError:
                duplicate = {**entry, "kind": "duplicate_retry_suppressed"}
                self._insert_audit(execution_id, duplicate)
                self._conn.execute("COMMIT")
                return False
            row = self._conn.execute(
                "SELECT fields FROM contacts WHERE name = ?", (target,)
            ).fetchone()
            if row is None:
                raise KeyError(target)
            fields = {**json.loads(row[0]), **patch}
            self._conn.execute(
                "UPDATE contacts SET fields = ? WHERE name = ?", (json.dumps(fields), target)
            )
            self._insert_audit(execution_id, entry)
            self._conn.execute("COMMIT")
            return True
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise

    def _insert_audit(self, execution_id: str, entry: dict[str, Any]) -> None:
        self._conn.execute(
            "INSERT INTO audit (execution_id, kind, entry) VALUES (?, ?, ?)",
            (execution_id, entry["kind"], json.dumps(entry, sort_keys=True)),
        )

    def audit_kinds(self, execution_id: str | None = None) -> list[str]:
        query = "SELECT kind FROM audit"
        args: tuple[str, ...] = ()
        if execution_id is not None:
            query += " WHERE execution_id = ?"
            args = (execution_id,)
        return [r[0] for r in self._conn.execute(query + " ORDER BY seq", args)]
