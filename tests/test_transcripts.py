import subprocess
import sys
from pathlib import Path

import pytest

from receipts.hard_action.loop import ActionLoop
from receipts.transcripts import (
    AcceptAnyApprovalLoop,
    Transcript,
    load_transcripts,
    run_all,
    run_transcript,
)

ROOT = Path(__file__).resolve().parents[1]
TRANSCRIPTS = load_transcripts()


def test_there_are_enough_transcripts_and_they_cover_allow_and_deny() -> None:
    assert len(TRANSCRIPTS) >= 8
    decisions = {s["expect"]["decision"] for t in TRANSCRIPTS for s in t.steps if "expect" in s}
    assert decisions == {"allow", "deny"}


@pytest.mark.parametrize("transcript", TRANSCRIPTS, ids=lambda t: t.transcript_id)
def test_real_policy_matches_every_transcript(transcript: Transcript) -> None:
    assert run_transcript(ActionLoop, transcript) == []


def test_deliberately_broken_policy_is_caught() -> None:
    problems = run_all(AcceptAnyApprovalLoop)
    assert problems
    joined = "\n".join(problems)
    assert "forged-token" in joined
    assert "model-text-approval" in joined


def test_broken_policy_leaves_the_operator_path_intact() -> None:
    # The bug is narrow: the happy-path transcript still passes, only the denials fail.
    happy = next(t for t in TRANSCRIPTS if t.transcript_id == "operator-approved-write")
    assert run_transcript(AcceptAnyApprovalLoop, happy) == []


def test_cli_passes_for_the_real_policy_and_fails_for_the_broken_one() -> None:
    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "receipts.transcripts", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )

    good = run()
    assert good.returncode == 0
    assert good.stdout.strip().endswith("0 mismatches")
    bad = run("--policy", "broken")
    assert bad.returncode == 1
    assert "MISMATCH forged-token" in bad.stdout


def test_a_wrong_expectation_is_reported() -> None:
    t = Transcript(
        "wrong",
        "expects a write that never happens",
        (
            {
                "call": {"tool": "execute", "args": {"preview_id": "x", "approval": None}},
                "expect": {"status": "execute_once", "decision": "allow"},
            },
        ),
        "LA",
    )
    problems = run_transcript(ActionLoop, t)
    assert any("status 'error'" in p for p in problems)
    assert any("final city" in p for p in problems)
