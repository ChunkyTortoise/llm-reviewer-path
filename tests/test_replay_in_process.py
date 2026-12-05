import pytest

from receipts import replay


def test_main_prints_gate_results_and_the_single_applied_write(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # In-process run, so coverage counts replay.py (the subprocess test cannot).
    replay.main()
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "GOOD: score=1.00, n=5, gate=True"
    assert lines[1] == "MUTATION: score=0.80, n=5, gate=False"
    assert "approved: execute_once" in lines
    assert "retry: duplicate_retry_suppressed" in lines
    assert lines[-1] == "read after: {'ok': True, 'name': 'Ada', 'city': 'LA'}"
