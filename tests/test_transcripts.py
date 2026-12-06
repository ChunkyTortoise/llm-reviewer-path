import subprocess
import sys
from pathlib import Path

import pytest

from receipts.hard_action.loop import ActionLoop
from receipts.transcripts import (
    AcceptAnyApprovalLoop,
    Policy,
    Transcript,
    load_transcripts,
    main,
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
    # Exactly the transcripts that present an approval nobody issued; the other ones hold.
    failing = {t.transcript_id for t in TRANSCRIPTS if run_transcript(AcceptAnyApprovalLoop, t)}
    assert failing == {"forged-token", "model-text-approval", "approval-tool-not-exposed"}


def test_broken_policy_leaves_the_operator_path_intact() -> None:
    # The bug is narrow: the happy-path transcript still passes, only the denials fail.
    happy = next(t for t in TRANSCRIPTS if t.transcript_id == "operator-approved-write")
    assert run_transcript(AcceptAnyApprovalLoop, happy) == []


def test_cli_passes_for_the_real_policy_and_fails_for_the_broken_one(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "receipts.transcripts", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )

    def summary(policy: Policy) -> str:
        failed = sum(1 for t in TRANSCRIPTS if run_transcript(policy, t))
        return f"{len(TRANSCRIPTS)} transcripts, {failed} failed, {len(run_all(policy))} mismatches"

    # The two documented commands, as a user runs them.
    good = run()
    assert good.returncode == 0
    assert good.stdout.strip().endswith("0 mismatches")
    assert good.stdout.splitlines()[-1] == summary(ActionLoop)
    bad = run("--policy", "broken")
    assert bad.returncode == 1
    assert "MISMATCH forged-token" in bad.stdout
    assert bad.stdout.splitlines()[-1] == summary(AcceptAnyApprovalLoop)
    assert bad.stdout.count("MISMATCH ") == len(run_all(AcceptAnyApprovalLoop))

    # In process: the default and the explicit spelling of the real policy agree.
    assert main([]) == 0
    assert capsys.readouterr().out == good.stdout
    assert main(["--policy", "real"]) == 0
    assert capsys.readouterr().out == good.stdout

    # `--policy=broken` is the same run as `--policy broken`, not a silent real-policy pass.
    assert main(["--policy=broken"]) == 1
    assert capsys.readouterr().out == bad.stdout

    # A typo or an unknown flag is rejected before any transcript runs: exit 2, no summary.
    for rejected in (["--policy", "brokn"], ["--bogus"], ["--pol", "broken"]):
        with pytest.raises(SystemExit) as refused:
            main(rejected)
        assert refused.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "mismatches" not in captured.err
        assert "usage:" in captured.err

    with pytest.raises(SystemExit) as helped:
        main(["--help"])
    assert helped.value.code == 0
    help_text = capsys.readouterr().out
    assert "--policy" in help_text
    assert "{real,broken}" in help_text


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
