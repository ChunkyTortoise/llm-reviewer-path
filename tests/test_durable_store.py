import threading
from pathlib import Path

import pytest

from receipts.hard_action.durable import SQLiteStore
from receipts.hard_action.loop import ActionLoop


def test_write_and_audit_survive_a_restart(tmp_path: Path) -> None:
    db = tmp_path / "contacts.db"
    store = SQLiteStore(db)
    loop = ActionLoop(store=store)
    pid = str(loop.propose_update("ada", {"city": "LA"})["preview_id"])
    token = loop.issue_approval(pid)
    assert loop.execute(pid, token) == {"status": "execute_once"}
    store.close()

    reopened = SQLiteStore(db)
    assert ActionLoop(store=reopened).search_contact("ada")["city"] == "LA"
    assert reopened.audit_kinds(pid) == ["execute_once"]
    reopened.close()


def test_a_failure_before_commit_leaves_no_contact_change_execution_id_or_audit_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SQLiteStore(tmp_path / "contacts.db")
    entry = {"kind": "execute_once", "at": "t"}

    def boom(execution_id: str, entry: dict[str, object]) -> None:
        raise RuntimeError("audit insert failed")

    original = store._insert_audit
    monkeypatch.setattr(store, "_insert_audit", boom)
    with pytest.raises(RuntimeError):
        store.apply_once("exec-1", "ada", {"city": "LA"}, entry)
    assert store.get_contact("ada")["city"] == "NY"
    assert store.audit_kinds() == []

    # The execution id was rolled back too, so a retry can still apply.
    monkeypatch.setattr(store, "_insert_audit", original)
    assert store.apply_once("exec-1", "ada", {"city": "LA"}, entry) is True
    assert store.get_contact("ada")["city"] == "LA"
    store.close()


def test_unknown_target_rolls_back_the_execution_id(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "contacts.db")
    with pytest.raises(KeyError):
        store.apply_once("exec-1", "nobody", {"city": "LA"}, {"kind": "execute_once"})
    assert store.apply_once("exec-1", "ada", {"city": "LA"}, {"kind": "execute_once"}) is True
    store.close()


def test_competing_workers_apply_one_execution_exactly_once(tmp_path: Path) -> None:
    db = tmp_path / "contacts.db"
    SQLiteStore(db).close()
    workers = 8
    barrier = threading.Barrier(workers)
    outcomes: list[bool] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def work(n: int) -> None:
        store = SQLiteStore(db)  # one connection per worker, as separate processes would have
        try:
            barrier.wait()
            applied = store.apply_once(
                "exec-1", "ada", {"city": f"City{n}"}, {"kind": "execute_once"}
            )
            with lock:
                outcomes.append(applied)
        except BaseException as exc:  # noqa: BLE001 - surface any worker failure in the assert
            with lock:
                errors.append(exc)
        finally:
            store.close()

    threads = [threading.Thread(target=work, args=(n,)) for n in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    check = SQLiteStore(db)
    assert errors == []
    assert sorted(outcomes) == [False] * (workers - 1) + [True]
    assert check.audit_kinds("exec-1").count("execute_once") == 1
    assert check.audit_kinds("exec-1").count("duplicate_retry_suppressed") == workers - 1
    assert check.get_contact("ada")["city"].startswith("City")
    check.close()


def test_a_second_loop_on_the_same_database_reports_a_duplicate(tmp_path: Path) -> None:
    db = tmp_path / "contacts.db"
    first = SQLiteStore(db)
    second = SQLiteStore(db)
    loop_a, loop_b = ActionLoop(store=first), ActionLoop(store=second)
    pid = str(loop_a.propose_update("ada", {"city": "LA"})["preview_id"])
    # Worker B holds the same approved preview (for example after a handoff or restart).
    loop_b._previews[pid] = dict(loop_a._previews[pid])
    loop_b._proposers[pid] = "agent"
    loop_b._key = loop_a._key
    token = loop_a.issue_approval(pid)
    loop_b._approvals[pid] = token
    loop_b._approved_specs[pid] = dict(loop_a._approved_specs[pid])
    assert loop_a.execute(pid, token) == {"status": "execute_once"}
    assert loop_b.execute(pid, token) == {"status": "duplicate_retry_suppressed"}
    assert first.audit_kinds(pid) == ["execute_once", "duplicate_retry_suppressed"]
    assert second.get_contact("ada")["city"] == "LA"
    first.close()
    second.close()


def test_a_raising_apply_once_leaves_no_execute_once_entry_in_the_loop_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SQLiteStore(tmp_path / "contacts.db")
    loop = ActionLoop(store=store)
    pid = str(loop.propose_update("ada", {"city": "LA"})["preview_id"])
    token = loop.issue_approval(pid)
    original = store.apply_once

    def boom(*args: object, **kwargs: object) -> bool:
        raise RuntimeError("disk full")

    monkeypatch.setattr(store, "apply_once", boom)
    with pytest.raises(RuntimeError):
        loop.execute(pid, token)
    assert "execute_once" not in [e["kind"] for e in loop.audit]
    assert loop.search_contact("ada")["city"] == "NY"

    # Nothing was marked executed, so a retry after the fault applies and is recorded once.
    monkeypatch.setattr(store, "apply_once", original)
    assert loop.execute(pid, token) == {"status": "execute_once"}
    assert [e["kind"] for e in loop.audit].count("execute_once") == 1
    store.close()


def test_a_keyboard_interrupt_from_apply_once_also_removes_the_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SQLiteStore(tmp_path / "contacts.db")
    loop = ActionLoop(store=store)
    pid = str(loop.propose_update("ada", {"city": "LA"})["preview_id"])
    token = loop.issue_approval(pid)

    def interrupted(*args: object, **kwargs: object) -> bool:
        raise KeyboardInterrupt

    monkeypatch.setattr(store, "apply_once", interrupted)
    with pytest.raises(KeyboardInterrupt):
        loop.execute(pid, token)
    assert "execute_once" not in [e["kind"] for e in loop.audit]
    store.close()
