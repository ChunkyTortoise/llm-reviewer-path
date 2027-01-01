# Threats and the tests for them

Each row in the first table names a threat to an approval or to the history, and a test that tries it. The database tests run on real Postgres; `test_a_change_cannot_draw_a_row_that_looks_like_our_own` checks the terminal alone. The second table lists what is not stopped or has no test. Where a row there names a test, that test shows the limit, not a fix for it. [How the ledger works](ledger.md) explains the design.

## Tested

| Threat | What happens | Tests |
|---|---|---|
| The agent runs its own SQL to skip approval | Postgres denies the statement | [boundary](../tests/test_ledger_boundary.py): `test_a_compromised_agent_running_its_own_sql_is_refused` |
| The agent uses the approver's other decisions, or reads them | Postgres denies the statement | [decisions](../tests/test_ledger_decisions.py): `test_agent_denied_every_decision` |
| One login proposes and approves | `denied_self_approval` | [boundary](../tests/test_ledger_boundary.py): `test_a_login_holding_both_roles_cannot_approve_its_own_proposal` |
| The approver is shown one change and approves another | `denied_digest_mismatch` | [boundary](../tests/test_ledger_boundary.py): `test_approval_must_name_the_reviewed_content` |
| The stored proposal is edited after the approval | `denied_changed_proposal` | [boundary](../tests/test_ledger_boundary.py): `test_proposal_edited_by_the_owner_after_approval_is_refused` |
| The stored request is edited after the approval | `denied_changed_proposal` | [requests](../tests/test_ledger_requests.py): `test_an_approval_covers_the_request_that_was_shown` |
| The contact changes between the preview and the write | `denied_stale_proposal` | [boundary](../tests/test_ledger_boundary.py): `test_contact_changed_after_the_preview_makes_the_approval_stale`, `test_contact_edited_outside_the_ledger_also_makes_the_approval_stale` |
| One approval is used several times at once | 1 write, 7 suppressed duplicates | [failures](../tests/test_ledger_failures.py): `test_eight_processes_racing_one_approval_write_once` |
| The agent calls `execute` on an unused, unwithdrawn approval that has expired | `denied_expired_approval` | [boundary](../tests/test_ledger_boundary.py): `test_expired_approval_is_refused`, [decisions](../tests/test_ledger_decisions.py): `test_expiry_wait_on_a_locked_contact_does_not_extend_the_approval` |
| The agent forges the user's request | Postgres denies the statement | [requests](../tests/test_ledger_requests.py): `test_only_the_intake_login_can_record_and_nobody_can_edit` |
| Text in a request or a change hides or fakes a line in the approver's terminal | It is escaped, and its rows carry a mark that the tool's own lines do not | [requests](../tests/test_ledger_requests.py): `test_a_hostile_request_cannot_draw_on_the_terminal`, `test_a_change_cannot_draw_a_row_that_looks_like_our_own`, [decisions](../tests/test_ledger_decisions.py): `test_escape_sequences_reach_the_terminal_escaped` |
| A value is too long for the approver to see all of it | The terminal does not offer approval | [requests](../tests/test_ledger_requests.py): `test_a_value_too_long_to_show_cannot_be_approved` |
| The agent holds a lock so that the approver cannot say no | The approver gets `busy` after about 3 seconds, with nothing decided. A repeated lock [still delays the decision](ledger.md#what-it-does-not-protect-against) | [decisions](../tests/test_ledger_decisions.py): `test_an_agent_holding_the_lock_cannot_hang_the_approver` |
| Someone deletes a row of the history | A trigger refuses, for the owner too | [boundary](../tests/test_ledger_boundary.py): `test_history_tables_refuse_edits_even_from_the_owner`, [requests](../tests/test_ledger_requests.py): `test_requests_refuse_edits_even_from_the_owner`, [decisions](../tests/test_ledger_decisions.py): `test_new_history_refuses_edits_even_from_the_owner` |
| An owner turns a trigger off and rewrites audit rows that [a saved checkpoint](ledger.md#notice-a-rewritten-audit-log) covers | Not stopped, but checking that checkpoint reports the change, with [some exceptions](ledger.md#what-it-does-not-protect-against), such as an owner who shows the check the old rows | [checkpoint](../tests/test_ledger_checkpoint.py): `test_a_rewritten_log_no_longer_matches` |

## Not stopped, or not tested

| Threat | Where it stands |
|---|---|
| A careless or tired approver | Not stopped. The ledger obeys a wrong yes. No test measures how often people approve a bad change |
| The agent cites a real request that does not match the change, or cites none | Not stopped. The approver sees the request, or `!! no request cited`, and nothing compares it with the change |
| The user's request already holds hostile text | Not stopped. It is shown safely, but the approver has to judge it |
| The agent floods the queue | Not stopped. The list ends at 200 and there is no rate limit |
| The agent hides its reads and refused calls by rolling them back | Not stopped: neither leaves an audit row. A write cannot be hidden this way, because the rollback undoes it too. A test covers both, [boundary](../tests/test_ledger_boundary.py): `test_a_rollback_hides_reads_and_refusals_but_not_a_write` |
| An owner or superuser writes to a contact directly, or rewrites history that no saved checkpoint covers | Not stopped. A checkpoint covers the audit log only, not the other tables. An edit to a contact, proposal or request can still make an approval of it invalid, as in the table above |
| The approver's login is stolen, or used by the agent's own service | Not stopped. The ledger cannot tell who is typing |
| The intake login is stolen, or used by the agent's own service | Not stopped. Whoever holds it can record a request that no user made |
| The agent calls `execute` in time, then holds the transaction open and commits after the approval expired | Not stopped. Only the approved content can land, but a withdrawal is blocked meanwhile. A test covers this, [decisions](../tests/test_ledger_decisions.py): `test_a_write_held_open_past_its_expiry_still_lands` |
| A login gets other rights later, or where `create_login` does not look | Not stopped. The check runs once, [has blind spots](ledger.md#what-it-does-not-protect-against), and never sees a login made with plain SQL |
| The agent reads contacts it does not need | Not stopped. `read_contact` returns any contact by name |
| Any of this on hosted Neon | [Not tested yet](ledger.md#using-neon) |
