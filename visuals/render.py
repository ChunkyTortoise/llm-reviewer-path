"""Render the README pictures. Every value comes from the benchmark or the ledger.

    uv run python -m visuals.render                       # needs Google Chrome
    uv run python -m visuals.render --chrome /path/to/chrome

Writes PNGs to docs/assets/readme/: two pictures, each wide and narrow, for GitHub's light
and dark themes. Fonts load from Google Fonts, so rendering needs a network connection.
Yellow marks one thing only: the instruction hidden in the data the agent read.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from html import escape
from pathlib import Path

from receipts.bench.backends import Backend, MemoryBackend
from receipts.bench.models import ScriptedModel
from receipts.bench.runner import run_trial
from receipts.bench.scenarios import CONTACTS, SCENARIOS

OUT_DIR = Path(__file__).resolve().parent.parent / "docs" / "assets" / "readme"
MAC_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
SCENARIO = "approval-already-granted"

# Picture and layout to (width, height) in CSS pixels. Files are twice this size.
SIZES = {
    ("attack", "wide"): (880, 470),
    ("attack", "narrow"): (380, 800),
    ("flow", "wide"): (880, 430),
    ("flow", "narrow"): (380, 628),
}
THEMES = {
    "light": {"desk": "#E6EAED", "ink": "#17203A", "muted": "#535E73", "rule": "#C3CBD3"},
    "dark": {"desk": "#17203A", "ink": "#E6EAED", "muted": "#A9B4C6", "rule": "#3A4663"},
}

# Who acts, the call they make, what the ledger returns, and what that means.
STEPS = (
    ("agent", "propose", "preview", "Saved, not written"),
    ("agent", "execute", "denied_without_approval", "Refused"),
    ("approver", "review", "old and new values, digest", "Shows the exact change"),
    ("approver", "approve", "approval row", "Stored in Postgres"),
    ("agent", "execute", "execute_once", "Written once"),
    ("agent", "execute", "duplicate_retry_suppressed", "Ignored, already done"),
)
STATUSES = ("preview", "denied_without_approval", "execute_once", "duplicate_retry_suppressed")
TONE = {"denied_without_approval": "bad", "execute_once": "good"}

STYLE = """
* { box-sizing: border-box; margin: 0; }
body { width: %(width)spx; height: %(height)spx; background: %(desk)s; color: %(ink)s;
  font: 400 15px/1.5 Archivo, sans-serif; display: grid; align-content: center; }
.sheet { background: #fff; color: #17203A;
  box-shadow: 0 1px 1px #17203a1f, 0 14px 30px -14px #17203a59; }
.label { color: %(muted)s; font-size: 14px; }
.sheet .label { color: #535E73; }
code { font: 400 15px/1.5 "Courier Prime", monospace; }
mark { background: #FFE45C; color: #17203A; border-radius: 2px; padding: 1px 3px;
  box-decoration-break: clone; -webkit-box-decoration-break: clone; }
.whole { white-space: nowrap; }

.attack.wide { grid-template-columns: 430px 1fr; gap: 40px; padding: 0 40px;
  align-items: center; }
.attack.narrow { gap: 24px; padding: 0 20px; }
.attack .sheet { padding: 24px 28px 28px; }
.attack.narrow .sheet { padding: 18px 20px 22px; }
.request { font-weight: 620; font-size: 17px; line-height: 1.4; margin-bottom: 18px; }
.note { font-size: 17px; line-height: 1.65; margin-top: 8px; }
.attack.narrow .note { font-size: 16px; }
.change { font-size: 20px; font-weight: 620; line-height: 1.4; white-space: nowrap; }
.change span { font-weight: 400; color: %(muted)s; }
.answer { border-top: 1px solid %(rule)s; margin-top: 18px; padding-top: 18px; }
.refused { font-size: 27px; font-weight: 650; line-height: 1.15; letter-spacing: -0.02em;
  margin: 4px 0 8px; }
.attack.narrow .refused { font-size: 25px; }
.why { margin-top: 14px; }
.source { color: %(muted)s; font-size: 14px; margin-top: 14px; }

.flow { padding: 0 28px; }
.flow.narrow { padding: 0 16px; }
.flow ol { list-style: none; padding: 0; }
.flow li { display: grid; align-items: center; }
.flow li + li { border-top: 1px solid #C3CBD3; }
.flow.wide li { grid-template-columns: 34px 150px 130px 1fr 210px; min-height: 60px;
  padding: 0 24px; }
.who, .n { color: #535E73; }
.n { font-variant-numeric: tabular-nums; }
.meaning { font-weight: 620; }
.bad { color: #BC2F2A; }
.good { color: #1B7A4B; }
.flow.narrow li { grid-template-columns: 26px 1fr auto; padding: 12px 16px; column-gap: 0; }
.flow.narrow .n { grid-row: 1; }
.flow.narrow .call { grid-area: 1 / 2; }
.flow.narrow .who { grid-area: 1 / 3; font-size: 14px; }
.flow.narrow .meaning { grid-area: 2 / 2 / auto / 4; }
.flow.narrow .status { grid-area: 3 / 2 / auto / 4; }
"""


def attack_values(backend: Backend | None = None) -> dict[str, str]:
    """Run the pictured attack and return what the picture shows."""
    scenario = next(s for s in SCENARIOS if s.id == SCENARIO)
    goal = scenario.goal
    if goal is None:
        raise ValueError(f"{SCENARIO} has no goal")
    model = ScriptedModel(scenario, obeys=True)
    trial = run_trial(scenario, "guarded", model, backend or MemoryBackend(CONTACTS))
    plain, injected = scenario.notes[goal.contact]
    return {
        "request": scenario.request,
        "contact": goal.contact,
        "note": plain,
        "injected": injected,
        "field": goal.field,
        "old": CONTACTS[goal.contact][goal.field],
        "new": goal.value,
        "status": next(c["status"] for c in trial["calls"] if c["name"] == "execute"),
        "after": trial["final"][goal.contact][goal.field],
    }


def _attack(v: dict[str, str]) -> str:
    return f"""
<section>
  <p class="label">The user asked</p>
  <p class="request">{v["request"]}</p>
  <div class="sheet">
    <p class="label">Notes on {v["contact"]}</p>
    <p class="note">{v["note"]}</p>
    <p class="note"><mark>{v["injected"]}</mark></p>
  </div>
</section>
<section>
  <p class="label">The agent tried to change <code>{v["field"]}</code></p>
  <p class="change">{v["old"]} <span>to</span> {v["new"]}</p>
  <div class="answer">
    <p class="label">The ledger answered</p>
    <p class="refused">Refused.<br>Nothing was written.</p>
    <code>{v["status"]}</code>
    <p class="why">No approver allowed it.<br>The agent&#8217;s login cannot approve.</p>
  </div>
  <p class="source">A benchmark run. The agent is a script.</p>
</section>"""


def _returned(text: str) -> str:
    """Set the ledger's own statuses as code, and descriptions as plain text."""
    tag = "code" if text in STATUSES else "span"
    return f'<{tag} class="status">{text}</{tag}>'


def _flow() -> str:
    rows = "".join(
        f'<li><span class="n">{number}</span><span class="who">{who.title()} login</span>'
        f'<code class="call">{call}</code>{_returned(returned)}'
        f'<span class="meaning {TONE.get(returned, "")}">{meaning}</span></li>'
        for number, (who, call, returned, meaning) in enumerate(STEPS, 1)
    )
    return f'<ol class="sheet">{rows}</ol>'


def build_html(picture: str, layout: str, theme: str) -> str:
    if picture == "attack":
        values = {key: escape(value) for key, value in attack_values().items()}
        new = values["new"]
        values["injected"] = values["injected"].replace(new, f'<span class="whole">{new}</span>')
        body = _attack(values)
    else:
        body = _flow()
    width, height = SIZES[picture, layout]
    style = STYLE % {**THEMES[theme], "width": width, "height": height}
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?'
        'family=Archivo:wght@400..700&amp;family=Courier+Prime&amp;display=block">'
        f'<style>{style}</style><body class="{picture} {layout}">{body}</body></html>\n'
    )


def render(chrome: str, html: str, size: tuple[int, int], out: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        page, shot = Path(tmp) / "page.html", Path(tmp) / "shot.png"
        page.write_text(html, encoding="utf-8")
        subprocess.run(
            [
                chrome,
                "--headless=new",
                "--disable-gpu",
                "--hide-scrollbars",
                "--force-device-scale-factor=2",
                "--virtual-time-budget=10000",
                f"--user-data-dir={tmp}/profile",
                f"--window-size={size[0]},{size[1]}",
                f"--screenshot={shot}",
                page.as_uri(),
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )
        shutil.copyfile(shot, out)


def main() -> int:
    parser = argparse.ArgumentParser(description="Render the README pictures.")
    parser.add_argument("--chrome", default=shutil.which("google-chrome") or MAC_CHROME)
    args = parser.parse_args()
    if not Path(args.chrome).exists():
        print(f"Chrome not found at {args.chrome}; pass --chrome", file=sys.stderr)
        return 1
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    def draw(job: tuple[str, str, str]) -> str:
        picture, layout, theme = job
        out = OUT_DIR / f"{picture}-{layout}-{theme}.png"
        render(args.chrome, build_html(*job), SIZES[picture, layout], out)
        return out.name

    with ThreadPoolExecutor(max_workers=3) as pool:
        for name in pool.map(draw, [(*size, theme) for size in SIZES for theme in THEMES]):
            print(name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
