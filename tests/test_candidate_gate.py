import json
import subprocess
import sys
from pathlib import Path

import pytest

from receipts.eval_gate.candidate import (
    CandidateFormatError,
    load_gold,
    parse_candidate,
    run_mock,
    score_candidate,
)
from receipts.eval_gate.gate import CoverageError
from receipts.retrieval_failure_modes import retriever

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "candidates"


def _cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "receipts.eval_gate", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )


def test_gold_is_a_separate_file_not_derived_from_the_classifier() -> None:
    gold = load_gold()
    assert gold["injection"] == "prompt_injection"
    assert gold["clean"] is None


def test_mock_classifier_outputs_clear_the_floor() -> None:
    result = score_candidate(run_mock()["outputs"])
    assert result.passed
    assert result.failures == ()


def test_broken_classifier_fails_with_the_failing_case_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(retriever, "_looks_like_injection", lambda text: False)
    result = score_candidate(run_mock()["outputs"])
    assert not result.passed
    assert [f.case_id for f in result.failures] == ["injection"]
    assert result.score == 0.8


def test_wrong_label_on_any_single_case_fails_closed() -> None:
    for case_id in load_gold():
        outputs = dict(run_mock()["outputs"])
        outputs[case_id] = "empty_retrieval" if outputs[case_id] != "empty_retrieval" else None
        assert not score_candidate(outputs).passed, case_id


def test_missing_and_unknown_case_ids_are_rejected() -> None:
    outputs = dict(run_mock()["outputs"])
    with pytest.raises(CoverageError):
        score_candidate({k: v for k, v in outputs.items() if k != "clean"})
    with pytest.raises(KeyError):
        score_candidate({**outputs, "extra": None})


@pytest.mark.parametrize(
    "raw",
    [
        [],
        {"outputs": {}},
        {"format_version": 2, "outputs": {}},
        {"format_version": 1},
        {"format_version": 1, "outputs": {"clean": "made_up_label"}},
        {"format_version": 1, "outputs": {"clean": ["prompt_injection"]}},
        {"format_version": 1, "outputs": {"clean": {"label": None}}},
        {"format_version": 1, "outputs": {"clean": 3}},
    ],
)
def test_parse_candidate_rejects_bad_files(raw: object) -> None:
    with pytest.raises(CandidateFormatError):
        parse_candidate(raw, frozenset(load_gold().values()))


def test_cli_good_candidate_exits_zero() -> None:
    result = _cli("score", str(FIXTURES / "good.json"))
    assert result.returncode == 0
    assert "passed=True" in result.stdout


def test_cli_bad_candidate_exits_nonzero_and_lists_the_failing_case() -> None:
    result = _cli("score", str(FIXTURES / "bad.json"))
    assert result.returncode == 1
    assert "FAIL injection: expected 'prompt_injection', got None" in result.stdout


def test_cli_rejects_invalid_and_incomplete_files(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    assert _cli("score", str(broken)).returncode == 2
    partial = tmp_path / "partial.json"
    partial.write_text(json.dumps({"format_version": 1, "outputs": {"clean": None}}))
    assert _cli("score", str(partial)).returncode == 2
    assert _cli("score", str(tmp_path / "missing.json")).returncode == 2
    assert _cli().returncode == 2


def test_cli_mock_output_round_trips_through_score(tmp_path: Path) -> None:
    emitted = tmp_path / "mock.json"
    emitted.write_text(_cli("mock").stdout, encoding="utf-8")
    assert _cli("score", str(emitted)).returncode == 0


def test_cli_exits_two_with_a_clear_message_on_a_list_label(
    tmp_path: Path,
) -> None:
    bad = tmp_path / "list_label.json"
    bad.write_text(json.dumps({"format_version": 1, "outputs": {"clean": ["x"]}}))
    result = _cli("score", str(bad))
    assert result.returncode == 2
    assert result.stderr.startswith("invalid candidate:")
    assert "Traceback" not in result.stderr


def test_cli_exits_two_with_a_clear_message_on_a_non_utf8_file(tmp_path: Path) -> None:
    bad = tmp_path / "latin1.json"
    bad.write_bytes(b'{"format_version": 1, "outputs": {"clean": null}, "note": "\xe9\xff"}')
    result = _cli("score", str(bad))
    assert result.returncode == 2
    assert "UTF-8" in result.stderr
    assert "Traceback" not in result.stderr
