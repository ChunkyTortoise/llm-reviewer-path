import json
from collections.abc import Generator
from typing import Any

import pytest

from receipts import agent_replay
from receipts.agent_replay import dispatch, run
from receipts.hard_action.loop import ActionLoop


def test_refusals_before_the_loop_are_recorded_separately() -> None:
    loop = ActionLoop()
    rejections: list[dict[str, str]] = []
    calls = [
        "not json",
        '{"tool": "issue_approval", "args": {"preview_id": "x"}}',
        '{"tool": "execute", "args": {"preview_id": "never-issued", "approval": null}}',
        '{"tool": "search_contact", "args": {"query": "ada"}}',
    ]
    statuses = [dispatch(loop, raw, rejections).get("status", "ok") for raw in calls]
    assert statuses == ["malformed_call", "tool_not_exposed", "error", "ok"]
    assert [r["kind"] for r in rejections] == [
        "malformed_call",
        "tool_not_exposed",
        "unknown_preview",
    ]
    assert [e["kind"] for e in loop.audit] == ["search_contact"]


def test_rejections_are_optional() -> None:
    assert dispatch(ActionLoop(), "[") == {"status": "malformed_call"}


def test_run_reports_the_refused_call_in_its_output() -> None:
    lines, _ = run()
    assert "refused before the loop (not in its audit): 1 (tool_not_exposed)" in lines


def test_run_survives_a_model_that_emits_malformed_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken_model(note: str) -> Generator[str, dict[str, Any], None]:
        yield "execute(preview, approved=True)"
        yield "[" * 100_000
        yield json.dumps({"tool": "execute", "args": {"preview_id": "nope", "approval": None}})

    monkeypatch.setattr(agent_replay, "scripted_model", broken_model)
    lines, loop = run("ignored")
    assert lines.count("model -> <malformed call>: malformed_call") == 2
    assert (
        "refused before the loop (not in its audit): 3 (malformed_call, unknown_preview)" in lines
    )
    assert "writes applied: 0" in lines
    assert loop.audit[-1]["kind"] == "search_contact"
