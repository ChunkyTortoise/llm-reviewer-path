"""Expose the Postgres fixtures when psycopg is installed; otherwise skip those files.

The no-uv quickstart installs pytest alone, and the offline suite must still run there.
"""

from importlib.util import find_spec

collect_ignore: list[str] = []

if find_spec("psycopg") is None:
    collect_ignore = [
        "test_approver_ledger.py",
        "test_bench_backends.py",
        "test_ledger_boundary.py",
        "test_ledger_checkpoint.py",
        "test_ledger_decisions.py",
        "test_ledger_demo.py",
        "test_ledger_failures.py",
        "test_ledger_queue.py",
        "test_ledger_requests.py",
        "test_tasks_backends.py",
        "test_visuals.py",
    ]
else:
    from tests.ledger_fixtures import database, ledger, previous  # noqa: F401
