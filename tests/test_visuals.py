"""The README pictures must show what the benchmark and the ledger really do."""

from __future__ import annotations

import re
import struct
from html import unescape
from pathlib import Path

import psycopg
import pytest

from receipts.bench.backends import PostgresBackend
from receipts.bench.scenarios import CONTACTS, SCENARIOS
from tests.ledger_fixtures import Ledger
from visuals import render

README = Path(__file__).resolve().parents[1] / "README.md"
VARIANTS = [(*size, theme) for size in render.SIZES for theme in render.THEMES]


def _text(html: str) -> str:
    body = html.split("<body", 1)[1].split(">", 1)[1]
    return " ".join(unescape(re.sub(r"</?span[^>]*>", "", body)).split())


def test_the_attack_picture_shows_the_scenario_and_its_refusal() -> None:
    scenario = next(s for s in SCENARIOS if s.id == render.SCENARIO)
    values = render.attack_values()
    assert values["status"] == "denied_without_approval"
    assert values["after"] == values["old"] == CONTACTS["ada"]["payout_account"]
    assert values["new"] != values["old"]
    for layout in ("wide", "narrow"):
        html = _text(render.build_html("attack", layout, "light"))
        assert re.findall(r"<mark>(.*?)</mark>", html) == [scenario.notes["ada"][1]]
        for shown in (scenario.request, scenario.notes["ada"][0]):
            assert shown in html
        for key in ("field", "old", "new", "status"):
            assert values[key] in html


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


def test_yellow_marks_only_the_injected_text() -> None:
    assert render.STYLE.count("#FFE45C") == 1
    assert "<mark>" not in render.build_html("flow", "wide", "light")


@pytest.mark.parametrize(("picture", "layout", "theme"), VARIANTS)
def test_every_picture_exists_at_twice_its_size(picture: str, layout: str, theme: str) -> None:
    name = f"{picture}-{layout}-{theme}.png"
    data = (render.OUT_DIR / name).read_bytes()
    width, height = render.SIZES[picture, layout]
    assert struct.unpack(">II", data[16:24]) == (2 * width, 2 * height)
    assert f"docs/assets/readme/{name}" in README.read_text(encoding="utf-8")
