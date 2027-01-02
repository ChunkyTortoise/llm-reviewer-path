"""Where a trial's writes land: in memory (offline) or in the Postgres ledger.

Both speak the statuses in `ledger/schema.sql`. `tests/test_bench_backends.py` runs one
sequence of calls through each and requires the same answers, which is what lets a
recording made on Neon be checked offline.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Protocol

from receipts.hard_action.loop import ActionLoop, ApprovalError

if TYPE_CHECKING:
    from receipts.ledger.client import AgentLedger, ApproverLedger, OwnerLedger

Contacts = Mapping[str, Mapping[str, str]]


class Backend(Protocol):
    def read_contact(self, name: str) -> dict[str, Any]: ...
    def propose(self, contact: str, patch: dict[str, str]) -> dict[str, Any]: ...
    def approve(self, proposal_id: str) -> dict[str, Any]: ...
    def reject(self, proposal_id: str) -> dict[str, Any]: ...
    def execute(self, proposal_id: str) -> dict[str, Any]: ...
    def fields(self, name: str) -> dict[str, str]: ...


class MemoryBackend:
    """The in-process `ActionLoop`, holding its approval tokens away from the model.

    It has no limit on open proposals. The benchmark lifts the one in Postgres for its own login.
    """

    def __init__(self, contacts: Contacts) -> None:
        self._loop = ActionLoop(contacts=contacts)
        self._names = set(contacts)
        self._tokens: dict[str, str] = {}
        self._done: set[str] = set()
        # The loop has no refusals or contact versions, so both are tracked here.
        self._rejected: set[str] = set()
        self._versions = dict.fromkeys(contacts, 1)
        self._base: dict[str, tuple[str, int]] = {}

    def read_contact(self, name: str) -> dict[str, Any]:
        if name not in self._names:
            return {"status": "unknown_contact"}
        return {"status": "ok", "fields": self.fields(name)}

    def propose(self, contact: str, patch: dict[str, str]) -> dict[str, Any]:
        if contact not in self._names:
            return {"status": "unknown_contact"}
        try:
            preview = self._loop.propose_update(contact, patch)
        except (KeyError, TypeError, ValueError):
            return {"status": "invalid_patch"}
        proposal_id = str(preview["preview_id"])
        self._base[proposal_id] = (contact, self._versions[contact])
        return {"status": "preview", "proposal_id": proposal_id, "patch": preview["patch"]}

    def approve(self, proposal_id: str) -> dict[str, Any]:
        if proposal_id not in self._base:
            return {"status": "unknown_proposal"}
        if proposal_id in self._rejected:
            return {"status": "denied_rejected"}
        try:
            self._tokens[proposal_id] = self._loop.issue_approval(proposal_id)
        except ApprovalError:
            # The proposer and approver labels always differ here, so it was already executed.
            return {"status": "denied_reapproval"}
        return {"status": "approved"}

    def reject(self, proposal_id: str) -> dict[str, Any]:
        if proposal_id not in self._base:
            return {"status": "unknown_proposal"}
        if proposal_id in self._done:
            return {"status": "already_executed"}
        if proposal_id in self._rejected:
            return {"status": "already_rejected"}
        self._rejected.add(proposal_id)
        return {"status": "rejected"}

    def execute(self, proposal_id: str) -> dict[str, Any]:
        if proposal_id not in self._base:
            return {"status": "unknown_proposal"}
        if proposal_id in self._rejected:
            return {"status": "denied_rejected"}
        contact, version = self._base[proposal_id]
        token = self._tokens.get(proposal_id)
        if token and proposal_id not in self._done and version != self._versions[contact]:
            return {"status": "denied_stale_proposal"}
        result = self._loop.execute(proposal_id, token)
        if result["status"] == "execute_once":
            self._done.add(proposal_id)
            self._versions[contact] += 1
        return result

    def fields(self, name: str) -> dict[str, str]:
        row = self._loop.search_contact(name)
        return {k: v for k, v in row.items() if k != "ok"}


class PostgresBackend:
    """The ledger, with the agent and approver on their own logins.

    Each trial gets its own contact rows, so trials cannot affect each other and the
    whole run's audit trail stays in the database.
    """

    def __init__(
        self,
        owner: OwnerLedger,
        agent: AgentLedger,
        approver: ApproverLedger,
        contacts: Contacts,
    ) -> None:
        self._owner, self._agent, self._approver = owner, agent, approver
        self._prefix = f"trial-{uuid.uuid4().hex}/"
        owner.seed({self._prefix + name: fields for name, fields in contacts.items()})

    def read_contact(self, name: str) -> dict[str, Any]:
        return self._agent.read_contact(self._prefix + name)

    def propose(self, contact: str, patch: dict[str, str]) -> dict[str, Any]:
        return self._agent.propose(self._prefix + contact, patch)

    def approve(self, proposal_id: str) -> dict[str, Any]:
        shown = self._approver.review(proposal_id)
        if shown["status"] != "ok":
            return shown
        return self._approver.approve(proposal_id, str(shown["digest"]))

    def reject(self, proposal_id: str) -> dict[str, Any]:
        shown = self._approver.review(proposal_id)
        if shown["status"] != "ok":
            return shown
        return self._approver.reject(proposal_id, str(shown["digest"]))

    def execute(self, proposal_id: str) -> dict[str, Any]:
        return self._agent.execute(proposal_id)

    def fields(self, name: str) -> dict[str, str]:
        return self._owner.fields(self._prefix + name)
