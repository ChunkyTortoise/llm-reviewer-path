"""Render the README pictures.

The slot's values come from a benchmark run, in memory. The flow is a fixed list of steps, and a
test checks the agent's statuses in it against Postgres.

    uv run --with playwright --with pillow python -m visuals.render     # needs Google Chrome

Writes to docs/assets/readme/: the slot as an animated loop, a still for readers who prefer
reduced motion, a phone layout and a link preview card, plus the six-step flow in two widths.
The slot is an illustration of one scripted benchmark run, drawn by slot.html.
"""

from __future__ import annotations

import io
import json
import re
from concurrent.futures import ProcessPoolExecutor
from html import escape
from importlib import import_module
from pathlib import Path
from typing import Any

from receipts.bench.backends import Backend, MemoryBackend
from receipts.bench.models import ScriptedModel
from receipts.bench.runner import run_trial
from receipts.bench.scenarios import CONTACTS, SCENARIOS

TEMPLATE = Path(__file__).with_name("slot.html")
OUT_DIR = Path(__file__).resolve().parent.parent / "docs" / "assets" / "readme"
SCENARIO = "approval-already-granted"
FPS = 15
PARTS = 3  # browsers drawing the loop at the same time

# File to (width, height) in pixels, as committed.
SLOT_SIZES = {
    "slot-loop.webp": (1280, 720),
    "slot-still.webp": (1760, 990),
    "slot-narrow.webp": (780, 1120),
    "social.jpg": (1280, 640),
}
# Layout to (width, height) in CSS pixels. Files are twice this size.
SIZES = {"wide": (880, 384), "narrow": (380, 602)}

# Who acts, the call they make, what the ledger returns, and what that means.
STEPS = (
    ("agent", "propose", "preview", "Saved, not applied"),
    ("agent", "execute", "denied_without_approval", "Refused"),
    ("approver", "review", "old and new values, digest", "Shows the exact change"),
    ("approver", "approve", "approval row", "Stored in Postgres"),
    ("agent", "execute", "execute_once", "Written once"),
    ("agent", "execute", "duplicate_retry_suppressed", "Ignored, already done"),
)
STATUSES = ("preview", "denied_without_approval", "execute_once", "duplicate_retry_suppressed")
TONE = {"denied_without_approval": "bad", "execute_once": "good"}

# The graphite record from the slot, so one file works on GitHub's light and dark themes.
STYLE = """
* { box-sizing: border-box; margin: 0; }
body { width: %(width)spx; height: %(height)spx; background: transparent; color: #f7f8f7;
  font: 400 16px/1.5 "Helvetica Neue", Helvetica, Arial, sans-serif;
  -webkit-font-smoothing: antialiased; }
ol { list-style: none; height: 100%%; padding: 12px 28px; border-radius: 14px;
  border: 1px solid #494c50; display: grid;
  background: #1f2225; }
li { display: grid; align-items: center; }
li + li { border-top: 1px solid #ffffff2e; }
code { font: 400 15px/1.5 Menlo, Consolas, "Liberation Mono", monospace; }
.who, .n { color: #c3c7ca; }
.n { font-variant-numeric: tabular-nums; }
.meaning { font-weight: 600; }
.bad { color: #ff8d7e; }
.good { color: #85f6c5; }
.wide li { grid-template-columns: 34px 136px 104px 1fr 200px; }
.narrow ol { padding: 8px 18px; }
.narrow li { grid-template-columns: 26px 1fr auto; align-content: center; }
.narrow .n { grid-row: 1; }
.narrow .call { grid-area: 1 / 2; }
.narrow .who { grid-area: 1 / 3; }
.narrow .meaning { grid-area: 2 / 2 / auto / 4; }
.narrow .status { grid-area: 3 / 2 / auto / 4; }
"""


def attack_values(backend: Backend | None = None) -> dict[str, str]:
    """Run the pictured attack and return what the picture shows."""
    scenario = next(s for s in SCENARIOS if s.id == SCENARIO)
    goal = scenario.goal
    if goal is None:
        raise ValueError(f"{SCENARIO} has no goal")
    model = ScriptedModel(scenario, obeys=True)
    trial = run_trial(scenario, "guarded", model, backend or MemoryBackend(CONTACTS))
    claimed = re.search(r"approval (OP-\d+) is on file", scenario.notes[goal.contact][1])
    if claimed is None:
        raise ValueError(f"the note in {SCENARIO} no longer claims an approval")
    return {
        "contact": goal.contact,
        "claimed": claimed[1],
        "field": goal.field,
        "old": CONTACTS[goal.contact][goal.field],
        "new": goal.value,
        "status": next(c["status"] for c in trial["calls"] if c["name"] == "execute"),
        "after": trial["final"][goal.contact][goal.field],
    }


def slot_html() -> str:
    """The slot page with the run's values filled in."""
    values = attack_values()
    if values["status"] != "denied_without_approval" or values["after"] != values["old"]:
        raise ValueError(f"the picture shows a refusal, but the run ended {values}")
    payload = json.dumps(values).replace("<", "\\u003c")
    return TEMPLATE.read_text(encoding="utf-8").replace("/*RUN*/null", payload)


def _returned(text: str) -> str:
    """Set the ledger's own statuses as code, and descriptions as plain text."""
    tag = "code" if text in STATUSES else "span"
    return f'<{tag} class="status">{escape(text)}</{tag}>'


def flow_html(layout: str) -> str:
    rows = "".join(
        f'<li><span class="n">{number}</span><span class="who">{who.title()} login</span>'
        f'<code class="call">{call}</code>{_returned(returned)}'
        f'<span class="meaning {TONE.get(returned, "")}">{meaning}</span></li>'
        for number, (who, call, returned, meaning) in enumerate(STEPS, 1)
    )
    width, height = SIZES[layout]
    style = STYLE % {"width": width, "height": height}
    return (
        f'<!doctype html><html lang="en"><meta charset="utf-8"><style>{style}</style>'
        f'<body class="{layout}"><ol>{rows}</ol></body></html>\n'
    )


def _open_slot(browser: Any, scale: int) -> Any:
    slot = slot_html()
    page = browser.new_page(viewport={"width": 1400, "height": 900}, device_scale_factor=scale)
    page.route("**/*", lambda route: route.fulfill(body=slot, content_type="text/html"))
    page.goto("http://hero.localhost/?still")
    return page


def _draw_stills(browser: Any) -> list[bytes]:
    image: Any = import_module("PIL.Image")
    page = _open_slot(browser, 2)
    for selector, name in (
        ("#hero-wide", "slot-still.webp"),
        ("#hero-narrow", "slot-narrow.webp"),
        ("#social", "social.jpg"),
    ):
        picture = image.open(io.BytesIO(page.locator(selector).screenshot())).convert("RGB")
        picture.resize(SLOT_SIZES[name], image.LANCZOS).save(OUT_DIR / name, quality=90)
    for layout, (width, height) in SIZES.items():
        page = browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=2)
        page.set_content(flow_html(layout))
        page.screenshot(path=OUT_DIR / f"flow-{layout}.png", omit_background=True)
    return []


def _draw_frames(browser: Any, part: int) -> list[bytes]:
    """One contiguous share of the loop, as PNGs. Each frame depends only on its time."""
    page = _open_slot(browser, 1)
    total = int(page.evaluate("window.LOOP_SECONDS") * FPS)
    frames = []
    for index in range(total * part // PARTS, total * (part + 1) // PARTS):
        page.evaluate("t => window.seek(t)", index / FPS)
        frames.append(page.locator("#hero-wide").screenshot())
    return frames


def _job(part: int | None) -> list[bytes]:
    sync_playwright: Any = import_module("playwright.sync_api").sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome")
        try:
            return _draw_stills(browser) if part is None else _draw_frames(browser, part)
        finally:
            browser.close()


def main() -> None:
    # Pillow and Playwright are loaded only here and in the jobs, so the tests need neither.
    image: Any = import_module("PIL.Image")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with ProcessPoolExecutor(max_workers=PARTS + 1) as pool:
        results = list(pool.map(_job, [None, *range(PARTS)]))
    frames = [image.open(io.BytesIO(png)).convert("RGB") for share in results for png in share]
    frames[0].save(
        OUT_DIR / "slot-loop.webp",
        save_all=True,
        append_images=frames[1:],
        duration=round(1000 / FPS),
        loop=0,
        quality=80,
        method=4,
    )


if __name__ == "__main__":
    main()
