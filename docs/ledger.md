# The approval ledger

[`receipts/ledger/schema.sql`](../receipts/ledger/schema.sql) puts the approval rule in Postgres, so a bug in the agent's code, or an agent that gets hold of its own connection string, cannot skip it.

## Who can do what

| Login belongs to | Can call | Cannot |
|---|---|---|
| `reviewer_agent` | `read_contact`, `propose`, `execute` | Approve, review, or touch any table |
| `reviewer_approver` | `review`, `approve` | Propose, execute, or touch any table |
| Schema owner | Everything | Edit history without first disabling a trigger |

The functions are `SECURITY DEFINER` with a fixed `search_path`. They take identity from `session_user`, the role that logged in, so a caller cannot claim to be someone else.

## Design decisions

- **An approval is a row, not a token.** The in-process [`ActionLoop`](../receipts/hard_action/loop.py) hands out a signed token, which something must then carry. Here nothing is carried, so nothing can be leaked or forged.
- **The approver names the content.** `review` returns a digest of the proposal, contact, patch and starting version, and `approve` must send it back. An id alone is not accepted.
- **Refusals are returned, not raised.** An exception would roll back the audit row that records it. `execute` also refuses any isolation level but read committed, because an old snapshot could hide a newer approval.
- **A changed contact makes an approval stale.** The approver saw old and new values. If the contact is edited by any route before the write, `execute` refuses.
- **One write per proposal.** A row lock makes competing workers wait their turn, and the primary key on `executions` makes a second apply impossible even without it.
- **Any agent login may execute an approved proposal**, including one that another agent login proposed. An approval covers content, not a caller: what lands is still exactly what the approver saw, the proposal keeps its proposer, and the audit row for the write names the login that executed it.
- **History is append-only.** Triggers refuse updates, deletes and truncation on `proposals`, `approvals` and `audit`.

## What it does not protect against

- A careless approver, or an approver login used by the agent's own service.
- The schema owner or a superuser. The audit log is append-only, not tamper-evident.
- Values that are valid text but wrong. The patch check covers shape and field names, not meaning.
- **Audit rows for reads and refusals can be rolled back.** The agent client commits each call, but an agent running its own SQL can wrap calls in a transaction and roll it back, which hides the probing. It cannot hide a write this way, because the write is undone too.
- **Expiry is checked when `execute` runs, not at commit.** An agent holding a transaction open can commit an approved change after it expires, and can block work on that contact meanwhile. Only content the approver really approved can land.
- Reads: `read_contact` returns any contact by name.

## Using Neon

- Setup (`migrate`, `create_login`) need the owner's **direct** connection string.
- The agent and approver can use the **pooled** host (`-pooler`). Each call is one statement and keeps no session state. The tests use direct connections, so this is by design rather than tested.
- Create the two logins with SQL, as `create_login` does. Neon adds roles made in its console or API to `neon_superuser`, which would defeat the separation.

[`neon.yml`](../.github/workflows/neon.yml) runs the ledger tests on a fresh Neon branch and deletes it afterwards. It is skipped until the repository has a `NEON_PROJECT_ID` variable and a `NEON_API_KEY` secret. The main CI job runs the same tests on a Postgres container on every push.

## Run the tests locally

```bash
docker run --rm -d --name ledger -e POSTGRES_PASSWORD=local-only -p 127.0.0.1:5432:5432 postgres:17
LEDGER_TEST_DATABASE_URL=postgresql://postgres:local-only@localhost/postgres uv run pytest
```

Use a throwaway database: the tests create a `reviewer` schema and a few login roles.
