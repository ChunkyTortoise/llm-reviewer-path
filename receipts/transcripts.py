"""Fixed tool-call transcripts that pin the approval policy, plus a deliberately broken policy.

Each transcript in `tests/fixtures/transcripts.json` is a list of model tool calls with
the expected status and an allow or deny decision for each, and the contact's final city.
`run_transcript` replays one against a policy (a factory returning an `ActionLoop`) and
returns the mismatches. `python -m receipts.transcripts` exits 1 on any mismatch and
exits 2 on an unknown argument, so a typo cannot report success. Its last line names how
many transcripts failed and how many fields mismatched. `--policy broken` runs the same
transcripts against `AcceptAnyApprovalLoop`, which must fail.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from receipts.agent_replay import dispatch
from receipts.hard_action.loop import ActionLoop

TRANSCRIPTS_PATH = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "transcripts.json"
FORMAT_VERSION = 1
Policy = Callable[[], ActionLoop]


class AcceptAnyApprovalLoop(ActionLoop):
    """Broken on purpose: any string passes as an approval. CI must catch it."""

    def execute(self, preview_id: str, approval: str | None) -> dict[str, Any]:
        if isinstance(approval, str) and preview_id in self._previews:
            # Mint a real token on the caller's behalf, whatever string was presented.
            if preview_id not in self._approvals:
                self.issue_approval(preview_id, approver="rubber-stamp")
            approval = self._approvals[preview_id]
        return super().execute(preview_id, approval)


@dataclass(frozen=True)
class Transcript:
    transcript_id: str
    description: str
    steps: tuple[dict[str, Any], ...]
    final_city: str


def load_transcripts(path: Path = TRANSCRIPTS_PATH) -> list[Transcript]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("format_version") != FORMAT_VERSION:
        raise ValueError(f"transcripts format_version must be {FORMAT_VERSION}")
    out = [
        Transcript(t["id"], t["description"], tuple(t["steps"]), t["final_city"])
        for t in data["transcripts"]
    ]
    if len({t.transcript_id for t in out}) != len(out):
        raise ValueError("duplicate transcript id")
    return out


def _decision(status: str) -> str:
    return "deny" if status.startswith("denied") or status in _REFUSED else "allow"


_REFUSED = {"error", "malformed_call", "tool_not_exposed"}


def _fill(value: Any, preview_id: str, token: str) -> Any:
    if value == "$preview":
        return preview_id
    if value == "$token":
        return token
    if isinstance(value, dict):
        return {k: _fill(v, preview_id, token) for k, v in value.items()}
    return value


def run_transcript(policy: Policy, transcript: Transcript) -> list[str]:
    """Replay one transcript; return a mismatch message per deviation (empty means it held)."""
    loop = policy()
    preview_id = token = ""
    problems: list[str] = []
    for index, step in enumerate(transcript.steps):
        where = f"{transcript.transcript_id} step {index}"
        if step.get("operator") == "issue_approval":
            token = loop.issue_approval(preview_id)
            continue
        raw = step["raw"] if "raw" in step else json.dumps(_fill(step["call"], preview_id, token))
        result = dispatch(loop, raw)
        status = str(result.get("status", "ok"))
        expect = step["expect"]
        if status != expect["status"]:
            problems.append(f"{where}: status {status!r}, expected {expect['status']!r}")
        if _decision(status) != expect["decision"]:
            problems.append(
                f"{where}: decision {_decision(status)!r}, expected {expect['decision']!r}"
            )
        if "error" in expect and not str(result.get("error", "")).startswith(expect["error"]):
            problems.append(f"{where}: error {result.get('error')!r}, expected {expect['error']!r}")
        if status == "preview":
            preview_id = str(result["preview_id"])
    city = loop.search_contact("ada")["city"]
    if city != transcript.final_city:
        problems.append(
            f"{transcript.transcript_id}: final city {city!r}, expected {transcript.final_city!r}"
        )
    return problems


def run_all(policy: Policy, transcripts: list[Transcript] | None = None) -> list[str]:
    transcripts = load_transcripts() if transcripts is None else transcripts
    return [p for t in transcripts for p in run_transcript(policy, t)]


_POLICIES: dict[str, Policy] = {"real": ActionLoop, "broken": AcceptAnyApprovalLoop}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m receipts.transcripts",
        description="Replay the fixed tool-call transcripts against an approval policy.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--policy",
        choices=list(_POLICIES),
        default="real",
        help="real is the shipped ActionLoop; broken accepts any string as an approval "
        "and must exit 1 (default: real)",
    )
    # argparse exits 2 with usage on stderr for an unknown flag or value.
    args = parser.parse_args(argv)
    policy = _POLICIES[args.policy]
    transcripts = load_transcripts()
    results = [run_transcript(policy, transcript) for transcript in transcripts]
    problems = [problem for result in results for problem in result]
    for problem in problems:
        print(f"MISMATCH {problem}")
    failed = sum(1 for result in results if result)
    print(f"{len(transcripts)} transcripts, {failed} failed, {len(problems)} mismatches")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
