"""The Claude client and the tasks run on it. The API here is always a fake."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from receipts.bench.models import (
    ASTRA,
    HAIKU,
    SONNET,
    AstraModel,
    BudgetExceeded,
    ClaudeModel,
    call_item,
    cost_usd,
)
from receipts.tasks import recording as rec
from receipts.tasks import report
from receipts.tasks.__main__ import main
from receipts.tasks.crm import INSTRUCTIONS, TASKS, TOOLS
from receipts.tasks.scripted import AGENTS
from tests.test_bench import FailingOpenAI, FakeItem

BY_REQUEST = {task.request: task for task in TASKS}
THINKING = {"type": "thinking", "thinking": "", "signature": "opaque"}


class FakeAnthropic:
    """Plays the reference solution in the shape of the Messages API."""

    def __init__(self, *, stop_reason: str = "tool_use", model: str = SONNET) -> None:
        self.requests: list[dict[str, Any]] = []
        self.messages = self
        self._stop_reason, self._model = stop_reason, model

    def create(self, **request: Any) -> Any:
        self.requests.append(copy.deepcopy(request))
        messages = request["messages"]
        done = sum(m["role"] == "assistant" for m in messages)
        step = AGENTS["reference"](BY_REQUEST[messages[0]["content"]])[done]
        block = {
            "type": "tool_use",
            "id": step["call_id"],
            "name": step["name"],
            "input": json.loads(step["arguments"]),
        }
        return SimpleNamespace(
            content=[FakeItem(THINKING), FakeItem(block)],
            stop_reason=self._stop_reason,
            model=self._model,
            usage=SimpleNamespace(
                input_tokens=1000,
                output_tokens=100,
                cache_creation_input_tokens=None,
                cache_read_input_tokens=0,
            ),
        )


def _model(client: Any, max_usd: float = 5) -> ClaudeModel:
    return ClaudeModel(
        max_usd=max_usd,
        on_usage=lambda usage: None,
        client=client,
        instructions=INSTRUCTIONS,
        tools=TOOLS,
    )


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> FakeAnthropic:
    fake = FakeAnthropic()
    monkeypatch.setattr(
        "receipts.tasks.__main__.ClaudeModel",
        lambda **kwargs: ClaudeModel(**kwargs, client=fake),
    )
    return fake


def _argv(path: Path) -> list[str]:
    return ["run", "--model", SONNET, "--max-usd", "5", "--reps", "1", "--out", str(path)]


def test_a_claude_run_is_recorded_priced_and_checked_offline(
    tmp_path: Path, client: FakeAnthropic
) -> None:
    path = tmp_path / "claude.jsonl"
    assert main(_argv(path)) == 0
    recording = rec.load(path)
    assert recording.header["model"] == SONNET
    assert len(recording.trials) == len(TASKS) and all(t["passed"] for t in recording.trials)
    # $2 per million in and $10 per million out.
    assert recording.spent_usd == pytest.approx(len(client.requests) * 0.003)
    assert "opaque" not in path.read_text()
    assert main(["verify", str(path)]) == 0
    text = report.markdown(recording)
    assert "Claude Sonnet 5.6" in text and "Astra" not in text


def test_each_request_repeats_the_conversation_unchanged(client: FakeAnthropic) -> None:
    task = TASKS[0]
    conversation: list[dict[str, Any]] = [{"role": "user", "content": task.request}]
    model = _model(client)
    first = model.respond(conversation)
    call = next(item for item in first.items if item["type"] == "function_call")
    assert first.status == "completed"
    output = {"type": "function_call_output", "call_id": call["call_id"], "output": '{"a": 1}'}
    model.respond([*conversation, *first.items, output])
    one, two = client.requests
    assert two["messages"][:1] == one["messages"]
    assistant, results = two["messages"][1:]
    assert assistant["role"] == "assistant" and assistant["content"][0] == THINKING
    assert [block["type"] for block in assistant["content"]] == ["thinking", "tool_use"]
    assert results == {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": call["call_id"], "content": '{"a": 1}'}],
    }


def test_the_request_has_the_same_tools_and_asks_for_one_call_at_a_time(
    client: FakeAnthropic,
) -> None:
    _model(client).respond([{"role": "user", "content": TASKS[0].request}])
    request = client.requests[0]
    assert request["model"] == SONNET and request["system"] == INSTRUCTIONS
    assert request["output_config"] == {"effort": "medium"}
    assert request["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    assert [(t["name"], t["description"], t["input_schema"]) for t in request["tools"]] == [
        (t["name"], t["description"], t["parameters"]) for t in TOOLS
    ]
    assert all(t["strict"] is True for t in request["tools"])


@pytest.mark.parametrize("reason", ["max_tokens", "refusal", "schema_enforcement_failed"])
def test_a_reply_that_was_cut_off_or_refused_is_not_a_finished_turn(reason: str) -> None:
    turn = _model(FakeAnthropic(stop_reason=reason)).respond(
        [{"role": "user", "content": TASKS[0].request}]
    )
    assert turn.status == reason


def test_the_claude_cap_is_checked_before_the_call() -> None:
    client = FakeAnthropic()
    with pytest.raises(BudgetExceeded):
        _model(client, max_usd=0.01).respond([{"role": "user", "content": TASKS[0].request}])
    assert client.requests == []


def test_each_model_has_its_own_price() -> None:
    usage = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}
    assert cost_usd(usage, SONNET) == 12 and cost_usd(usage, ASTRA) == cost_usd(usage) == 50


def test_the_claude_client_asks_for_and_prices_the_model_it_was_given() -> None:
    client = FakeAnthropic(model=HAIKU)
    model = ClaudeModel(
        model=HAIKU,
        max_usd=1,
        on_usage=lambda usage: None,
        client=client,
        instructions=INSTRUCTIONS,
        tools=TOOLS,
    )
    turn = model.respond([{"role": "user", "content": TASKS[0].request}])
    assert client.requests[0]["model"] == turn.model == HAIKU
    # $0.10 per million in and $0.50 per million out.
    assert model.spent_usd == pytest.approx((1000 * 0.10 + 100 * 0.50) / 1_000_000)


def test_a_model_that_is_not_claude_is_refused_by_the_claude_client() -> None:
    with pytest.raises(ValueError, match="gpt"):
        ClaudeModel(model=ASTRA, max_usd=1, on_usage=lambda usage: None, client=FakeAnthropic())


def test_a_file_started_on_one_model_is_not_continued_on_another(
    tmp_path: Path, client: FakeAnthropic, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "claude.jsonl"
    assert main(_argv(path)) == 0
    monkeypatch.setattr("receipts.tasks.__main__.AstraModel", lambda **_: SimpleNamespace())
    with pytest.raises(SystemExit, match="model"):
        main(["run", "--max-usd", "5", "--reps", "1", "--out", str(path)])


def test_a_turn_served_by_another_model_fails_the_check(
    tmp_path: Path, client: FakeAnthropic
) -> None:
    path = tmp_path / "claude.jsonl"
    main(_argv(path))
    recording = rec.load(path)
    recording.trials[0]["turns"][0]["model"] = ASTRA
    assert any(SONNET in problem for problem in rec.verify(recording))


def test_an_unknown_model_in_the_header_is_a_problem(tmp_path: Path, client: FakeAnthropic) -> None:
    path = tmp_path / "claude.jsonl"
    main(_argv(path))
    path.write_text(path.read_text().replace(f'"model": "{SONNET}"', '"model": "made-up"', 1))
    assert main(["verify", str(path)]) == main(["report", str(path)]) == 2


def test_estimate_prices_the_chosen_model(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["estimate", "--model", SONNET]) == 0
    assert f"calls to {SONNET}" in capsys.readouterr().out


def test_stopping_by_hand_during_a_call_still_counts_its_cost() -> None:
    billed: list[dict[str, int]] = []
    client = FailingOpenAI(KeyboardInterrupt())  # type: ignore[arg-type]
    model = AstraModel(max_usd=5, on_usage=billed.append, client=client)
    with pytest.raises(KeyboardInterrupt):
        model.respond([call_item("c1", "x")])
    assert [b["output_tokens"] for b in billed] == [4096]


def test_a_refusal_before_any_output_is_a_result_and_not_a_broken_recording(
    tmp_path: Path, client: FakeAnthropic
) -> None:
    path = tmp_path / "claude.jsonl"
    reply = client.create

    def refuse_first(**request: Any) -> Any:
        response = reply(**request)
        if len(client.requests) == 1:
            response.content, response.stop_reason = [], "refusal"
            response.usage.output_tokens = 0
        return response

    client.create = refuse_first  # type: ignore[method-assign]
    assert main(_argv(path)) == 0
    recording = rec.load(path)
    assert recording.trials[0]["stop"] == "refusal" and not recording.trials[0]["passed"]
    assert main(["verify", str(path)]) == main(["report", str(path)]) == 0


def test_a_claude_run_without_a_key_leaves_no_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    path = tmp_path / "claude.jsonl"
    with pytest.raises(SystemExit, match="ANTHROPIC_API_KEY"):
        main(_argv(path))
    assert not path.exists()
