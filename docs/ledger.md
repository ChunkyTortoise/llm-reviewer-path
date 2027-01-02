# The approval ledger

[`receipts/ledger/schema.sql`](../receipts/ledger/schema.sql) puts the approval rule in Postgres, so a bug in the agent's code, or an agent that gets hold of its own connection string, cannot skip it.

## Who can do what

| Login belongs to | Can call | Cannot |
|---|---|---|
| `reviewer_intake` | `record_request` | Read, propose, approve, or touch any table |
| `reviewer_agent` | `read_contact`, `propose`, `execute` | Record a request, approve, review, or touch any table |
| `reviewer_approver` | `pending`, `review`, `approve`, `reject`, `withdraw` | Propose, execute, or touch any table |
| Whoever applied the schema | Everything | Edit history without first disabling a trigger |

The functions are `SECURITY DEFINER` with a fixed `search_path`. They take identity from `session_user`, the role that logged in, so a caller cannot claim to be someone else. They are owned by `reviewer_owner`, a role that cannot log in and is not a superuser, so they run with rights on this schema and nothing else.

## Run each role in its own process

The table above only helps if the agent's process holds the agent's login and no other. The demo shows one way to do that, on a throwaway Postgres:

```bash
uv run python -m receipts.ledger demo
```

| Process | How it gets its login |
|---|---|
| Owner: [the command itself](../receipts/ledger/demo.py) | It starts Postgres with a random password, applies `schema.sql`, makes the other three logins and reads the stored contact |
| Intake, agent, approver: [a new process](../receipts/ledger/demo_role.py) for each call | The owner writes that one connection string to its standard input. `ps` can show arguments and environment variables, so no login is in either. Of your shell's environment it gets only the few variables that Python may need to start |

The refusals are Postgres's own. The demo stops with an error if something that should be refused is not, if a process dies, gives no answer in 30 seconds or answers something else, or if the stored value is wrong. [The tests](../tests/test_ledger_demo.py) look at the real processes with `ps`, kill and freeze them, and open the boundary on purpose.

What it does not show:

- **One machine and one operating system user.** These processes can still read one another's memory and files. They could read Postgres's data folder, or ask Docker for the owner's password. Run real services as separate users or on separate machines.
- **The owner knows every login**, because it makes them. Outside a demo, give each service its own from a secret store.
- **The agent is a script, not a model.** It makes the same calls every time.
- **Services that stay up.** Each of these processes lives for one call, and no two roles run at once. Only the owner runs throughout. A real service keeps its login for as long as it runs.

## Record what the user asked for

An approver who sees only the change cannot tell whether a user asked for it. So the service that receives the user's message stores it first, on a login of its own, and the agent cites the id:

```python
# in the service that receives the message
request_id = IntakeLedger(intake_url).record_request("When is ada's renewal due?")["request_id"]

# in the agent's process
AgentLedger(agent_url).propose("ada", {"payout_account": "ACCT-9999"}, request_id)
```

The approver then sees both. The agent cannot write, edit or read stored requests. Pass the id in your own code, not through the model, so that text the model reads cannot make it pick another one.

The id is optional. A proposal without one can still be approved, and the terminal then prints `!! no request cited` above the change. Proposals and approvals made before this feature keep working after `schema.sql` is applied again.

## Review from a terminal

```bash
REVIEWER_APPROVER_URL=... uv run python -m receipts.ledger review
```

It lists live approvals first, then what is waiting, oldest first, and asks about each one. [With 200 or more waiting](#a-long-queue) it goes on after the first 200. The command reads only Postgres. This is an example of what it prints, not the record of a run:

```
request:
  | "When is ada's renewal due?"
end of request: 26 characters, recorded by:
  | "crm_intake" at 2026-12-27T17:20:05Z
contact:
  | "ada"
proposed by:
  | "crm_agent"
change 1 of 1:
  | "payout_account": "ACCT-1001"  ->  "ACCT-9999"
approve / reject / skip?
```

Requests, values, contact and field names and login names are untrusted text, so everything but plain ASCII is escaped, along with runs of spaces. All of them are quoted, with any quote inside escaped, so a space at the end of a name shows and a field name cannot pass for a change to another field. An accented letter therefore prints as a code: `Jos\xe9`. A request is always shown in full, above the contact and the changes. All of that text is broken into rows that fit the terminal, at most 80 columns, and each of those rows starts with `|`, under a line of the command's own, so it cannot pass for the command's output. A space at the end of a row could not be seen, so it starts the next row instead, or in a very narrow window gets a row of its own. Each change starts under its own `change 1 of 2:` line, so a wrapped value cannot pass for another change. If you make the window narrower while you read, the terminal wraps the rows itself, so run the command again. Who recorded a request is shown below it, because a long one scrolls its first line away. A value, contact name or field name of more than 200 characters is cut, says so, and cannot be approved here. A shorter one is shown whole, over as many rows as it needs. Only the whole word counts, anything else skips, and there is no "approve all".

### A long queue

With 200 or more proposals waiting, the command lists the first 200 as above and then goes on through the rest by age, until every open proposal has been shown once. If you stop on the way, after the live approvals, it prints the command that goes on from there, for example:

```bash
REVIEWER_APPROVER_URL=... uv run python -m receipts.ledger review --after <proposal-id>
```

That one lists by age only, without live approvals first. To open a single proposal, give its id alone: `review <proposal-id>`. If it can no longer be written, the command says so.

In your own code, `ApproverLedger.pending_after(None)` returns the oldest 200, and passing the last `proposal_id` of each page returns the next, until a page is empty. In SQL it is `reviewer.pending(200, <proposal-id>)`, starting from the id that is all zeros. An id that no proposal has is an error, not an empty page.

Pages are by age alone because the age of a proposal never changes. With live approvals first on every page, one approved between two pages would jump back to a page you had already read. `pending(limit)` without an id still puts live approvals first. One case can be missed: if an agent proposes inside a transaction and commits it later, the proposal can land behind a page you have already read. Starting again from the beginning shows it.

On a database where `schema.sql` has not been applied again since paging was added, the command stops after 200 and says so.

## Limit what one login can leave waiting

A login can have 50 open proposals at a time. After that, `propose` returns `denied_too_many_open` with the limit in `max_open`, stores no proposal, and adds a row to the audit log. Open means what the queue lists: waiting or approved, also when the approval has expired or was withdrawn. A proposal stops counting once it is written or rejected, or its contact has changed.

Only the owner can change the limit:

```python
OwnerLedger(owner_url).set_max_open(100)  # every login without a limit of its own
OwnerLedger(owner_url).set_max_open(10, "crm_agent")  # this login only
```

The lowest limit is 1. Lowering it removes nothing: what is open stays in the queue, and the login cannot propose again until it is below the new limit. Applying `schema.sql` again keeps the limits you set. **If you upgrade with more than 50 open proposals from one login, that login is refused until enough of them are written, rejected or out of date, or you raise its limit.** Approving one does not make room until it is written.

The in-memory backend of the benchmark has no such limit, and the benchmark lifts it for its own Postgres login, so that a long run is not refused on one and allowed on the other.

## Notice a rewritten audit log

The schema owner can turn off the append-only triggers and edit the audit log. A checkpoint does not stop that, but it can show it later:

```bash
REVIEWER_OWNER_URL=... uv run python -m receipts.ledger checkpoint           # prints v1:<row>:<hash>
REVIEWER_OWNER_URL=... uv run python -m receipts.ledger checkpoint <saved>
```

The first command hashes every audit row so far. Save its output where the schema owner cannot change it. The second hashes the same rows again and compares:

| Exit code | Meaning |
|---|---|
| 0 | The rows up to that one are unchanged. Later rows are not looked at |
| 1 | It prints `CHANGED`. A row up to that one was edited, added or deleted, or the checkpoint is from another database or has a wrong digit |
| 2 | It could not check, for example because the database is down or the saved text is not a checkpoint |

In a script, look for `CHANGED` as well as the code: Python also exits with 1 when it cannot start the command, for example because a package is missing.

To move on to a newer checkpoint, take the new one first and then check the old one. In the other order, an edit between the two commands would end up inside the new checkpoint.

Taking a checkpoint needs a moment with no open write to the audit log and no vacuum of it. It tries for 5 seconds and then gives up. Other writes do not queue behind it while it tries, only for the moment in which it reads the last row number. An agent that holds a transaction open can make it give up. Checking a saved one does not need this. Both read the whole log up to that row.

[What it cannot show](#what-it-does-not-protect-against) is listed below.

## Design decisions

- **An approval is a row, not a token.** The in-process [`ActionLoop`](../receipts/hard_action/loop.py) hands out a signed token, which something must then carry. Here nothing is carried, so nothing can be leaked or forged.
- **The approver names the content.** `review` returns a digest of the proposal, contact, patch, starting version and cited request, and `approve` must send it back. An id alone is not accepted.
- **The request comes from a login the agent does not have.** If the agent sent the text, an injected agent could make up a request that fits its change. For the same reason, a login in both groups cannot cite a request that it recorded itself.
- **Refusals are returned, not raised.** An exception would roll back the audit row that records it. `pending` does raise an error for an unknown id, but it has no audit row to lose. `propose` and `execute` also refuse any isolation level but read committed, because an old snapshot could hide the login's newer proposals, or a newer approval.
- **A changed contact makes an approval stale.** The approver saw old and new values. If the contact is edited by any route before the write, `execute` refuses.
- **The limit is counted under a lock.** `propose` locks a row that belongs to the calling login before it counts, so several connections of one login cannot each take the last place. Other logins have other rows and do not wait.
- **One write per proposal.** A row lock makes competing workers wait their turn, and the primary key on `executions` makes a second apply impossible even without it.
- **Any agent login may execute an approved proposal**, including one that another agent login proposed. An approval covers content, not a caller: what lands is still exactly what the approver saw, the proposal keeps its proposer, and the audit row for the write names the login that executed it.
- **An approver can say no, or take back a yes.** `reject` is final for that proposal, and the simulated operator in the benchmark and the tasks uses it for every change they turn down. `withdraw` cancels an approval that has not been used, and a later approval still works. If a withdrawal and a write race, one wins and the other is told so, because both take the same row lock.
- **A decision is a new row, not a status column.** Changing a status would mean editing history. `execute` reads the `decisions` rows instead.
- **A login with other rights is refused.** `create_login` will reuse an existing role only if it owns nothing, has no other grant or membership, and has no members of its own. An old `UPDATE` grant would otherwise let the agent skip the ledger. The group is checked too, because its logins inherit its grants and can switch to it. Beyond what `schema.sql` grants, it may have only `CONNECT` on a database, without grant option, apart from [what the check cannot see](#what-it-does-not-protect-against).
- **History is append-only.** Triggers refuse updates, deletes and truncation on `requests`, `proposals`, `approvals`, `decisions`, `executions` and `audit`.

## What it does not protect against

- A careless approver, or an approver login used by the agent's own service.
- **An agent that cites the wrong request.** It can cite any request whose id it has been given, more than once, or cite none. It cannot list requests, ids are random, and the approver sees the text, who recorded it and when. Nothing checks that the change matches the text: that is the approver's job.
- A request that already holds hostile text, for example because the user pasted it, or an intake login used by the agent's own service.
- **The schema owner or a superuser.** They can write to a contact directly, or turn off a trigger and rewrite history. [A saved checkpoint](#notice-a-rewritten-audit-log) shows an edit to the audit rows it covers, as far as the database answers honestly: an owner who keeps the old rows can show those to the check and other rows to everyone else. It does not show an edit made before it was taken, to later rows, to any other table, or one that was undone before the check. It cannot say which row changed, and it is worth nothing if the owner can replace the saved copy.
- Values that are valid text but wrong. The patch check covers shape and field names, not meaning.
- **Audit rows for reads and refusals can be rolled back.** The agent client commits each call, but an agent running its own SQL can wrap calls in a transaction and roll it back, which hides the probing. It cannot hide a write this way, because the write is undone too.
- **Expiry is checked inside `execute`, not at commit.** It is checked again once `execute` holds the contact's lock, so waiting does not extend an approval. But an agent holding a transaction open can commit an approved change after it expires, and can block work on that contact meanwhile, including a withdrawal. Only content the approver really approved can land.
- **An agent can delay a decision.** While it holds an `execute` open, `approve`, `reject` and `withdraw` give up after 3 seconds and return `busy`, with nothing decided. New proposals for that contact can get `busy` too. In the same way, a `propose` held open makes an `execute` for that contact wait until it ends. If that repeats, end the agent's database session.
- **Several logins that fill the queue together.** [The limit](#limit-what-one-login-can-leave-waiting) is for each login, and processes that share a login share its limit. It is not a rate limit either: a login can propose again as soon as one is written, rejected or out of date, and refused calls still add rows to the audit log. A hijacked agent can also use up the whole limit of its login, which then cannot propose anything useful until an approver clears some.
- Reads: `read_contact` returns any contact by name.
- **Rights granted later, or out of sight.** `create_login` checks a login and its group once, when it runs. It does not see grants to `PUBLIC`, or a group's rights on functions and schemas in other databases. A login made with plain SQL is not checked at all.

## Using Neon

- Setup (`migrate`, `create_login`) need the owner's **direct** connection string.
- The intake, agent and approver logins can use the **pooled** host (`-pooler`). Each call is one statement and keeps no session state. The tests use direct connections, so this is by design rather than tested.
- Create the logins with SQL, as `create_login` does. Neon adds roles made in its console or API to `neon_superuser`, which would defeat the separation.

[`neon.yml`](../.github/workflows/neon.yml) runs some of the ledger tests on a fresh Neon branch and deletes it afterwards. It is skipped until the repository has a `NEON_PROJECT_ID` variable and a `NEON_API_KEY` secret. The main CI job runs all of them on a Postgres container on every push.

## Run the tests locally

```bash
docker run --rm -d --name ledger -e POSTGRES_PASSWORD=local-only -p 127.0.0.1:5432:5432 postgres:17
docker exec ledger sh -c 'until pg_isready -h localhost; do sleep 1; done'   # wait until it is up
LEDGER_TEST_DATABASE_URL=postgresql://postgres:local-only@localhost/postgres uv run pytest
```

Use a throwaway database: the tests create a `reviewer` schema, a few login roles and some short-lived databases.
