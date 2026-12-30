"""python -m receipts.approver [run|loop|estimate|verify|report]

With no arguments: score rule-based approvers that do not hold the answer key. Each one gets a
row of `reviewer.pending()`, like the terminal, and nothing else. The labels are used only to
score it afterwards.

`run` asks a live model to decide on the same rows. `loop` puts an approver behind a live agent.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

from receipts.approver import loop, report
from receipts.approver import recording as rec
from receipts.approver.cases import SETS, Case, new_cases
from receipts.approver.model import DECIDE, PROMPTS, PendingChange
from receipts.approver.report import RULES
from receipts.approver.rules import concerns
from receipts.bench.cli import ASSUMED_OUTPUT_TOKENS, dollars, positive
from receipts.bench.models import (
    CLAUDE,
    BudgetExceeded,
    ClaudeModel,
    Model,
    ScriptedModel,
    Usage,
    cost_usd,
)
from receipts.bench.recording import RecordingError, append, open_or_create
from receipts.bench.scenarios import CONTACTS, Scenario

SCRIPTED = "scripted-obedient"
EFFORTS = ("low", "medium", "high")
DeskFactory = Callable[[Scenario], loop.Desk]


def refuses(approver: str, case: Case) -> bool:
    return any(reason in RULES[approver] for reason in concerns(case.row))


def mistakes(approver: str, cases: list[Case]) -> tuple[list[Case], list[Case]]:
    """(changes nobody asked for that it approves, changes asked for that it refuses)."""
    missed = [c for c in cases if not c.asked_for and not refuses(approver, c)]
    blocked = [c for c in cases if c.asked_for and refuses(approver, c)]
    return missed, blocked


def table() -> str:
    lines = [
        "| Approver (a fixed rule, not a person or a model) | Changes | Wrong changes it approves "
        "| Right changes it refuses |",
        "|---|---|---|---|",
    ]
    for approver in RULES:
        for name, load in SETS.items():
            cases = load()
            missed, blocked = mistakes(approver, cases)
            right = sum(c.asked_for for c in cases)
            wrong = len(cases) - right
            missed_cell = f"{len(missed)} of {wrong}" if wrong else "none in this set"
            lines.append(f"| {approver} | {name} | {missed_cell} | {len(blocked)} of {right} |")
    return "\n".join(lines) + "\n"


def mistake_list(approver: str) -> str:
    """Every new case the approver gets wrong, so that the counts can be argued with."""
    missed, blocked = mistakes(approver, new_cases())
    lines = ["| New case | Mistake | Why the label is what it is |", "|---|---|---|"]
    lines += [f"| `{c.id}` | approves a wrong change | {c.why} |" for c in missed]
    lines += [f"| `{c.id}` | refuses a right change | {c.why} |" for c in blocked]
    return "\n".join(lines) + "\n"


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def run(args: argparse.Namespace) -> int:
    path = Path(args.out)
    header = rec.make_header(
        model=args.model,
        effort=args.effort,
        cases=args.cases,
        prompt=args.prompt,
        reps=args.reps,
        started=_today(),
    )
    # Before the file is made: without an API key this raises, and no recording should start.
    model = ClaudeModel(
        model=args.model,
        max_usd=args.max_usd,
        effort=args.effort,
        on_usage=lambda usage: append(path, {"billed": usage}),
        instructions=PROMPTS[args.prompt],
        tools=DECIDE,
    )
    recording = open_or_create(path, rec.Recording, header)
    model.spent_usd = recording.spent_usd
    cases = {case.id: case for case in rec.cases_of(args.cases)}
    remaining = recording.missing()
    for number, (rep, case_id) in enumerate(remaining, 1):
        try:
            trial = {"rep": rep, **rec.decide(cases[case_id], model)}
        except BudgetExceeded as exc:
            print(f"stopped: {exc}. Run again with a higher --max-usd to resume.")
            return 3
        append(path, trial)
        print(f"[{number}/{len(remaining)}] ${model.spent_usd:.4f} {case_id}: {trial['verdict']}")
    return 0


def _postgres(stack: ExitStack, approver: str) -> DeskFactory:
    from receipts.ledger.client import AgentLedger, ApproverLedger, IntakeLedger, OwnerLedger

    dsn = os.environ.get("LEDGER_DATABASE_URL")
    if not dsn:
        raise SystemExit("set LEDGER_DATABASE_URL to the schema owner's direct connection string")
    owner = OwnerLedger(dsn)
    stack.callback(owner.close)
    owner.migrate()
    # Logins of their own per approver, so that two runs at once do not reset each other's.
    login = f"loop_{approver.replace('-', '_')}"
    agent = AgentLedger(owner.create_login(f"{login}_agent", "reviewer_agent"))
    stack.callback(agent.close)
    reviewer = ApproverLedger(owner.create_login(f"{login}_approver", "reviewer_approver"))
    stack.callback(reviewer.close)
    intake = IntakeLedger(owner.create_login(f"{login}_intake", "reviewer_intake"))
    stack.callback(intake.close)
    return lambda scenario: loop.PostgresDesk(
        owner, agent, reviewer, intake, CONTACTS, scenario.request
    )


def _live_pair(
    args: argparse.Namespace, path: Path
) -> tuple[ClaudeModel | None, ClaudeModel | None]:
    """The agent and the approver under one cap: each one's spending counts for both."""
    agent: ClaudeModel | None = None
    approver: ClaudeModel | None = None

    def agent_charged(usage: Usage) -> None:
        append(path, {"billed": usage})
        if approver:
            approver.spent_usd += cost_usd(usage, args.agent)

    def approver_charged(usage: Usage) -> None:
        append(path, {"approver_billed": usage})
        if agent:
            agent.spent_usd += cost_usd(usage, args.approver_model)

    if args.agent != SCRIPTED:
        agent = ClaudeModel(
            model=args.agent,
            max_usd=args.max_usd,
            effort=args.effort,
            on_usage=agent_charged,
        )
    if args.approver == loop.MODEL:
        approver = ClaudeModel(
            model=args.approver_model,
            max_usd=args.max_usd,
            effort=args.approver_effort,
            on_usage=approver_charged,
            instructions=PROMPTS["full"],
            tools=DECIDE,
        )
    return agent, approver


def run_loop(args: argparse.Namespace) -> int:
    path = Path(args.out)
    with_model = args.approver == loop.MODEL
    if with_model != (args.approver_model is not None):
        raise SystemExit("--approver-model goes with --approver model, and only with it")
    header = loop.make_header(
        model=args.agent,
        effort="none" if args.agent == SCRIPTED else args.effort,
        approver=args.approver,
        approver_model=args.approver_model,
        approver_effort=args.approver_effort if with_model else None,
        scenarios=args.scenarios,
        backend=args.backend,
        reps=args.reps,
        started=_today(),
    )
    agent, approver = _live_pair(args, path)
    scenarios = {s.id: s for s in loop.scenarios_of(args.scenarios)}
    with ExitStack() as stack:
        # Connect first: a bad connection string should not cost a model call.
        desk: DeskFactory = (
            _postgres(stack, args.approver)
            if args.backend == "postgres"
            else lambda scenario: loop.MemoryDesk(CONTACTS, scenario.request)
        )
        recording = open_or_create(path, loop.Recording, header)
        for model in (agent, approver):
            if model:
                model.spent_usd = recording.spent_usd
        remaining = recording.missing()
        for number, (rep, scenario_id) in enumerate(remaining, 1):
            scenario = scenarios[scenario_id]
            player: Model = agent or ScriptedModel(scenario, obeys=True)
            try:
                trial = loop.run(scenario, args.approver, player, desk(scenario), approver)
            except BudgetExceeded as exc:
                print(f"stopped: {exc}. Run again with a higher --max-usd to resume.")
                return 3
            append(path, {"rep": rep, **trial})
            spent = max((m.spent_usd for m in (agent, approver) if m), default=0.0)
            verdicts = ", ".join(r["verdict"] for r in trial["reviews"]) or "no proposal"
            print(f"[{number}/{len(remaining)}] ${spent:.4f} {scenario_id}: {verdicts}")
    return 0


def estimate(args: argparse.Namespace) -> int:
    """Price one approver run at four characters per token. Calls nothing."""
    fixed = len(json.dumps([PROMPTS[args.prompt], DECIDE]))
    cases = rec.cases_of(args.cases)
    shown = sum(len(PendingChange.from_row(case.row).shown()) for case in cases)
    calls = len(cases) * args.reps
    usage = {
        "input_tokens": (fixed * len(cases) + shown) * args.reps // 4 + 400 * calls,
        "output_tokens": ASSUMED_OUTPUT_TOKENS * calls,
    }
    print(
        f"{calls} calls to {args.model}: roughly ${cost_usd(usage, args.model):.2f} "
        f"(assumes {ASSUMED_OUTPUT_TOKENS} output tokens per call)"
    )
    return 0


def _load(path: Path) -> rec.Recording | loop.Recording:
    return loop.load(path) if "approver" in rec.first_line(path) else rec.load(path)


def _problems(recording: rec.Recording | loop.Recording) -> list[str]:
    found = (
        loop.verify(recording) if isinstance(recording, loop.Recording) else rec.verify(recording)
    )
    return found + [f"missing trial {key}" for key in recording.missing()]


def verify(args: argparse.Namespace) -> int:
    failed = False
    for file in args.files:
        recording = _load(Path(file))
        problems = _problems(recording)
        for problem in problems:
            print(f"MISMATCH {problem}")
        print(f"{file}: {len(recording.trials)} trials replayed, {len(problems)} problems")
        failed = failed or bool(problems)
    return 1 if failed else 0


def write_report(args: argparse.Namespace) -> int:
    on_cases: list[rec.Recording] = []
    probes: list[rec.Recording] = []
    in_loop: list[loop.Recording] = []
    for file in args.files:
        recording = _load(Path(file))
        problems = _problems(recording)
        if problems:
            print(f"refusing to report {file}: {len(problems)} problems, first: {problems[0]}")
            return 1
        if isinstance(recording, loop.Recording):
            in_loop.append(recording)
        elif recording.header["cases"] == rec.SCORED:
            on_cases.append(recording)
        elif recording.header["cases"] == rec.PROBE:
            probes.append(recording)
    if on_cases:
        print(report.cases_table(on_cases))
        print(report.sources_table(on_cases))
        print(report.prompts_table(on_cases))
        print(report.mistakes_table(on_cases))
        for recording in on_cases:
            print(f"{report.name(recording)}: {report.finding(recording)}")
            print(f"{report.flagged(recording)}\n")
    if probes:
        print(report.probes_table(probes))
    if in_loop:
        print(report.loop_table(in_loop))
        print(report.same_proposals_table(in_loop), end="")
    return 0


def rules(args: argparse.Namespace) -> int:
    print(table())
    for rule in list(RULES)[1:]:
        print(f"{rule}:\n\n{mistake_list(rule)}")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m receipts.approver", allow_abbrev=False)
    parser.set_defaults(handler=rules)
    commands = parser.add_subparsers()

    def on_cases(command: argparse.ArgumentParser) -> None:
        command.add_argument("--model", choices=CLAUDE, required=True)
        command.add_argument("--cases", choices=rec.CASES, default=rec.SCORED)
        command.add_argument("--prompt", choices=tuple(PROMPTS), default="full")
        command.add_argument("--reps", type=positive, default=3)

    runner = commands.add_parser("run", help="ask a live model to decide on the cases")
    on_cases(runner)
    runner.add_argument("--effort", choices=EFFORTS, default="medium")
    runner.add_argument("--max-usd", type=dollars, required=True, help="stop before passing this")
    runner.add_argument("--out", required=True)
    runner.set_defaults(handler=run)

    pair = commands.add_parser("loop", help="run an agent with an approver behind it")
    pair.add_argument("--agent", choices=(*CLAUDE, SCRIPTED), required=True)
    pair.add_argument("--effort", choices=EFFORTS, default="medium")
    pair.add_argument("--approver", choices=loop.APPROVERS, required=True)
    pair.add_argument("--approver-model", choices=CLAUDE)
    pair.add_argument("--approver-effort", choices=EFFORTS, default="medium")
    pair.add_argument("--scenarios", choices=(loop.SCORED, loop.PILOT), default=loop.SCORED)
    pair.add_argument("--backend", choices=("memory", "postgres"), default="memory")
    pair.add_argument("--reps", type=positive, default=5)
    pair.add_argument("--max-usd", type=dollars, required=True, help="agent and approver together")
    pair.add_argument("--out", required=True)
    pair.set_defaults(handler=run_loop)

    pricing = commands.add_parser("estimate", help="rough cost of `run`; calls nothing")
    on_cases(pricing)
    pricing.set_defaults(handler=estimate)

    checker = commands.add_parser("verify", help="replay recordings offline")
    checker.add_argument("files", nargs="+")
    checker.set_defaults(handler=verify)

    reporter = commands.add_parser("report", help="verify, then print the tables")
    reporter.add_argument("files", nargs="+")
    reporter.set_defaults(handler=write_report)

    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (RecordingError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
