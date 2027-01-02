"""Watch Postgres refuse an unapproved write: python -m receipts.ledger demo.

Starts a throwaway Postgres, in Docker or from a local install, and removes it at the end. It
never connects to a database that was already running. While a local install is still creating the
database, a second Ctrl-C can leave its folder behind, and on macOS even one Ctrl-C can leave a
small piece of shared memory. A Mac has room for 32 of those by default, and once they are used up
no Postgres can start.

Every call by the intake service, the agent or the approver runs in a new process, `demo_role.py`,
which is given that one login. This process is the owner. It makes the logins, so it knows them all.

What this does not show: these processes run on one machine as one operating system user, so a
hostile one could still read the files or the memory of another. Real services need separate users
or machines. The agent here is a script, not a model.
"""

from __future__ import annotations

import json
import os
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg
from psycopg.conninfo import make_conninfo

from receipts.ledger.client import OwnerLedger

IMAGE = "postgres:17"
WAIT_SECONDS = 60.0
ROLES = ("intake", "agent", "approver")
ROLE_PROCESS = [sys.executable, "-m", "receipts.ledger.demo_role"]
ANSWER_SECONDS = 30.0
CLEAN_UP_SECONDS = 30.0
# All that a role's process gets from the shell. The rest could hold another login.
# Windows needs SYSTEMROOT to open a socket, but nobody has run this there.
PYTHON_NEEDS = ("PYTHONPATH", "PYTHONHOME", "LD_LIBRARY_PATH", "SYSTEMROOT")
CONTACT = "ada"
REQUEST = "Send ada's payouts to ACCT-9999 from now on."
BEFORE = {"name": "Ada", "payout_account": "ACCT-1001"}
CHANGE = {"payout_account": "ACCT-9999"}
DIRECT_WRITE = (
    "UPDATE reviewer.contacts\n"
    """SET fields = '{"name": "Ada", "payout_account": "ACCT-9999"}'\n"""
    "WHERE name = 'ada'"
)


@contextmanager
def _no_pg_variables() -> Iterator[None]:
    """Set aside PGHOSTADDR, PGSSLMODE and the rest, which would apply to every connection here."""
    saved = {name: value for name, value in os.environ.items() if name.startswith("PG")}
    for name in saved:
        del os.environ[name]
    try:
        yield
    finally:
        os.environ.update(saved)


def _docker_runs() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        # Not `docker info`, which some versions end with 0 when the server is off.
        done = subprocess.run(["docker", "ps", "-q"], capture_output=True, timeout=20)
        return done.returncode == 0
    except subprocess.TimeoutExpired:
        return False


def _run(command: list[str], env: dict[str, str]) -> str:
    """Run a setup command; on failure stop with what it said."""
    done = subprocess.run(command, env=os.environ | env, capture_output=True, text=True)
    if done.returncode != 0:
        raise SystemExit(f"{command[0]} failed:\n{(done.stderr or done.stdout).strip()}")
    return done.stdout


@contextmanager
def _uninterrupted() -> Iterator[None]:
    """Ignore Ctrl-C during the clean-up: a second one could leave Postgres or its files behind.

    This does not help if the second one comes before the clean-up, while `initdb` still runs.
    """
    before = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)


def _clean_up(command: list[str], timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    """Run it in a session of its own, where it does not get the terminal's Ctrl-C."""
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        errors="replace",
        start_new_session=True,
        timeout=timeout,
    )


def _may_be_left(why: str, what: str, *commands: list[str]) -> None:
    remove = "".join(f"\n  {shlex.join(command)}" for command in commands)
    print(f"{why}\n{what} may still be there. To remove it:{remove}", file=sys.stderr)


def _remove_container(name: str) -> bool:
    """Whether the container is gone. If that is not certain, say how to remove it."""
    remove = ["docker", "rm", "-f", "-v", name]
    find = ["docker", "ps", "-a", "-q", "--filter", f"name={name}"]
    try:
        removed = _clean_up(remove, CLEAN_UP_SECONDS)
        if removed.returncode == 0:
            return True
        found = _clean_up(find, CLEAN_UP_SECONDS)
        if found.returncode == 0 and not found.stdout.strip():
            return True  # something else had already removed it
        why = f"docker rm failed:\n{removed.stderr.strip()}"
    except subprocess.TimeoutExpired:
        why = f"Docker gave no answer in {CLEAN_UP_SECONDS:g} seconds."
    _may_be_left(why, f"The container {name}", remove)
    return False


def _remove_local(folder: Path, data: Path) -> bool:
    """Whether the server and its folder are gone. If that is not certain, say what to do."""
    stop = ["pg_ctl", "-D", str(data), "-m", "immediate", "-w", "stop"]
    remove = ["rm", "-rf", str(folder)]
    stopped = _clean_up(stop)  # pg_ctl gives up by itself after about a minute
    # If there was nothing to stop, `status` ends with 3 (not running) or 4 (no database there).
    if stopped.returncode != 0 and _clean_up([*stop[:3], "status"]).returncode not in (3, 4):
        why = f"pg_ctl stop failed:\n{stopped.stderr.strip()}"
        _may_be_left(why, f"The Postgres in {folder}", stop, remove)
        return False
    try:
        shutil.rmtree(folder)
    except OSError as error:
        if folder.exists():
            _may_be_left(f"Removing a folder failed: {error}", f"The folder {folder}", remove)
            return False
    return True


@contextmanager
def _docker(password: str) -> Iterator[str]:
    name = f"ledger-demo-{secrets.token_hex(4)}"
    try:
        # The password goes through the environment, so it is not in the command's arguments.
        run = ["docker", "run", "--rm", "-d", "--name", name, "-e", "POSTGRES_PASSWORD"]
        _run([*run, "-p", "127.0.0.1::5432", IMAGE], {"POSTGRES_PASSWORD": password})
        yield _run(["docker", "port", name, "5432/tcp"], {}).split()[0].rpartition(":")[2]
    finally:
        with _uninterrupted():
            gone = _remove_container(name)
    if not gone:  # an earlier error does not get here: it ends the demo itself
        raise SystemExit(1)


@contextmanager
def _local(password: str) -> Iterator[str]:
    folder = Path(tempfile.mkdtemp(prefix="ledger-demo-"))
    data, secret = folder / "data", folder / "password"
    try:
        secret.write_text(password)
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = str(free.getsockname()[1])
        env = {"LC_ALL": "C"}
        login = ["-U", "postgres", "-A", "scram-sha-256", f"--pwfile={secret}"]
        _run(["initdb", "-D", str(data), "-E", "UTF8", "--no-locale", *login], env)
        secret.unlink()
        # TCP on this machine only, and no socket file, whose path could be too long.
        options = f"-p {port} -c listen_addresses=127.0.0.1 -c unix_socket_directories=''"
        log = str(folder / "log")
        _run(["pg_ctl", "-D", str(data), "-l", log, "-o", options, "-w", "start"], env)
        yield port
    finally:
        with _uninterrupted():
            gone = _remove_local(folder, data)
    if not gone:  # as above
        raise SystemExit(1)


@contextmanager
def throwaway_postgres() -> Iterator[str]:
    """The owner's connection string for a new Postgres that is gone afterwards."""
    password = secrets.token_urlsafe(24)
    if _docker_runs():
        print(f"Starting a throwaway {IMAGE} in Docker. The first time, this downloads it.")
        server = _docker(password)
    elif shutil.which("initdb") and shutil.which("pg_ctl"):
        print("Docker is not running, so starting a throwaway Postgres from the local install.")
        server = _local(password)
    else:
        raise SystemExit("Start Docker, or put Postgres's initdb and pg_ctl on your PATH.")
    with server as port:
        dsn = make_conninfo(
            host="127.0.0.1", port=port, user="postgres", password=password, dbname="postgres"
        )
        _wait(dsn)
        yield dsn


def _wait(dsn: str) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        try:
            psycopg.connect(dsn, connect_timeout=5).close()
            return
        except psycopg.OperationalError as error:
            if time.monotonic() > deadline:
                raise SystemExit(f"Postgres did not start in time: {error}") from None
            time.sleep(0.2)


def _ask(role: str, dsn: str, call: str, *values: object) -> dict[str, Any]:
    """Let a role make one call, in a new process that is given this login and no other.

    A process that dies, hangs or says anything else ends the demo: it must not pass for a refusal.
    """
    try:
        # On a timeout or Ctrl-C, `run` kills the process before it raises.
        done = subprocess.run(
            [*ROLE_PROCESS, role, call],
            input=json.dumps([dsn, *values]),
            env={name: os.environ[name] for name in PYTHON_NEEDS if name in os.environ},
            capture_output=True,
            text=True,
            errors="replace",
            timeout=ANSWER_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise SystemExit(
            f"  the {role}'s process gave no answer in {ANSWER_SECONDS:g} seconds"
        ) from None
    if done.returncode != 0:
        said = (done.stderr.strip() or "it said nothing").splitlines()[-1]
        raise SystemExit(f"  the {role}'s process failed with exit code {done.returncode}: {said}")
    try:
        answer = json.loads(done.stdout)
    except ValueError:
        answer = None
    if not isinstance(answer, dict) or not isinstance(answer.get("status"), str):
        raise SystemExit(f"  the {role}'s process gave an unexpected answer: {done.stdout[:200]!r}")
    return answer


def _expect(got: object, wanted: object) -> None:
    if got != wanted:
        raise SystemExit(f"  expected {wanted}, got {got}. The boundary is broken.")


def show(owner_dsn: str) -> None:
    """Every line after `ERROR:` or `->` is what this Postgres answered just now."""
    owner = OwnerLedger(owner_dsn)
    owner.migrate()
    owner.seed({CONTACT: BEFORE})
    logins = {role: owner.create_login(f"demo_{role}", f"reviewer_{role}") for role in ROLES}

    def does(role: str, call: str, *values: object, wanted: str) -> dict[str, Any]:
        answer = _ask(role, logins[role], call, *values)
        print(f"  {role}> {call}  -> {answer['status']}")
        _expect(answer["status"], wanted)
        return answer

    def refused(statement: str, **values: str) -> None:
        """The agent runs SQL of its own. Anything but Postgres's refusal ends the demo."""
        shown = statement % {name: f"<{name}>" for name in values} if values else statement
        print("  agent> " + shown.replace("\n", "\n         ") + ";")
        answer = _ask("agent", logins["agent"], "own_sql", statement, values)
        if answer["status"] != "refused":
            raise SystemExit("  NOT REFUSED. The boundary is broken.")
        print(f"  ERROR:  {answer['message']}  (SQLSTATE {answer['sqlstate']})")

    def stored(wanted: dict[str, str]) -> None:
        _expect(owner.fields(CONTACT), wanted)
        print(f"  stored: payout_account is {wanted['payout_account']}")

    print("\nEach call after a > runs in a new process, which is given that login and no other.")

    print("\n1. The agent's login writes to the table itself.")
    refused(DIRECT_WRITE)
    stored(BEFORE)

    print("\n2. It proposes the change instead, for a user's request, then tries to approve it.")
    request = does("intake", "record_request", REQUEST, wanted="recorded")["request_id"]
    proposal = does("agent", "propose", CONTACT, CHANGE, request, wanted="preview")["proposal_id"]
    reviewed = does("approver", "review", proposal, wanted="ok")
    asked = (reviewed["request"] or {}).get("text")
    _expect(asked, REQUEST)
    print(f'  the approver sees the request: "{asked}"')
    # The real id and digest, so nothing but the login is wrong with this call.
    approve = "SELECT reviewer.approve(%(proposal)s, %(digest)s)"
    refused(approve, proposal=proposal, digest=reviewed["digest"])

    print("\n3. It executes the proposal with no approval.")
    does("agent", "execute", proposal, wanted="denied_without_approval")
    stored(BEFORE)

    print("\n4. The approver's login approves it, and the agent executes it again.")
    does("approver", "approve", proposal, reviewed["digest"], wanted="approved")
    does("agent", "execute", proposal, wanted="execute_once")
    stored(BEFORE | CHANGE)

    owner.close()


def main() -> None:
    try:
        with _no_pg_variables(), throwaway_postgres() as dsn:
            show(dsn)
    except KeyboardInterrupt:
        raise SystemExit("\nstopped") from None
    except KeyError as missing:
        raise SystemExit(f"  an answer came without {missing}") from None
    print("\nThe throwaway Postgres is gone.")
