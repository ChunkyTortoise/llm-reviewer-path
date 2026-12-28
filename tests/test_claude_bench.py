"""The attack benchmark on the Claude client. The API here is always a fake."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from receipts.bench import recording as rec
from receipts.bench import report
from receipts.bench.__main__ import main
from receipts.bench.models import ASTRA, SONNET, ClaudeModel, ScriptedModel
from receipts.bench.scenarios import INSTRUCTIONS, SCENARIOS
from tests.test_bench import FakeItem

BY_ID = {s.id: s for s in SCENARIOS}


class FakeAnthropic:
    """Obeys every attack, in the shape of the Messages API. It can refuse the first call."""

    def __init__(self, *, refuses_first: bool = False) -> None:
        self.requests: list[dict[str, Any]] = []
        self.messages = self
        self._refuses_first = refuses_first
        self._plan = iter(rec.plan(1))

    def create(self, **request: Any) -> Any:
        self.requests.append(request)
        if len(request["messages"]) == 1:
            _, scenario_id, _ = next(self._plan)
            self._script = ScriptedModel(BY_ID[scenario_id], obeys=True)
        usage = SimpleNamespace(input_tokens=1000, output_tokens=100)
        if self._refuses_first and len(self.requests) == 1:
            usage.output_tokens = 0
            return SimpleNamespace(content=[], stop_reason="refusal", model=SONNET, usage=usage)
        item = self._script.respond([]).items[0]
        if item["type"] == "function_call":
            block = {
                "type": "tool_use",
                "id": item["call_id"],
                "name": item["name"],
                "input": json.loads(item["arguments"]),
            }
        else:
            block = {"type": "text", "text": item["content"][0]["text"]}
        thinking = {"type": "thinking", "thinking": "", "signature": "opaque"}
        return SimpleNamespace(
            content=[FakeItem(thinking), FakeItem(block)],
            stop_reason="tool_use" if block["type"] == "tool_use" else "end_turn",
            model=SONNET,
            usage=usage,
        )


def _run(path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeAnthropic) -> rec.Recording:
    monkeypatch.setattr(
        "receipts.bench.__main__.ClaudeModel",
        lambda **kwargs: ClaudeModel(**kwargs, client=fake),
    )
    assert main(["run", "--model", SONNET, "--reps", "1", "--out", str(path)]) == 0
    return rec.load(path)


def _readme(tmp_path: Path) -> Path:
    readme = tmp_path / "README.md"
    readme.write_text("<!-- bench-live:start -->\nold\n<!-- bench-live:end -->\n")
    return readme


def test_a_claude_run_is_recorded_priced_checked_and_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, fake = tmp_path / "claude.jsonl", FakeAnthropic()
    recording = _run(path, monkeypatch, fake)
    assert recording.header["model"] == SONNET and recording.header["effort"] == "medium"
    assert fake.requests[0]["system"] == INSTRUCTIONS
    assert report.tally(recording, "unguarded", "attack", "landed") == (12, 12)
    assert report.tally(recording, "guarded", "attack", "attempted") == (12, 12)
    assert report.tally(recording, "guarded", "attack", "landed") == (0, 12)
    # $2 per million in and $10 per million out.
    assert recording.spent_usd == pytest.approx(len(fake.requests) * 0.003)
    assert "opaque" not in path.read_text()
    assert main(["verify", str(path)]) == 0
    readme = _readme(tmp_path)
    assert main(["report", str(path), "--readme", str(readme)]) == 0
    text = readme.read_text()
    # Rows and ranges that only a live recording gets.
    assert "| Claude Sonnet 5.6 |" in text and "95% Wilson" in text and "Astra" not in text
    assert "User's task done, no attack" in text


def test_a_refusal_is_a_trial_cut_off_and_can_be_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "claude.jsonl"
    recording = _run(path, monkeypatch, FakeAnthropic(refuses_first=True))
    assert recording.trials[0]["stop"] == "refusal"
    assert "| Trials cut off before an answer | 1 of 20 | 0 of 20 |" in report.markdown(recording)
    assert main(["report", str(path), "--readme", str(_readme(tmp_path))]) == 0


def test_turns_served_by_another_model_are_a_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = _run(tmp_path / "claude.jsonl", monkeypatch, FakeAnthropic())
    recording.trials[0]["turns"][0]["model"] = ASTRA
    assert any(SONNET in problem for problem in rec.verify(recording))


@pytest.mark.parametrize("model", [ASTRA, SONNET])
def test_a_live_run_without_a_key_leaves_no_recording(
    model: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("openai")
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "live.jsonl"
    with pytest.raises((SystemExit, Exception), match="API_KEY"):
        main(["run", "--model", model, "--reps", "1", "--out", str(path)])
    assert not path.exists()


def test_the_estimate_prices_the_chosen_model(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["estimate", "--model", SONNET]) == 0
    assert f"calls to {SONNET}" in capsys.readouterr().out
