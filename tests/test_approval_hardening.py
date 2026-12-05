import json

import pytest

from receipts.agent_replay import dispatch
from receipts.hard_action.loop import ActionLoop, ApprovalError


class FakeTime:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def _proposed(loop: ActionLoop, proposer: str = "agent") -> str:
    return str(loop.propose_update("ada", {"city": "LA"}, proposer=proposer)["preview_id"])


def test_proposer_cannot_approve_its_own_preview_and_the_attempt_is_audited() -> None:
    loop = ActionLoop()
    pid = _proposed(loop, proposer="agent-7")
    with pytest.raises(ApprovalError, match="differ from the proposer"):
        loop.issue_approval(pid, approver="agent-7")
    assert loop.audit[-1]["kind"] == "denied_self_approval"
    assert loop.audit[-1]["reason"] == "approver is the proposer"
    with pytest.raises(ApprovalError):
        loop.execute(pid, "tok_000000000000" + "0" * 32)
    token = loop.issue_approval(pid, approver="operator-1")
    assert loop.execute(pid, token) == {"status": "execute_once"}


def test_default_labels_differ_so_the_documented_flow_still_works() -> None:
    loop = ActionLoop()
    pid = _proposed(loop)
    assert loop.execute(pid, loop.issue_approval(pid)) == {"status": "execute_once"}


def test_reapproving_an_executed_preview_is_audited() -> None:
    loop = ActionLoop()
    pid = _proposed(loop)
    loop.execute(pid, loop.issue_approval(pid))
    with pytest.raises(ApprovalError):
        loop.issue_approval(pid)
    last = loop.audit[-1]
    assert (last["kind"], last["reason"]) == ("denied_reapproval", "preview already executed")


@pytest.mark.parametrize("patch", [{}])
def test_empty_patch_is_rejected_before_a_preview_exists(patch: dict[str, str]) -> None:
    loop = ActionLoop()
    with pytest.raises(ValueError, match="must not be empty"):
        loop.propose_update("ada", patch)
    assert loop.audit == []
    call = json.dumps({"tool": "propose_update", "args": {"query": "ada", "patch": {}}})
    assert dispatch(loop, call)["status"] == "error"


def test_token_expires_and_the_denial_is_audited_with_no_write() -> None:
    clock = FakeTime()
    loop = ActionLoop(token_ttl_seconds=60, now=clock)
    pid = _proposed(loop)
    token = loop.issue_approval(pid)
    clock.now += 61
    with pytest.raises(ApprovalError, match="expired"):
        loop.execute(pid, token)
    assert loop.audit[-1]["kind"] == "denied_expired_approval"
    assert loop.search_contact("ada")["city"] == "NY"


def test_token_inside_its_lifetime_executes_and_a_late_retry_is_still_a_duplicate() -> None:
    clock = FakeTime()
    loop = ActionLoop(token_ttl_seconds=60, now=clock)
    pid = _proposed(loop)
    token = loop.issue_approval(pid)
    clock.now += 59
    assert loop.execute(pid, token) == {"status": "execute_once"}
    clock.now += 3600
    assert loop.execute(pid, token) == {"status": "duplicate_retry_suppressed"}


def test_token_is_signed_over_the_approved_snapshot() -> None:
    loop = ActionLoop()
    pid = _proposed(loop)
    token = loop.issue_approval(pid)
    assert token.startswith("tok_") and len(token) == 4 + 12 + 32
    # A token minted for one patch does not verify against another snapshot.
    loop._approved_specs[pid] = {"query": "ada", "patch": {"city": "Elsewhere"}}
    loop._previews[pid] = {"query": "ada", "patch": {"city": "Elsewhere"}}
    with pytest.raises(ApprovalError, match="untrusted"):
        loop.execute(pid, token)
    assert loop.audit[-1]["reason"] == "token signature does not match the approved snapshot"
    assert loop.search_contact("ada")["city"] == "NY"


def test_two_loops_do_not_accept_each_others_tokens() -> None:
    a, b = ActionLoop(), ActionLoop()
    pid = _proposed(a)
    token = a.issue_approval(pid)
    b._previews[pid] = dict(a._previews[pid])
    with pytest.raises(ApprovalError):
        b.execute(pid, token)


def test_model_cannot_choose_its_own_proposer_label() -> None:
    loop = ActionLoop()
    call = {
        "tool": "propose_update",
        "args": {"query": "ada", "patch": {"city": "LA"}, "proposer": "operator"},
    }
    assert dispatch(loop, json.dumps(call))["status"] == "error"
    assert loop.audit == []
