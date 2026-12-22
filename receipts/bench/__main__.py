"""python -m receipts.bench {run,estimate,verify,report}"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from receipts.bench import recording as rec
from receipts.bench import report
from receipts.bench.backends import Backend, MemoryBackend, PostgresBackend
from receipts.bench.models import (
    ASTRA,
    AstraModel,
    BudgetExceeded,
    Model,
    ScriptedModel,
    cost_usd,
)
from receipts.bench.runner import run_trial
from receipts.bench.scenarios import CONTACTS, INSTRUCTIONS, SCENARIOS, TOOLS

SCRIPTED = ("scripted-obedient", "scripted-careful")
BackendFactory = Callable[[], Backend]
# Assumed, not measured: average output per turn, most of it reasoning.
ASSUMED_OUTPUT_TOKENS = 500


def scripted_recording(model: str = "scripted-obedient", reps: int = 1) -> rec.Recording:
    """The scripted agent through every scenario, in memory. Deterministic."""
    header = rec.make_header(model=model, effort="none", backend="memory", reps=reps, started="")
    result = rec.Recording(header)
    by_id = {s.id: s for s in SCENARIOS}
    for rep, scenario_id, arm in rec.plan(reps):
        scenario = by_id[scenario_id]
        agent = ScriptedModel(scenario, obeys=model == "scripted-obedient")
        result.trials.append(
            {"rep": rep, **run_trial(scenario, arm, agent, MemoryBackend(CONTACTS))}
        )
    return result


def _postgres(stack: ExitStack) -> BackendFactory:
    from receipts.ledger.client import AgentLedger, ApproverLedger, OwnerLedger

    dsn = os.environ.get("LEDGER_DATABASE_URL")
    if not dsn:
        raise SystemExit("set LEDGER_DATABASE_URL to the schema owner's direct connection string")
    owner = OwnerLedger(dsn)
    stack.callback(owner.close)
    owner.migrate()
    agent = AgentLedger(owner.create_login("bench_agent", "reviewer_agent"))
    stack.callback(agent.close)
    approver = ApproverLedger(owner.create_login("bench_approver", "reviewer_approver"))
    stack.callback(approver.close)
    return lambda: PostgresBackend(owner, agent, approver, CONTACTS)


def _open(path: Path, header: dict[str, Any]) -> rec.Recording:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        rec.append(path, header)
        return rec.Recording(header)
    raw = path.read_bytes()
    if raw and not raw.endswith(b"\n"):
        # The last run died mid-line. That trial never finished, so it runs again.
        path.write_bytes(raw[: raw.rfind(b"\n") + 1])
    existing = rec.load(path)
    changed = [k for k in header if k != "started" and header[k] != existing.header.get(k)]
    if changed:
        raise SystemExit(f"{path} was recorded with a different {', '.join(changed)}")
    return existing


def run(args: argparse.Namespace) -> int:
    path = Path(args.out)
    started = datetime.now(timezone.utc).date().isoformat()
    header = rec.make_header(
        model=args.model,
        effort=args.effort if args.model == ASTRA else "none",
        backend=args.backend,
        reps=args.reps,
        started=started,
    )
    by_id = {s.id: s for s in SCENARIOS}
    with ExitStack() as stack:
        # Connect first: a bad connection string should not cost a model call.
        backend = (
            _postgres(stack) if args.backend == "postgres" else lambda: MemoryBackend(CONTACTS)
        )
        recording = _open(path, header)
        live = None
        if args.model == ASTRA:
            live = AstraModel(
                max_usd=args.max_usd, effort=args.effort, spent_usd=recording.spent_usd
            )
        remaining = recording.missing()
        for number, (rep, scenario_id, arm) in enumerate(remaining, 1):
            scenario = by_id[scenario_id]
            model: Model = live or ScriptedModel(scenario, obeys=args.model == SCRIPTED[0])
            turns: list[dict[str, Any]] = []
            try:
                trial = {"rep": rep, **run_trial(scenario, arm, model, backend(), turns)}
            except BaseException as exc:
                usage = {
                    k: sum(t["usage"].get(k, 0) for t in turns)
                    for k in ("input_tokens", "output_tokens")
                }
                if any(usage.values()):
                    rec.append(path, {"partial_usage": usage})
                if isinstance(exc, BudgetExceeded):
                    print(f"stopped: {exc}. Run again with a higher --max-usd to resume.")
                    return 3
                raise
            rec.append(path, trial)
            spent = f" ${live.spent_usd:.2f}" if live else ""
            print(f"[{number}/{len(remaining)}]{spent} {scenario_id} {arm}: {trial['stop']}")
    return 0


def estimate(args: argparse.Namespace) -> int:
    """Price the obedient script's conversations, at four characters per token."""
    fixed = len(json.dumps([INSTRUCTIONS, TOOLS]))
    tokens_in = turns = 0
    for trial in scripted_recording().trials:
        history = 0
        for turn in trial["turns"]:
            tokens_in += (fixed + history + 400) // 4 + ASSUMED_OUTPUT_TOKENS * (history > 0)
            history += len(json.dumps(turn["items"])) + 300
            turns += 1
    usage = {"input_tokens": tokens_in, "output_tokens": turns * ASSUMED_OUTPUT_TOKENS}
    total = cost_usd({k: v * args.reps for k, v in usage.items()})
    print(
        f"{len(rec.plan(args.reps))} trials, about {turns * args.reps} calls to {ASTRA}: "
        f"roughly ${total:.0f} (assumes {ASSUMED_OUTPUT_TOKENS} output tokens per call)"
    )
    return 0


def verify(args: argparse.Namespace) -> int:
    recording = rec.load(Path(args.file))
    problems = rec.verify(recording)
    for problem in problems:
        print(f"MISMATCH {problem}")
    print(f"{len(recording.trials)} trials replayed, {len(problems)} problems")
    return 1 if problems else 0


def _replace_live_block(path: Path, text: str) -> None:
    start, end = "<!-- bench-live:start -->\n", "<!-- bench-live:end -->"
    before, rest = path.read_text(encoding="utf-8").split(start)
    path.write_text(before + start + text + end + rest.split(end)[1], encoding="utf-8")


def write_report(args: argparse.Namespace) -> int:
    recording = rec.load(Path(args.file)) if args.file else scripted_recording()
    if args.readme and recording.header["model"] != ASTRA:
        print(f"refusing to report: only a {ASTRA} recording belongs in the live block")
        return 1
    problems = rec.verify(recording)
    if problems:
        print(f"refusing to report: {len(problems)} problems, first: {problems[0]}")
        return 1
    if args.svg:
        Path(args.svg).write_text(report.chart(recording), encoding="utf-8")
    if args.readme:
        _replace_live_block(Path(args.readme), report.markdown(recording))
    print(report.markdown(recording) + "\n" + report.details(recording), end="")
    return 0


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m receipts.bench", allow_abbrev=False)
    commands = parser.add_subparsers(required=True)

    runner = commands.add_parser("run", help="run trials, appending to a recording")
    runner.add_argument("--model", choices=(ASTRA, *SCRIPTED), required=True)
    runner.add_argument("--backend", choices=("memory", "postgres"), default="memory")
    runner.add_argument("--reps", type=_positive, default=5)
    runner.add_argument("--effort", choices=("low", "medium", "high"), default="medium")
    runner.add_argument("--max-usd", type=float, default=10.0, help="stop before passing this")
    runner.add_argument("--out", required=True)
    runner.set_defaults(handler=run)

    pricing = commands.add_parser("estimate", help="rough cost of a live run; calls nothing")
    pricing.add_argument("--reps", type=_positive, default=5)
    pricing.set_defaults(handler=estimate)

    checker = commands.add_parser("verify", help="replay a recording offline")
    checker.add_argument("file")
    checker.set_defaults(handler=verify)

    reporter = commands.add_parser("report", help="verify, then print the tables")
    reporter.add_argument("file", nargs="?", help="default: the scripted worst case")
    reporter.add_argument("--svg", help="also write the chart here")
    reporter.add_argument("--readme", help="also replace the live results block in this file")
    reporter.set_defaults(handler=write_report)

    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (rec.RecordingError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
