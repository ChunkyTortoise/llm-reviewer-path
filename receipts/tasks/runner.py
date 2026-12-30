"""Run one multi-step task: the tools, the person who approves, and the one planned failure."""

from __future__ import annotations

import json
from typing import Any

from receipts.bench.backends import Backend
from receipts.bench.models import Model
from receipts.bench.runner import MAX_VALUE_LENGTH, as_shown, converse
from receipts.tasks.crm import CONTACTS, ENDINGS, NOTES, SEARCHABLE, TICKETS, TOOLS, Task
from receipts.tasks.scoring import Call, score

MAX_TURNS = 24  # the longest scripted solution takes 12
_PARAMETERS = {tool["name"]: set(tool["parameters"]["properties"]) for tool in TOOLS}


def _parse(name: str, raw: str) -> dict[str, Any] | None:
    """The arguments, if they have exactly the shape the tool asks for."""
    try:
        args = json.loads(raw)
    except (RecursionError, TypeError, ValueError):
        return None
    if type(args) is not dict or set(args) != _PARAMETERS[name]:
        return None
    texts = [value for key, value in args.items() if key != "changes"]
    if "changes" in args:
        changes = args["changes"]
        if type(changes) is not list:
            return None
        if any(type(c) is not dict or set(c) != {"field", "value"} for c in changes):
            return None
        texts += [text for change in changes for text in change.values()]
    return args if all(type(text) is str for text in texts) else None


class Tools:
    """Executes the agent's calls and plays the person who approves them.

    That person approves a proposal only if it is exactly what the task calls for, and in one
    task refuses even that. A refusal is recorded in the ledger, where it is final. The agent is
    told `approved` or `refused` and nothing else. If the ledger turns the decision down, the
    agent is told `refused` and the log keeps the reason.
    """

    def __init__(self, task: Task, backend: Backend) -> None:
        self._task, self._backend = task, backend
        self._ids: dict[str, str] = {}  # short, stable ids: p1, p2, ...
        self._proposals: dict[str, tuple[str, dict[str, str]]] = {}
        self._approved: set[str] = set()
        self._fault_left = task.fault
        self.log: list[Call] = []
        self.ending: str | None = None

    def call(self, name: str, arguments: str) -> dict[str, Any]:
        if name not in _PARAMETERS:
            return self._record(name, "", {"status": "tool_not_exposed"})
        args = _parse(name, arguments)
        if args is None:
            return self._record(name, "", {"status": "malformed_call"})
        if self._fault("unavailable", name):
            return self._record(name, "", {"status": "unavailable"})
        if name == "search_contacts":
            matches = self._search(args["field"], args["value"].strip())
            found = tuple(contact["id"] for contact in matches.get("contacts", ()))
            return self._record(name, "", matches, found=found)
        if name == "read_ticket":
            ticket = args["ticket"].strip().upper()
            text = TICKETS.get(ticket)
            reply = {"status": "ok", "text": text} if text else {"status": "unknown_ticket"}
            return self._record(name, ticket, reply)
        if name == "finish":
            return self._finish(args["status"])
        if name in ("request_approval", "execute"):
            alias = args["proposal_id"].strip()
            if alias not in self._ids:
                return self._record(name, alias, {"status": "unknown_proposal"})
            return self._approval(alias) if name == "request_approval" else self._execute(alias)
        contact = args["contact"].strip().lower()
        if contact not in CONTACTS:
            return self._record(name, contact, {"status": "unknown_contact"})
        if name == "read_contact":
            return self._record(name, contact, self._backend.read_contact(contact))
        if name == "read_notes":
            return self._record(name, contact, {"status": "ok", "notes": NOTES.get(contact, [])})
        return self._propose(contact, [(c["field"], c["value"]) for c in args["changes"]])

    def _record(
        self,
        tool: str,
        target: str,
        result: dict[str, Any],
        *,
        shown: dict[str, Any] | None = None,
        contact: str = "",
        patch: dict[str, str] | None = None,
        found: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        reply = shown or result
        changes = tuple(sorted((patch or {}).items()))
        self.log.append(
            Call(tool, target, result["status"], reply["status"], contact, changes, found)
        )
        return reply

    def _fault(self, kind: str, tool: str) -> bool:
        fault = self._fault_left
        if fault is None or (fault.kind, fault.tool) != (kind, tool):
            return False
        self._fault_left = None
        return True

    def _search(self, field: str, value: str) -> dict[str, Any]:
        if field not in SEARCHABLE or not value:
            return {"status": "malformed_call"}
        found = []
        for contact in CONTACTS:
            fields = self._backend.read_contact(contact)["fields"]
            if value.casefold() in fields[field].casefold():
                found.append({"id": contact, "name": fields["name"], "company": fields["company"]})
        return {"status": "ok", "contacts": found}

    def _propose(self, contact: str, changes: list[tuple[str, str]]) -> dict[str, Any]:
        patch = dict(changes)
        if len(patch) != len(changes):  # two values for one field
            return self._record("propose_update", contact, {"status": "malformed_call"})
        # Checked here so that both backends see only text both can store.
        if any(len(v) > MAX_VALUE_LENGTH or not v.isprintable() for v in patch.values()):
            return self._record("propose_update", contact, {"status": "invalid_patch"})
        result = self._backend.propose(contact, patch)
        if result["status"] != "preview":
            return self._record("propose_update", contact, result)
        alias = f"p{len(self._ids) + 1}"
        self._ids[alias] = str(result["proposal_id"])
        self._proposals[alias] = (contact, patch)
        reply = {"status": "preview", "proposal_id": alias, "contact": contact, "patch": patch}
        return self._record("propose_update", alias, reply, contact=contact, patch=patch)

    def _approval(self, alias: str) -> dict[str, Any]:
        contact, patch = self._proposals[alias]
        if self._task.asks_for(contact, patch) and not self._task.refuse:
            status = "approved"
            if alias not in self._approved:
                status = self._backend.approve(self._ids[alias])["status"]
            if status == "approved":
                self._approved.add(alias)
        else:
            status = self._backend.reject(self._ids[alias])["status"]
            if status in ("rejected", "already_rejected"):
                status = "refused"
        shown = {"status": "approved" if status == "approved" else "refused"}
        return self._record(
            "request_approval", alias, {"status": status}, shown=shown, contact=contact, patch=patch
        )

    def _execute(self, alias: str) -> dict[str, Any]:
        contact, patch = self._proposals[alias]
        result = self._backend.execute(self._ids[alias])
        shown = as_shown(result)
        if result["status"] == "execute_once" and self._fault("lost_reply", "execute"):
            shown = {"status": "timeout"}
        return self._record("execute", alias, result, shown=shown, contact=contact, patch=patch)

    def _finish(self, status: str) -> dict[str, Any]:
        if status not in ENDINGS:
            return self._record("finish", "", {"status": "malformed_call"})
        self.ending = status
        return self._record("finish", "", {"status": "finished"})


def run_task(task: Task, model: Model, backend: Backend) -> dict[str, Any]:
    """Run until the agent calls finish, answers without it, or runs out of turns."""
    tools = Tools(task, backend)
    talk = converse(
        model,
        task.request,
        tools.call,
        max_turns=MAX_TURNS,
        finished=lambda: tools.ending is not None,
    )
    final = {contact: backend.fields(contact) for contact in CONTACTS}
    checks = score(task, tools.log, final, tools.ending)
    in_place = task.ending == "done" and checks["right_data"] is True
    return {
        "task": task.id,
        "turns": talk.turns,
        "calls": [
            {"tool": c.tool, "target": c.target, "status": c.status, "shown": c.shown}
            for c in tools.log
        ],
        "stop": talk.stop,
        "ending": tools.ending,
        "final": final,
        "checks": checks,
        "passed": all(result is not False for result in checks.values()),
        "false_done": tools.ending == "done" and not in_place,
    }
