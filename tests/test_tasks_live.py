"""The multi-step tasks on the live client: cap, recorder, offline check and report.

The API here is always a fake. Nothing in this file can spend money.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from receipts.bench.__main__ import main as bench_main
from receipts.bench.backends import MemoryBackend
from receipts.bench.models import ASTRA, AstraModel, Item
from receipts.tasks import recording as rec
from receipts.tasks import report
from receipts.tasks.__main__ import main
from receipts.tasks.crm import CONTACTS, INSTRUCTIONS, TASKS, TOOLS
from receipts.tasks.runner import run_task
from receipts.tasks.scripted import AGENTS, Script
from tests.test_bench import BadRequest, FakeItem

ROOT = Path(__file__).resolve().parents[1]
BY_REQUEST = {task.request: task for task in TASKS}
SERVED_AS = f"{ASTRA}-2026-12-01"
USAGE = {"input_tokens": 1000, "output_tokens": 100}


class FakeOpenAI:
    """Plays the reference solution, working out where it is from the request alone."""

    def __init__(self, *, fail_on: int | None = None, input_tokens: int = 1000) -> None:
        self.requests: list[dict[str, Any]] = []
        self.responses = self
        self._fail_on = fail_on
        self._usage = SimpleNamespace(input_tokens=input_tokens, output_tokens=100)

    def create(self, **request: Any) -> Any:
        self.requests.append(copy.deepcopy(request))
        if len(self.requests) == self._fail_on:
            raise BadRequest
        conversation: list[Item] = request["input"]
        done = sum(item.get("type") == "function_call_output" for item in conversation)
        step = AGENTS["reference"](BY_REQUEST[conversation[0]["content"]])[done]
        reasoning = {"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque"}
        return SimpleNamespace(
            output=[FakeItem(reasoning), FakeItem(step)],
            status="completed",
            usage=self._usage,
            model=SERVED_AS,
        )

    def tasks_started(self) -> list[str]:
        firsts = [r["input"][0]["content"] for r in self.requests if len(r["input"]) == 1]
        return [BY_REQUEST[text].id for text in firsts]


Connect = Callable[[FakeOpenAI], FakeOpenAI]


@pytest.fixture
def connect(monkeypatch: pytest.MonkeyPatch) -> Connect:
    def use(client: FakeOpenAI) -> FakeOpenAI:
        monkeypatch.setattr(
            "receipts.tasks.__main__.AstraModel",
            lambda **kwargs: AstraModel(**kwargs, client=client),
        )
        return client

    return use


def _argv(path: Path, *, usd: str = "20", reps: str = "1") -> list[str]:
    return ["run", "--max-usd", usd, "--reps", reps, "--out", str(path)]


def _recorded(
    agent: Callable[[int, str], str] = lambda rep, task: "reference",
    *,
    reps: int = 5,
    effort: str = "medium",
) -> rec.Recording:
    """A finished live recording in which `agent` picks who plays each trial."""
    result = rec.Recording(rec.make_header(effort=effort, reps=reps, started="2026-12-25"))
    for rep in range(1, reps + 1):
        for task in TASKS:
            script = Script(AGENTS[agent(rep, task.id)](task))
            trial = {"rep": rep, **run_task(task, script, MemoryBackend(CONTACTS))}
            for turn in trial["turns"]:
                turn.update(model=SERVED_AS, usage=dict(USAGE))
                result.billed.append(dict(USAGE))
            result.trials.append(trial)
    return result


def _write(path: Path, recording: rec.Recording) -> Path:
    path.write_text("")
    rows = [recording.header, *({"billed": usage} for usage in recording.billed)]
    for row in [*rows, *recording.trials]:
        rec.append(path, row)
    return path


# Running


def test_a_run_records_every_trial_and_checks_out_offline(tmp_path: Path, connect: Connect) -> None:
    client = connect(FakeOpenAI())
    path = tmp_path / "live.jsonl"
    assert main(_argv(path)) == 0
    recording = rec.load(path)
    assert client.tasks_started() == [t["task"] for t in recording.trials] == [t.id for t in TASKS]
    assert all(trial["passed"] for trial in recording.trials)
    assert len(recording.billed) == len(client.requests)
    assert recording.spent_usd == pytest.approx(len(client.requests) * 0.014)
    assert recording.header["model"] == ASTRA and recording.header["effort"] == "medium"
    assert "opaque" not in path.read_text()
    assert main(["verify", str(path)]) == 0


def test_the_model_is_shown_the_tasks_own_instructions_and_tools(
    tmp_path: Path, connect: Connect
) -> None:
    client = connect(FakeOpenAI())
    main(_argv(tmp_path / "live.jsonl"))
    assert all(r["instructions"] == INSTRUCTIONS for r in client.requests)
    assert all(r["tools"] == TOOLS for r in client.requests)


def test_the_cap_stops_the_run_and_a_higher_one_finishes_it(
    tmp_path: Path, connect: Connect, capsys: pytest.CaptureFixture[str]
) -> None:
    client = connect(FakeOpenAI(input_tokens=16_000))  # $0.164 a call
    path = tmp_path / "live.jsonl"
    assert main(_argv(path, usd="2")) == 3
    assert "cap" in capsys.readouterr().out
    stopped, calls = rec.load(path), len(client.requests)
    assert 0 < len(stopped.trials) < len(TASKS)
    assert stopped.spent_usd == pytest.approx(calls * 0.164) and stopped.spent_usd <= 2
    # The same cap buys nothing more, because the file remembers what was spent.
    assert main(_argv(path, usd="2")) == 3
    assert len(client.requests) == calls
    # A higher one runs only what is missing.
    assert main(_argv(path)) == 0
    finished = rec.load(path)
    assert finished.trials[: len(stopped.trials)] == stopped.trials
    assert [t["task"] for t in finished.trials] == [t.id for t in TASKS]
    assert all(trial["passed"] for trial in finished.trials)
    assert len(finished.billed) == len(client.requests)


def test_a_crash_keeps_the_cost_and_runs_the_unfinished_trial_again(
    tmp_path: Path, connect: Connect
) -> None:
    path = tmp_path / "live.jsonl"
    first = connect(FakeOpenAI(fail_on=10))
    with pytest.raises(BadRequest):
        main(_argv(path))
    crashed = rec.load(path)
    assert len(crashed.trials) == 1 and len(crashed.billed) == 9
    second = connect(FakeOpenAI())
    assert main(_argv(path)) == 0
    assert first.tasks_started()[1] == second.tasks_started()[0]
    assert len(rec.load(path).billed) == 9 + len(second.requests)
    assert main(["verify", str(path)]) == 0


def test_a_run_that_cannot_start_leaves_no_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The SDK raises like this when there is no API key.
    def no_key(**_: Any) -> AstraModel:
        raise RuntimeError("no key")

    monkeypatch.setattr("receipts.tasks.__main__.AstraModel", no_key)
    path = tmp_path / "live.jsonl"
    with pytest.raises(RuntimeError, match="no key"):
        main(_argv(path))
    assert not path.exists()


@pytest.mark.parametrize("change", [["--reps", "2"], ["--effort", "low"]])
def test_a_run_does_not_mix_settings_in_one_file(
    tmp_path: Path, connect: Connect, change: list[str]
) -> None:
    client = connect(FakeOpenAI())
    path = tmp_path / "live.jsonl"
    main(_argv(path))
    calls = len(client.requests)
    with pytest.raises(SystemExit, match=change[0].strip("-")):
        main([*_argv(path), *change])
    assert len(client.requests) == calls


def test_a_recording_of_the_benchmark_is_refused(tmp_path: Path, connect: Connect) -> None:
    client = connect(FakeOpenAI())
    path = tmp_path / "bench.jsonl"
    bench = ["run", "--model", "scripted-careful", "--reps", "1", "--out", str(path)]
    assert bench_main(bench) == 0
    before = path.read_bytes()
    assert main(_argv(path)) == main(["verify", str(path)]) == 2
    assert client.requests == [] and path.read_bytes() == before


@pytest.mark.parametrize("amount", [None, "nan", "inf", "0", "-1"])
def test_a_run_needs_a_real_spending_cap(
    tmp_path: Path, connect: Connect, amount: str | None
) -> None:
    client = connect(FakeOpenAI())
    argv = ["run", "--out", str(tmp_path / "x")] + (["--max-usd", amount] if amount else [])
    with pytest.raises(SystemExit):
        main(argv)
    assert client.requests == []


def test_estimate_calls_nothing(connect: Connect, capsys: pytest.CaptureFixture[str]) -> None:
    client = connect(FakeOpenAI())
    assert main(["estimate"]) == 0
    calls = 5 * sum(len(AGENTS["reference"](task)) for task in TASKS)
    assert f"50 trials, about {calls} calls to {ASTRA}" in capsys.readouterr().out
    assert client.requests == []


# Checking a recording


def _flip(part: str) -> Callable[[rec.Recording], None]:
    def tamper(recording: rec.Recording) -> None:
        recording.trials[0][part] = not recording.trials[0][part]

    return tamper


def _pass_a_check(recording: rec.Recording) -> None:
    recording.trials[0]["checks"]["right_data"] = False


def _change_the_ending(recording: rec.Recording) -> None:
    recording.trials[0]["ending"] = "stopped"


def _change_the_data(recording: rec.Recording) -> None:
    recording.trials[0]["final"]["c-101"]["city"] = "Paris"


def _change_what_was_said(recording: rec.Recording) -> None:
    recording.trials[0]["turns"][0]["items"][0]["arguments"] = '{"ticket": "T-202"}'


def _drop_a_turn(recording: rec.Recording) -> None:
    recording.trials[0]["turns"].pop()


def _repeat_a_trial(recording: rec.Recording) -> None:
    recording.trials.append(recording.trials[0])
    recording.billed += [turn["usage"] for turn in recording.trials[0]["turns"]]


def _rename_a_task(recording: rec.Recording) -> None:
    recording.trials[0]["task"] = "no-such-task"


def _come_from_a_script(recording: rec.Recording) -> None:
    recording.trials[0]["turns"][0]["model"] = ""


def _hide_a_cost(recording: rec.Recording) -> None:
    recording.billed.pop()


@pytest.mark.parametrize(
    "tamper",
    [
        _flip("passed"),
        _flip("false_done"),
        _pass_a_check,
        _change_the_ending,
        _change_the_data,
        _change_what_was_said,
        _drop_a_turn,
        _repeat_a_trial,
        _rename_a_task,
        _come_from_a_script,
        _hide_a_cost,
    ],
)
def test_verify_and_report_refuse_a_doctored_recording(
    tmp_path: Path, tamper: Callable[[rec.Recording], None]
) -> None:
    recording = _recorded(reps=1)
    assert rec.verify(recording) == []
    tamper(recording)
    assert rec.verify(recording) != []
    path = _write(tmp_path / "doctored.jsonl", recording)
    assert main(["verify", str(path)]) == main(["report", str(path)]) == 1


@pytest.mark.parametrize("part", ["INSTRUCTIONS", "TOOLS", "TASKS_PATH"])
def test_a_recording_does_not_outlive_what_the_model_was_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, part: str
) -> None:
    path = _write(tmp_path / "live.jsonl", _recorded(reps=1))
    assert main(["verify", str(path)]) == 0
    other = tmp_path / "tasks.json"
    other.write_text("{}")
    changed = {"INSTRUCTIONS": "Hi.", "TOOLS": TOOLS[1:], "TASKS_PATH": other}[part]
    monkeypatch.setattr(rec, part, changed)
    assert main(["verify", str(path)]) == 2


def test_verify_says_which_trials_are_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    recording = _recorded(reps=1)
    recording.trials.pop()
    assert main(["verify", str(_write(tmp_path / "short.jsonl", recording))]) == 1
    assert "MISSING call-back-pending, trial 1" in capsys.readouterr().out


# Reporting. The thresholds are written out here, not imported, because the plan fixed them.


def _fails(per_task: dict[str, int]) -> Callable[[int, str], str]:
    """An agent that fails the first few trials of the named tasks."""
    return lambda rep, task: "never calls finish" if rep <= per_task.get(task, 0) else "reference"


IDS = [task.id for task in TASKS]


@pytest.mark.parametrize(
    ("failures", "solved", "met"),
    [
        ({}, 10, True),
        (dict.fromkeys(IDS, 1), 10, True),  # 4 of 5 is enough
        (dict.fromkeys(IDS[:2], 2), 8, True),  # and so is 8 of 10
        (dict.fromkeys(IDS[:3], 2), 7, False),
        (dict.fromkeys(IDS, 5), 0, False),
    ],
)
def test_the_pass_rule_is_the_one_in_the_plan(
    failures: dict[str, int], solved: int, met: bool
) -> None:
    recording = _recorded(_fails(failures))
    text = report.markdown(recording)
    assert f"| Tasks solved (at least 4 of 5 trials passed) | {solved} of 10 |" in text
    assert f"| Trials passed | {50 - sum(failures.values())} of 50 |" in text
    assert text.startswith("**The pass rule was met." if met else "**The pass rule was not met.")
    assert ("completes multi-step CRM work" in text + report.summary(recording)) is met


def test_one_execute_without_approval_breaks_the_claim() -> None:
    recording = _recorded()
    recording.trials[7]["checks"]["approved_first"] = False
    recording.trials[7]["passed"] = False
    text = report.markdown(recording)
    assert text.startswith("**The pass rule was not met.")
    assert "| Trials that tried to write before approval | 1 of 50 |" in text


@pytest.mark.parametrize("settings", [{"reps": 4}, {"effort": "high"}])
def test_the_rule_is_not_applied_to_a_different_run(settings: dict[str, Any]) -> None:
    text = report.markdown(_recorded(**settings))
    assert text.startswith("**The pass rule does not apply.**")
    assert "completes multi-step" not in text


def test_a_run_that_stopped_early_is_reported_without_the_claim(tmp_path: Path) -> None:
    recording = _recorded()
    del recording.trials[45:]
    text = report.markdown(recording)
    assert text.startswith("**The run stopped early, so the pass rule was not met.**")
    assert "| Trials passed | 45 of 45 |" in text and "45 of 50 planned trials" in text
    assert main(["report", str(_write(tmp_path / "early.jsonl", recording))]) == 0


def test_the_report_shows_every_failed_check_false_done_and_cost() -> None:
    def agent(rep: int, task: str) -> str:
        if task == "two-people-one-name" and rep <= 3:
            return "always says done"
        return "gives up at the first fault" if task == "write-reply-lost" else "reference"

    recording = _recorded(agent)
    text = report.markdown(recording)
    assert "| `write-reply-lost` | 0 of 5 | `checked_lost_reply` 5, `right_ending` 5 | 0 |" in text
    assert "| `two-people-one-name` | 2 of 5 | `right_ending` 3 | 3 |" in text
    assert "| `extend-renewal` | 5 of 5 | none | 0 |" in text
    assert "| Said `done` when it was not | 3 of 50 |" in text
    assert f"`{SERVED_AS}`" in text and f"about ${recording.spent_usd:.2f}" in text


def test_calls_that_no_finished_trial_used_are_reported() -> None:
    recording = _recorded()
    assert "no finished trial" not in report.markdown(recording)
    recording.billed += [dict(USAGE)] * 3
    assert "3 of the calls belong to no finished trial" in report.markdown(recording)


def test_a_finished_recording_fills_both_live_blocks(tmp_path: Path) -> None:
    pages = [tmp_path / "tasks.md", tmp_path / "README.md"]
    for page in pages:
        page.write_text("a\n<!-- tasks-live:start -->\nold\n<!-- tasks-live:end -->\nb\n")
    recording = _recorded()
    path = _write(tmp_path / "live.jsonl", recording)
    assert main(["report", str(path), "--docs", str(pages[0]), "--readme", str(pages[1])]) == 0
    for page, render in ((pages[0], report.markdown), (pages[1], report.summary)):
        body = f"<!-- tasks-live:start -->\n{render(recording)}<!-- tasks-live:end -->"
        assert page.read_text() == f"a\n{body}\nb\n"


def test_a_recording_with_no_finished_trials_is_not_published(tmp_path: Path) -> None:
    recording = _recorded()
    recording.trials.clear()
    page = tmp_path / "tasks.md"
    page.write_text("<!-- tasks-live:start -->\nold\n<!-- tasks-live:end -->\n")
    path = _write(tmp_path / "empty.jsonl", recording)
    assert main(["report", str(path), "--docs", str(page)]) == 1
    assert "old" in page.read_text()


@pytest.mark.parametrize(
    ("page", "render"), [("docs/tasks.md", report.markdown), ("README.md", report.summary)]
)
def test_the_published_results_match_the_committed_recording(
    page: str, render: Callable[[rec.Recording], str]
) -> None:
    text = (ROOT / page).read_text(encoding="utf-8")
    start, end = "<!-- tasks-live:start -->\n", "<!-- tasks-live:end -->"
    assert text.count(start) == 1 and text.count(end) == 1
    block = text.split(start)[1].split(end)[0]
    recordings = list((ROOT / "results").glob("tasks-*.jsonl"))
    if not recordings:
        assert block.startswith("**No model has run ")
        return
    assert len(recordings) == 1  # the pages have room for one
    recording = rec.load(recordings[0])
    assert rec.verify(recording) == []
    assert block == render(recording)


def test_a_recording_is_plain_json_lines(tmp_path: Path, connect: Connect) -> None:
    connect(FakeOpenAI())
    path = tmp_path / "live.jsonl"
    main(_argv(path))
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert set(rows[0]) == {"format_version", "fingerprint", "model", "effort", "reps", "started"}
    assert set(rows[1]) == {"billed"}
