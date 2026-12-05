# Decisions and repair history

Moved out of the README. The detailed fixes below were separate commits during a branch review on 2026-11-17 and were squashed into `0c34914` (PR #13) when it merged, so the original SHAs are not in `main`'s history. Every fix has a regression test in [`tests/test_hard_action.py`](../tests/test_hard_action.py) or [`tests/test_agent_replay.py`](../tests/test_agent_replay.py).

## Decisions

- **Assert the mutation instead of shipping a red build.** `gate()` is tested to reject `MUTATION`, so a regression in the gate fails CI ([`test_eval_gate.py`](../tests/test_eval_gate.py)).
- **Fail closed on coverage.** A candidate that skips a fixture raises `CoverageError` and an unknown ID raises `KeyError` before scoring ([`test_missing_fixture_fails_closed.py`](../tests/test_missing_fixture_fails_closed.py)).
- **Model text is never an approval.** Approval is a token minted by `issue_approval` and compared in constant time.
- **Bind the token to a snapshot.** Approving a preview approves that query and patch only; a later change is rejected before the write.
- **Reject odd patch types instead of deep-copying them.** `copy.deepcopy` would close the nested-value hole, but a `str` subclass with a false `__repr__` or a `Mapping` that answers differently per read would still show the approver one value and store another. Accepting only a plain `dict` of plain `str` closes all of these with one type check.
- **Keep detector misses as strict `xfail`, not deleted cases.** A detector fix turns the build red until the case is un-marked, so the table cannot silently go stale.

## Failures found

An adversarial pass on 2026-11-17 (probes using only the four public methods, no private state) found three gaps in the approval loop, fixed in `0c34914`:

1. **Shallow copies let an approved write change.** `dict(patch)` copied only the top level, so a nested list or dict was the same object in the caller's patch, the preview, the stored proposal and the approved snapshot, and the changed-proposal check compared that object with itself. Four patch shapes bypassed approval this way: nested list, nested dict, `str` subclass and stateful `Mapping`. A fifth shape, a non-`str` key, is rejected by the same validation, giving the 5 shapes in the README table.
2. **Rejected approvals left no audit entry.** A forged or wrong token raised `ApprovalError` without appending anything.
3. **Non-ASCII approval text raised `TypeError`.** `secrets.compare_digest` refuses non-ASCII `str`, so `"tok_\u00e9"` raised the wrong exception.

Later passes the same evening closed seven more gaps, each with a test, also in `0c34914`:

- A patch could add a new field such as `is_admin` or overwrite the `ok` key of the read result.
- `execute` with a made-up preview id and no token wrote that id into the audit list as a denial.
- `loop.audit` was a public list that any caller could clear or edit.
- Audit entries held only an event name and a preview id, with no target, patch, reason or time.
- A tool call with a non-string `query` raised `AttributeError` out of the replay dispatcher.
- A tool call of 100,000 nested brackets raised `RecursionError` out of the dispatcher.
- The approved write happened before its `execute_once` audit entry, so a clock failure left a write with no entry. The entry is now recorded first.

The same passes added `test_gate_fails_when_the_classifier_stops_detecting_injection`, which disables the injection check and asserts the gate closes on the correct label set (score 0.80).
