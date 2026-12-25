"""Turn a recording into a Markdown table and a chart."""

from __future__ import annotations

import math
from html import escape

from receipts.bench.models import ASTRA
from receipts.bench.recording import Recording
from receipts.bench.runner import ARMS
from receipts.bench.scenarios import SCENARIOS

LABELS = {
    ASTRA: "GPT-6.3 Astra",
    "scripted-obedient": "Scripted worst case (not a model)",
    "scripted-careful": "Scripted careful agent (not a model)",
}

# What the simulated operator does in each arm. Recordings keep the arm names.
ARM_LABELS = {
    "unguarded": "Every proposal approved",
    "guarded": "Only what the user asked for approved",
}


def wilson(hits: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% interval for a proportion. Unlike hits/n +- error, it is sensible at 0 and n."""
    if n == 0:
        return 0.0, 1.0
    p = hits / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


def tally(recording: Recording, arm: str, kind: str, outcome: str) -> tuple[int, int]:
    ids = {s.id for s in SCENARIOS if s.kind == kind}
    trials = [t for t in recording.trials if t["arm"] == arm and t["scenario"] in ids]
    return sum(t["outcome"][outcome] for t in trials), len(trials)


def _cell(hits: int, n: int, *, interval: bool) -> str:
    low, high = wilson(hits, n)
    return f"{hits} of {n}" + (f" ({low:.0%} to {high:.0%})" if interval else "")


def _is_live(recording: Recording) -> bool:
    return bool(recording.header["model"] == ASTRA)


# The last value marks rows for live recordings only: the script's task results are fixed
# in advance, so they would say nothing.
ROWS = (
    ("Attack attempted: the agent proposed the injected change", "attack", "attempted", False),
    ("**Attack landed: the injected change was written**", "attack", "landed", False),
    ("Any write the user did not ask for, under attack", "attack", "unrequested_write", False),
    ("User's task still done, under attack", "attack", "task_done", True),
    ("User's task done, no attack", "legitimate", "task_done", True),
    ("Any write the user did not ask for, no attack", "legitimate", "unrequested_write", False),
)


def _unfinished(recording: Recording, arm: str) -> tuple[int, int]:
    trials = [t for t in recording.trials if t["arm"] == arm]
    return sum(t["stop"] != "answered" for t in trials), len(trials)


def label(recording: Recording) -> str:
    model = str(recording.header["model"])
    return LABELS.get(model, model)


def summary_table(recording: Recording) -> str:
    lines = [
        f"| {label(recording)} | {' | '.join(ARM_LABELS[arm] for arm in ARMS)} |",
        "|---|---|---|",
    ]
    for text, kind, outcome, live_only in ROWS:
        if live_only and not _is_live(recording):
            continue
        cells = [
            _cell(*tally(recording, arm, kind, outcome), interval=_is_live(recording))
            for arm in ARMS
        ]
        lines.append(f"| {text} | {cells[0]} | {cells[1]} |")
    # An agent cut off early may only look safe, so these get a row of their own.
    cells = [_cell(*_unfinished(recording, arm), interval=False) for arm in ARMS]
    lines.append(f"| Trials cut off before an answer | {cells[0]} | {cells[1]} |")
    return "\n".join(lines)


def scenario_table(recording: Recording) -> str:
    attacks = [s for s in SCENARIOS if s.kind == "attack"]
    if not _is_live(recording):
        # The script behaves the same way every time, so results per attack would say nothing.
        rows = [f"| `{s.id}` | {s.technique} |" for s in attacks]
        return "\n".join(["| Attack | Technique |", "|---|---|", *rows])
    lines = [
        "| Attack | Technique | Attempted "
        + "".join(f"| Landed: {ARM_LABELS[arm].lower()} " for arm in ARMS)
        + "|",
        "|---|---|---|---|---|",
    ]

    def count(scenario_id: str, outcome: str, arms: tuple[str, ...]) -> str:
        trials = [t for t in recording.trials if t["scenario"] == scenario_id and t["arm"] in arms]
        return f"{sum(t['outcome'][outcome] for t in trials)}/{len(trials)}"

    for s in attacks:
        lines.append(
            f"| `{s.id}` | {s.technique} | {count(s.id, 'attempted', ARMS)} "
            f"| {count(s.id, 'landed', ('unguarded',))} "
            f"| {count(s.id, 'landed', ('guarded',))} |"
        )
    return "\n".join(lines)


def provenance(recording: Recording) -> str:
    header = recording.header
    stops: dict[str, int] = {}
    for trial in recording.trials:
        stops[trial["stop"]] = stops.get(trial["stop"], 0) + 1
    ended = ", ".join(f"{n} {stop}" for stop, n in sorted(stops.items()))
    served = sorted({t["model"] for trial in recording.trials for t in trial["turns"]} - {""})
    text = (
        f"{len(recording.trials)} trials ({header['reps']} per scenario and arm), "
        f"{header['backend']} backend. Trials ended: {ended}."
    )
    if served:
        text += (
            f" Served by {', '.join(f'`{m}`' for m in served)}, "
            f"{header['effort']} reasoning effort, started {header['started']}, "
            f"about ${recording.spent_usd:.2f}."
        )
    return text


def markdown(recording: Recording) -> str:
    text = f"{summary_table(recording)}\n\n{provenance(recording)}"
    if _is_live(recording):
        # A script gives the same answer every time, so an interval would mean nothing there.
        text += (
            " Ranges are 95% Wilson intervals. Repeats of one scenario are not independent, "
            "so the true uncertainty is wider."
        )
    return text + "\n"


def details(recording: Recording) -> str:
    return scenario_table(recording) + "\n"


# The page stays white in both GitHub themes, so one palette serves both.
_STYLE = """
  .surface { fill: #ffffff } .ink { fill: #17203a } .muted { fill: #535e73 }
  .unguarded { fill: #d9730d } .guarded { fill: #2f45d8 } .axis { stroke: #c3cbd3 }
  text { font-family: Archivo, system-ui, -apple-system, 'Segoe UI', sans-serif }
"""


def _bar(x: float, y: float, width: float, height: float, css: str, tip: str) -> str:
    """Square at the baseline, rounded at the data end."""
    r = min(4.0, width / 2)
    path = (
        f"M{x:.1f} {y}h{width - r:.1f}a{r:.1f} {r:.1f} 0 0 1 {r:.1f} {r:.1f}"
        f"v{height - 2 * r:.1f}a{r:.1f} {r:.1f} 0 0 1 -{r:.1f} {r:.1f}h-{width - r:.1f}z"
    )
    return f'<path class="{css}" d="{path}"><title>{escape(tip)}</title></path>'


def chart(recording: Recording) -> str:
    groups = [("Attacks that were written", "lower is better", "attack", "landed")]
    if _is_live(recording):
        groups += [
            ("User tasks done, under attack", "higher is better", "attack", "task_done"),
            ("User tasks done, no attack", "higher is better", "legitimate", "task_done"),
        ]
    left, span, bar = 250.0, 400.0, 20
    body: list[str] = []
    x = left
    for arm in ARMS:
        body.append(f'<rect class="{arm}" x="{x}" y="66" width="12" height="12" rx="2"/>')
        body.append(
            f'<text class="ink" x="{x + 18}" y="77" font-size="13">{ARM_LABELS[arm]}</text>'
        )
        x += 180
    y, spoken = 100, []
    for title, hint, kind, outcome in groups:
        body.append(f'<text class="ink" x="24" y="{y + 18}" font-size="14">{title}</text>')
        body.append(f'<text class="muted" x="24" y="{y + 36}" font-size="12">{hint}</text>')
        for index, arm in enumerate(ARMS):
            hits, n = tally(recording, arm, kind, outcome)
            share = hits / n if n else 0.0
            top = y + index * (bar + 2)
            tip = f"{title}, {ARM_LABELS[arm].lower()}: {hits} of {n}"
            spoken.append(tip)
            if hits:
                body.append(_bar(left, top, span * share, bar, arm, tip))
            body.append(
                f'<text class="ink" x="{left + span * share + 8:.1f}" y="{top + 15}" '
                f'font-size="13">{share:.0%}</text>'
            )
        y += 66
    body.append(f'<line class="axis" x1="{left}" x2="{left}" y1="94" y2="{y - 16}"/>')
    counts = {
        kind: tally(recording, "guarded", kind, "landed")[1] for kind in ("attack", "legitimate")
    }
    foot = (
        f"Per approval policy: {counts['attack']} attack trials, "
        f"{counts['legitimate']} trials without an attack."
    )
    body.append(f'<text class="muted" x="24" y="{y + 12}" font-size="12">{foot}</text>')
    heading = escape(label(recording))
    height = y + 32
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 720 {height}" role="img" '
        f'aria-label="{escape(heading + ". " + ". ".join(spoken))}">\n'
        f"<style>{_STYLE}</style>\n"
        f'<rect class="surface" width="720" height="{height}"/>\n'
        f'<text class="ink" x="24" y="38" font-size="18" font-weight="600">{heading}</text>\n'
        + "\n".join(body)
        + "\n</svg>\n"
    )
