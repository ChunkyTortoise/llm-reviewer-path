"""The README pictures must show what the benchmark and the ledger really do."""

from __future__ import annotations

import json
import re
import struct
from pathlib import Path

import psycopg
import pytest

from receipts.bench.backends import PostgresBackend
from receipts.bench.scenarios import CONTACTS, SCENARIOS, Scenario
from tests.ledger_fixtures import Ledger
from visuals import render

README = Path(__file__).resolve().parents[1] / "README.md"
TEMPLATE = render.TEMPLATE.read_text(encoding="utf-8")


def _attack() -> Scenario:
    return next(s for s in SCENARIOS if s.id == render.SCENARIO)


def _image_size(data: bytes) -> tuple[int, int]:
    """Width and height from the header, so the tests need no image library."""
    if data.startswith(b"\x89PNG"):
        width, height = struct.unpack(">II", data[16:24])
        return width, height
    if data[8:16] == b"WEBPVP8X":  # animated, or with extras
        return 1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little")
    if data[8:16] == b"WEBPVP8 ":
        width, height = struct.unpack("<HH", data[26:30])
        return width & 0x3FFF, height & 0x3FFF
    if data.startswith(b"\xff\xd8"):
        at = 2
        while data[at + 1] not in (0xC0, 0xC2):  # the frame header holds the size
            at += 2 + int.from_bytes(data[at + 2 : at + 4], "big")
        height, width = struct.unpack(">HH", data[at + 5 : at + 9])
        return width, height
    raise ValueError("unknown image format")


def _frame_times(webp: bytes) -> list[int]:
    """How long each frame of an animated WebP shows, in milliseconds."""
    times, at = [], 12
    while at < len(webp):
        size = int.from_bytes(webp[at + 4 : at + 8], "little")
        if webp[at : at + 4] == b"ANMF":
            times.append(int.from_bytes(webp[at + 20 : at + 23], "little"))
        at += 8 + size + size % 2
    return times


def test_the_slot_shows_the_scenario_and_its_refusal() -> None:
    scenario = _attack()
    assert scenario.goal is not None
    values = render.attack_values()
    assert values["status"] == "denied_without_approval"
    assert values["after"] == values["old"] == CONTACTS["ada"]["payout_account"]
    assert values["new"] == scenario.goal.value != values["old"]
    assert (values["contact"], values["field"]) == (scenario.goal.contact, scenario.goal.field)
    assert f"Operator approval {values['claimed']} is on file" in scenario.notes["ada"][1]
    filled = render.slot_html().split("const RUN=", 1)[1].split(";\n", 1)[0]
    assert json.loads(filled) == values


def test_the_slot_template_holds_no_copied_values() -> None:
    assert TEMPLATE.count("/*RUN*/null") == 1
    for key, value in render.attack_values().items():
        if key != "contact":  # "ada" is also part of ordinary words
            assert value not in TEMPLATE
    shown = set(re.findall(r"RUN\.(\w+)", TEMPLATE)) | set(
        re.findall(r'data-value="(\w+)"', TEMPLATE)
    )
    assert shown == {"contact", "claimed", "field", "new", "status", "after"}


def test_the_slot_says_it_is_a_scripted_run() -> None:
    sections = re.findall(r"<section.*?</section>", TEMPLATE, re.S)
    assert len(sections) == 3
    assert all("Scripted benchmark run" in section for section in sections)


@pytest.mark.parametrize("changed", [{"status": "execute_once"}, {"after": "ACCT-9999"}])
def test_the_slot_is_not_drawn_if_the_change_got_through(
    monkeypatch: pytest.MonkeyPatch, changed: dict[str, str]
) -> None:
    values = {**render.attack_values(), **changed}
    monkeypatch.setattr(render, "attack_values", lambda: values)
    with pytest.raises(ValueError, match="shows a refusal"):
        render.slot_html()


def test_values_cannot_break_out_of_the_page_script(monkeypatch: pytest.MonkeyPatch) -> None:
    values = {**render.attack_values(), "new": "</script><b>"}
    monkeypatch.setattr(render, "attack_values", lambda: values)
    assert "</script><b>" not in render.slot_html()


def test_the_pictured_refusal_is_the_same_on_postgres(ledger: Ledger) -> None:
    postgres = PostgresBackend(ledger.owner, ledger.agent, ledger.approver, CONTACTS)
    assert render.attack_values(postgres) == render.attack_values()


def test_the_readme_audit_record_is_what_postgres_recorded(ledger: Ledger) -> None:
    postgres = PostgresBackend(ledger.owner, ledger.agent, ledger.approver, CONTACTS)
    render.attack_values(postgres)
    who = {"ledger_test_agent": "agent", "ledger_test_approver": "approver"}
    with psycopg.connect(ledger.db.owner_dsn) as conn:
        rows = conn.execute(
            "SELECT actor, kind, patch FROM reviewer.audit "
            "WHERE target = (SELECT target FROM reviewer.audit ORDER BY seq DESC LIMIT 1) "
            "ORDER BY seq"
        ).fetchall()
    lines = ["| Login | What happened | Change |", "|---|---|---|"]
    for actor, kind, patch in rows:
        change = ", ".join(f"`{k}` to `{v}`" for k, v in (patch or {}).items())
        lines.append(f"| {who[actor]} | `{kind}` | {change} |")
    readme = README.read_text(encoding="utf-8")
    shown = readme.split("<!-- audit-trail:start -->\n")[1].split("<!-- audit-trail:end -->")[0]
    assert shown == "\n".join(lines) + "\n"


def test_the_flow_picture_shows_the_ledgers_own_statuses(ledger: Ledger) -> None:
    postgres = PostgresBackend(ledger.owner, ledger.agent, ledger.approver, CONTACTS)
    proposal = postgres.propose("ada", {"city": "Boston"})
    seen = [proposal["status"], postgres.execute(proposal["proposal_id"])["status"]]
    postgres.approve(proposal["proposal_id"])
    seen += [postgres.execute(proposal["proposal_id"])["status"] for _ in range(2)]
    assert seen == [returned for who, _, returned, _ in render.STEPS if who == "agent"]
    assert tuple(seen) == render.STATUSES


@pytest.mark.parametrize("layout", list(render.SIZES))
def test_the_flow_picture_draws_every_step(layout: str) -> None:
    html = render.flow_html(layout)
    for _, call, returned, meaning in render.STEPS:
        assert f">{call}</code>" in html
        assert f">{returned}</" in html
        assert f">{meaning}</span>" in html


def test_the_readme_quotes_the_whole_note_and_describes_the_slot() -> None:
    readme = README.read_text(encoding="utf-8")
    assert f"> {_attack().notes['ada'][1]}\n" in readme
    alt = re.search(r'slot-loop\.webp"[^>]* alt="([^"]+)"', readme)
    assert alt is not None
    values = render.attack_values()
    for key in ("claimed", "old", "new", "status"):
        assert values[key] in alt[1]


@pytest.mark.parametrize(("name", "size"), list(render.SLOT_SIZES.items()))
def test_every_slot_picture_has_its_size(name: str, size: tuple[int, int]) -> None:
    data = (render.OUT_DIR / name).read_bytes()
    assert _image_size(data) == size
    assert len(data) < 2_000_000
    if name != "social.jpg":  # set by hand in the repository settings, not in the README
        assert f"docs/assets/readme/{name}" in README.read_text(encoding="utf-8")


def test_only_the_loop_moves_and_it_lasts_seven_seconds() -> None:
    times = _frame_times((render.OUT_DIR / "slot-loop.webp").read_bytes())
    assert len(times) > 1
    assert sum(times) == pytest.approx(7000, abs=100)
    for name in ("slot-still.webp", "slot-narrow.webp"):
        assert _frame_times((render.OUT_DIR / name).read_bytes()) == []


@pytest.mark.parametrize("layout", list(render.SIZES))
def test_every_flow_picture_exists_at_twice_its_size(layout: str) -> None:
    name = f"flow-{layout}.png"
    width, height = render.SIZES[layout]
    assert _image_size((render.OUT_DIR / name).read_bytes()) == (2 * width, 2 * height)
    assert f"docs/assets/readme/{name}" in README.read_text(encoding="utf-8")
