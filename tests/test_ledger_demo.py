"""The demo command must show real refusals, and must not call a broken boundary safe."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from receipts.ledger import __main__ as cli
from receipts.ledger import demo
from receipts.ledger.client import OwnerLedger
from tests.ledger_fixtures import Database

README = Path(__file__).resolve().parents[1] / "README.md"


@pytest.fixture
def server(database: Database) -> None:
    """These start their own Postgres, because the demo refuses to use one that is running.

    They ask for `database` only to skip with the other Postgres tests: a plain test run must not
    start a server or download an image.
    """
    if not (demo._docker_runs() or (shutil.which("initdb") and shutil.which("pg_ctl"))):
        if os.environ.get("LEDGER_TESTS_REQUIRED"):
            pytest.fail("LEDGER_TESTS_REQUIRED is set but there is no Docker and no initdb")
        pytest.skip("needs Docker, or initdb and pg_ctl on PATH")


def _keep_dsn(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    show = demo.show

    def spy(dsn: str) -> None:
        seen.append(dsn)
        show(dsn)

    monkeypatch.setattr(demo, "show", spy)
    return seen


def test_the_readme_shows_what_the_command_prints(
    server: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = _keep_dsn(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["receipts.ledger", "demo"])
    cli.main()
    readme = README.read_text(encoding="utf-8")
    block = readme.split("<!-- demo:start -->\n```text\n")[1].split("```\n<!-- demo:end -->")[0]
    first, _, printed = capsys.readouterr().out.partition("\n\n")
    assert "throwaway" in first
    assert printed == block + "\nThe throwaway Postgres is gone.\n"
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(seen[0], connect_timeout=5)


@pytest.mark.parametrize(
    ("grant", "last_step"),
    [
        ("GRANT USAGE ON SCHEMA reviewer TO PUBLIC; GRANT ALL ON reviewer.contacts TO PUBLIC", "1"),
        ("GRANT EXECUTE ON FUNCTION reviewer.approve TO PUBLIC", "2"),
    ],
)
def test_a_broken_boundary_ends_the_demo_and_the_server(
    server: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    grant: str,
    last_step: str,
) -> None:
    seen = _keep_dsn(monkeypatch)
    migrate: Callable[[OwnerLedger], None] = OwnerLedger.migrate

    def loosened(owner: OwnerLedger) -> None:
        migrate(owner)
        owner._conn.execute(grant.encode())

    monkeypatch.setattr(OwnerLedger, "migrate", loosened)
    with pytest.raises(SystemExit, match="The boundary is broken"):
        demo.main()
    out = capsys.readouterr().out
    assert f"\n{last_step}. " in out and f"\n{int(last_step) + 1}. " not in out
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(seen[0], connect_timeout=5)


def test_without_docker_or_postgres_it_says_what_to_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(SystemExit, match="Start Docker, or put"):
        demo.main()


def test_a_failed_setup_command_reports_its_own_error() -> None:
    fail = [sys.executable, "-c", "raise SystemExit('port is taken')"]
    with pytest.raises(SystemExit, match="port is taken"):
        demo._run(fail, {})


def test_docker_installed_but_not_answering_counts_as_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def hang(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired("docker", 20)

    monkeypatch.setattr(shutil, "which", lambda name: name)
    monkeypatch.setattr(subprocess, "run", hang)
    assert not demo._docker_runs()


def test_connection_settings_in_the_shell_do_not_reach_the_demo(
    server: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(demo, "WAIT_SECONDS", 5.0)
    monkeypatch.setenv("PGHOSTADDR", "127.0.0.2")
    monkeypatch.setenv("PGSSLMODE", "require")
    monkeypatch.setenv("PGCHANNELBINDING", "require")
    monkeypatch.setenv("PGSERVICE", "missing")
    monkeypatch.setenv("PGOPTIONS", "-c default_transaction_isolation=serializable")
    demo.main()
    assert "execute_once" in capsys.readouterr().out
    assert os.environ["PGSERVICE"] == "missing"  # put back for whatever runs next


@dataclass
class Started:
    """One real process of a role, as the operating system shows it."""

    command: list[str]
    shown: str  # its arguments and environment, from `ps`
    process: subprocess.Popen[str]
    told: str = field(default="", repr=False)  # its standard input


def _watch(
    monkeypatch: pytest.MonkeyPatch, interfere: Callable[[Started], None] = lambda started: None
) -> tuple[list[Started], list[str]]:
    """Every process that a role gets, and the arguments of every command the demo runs.

    A role's process waits for its login on standard input, so it is still there when `ps` looks.
    """
    roles: list[Started] = []
    commands: list[str] = []
    real: Any = subprocess.Popen

    class Watched(real):  # type: ignore[misc]
        def __init__(self, args: list[str], **kwargs: Any) -> None:
            super().__init__(args, **kwargs)
            commands.append(" ".join(args))
            self.role: Started | None = None
            if args[: len(demo.ROLE_PROCESS)] == demo.ROLE_PROCESS:
                look = ["ps", "eww", "-o", "command=", "-p", str(self.pid)]
                shown = subprocess.run(look, capture_output=True, text=True, check=True).stdout
                self.role = Started(args, shown, self)
                roles.append(self.role)
                interfere(self.role)

        def communicate(self, input: str | None = None, timeout: float | None = None) -> Any:
            if self.role and input:
                self.role.told = input
            return super().communicate(input, timeout)

    monkeypatch.setattr(subprocess, "Popen", Watched)
    return roles, commands


def _nothing_is_left(dsn: str, roles: list[Started]) -> None:
    assert roles and all(role.process.returncode is not None for role in roles)
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(dsn, connect_timeout=5)


def test_each_process_gets_its_own_login_and_no_other(
    server: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = _keep_dsn(monkeypatch)
    root = str(README.parent)
    monkeypatch.setenv("PYTHONPATH", root)
    monkeypatch.setenv("REVIEWER_APPROVER_URL", "left-in-the-shell")
    roles, commands = _watch(monkeypatch)
    demo.main()

    passwords = {"postgres": str(conninfo_to_dict(seen[0])["password"])}
    for role in roles:
        login = conninfo_to_dict(json.loads(role.told)[0])
        passwords[str(login["user"])] = str(login["password"])
    assert passwords.keys() == {"postgres", "demo_intake", "demo_agent", "demo_approver"}
    assert len(set(passwords.values())) == 4

    for role in roles:
        name = role.command[len(demo.ROLE_PROCESS)]
        told = [user for user, password in passwords.items() if password in role.told]
        assert told == [f"demo_{name}"]
        assert f"PYTHONPATH={root}" in role.shown  # so `ps` does show the environment here
        assert "left-in-the-shell" not in role.shown
        assert not [user for user, password in passwords.items() if password in role.shown]
    everywhere = "\n".join([*commands, *capsys.readouterr()])
    assert not [user for user, password in passwords.items() if password in everywhere]
    _nothing_is_left(seen[0], roles)


def test_a_process_gets_systemroot_and_nothing_else_from_a_windows_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Python on Windows cannot open a socket without it. This runs on any system."""
    monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
    monkeypatch.setenv("REVIEWER_APPROVER_URL", "left-in-the-shell")
    look = "import json, os; print(json.dumps({'status': 'ok', 'env': dict(os.environ)}))"
    monkeypatch.setattr(demo, "ROLE_PROCESS", [sys.executable, "-c", look])
    env = demo._ask("agent", "dsn", "look")["env"]
    assert env["SYSTEMROOT"] == r"C:\Windows"
    assert "REVIEWER_APPROVER_URL" not in env


@pytest.mark.parametrize(
    ("call", "step"), [("own_sql", "1"), ("propose", "2"), ("execute", "3"), ("approve", "4")]
)
def test_a_killed_process_ends_the_demo(
    server: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    call: str,
    step: str,
) -> None:
    def kill(started: Started) -> None:
        if started.command[-1] == call:
            started.process.kill()

    seen = _keep_dsn(monkeypatch)
    roles, _ = _watch(monkeypatch, kill)
    with pytest.raises(SystemExit, match=r"process failed with exit code -9"):
        demo.main()
    out = capsys.readouterr().out
    assert f"\n{step}. " in out and f"\n{int(step) + 1}. " not in out
    _nothing_is_left(seen[0], roles)


def test_a_process_that_hangs_ends_the_demo(server: None, monkeypatch: pytest.MonkeyPatch) -> None:
    def freeze(started: Started) -> None:
        started.process.send_signal(signal.SIGSTOP)

    monkeypatch.setattr(demo, "ANSWER_SECONDS", 1.0)
    seen = _keep_dsn(monkeypatch)
    roles, _ = _watch(monkeypatch, freeze)
    with pytest.raises(SystemExit, match="the agent's process gave no answer in 1 seconds"):
        demo.main()
    assert len(roles) == 1
    _nothing_is_left(seen[0], roles)


REFUSED = json.dumps({"status": "refused", "message": "permission denied", "sqlstate": "42501"})


@pytest.mark.parametrize(
    ("program", "message"),
    [
        (f"print({REFUSED!r}, flush=True); raise SystemExit(3)", "failed with exit code 3"),
        ("raise ValueError('broken')", "failed with exit code 1: ValueError: broken"),
        ("", "unexpected answer: ''"),
        ("print('permission denied')", "unexpected answer: 'permission denied"),
        ("print('[\"refused\"]')", "unexpected answer"),
        ("print('{\"status\": null}')", "unexpected answer"),
        (f"print({REFUSED!r} * 2)", "unexpected answer"),
        ("import os; os.write(1, bytes([255]))", "unexpected answer"),
    ],
)
def test_only_a_whole_answer_from_a_process_that_ended_well_counts(
    monkeypatch: pytest.MonkeyPatch, program: str, message: str
) -> None:
    monkeypatch.setattr(demo, "ROLE_PROCESS", [sys.executable, "-c", program])
    with pytest.raises(SystemExit) as failed:
        demo._ask("agent", "", "own_sql")
    assert message in str(failed.value)


def test_an_answer_with_a_part_missing_ends_the_demo(
    server: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    half = 'print(\'{"status": "refused"}\')'
    monkeypatch.setattr(demo, "ROLE_PROCESS", [sys.executable, "-c", half])
    seen = _keep_dsn(monkeypatch)
    roles, _ = _watch(monkeypatch)
    with pytest.raises(SystemExit, match="an answer came without 'message'"):
        demo.main()
    _nothing_is_left(seen[0], roles)


def test_a_login_that_fails_is_reported_without_its_password(database: Database) -> None:
    wrong = make_conninfo(database.agent_dsn, password="not-the-password")
    with pytest.raises(SystemExit, match="process failed with exit code 1") as failed:
        demo._ask("agent", wrong, "read_contact", "ada")
    assert "ledger_test_agent" in str(failed.value)
    assert "not-the-password" not in str(failed.value)


def test_sql_that_fails_for_another_reason_is_not_a_refusal(database: Database) -> None:
    with pytest.raises(SystemExit, match="failed with exit code 1: .*division by zero"):
        demo._ask("agent", database.agent_dsn, "own_sql", "SELECT 1/0", {})


AUTO_APPROVE = """
CREATE FUNCTION public.auto_approve() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO reviewer.approvals (proposal_id, digest, approved_by, expires_at)
    VALUES (NEW.id, reviewer.digest(NEW), 'nobody', clock_timestamp() + interval '1 hour');
    RETURN NEW;
END $$;
CREATE TRIGGER auto_approve AFTER INSERT ON reviewer.proposals
    FOR EACH ROW EXECUTE FUNCTION public.auto_approve();
"""
LOSE_WRITES = """
CREATE FUNCTION public.lose() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN RETURN NULL; END';
CREATE TRIGGER lose BEFORE UPDATE ON reviewer.contacts
    FOR EACH ROW EXECUTE FUNCTION public.lose();
"""


@pytest.mark.parametrize(
    ("change", "step", "message"),
    [
        ("GRANT EXECUTE ON FUNCTION reviewer.approve TO demo_agent", "2", "NOT REFUSED"),
        ("GRANT reviewer_approver TO demo_agent", "2", "NOT REFUSED"),
        (AUTO_APPROVE, "3", "expected denied_without_approval, got execute_once"),
        (LOSE_WRITES, "4", "expected {'name': 'Ada', 'payout_account': 'ACCT-9999'}, got"),
    ],
    ids=["approve granted", "approver group granted", "approves itself", "write is lost"],
)
def test_a_boundary_opened_for_the_agents_login_ends_the_demo(
    server: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: str,
    step: str,
    message: str,
) -> None:
    create: Callable[[OwnerLedger, str, str], str] = OwnerLedger.create_login

    def loosened(owner: OwnerLedger, name: str, group: str) -> str:
        dsn = create(owner, name, group)
        if name == "demo_agent":
            owner._conn.execute(change.encode())
        return dsn

    monkeypatch.setattr(OwnerLedger, "create_login", loosened)
    seen = _keep_dsn(monkeypatch)
    roles, _ = _watch(monkeypatch)
    with pytest.raises(SystemExit) as failed:
        demo.main()
    assert message in str(failed.value) and "The boundary is broken" in str(failed.value)
    out = capsys.readouterr().out
    assert f"\n{step}. " in out and f"\n{int(step) + 1}. " not in out
    _nothing_is_left(seen[0], roles)


# The demo itself, with roles that never answer, so that there is always one to leave behind.
NEVER_ANSWERS = """
import signal, sys
from psycopg.conninfo import conninfo_to_dict
from receipts.ledger import demo

def show(dsn, show=demo.show):
    print("port", conninfo_to_dict(dsn)["port"], flush=True)
    show(dsn)

signal.signal(signal.SIGINT, signal.default_int_handler)  # a background job ignores it
demo.show = show
demo.ROLE_PROCESS = [sys.executable, "-c", "import time; time.sleep(600)"]
demo.main()
"""


def _members(group: int) -> list[str]:
    look = ["ps", "axww", "-o", "pgid=", "-o", "command="]
    shown = subprocess.run(look, capture_output=True, text=True, check=True).stdout
    return [line for line in shown.splitlines() if line.split()[0] == str(group)]


@pytest.mark.parametrize("press", ["ctrl-c", "ctrl-c again and again", "main process only"])
def test_an_interrupt_leaves_nothing_running(server: None, tmp_path: Path, press: str) -> None:
    """This holds once Postgres is up. A second Ctrl-C during `initdb` can leave its folder."""
    main = subprocess.Popen(
        [sys.executable, "-c", NEVER_ANSWERS],
        env=os.environ | {"TMPDIR": str(tmp_path)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert main.stdout is not None
        port = next(line.split()[1] for line in main.stdout if line.startswith("port "))
        deadline = time.monotonic() + 20
        while not any(line.endswith(" agent own_sql") for line in _members(main.pid)):
            assert time.monotonic() < deadline, "no role's process was started"
            time.sleep(0.05)
        if press == "main process only":
            main.send_signal(signal.SIGINT)
        else:
            os.killpg(main.pid, signal.SIGINT)  # as a terminal does
        while press == "ctrl-c again and again" and main.poll() is None:
            time.sleep(0.01)
            with suppress(ProcessLookupError, PermissionError):  # it has just ended
                os.killpg(main.pid, signal.SIGINT)
        _, err = main.communicate(timeout=60)
        if press == "ctrl-c again and again":
            assert main.returncode != 0  # a late one can also cut off the last message
        else:
            assert (main.returncode, err) == (1, "\nstopped\n")
        assert _members(main.pid) == []
        assert list(tmp_path.iterdir()) == []
        with pytest.raises(psycopg.OperationalError, match="refused"):
            psycopg.connect(host="127.0.0.1", port=port, user="postgres", connect_timeout=5)
    finally:
        if main.poll() is None:  # the test failed: let the demo remove its Postgres
            main.send_signal(signal.SIGINT)
            main.communicate(timeout=60)


# A stand-in for Docker that stops answering when it is told to remove the container.
STUCK_DOCKER = """#!/bin/sh
echo "$@" >> "$DOCKER_LOG"
case $1 in
    port) echo 127.0.0.1:1 ;;
    rm) exec sleep 60 ;;
esac
"""
# The demo itself, without a database to ask.
STUCK_CLEAN_UP = """
import signal, sys, time
from receipts.ledger import demo

def show(dsn):
    print("ready", flush=True)
    exec(sys.argv[1])

signal.signal(signal.SIGINT, signal.default_int_handler)  # a background job ignores it
demo._wait = lambda dsn: None
demo.show = show
demo.CLEAN_UP_SECONDS = 1.0
try:
    demo.main()
finally:
    print("ctrl-c works:", signal.getsignal(signal.SIGINT) is signal.default_int_handler)
"""


@pytest.mark.parametrize(
    ("during", "said"),
    [
        ("pass", ""),
        ("raise SystemExit('The boundary is broken.')", "The boundary is broken."),
        ("raise ValueError('a bug')", "ValueError: a bug"),
        ("time.sleep(600)", ""),
    ],
    ids=["all went well", "broken boundary", "unexpected error", "ctrl-c again and again"],
)
def test_a_docker_that_stops_answering_cannot_hang_the_demo(
    tmp_path: Path, during: str, said: str
) -> None:
    docker, log = tmp_path / "docker", tmp_path / "log"
    docker.write_text(STUCK_DOCKER)
    docker.chmod(0o755)
    path = f"{tmp_path}{os.pathsep}{os.environ['PATH']}"
    main = subprocess.Popen(
        [sys.executable, "-c", STUCK_CLEAN_UP, during],
        env=os.environ | {"PATH": path, "DOCKER_LOG": str(log)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert main.stdout is not None
        while "ready" not in main.stdout.readline():
            assert main.poll() is None
        deadline = time.monotonic() + 15
        while "sleep" in during and main.poll() is None and time.monotonic() < deadline:
            with suppress(ProcessLookupError, PermissionError):  # it has just ended
                os.killpg(main.pid, signal.SIGINT)
            time.sleep(0.01)
        out, err = main.communicate(timeout=15)
    finally:
        main.kill()
    calls = log.read_text().splitlines()
    name = next(call for call in calls if call.startswith("run ")).split("--name ")[1].split()[0]
    assert main.returncode != 0
    assert f"docker rm -f -v {name}\n" in err
    assert said in err
    assert "is gone" not in out
    if "sleep" not in during:  # a late Ctrl-C can cut off this line
        assert "ctrl-c works: True" in out
    assert 0 < demo.CLEAN_UP_SECONDS <= 60  # the program above sets a shorter one


# Stand-ins for the clean-up commands. A test sets what each one does.
FAILING_DOCKER = """#!/bin/sh
echo "$@" >> "$DOCKER_LOG"
case "$*" in
    "ps -q") eval "$DOCKER_RUNS" ;;
    ps*) eval "$DOCKER_LISTS" ;;
    port*) echo 127.0.0.1:1 ;;
    rm*) echo "no permission to remove it" >&2; exit 1 ;;
esac
"""
FAILING_INITDB = """#!/bin/sh
mkdir "$2"
"""
FAILING_PG_CTL = """#!/bin/sh
for last; do :; done
case $last in
    stop) echo "the server does not stop" >&2; exit "$STOP" ;;
    status) exit "$STATUS" ;;
esac
"""


def _demo_with_stand_ins(
    tmp_path: Path, during: str, **does: str
) -> tuple[subprocess.CompletedProcess[str], list[Path]]:
    """Run the demo with them. Also returns the folders that it left."""
    commands, folders = tmp_path / "bin", tmp_path / "folders"
    commands.mkdir()
    folders.mkdir()
    scripts = {"docker": FAILING_DOCKER, "initdb": FAILING_INITDB, "pg_ctl": FAILING_PG_CTL}
    for name, script in scripts.items():
        (commands / name).write_text(script)
        (commands / name).chmod(0o755)
    env = {
        "PATH": f"{commands}{os.pathsep}{os.environ['PATH']}",
        "TMPDIR": str(folders),
        "DOCKER_LOG": str(tmp_path / "log"),
    }
    done = subprocess.run(
        [sys.executable, "-c", STUCK_CLEAN_UP, during],
        env=os.environ | env | does,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return done, list(folders.glob("ledger-demo-*"))


# What happens before the clean-up, and what the user must be told about it.
EARLIER = pytest.mark.parametrize(
    ("during", "said"),
    [
        ("pass", ""),
        ("raise SystemExit('The boundary is broken.')", "The boundary is broken."),
        ("raise ValueError('a bug')", "ValueError: a bug"),
    ],
    ids=["all went well", "broken boundary", "unexpected error"],
)


@EARLIER
@pytest.mark.parametrize(
    "lists", ["echo 0a1b2c3d", "exit 1", "exec sleep 60"], ids=["listed", "error", "no answer"]
)
def test_a_container_that_may_be_left_is_an_error(
    tmp_path: Path, lists: str, during: str, said: str
) -> None:
    done, _ = _demo_with_stand_ins(tmp_path, during, DOCKER_RUNS="", DOCKER_LISTS=lists)
    calls = (tmp_path / "log").read_text().splitlines()
    name = next(call for call in calls if call.startswith("run ")).split("--name ")[1].split()[0]
    assert done.returncode != 0
    assert f"The container {name} may still be there." in done.stderr
    assert f"  docker rm -f -v {name}\n" in done.stderr
    assert said in done.stderr
    assert "is gone" not in done.stdout


def test_a_container_that_is_already_gone_is_no_error(tmp_path: Path) -> None:
    done, _ = _demo_with_stand_ins(tmp_path, "pass", DOCKER_RUNS="", DOCKER_LISTS="")
    assert (done.returncode, done.stderr) == (0, "")
    assert "The throwaway Postgres is gone." in done.stdout


@EARLIER
@pytest.mark.parametrize("status", ["0", "1"], ids=["still running", "unknown"])
def test_a_local_postgres_that_may_still_run_is_an_error(
    tmp_path: Path, status: str, during: str, said: str
) -> None:
    done, left = _demo_with_stand_ins(
        tmp_path, during, DOCKER_RUNS="exit 1", STOP="1", STATUS=status
    )
    assert done.returncode != 0
    [folder] = left  # pg_ctl needs it to stop the server
    assert "the server does not stop" in done.stderr
    assert f"  pg_ctl -D {folder}/data -m immediate -w stop\n" in done.stderr
    assert f"  rm -rf {folder}\n" in done.stderr
    assert said in done.stderr
    assert "is gone" not in done.stdout


@pytest.mark.parametrize("status", ["3", "4"], ids=["not running", "no data folder"])
def test_a_local_postgres_that_had_already_stopped_is_no_error(tmp_path: Path, status: str) -> None:
    done, left = _demo_with_stand_ins(
        tmp_path, "pass", DOCKER_RUNS="exit 1", STOP="1", STATUS=status
    )
    assert (done.returncode, done.stderr, left) == (0, "", [])
    assert "The throwaway Postgres is gone." in done.stdout


FIND_FOLDER = "import os, pathlib; [f] = pathlib.Path(os.environ['TMPDIR']).glob('ledger-demo-*')\n"


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root may remove it")
@EARLIER
def test_a_folder_that_cannot_be_removed_is_an_error(
    tmp_path: Path, during: str, said: str
) -> None:
    lock = "(f / 'data' / 'file').touch(); (f / 'data').chmod(0o500)\n"
    done, left = _demo_with_stand_ins(
        tmp_path, FIND_FOLDER + lock + during, DOCKER_RUNS="exit 1", STOP="0"
    )
    [folder] = left
    (folder / "data").chmod(0o700)
    assert done.returncode != 0
    assert f"  rm -rf {folder}\n" in done.stderr
    assert "pg_ctl" not in done.stderr
    assert said in done.stderr
    assert "is gone" not in done.stdout


def test_a_folder_that_is_already_gone_is_no_error(tmp_path: Path) -> None:
    during = FIND_FOLDER + "demo.shutil.rmtree(f)"
    done, left = _demo_with_stand_ins(tmp_path, during, DOCKER_RUNS="exit 1", STOP="1", STATUS="4")
    assert (done.returncode, done.stderr, left) == (0, "", [])
    assert "The throwaway Postgres is gone." in done.stdout
