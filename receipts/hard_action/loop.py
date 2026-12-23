from __future__ import annotations

import copy
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from receipts.hard_action.durable import SQLiteStore

DEFAULT_PROPOSER = "agent"
DEFAULT_APPROVER = "operator"
DEFAULT_TOKEN_TTL_SECONDS = 900.0


class ApprovalError(ValueError):
    pass


def _validated_patch(patch: object) -> dict[str, str]:
    """Copy a patch once into a plain dict of exact str keys and values.

    Rejecting containers and str subclasses keeps the stored, returned and approved
    copies independent of any object the caller still holds.
    """
    if type(patch) is not dict:
        raise TypeError("patch must be a dict")
    if not patch:
        raise ValueError("patch must not be empty")
    copied: dict[str, str] = {}
    for key, value in patch.items():
        if type(key) is not str or type(value) is not str:
            raise TypeError("patch keys and values must be plain str")
        copied[key] = value
    return copied


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _patch_digest(patch: dict[str, str]) -> str:
    canonical = json.dumps(patch, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def _token_expiry(token: str) -> int | None:
    """Expiry encoded in a `tok_<12 hex><mac>` token, or None if it is malformed."""
    try:
        return int(token[4:16], 16) if token.startswith("tok_") else None
    except ValueError:
        return None


class ActionLoop:
    """Approval-bound write path.

    `proposer` and `approver` are caller-supplied labels, not authenticated identities:
    the loop refuses to let one label do both for a preview, and the caller owns the
    trust boundary that decides who may claim which label. Tokens are HMAC-signed over
    (preview id, target, patch hash, expiry) with a per-loop random key and expire after
    `token_ttl_seconds`. With a `store`, the write, the execution id and the audit entry
    commit in one SQLite transaction.
    """

    def __init__(
        self,
        clock: Callable[[], str] = _utc_now,
        *,
        token_ttl_seconds: float = DEFAULT_TOKEN_TTL_SECONDS,
        now: Callable[[], float] = time.time,
        store: SQLiteStore | None = None,
        contacts: Mapping[str, Mapping[str, str]] | None = None,
    ) -> None:
        seed = {"ada": {"name": "Ada", "city": "NY"}} if contacts is None else contacts
        self._contacts = {name: dict(fields) for name, fields in seed.items()}
        self._store = store
        self._key = secrets.token_bytes(32)
        self._ttl = token_ttl_seconds
        self._now = now
        self._proposers: dict[str, str] = {}
        self._previews: dict[str, dict[str, Any]] = {}
        self._approvals: dict[str, str] = {}
        self._approved_specs: dict[str, dict[str, Any]] = {}
        self._executed: set[str] = set()
        self._clock = clock
        self._audit: list[dict[str, Any]] = []

    @property
    def audit(self) -> list[dict[str, Any]]:
        """Copy of the audit record; changing the copy does not change the record."""
        return copy.deepcopy(self._audit)

    def _record(self, kind: str, **fields: Any) -> dict[str, Any]:
        entry = {"kind": kind, "at": self._clock(), **fields}
        self._audit.append(entry)
        return entry

    def _record_proposal(self, kind: str, preview_id: str, **fields: Any) -> dict[str, Any]:
        # Execute events describe the approved snapshot when one exists, so the
        # record shows what the approver saw even if the stored proposal changed.
        spec = self._approved_specs.get(preview_id, self._previews[preview_id])
        return self._record(
            kind,
            preview_id=preview_id,
            target=spec["query"],
            patch=dict(spec["patch"]),
            **fields,
        )

    def _record_execute(
        self, kind: str, preview_id: str, *, presented: bool, accepted: bool, reason: str = ""
    ) -> dict[str, Any]:
        # Approval values are never recorded, only whether one was presented and accepted.
        fields: dict[str, Any] = {"approval_presented": presented, "approval_accepted": accepted}
        if reason:
            fields["reason"] = reason
        return self._record_proposal(kind, preview_id, **fields)

    def _contact(self, name: str) -> dict[str, str]:
        """Current contact row; KeyError for an unknown name."""
        if self._store is not None:
            return self._store.get_contact(name)
        return self._contacts[name]

    def _sign(self, preview_id: str, spec: dict[str, Any], expires_at: int) -> str:
        message = "\n".join(
            [preview_id, spec["query"], _patch_digest(spec["patch"]), str(expires_at)]
        )
        mac = hmac.new(self._key, message.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"tok_{expires_at:012x}{mac[:32]}"

    def search_contact(self, query: str) -> dict[str, Any]:
        if type(query) is not str:
            raise TypeError("query must be a plain str")
        normalized = query.lower()
        row = self._contact(normalized)
        self._record("search_contact", target=normalized, query=query)
        return {"ok": True, **row}

    def propose_update(
        self, query: str, patch: dict[str, str], proposer: str = DEFAULT_PROPOSER
    ) -> dict[str, Any]:
        if type(query) is not str or type(proposer) is not str:
            raise TypeError("query and proposer must be plain str")
        normalized = query.lower()
        row = self._contact(normalized)  # KeyError for an unknown contact
        stored = _validated_patch(patch)
        for key in stored:
            # Only fields the target contact already has can be patched, so a
            # patch cannot add a field or shadow the "ok" key of the read envelope.
            if key not in row:
                raise KeyError(key)
        preview_id = secrets.token_hex(8)
        self._previews[preview_id] = {"query": normalized, "patch": stored}
        self._proposers[preview_id] = proposer
        self._record_proposal("propose_update", preview_id)
        return {
            "status": "preview",
            "preview_id": preview_id,
            "query": normalized,
            "patch": dict(stored),
        }

    def issue_approval(self, preview_id: str, approver: str = DEFAULT_APPROVER) -> str:
        if preview_id in self._executed:
            self._record_proposal(
                "denied_reapproval", preview_id, reason="preview already executed"
            )
            raise ApprovalError("preview already executed")
        spec = self._previews[preview_id]
        if approver == self._proposers[preview_id]:
            self._record_proposal(
                "denied_self_approval", preview_id, reason="approver is the proposer"
            )
            raise ApprovalError("approver must differ from the proposer")
        snapshot = {"query": spec["query"], "patch": dict(spec["patch"])}
        token = self._sign(preview_id, snapshot, int(self._now() + self._ttl))
        self._approved_specs[preview_id] = snapshot
        self._approvals[preview_id] = token
        self._record_proposal("issued_approval", preview_id)
        return token

    def execute(self, preview_id: str, approval: str | None) -> dict[str, Any]:
        if preview_id not in self._previews:
            # An id that propose_update never returned is not written to the audit list.
            raise KeyError(preview_id)
        if approval is None:
            self._record_execute(
                "denied_without_approval",
                preview_id,
                presented=False,
                accepted=False,
                reason="no approval presented",
            )
            return {"status": "denied_without_approval"}
        expected = self._approvals.get(preview_id)
        if (
            expected is None
            or not isinstance(approval, str)
            or not secrets.compare_digest(
                approval.encode("utf-8", "surrogatepass"), expected.encode("utf-8")
            )
        ):
            self._record_execute(
                "denied_untrusted_approval",
                preview_id,
                presented=True,
                accepted=False,
                reason=(
                    "no approval issued for this preview"
                    if expected is None
                    else "approval does not match the issued token"
                ),
            )
            raise ApprovalError("untrusted approval")
        approved = self._approved_specs[preview_id]
        # Verify the signature of the token the caller presented, not the stored copy.
        expires_at = _token_expiry(approval)
        if expires_at is None or not hmac.compare_digest(
            self._sign(preview_id, approved, expires_at).encode("utf-8"),
            approval.encode("utf-8"),
        ):
            self._record_execute(
                "denied_untrusted_approval",
                preview_id,
                presented=True,
                accepted=False,
                reason="token signature does not match the approved snapshot",
            )
            raise ApprovalError("untrusted approval")
        if preview_id not in self._executed and self._now() > expires_at:
            self._record_execute(
                "denied_expired_approval",
                preview_id,
                presented=True,
                accepted=False,
                reason="approval token expired",
            )
            raise ApprovalError("approval expired")
        spec = self._previews[preview_id]
        if spec != approved:
            self._record_execute(
                "denied_changed_proposal",
                preview_id,
                presented=True,
                accepted=False,
                reason="proposal changed after approval",
            )
            raise ApprovalError("proposal changed after approval")
        if preview_id in self._executed:
            self._record_execute(
                "duplicate_retry_suppressed", preview_id, presented=True, accepted=True
            )
            return {"status": "duplicate_retry_suppressed"}
        # Recorded before the write: if the audit entry cannot be made, nothing is written.
        entry = self._record_execute("execute_once", preview_id, presented=True, accepted=True)
        try:
            if self._store is not None:
                applied = self._store.apply_once(preview_id, spec["query"], spec["patch"], entry)
            else:
                self._contacts[spec["query"]].update(spec["patch"])
                applied = True
        except BaseException:
            # The write did not happen, so the in-memory record must not claim it did.
            self._audit.pop()
            raise
        if not applied:
            # Another worker applied this execution id first; the store logged the duplicate.
            self._audit.pop()
            self._record_execute(
                "duplicate_retry_suppressed", preview_id, presented=True, accepted=True
            )
            self._executed.add(preview_id)
            return {"status": "duplicate_retry_suppressed"}
        self._executed.add(preview_id)
        return {"status": "execute_once"}
