"""A worker's spawn instant is a TIMESTAMP, measurable in seconds — not a process fingerprint.

`worker_started_at` holds the restart-stable fingerprint used to tell our worker from a process that
recycled the PID ("<instantiation>|<start time>": boot witness + clock ticks on Linux, epoch
centiseconds on macOS). Subtracting it from `completed_at` never gave a duration: on macOS the boot
witness is unavailable, so the value was `"|<centésimas>"` — text in an INTEGER column, read as year
58888, and rows were reported as 29-million-minute runs (t_7628b424). The spawn instant therefore
lives in its own column, `worker_started_epoch`, written beside the fingerprint at every spawn.
"""

import os
import sqlite3
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    conn = kbc.connect(tmp_path / "kanban.db")
    try:
        yield conn
    finally:
        conn.close()


def _spawned(conn, pid: int | None = None) -> tuple[str, int]:
    """A claimed task with a published worker, like the dispatcher leaves it after spawn."""
    pid = pid or os.getpid()
    tid = kb.create_task(conn, title="job", assignee="worker")
    kb.claim_task(conn, tid)
    kbd._set_worker_pid(conn, tid, pid)
    run_id = conn.execute("SELECT current_run_id FROM tasks WHERE id = ?", (tid,)).fetchone()[0]
    return tid, run_id


def test_spawn_publishes_an_epoch_in_seconds(board):
    """One spawn writes both facts: the fingerprint (liveness) and the epoch (measurement)."""
    conn = board
    before = int(time.time())
    tid, run_id = _spawned(conn)
    task = conn.execute("SELECT worker_started_at, worker_started_epoch FROM tasks WHERE id = ?",
                        (tid,)).fetchone()
    run = conn.execute("SELECT worker_started_at, worker_started_epoch FROM task_runs WHERE id = ?",
                       (run_id,)).fetchone()

    for row in (task, run):
        assert isinstance(row["worker_started_epoch"], int), "epoch must be stored as an integer"
        assert before <= row["worker_started_epoch"] <= int(time.time()) + 1
        # Both columns describe the same spawn, so the fingerprint cannot be the timestamp.
        assert str(row["worker_started_at"]) != str(row["worker_started_epoch"])

    event = [e for e in kb.list_events(conn, tid) if e.kind == "spawned"][-1]
    payload = event.payload if isinstance(event.payload, dict) else __import__("json").loads(event.payload)
    assert payload["started_epoch"] == task["worker_started_epoch"]
    # Compared as text on purpose: a fingerprint without a boot witness is a bare run of digits, which
    # the column's INTEGER affinity converts to an integer while the event keeps the string. That
    # coercion is what made `"|centésimas"` look like a real epoch, so it is pinned here explicitly.
    assert str(payload["started_at"]) == str(task["worker_started_at"])


def test_fingerprint_has_no_empty_leading_field(board):
    """The old shape was `"|<centésimas>"`: the boot witness was empty and the pipe stayed. A bare
    pipe-leading value is what made the column look like a corrupt compound and unparseable as time."""
    conn = board
    tid, _ = _spawned(conn)
    row = conn.execute(
        "SELECT typeof(worker_started_at), worker_started_at FROM tasks WHERE id = ?", (tid,)
    ).fetchone()
    kind, fingerprint = row[0], row[1]
    assert not str(fingerprint).startswith("|")
    assert str(fingerprint).strip("|") != ""
    if "|" in str(fingerprint):
        head, _, tail = str(fingerprint).partition("|")
        assert head and tail, "a compound fingerprint needs both halves"
    else:
        # No instantiation witness (macOS): the start time alone is the fingerprint and it is stored as
        # the integer it is — a digit string would only be coerced back by column affinity, leaving the
        # stored value and the event payload differing in type (which is how `"|centésimas"` hid).
        assert kind == "integer", f"a witness-less fingerprint must be an integer, not {kind}"


def test_duration_of_a_finished_run_is_measurable_in_minutes(board):
    """The question this field exists for: how long did the worker take?"""
    conn = board
    tid, run_id = _spawned(conn)
    kb.complete_task(conn, tid, summary="done", expected_run_id=run_id)

    run = kb.get_run(conn, run_id)
    assert run.ended_at and run.worker_started_epoch
    elapsed = run.ended_at - run.worker_started_epoch
    assert 0 <= elapsed < 120, f"expected seconds, got {elapsed}"

    task = conn.execute("SELECT worker_started_epoch FROM tasks WHERE id = ?", (tid,)).fetchone()
    assert task["worker_started_epoch"] == run.worker_started_epoch, "kept after the run closes"


def test_adopted_worker_gets_the_same_epoch(board):
    """The bound-interpreter path publishes the spawn instant too, or those runs stay unmeasurable."""
    conn = board
    tid = kb.create_task(conn, title="job", assignee="worker")
    kb.claim_task(conn, tid)
    run_id = conn.execute("SELECT current_run_id FROM tasks WHERE id = ?", (tid,)).fetchone()[0]
    before = int(time.time())
    assert kbd.adopt_worker_pid(conn, tid, run_id, os.getpid()) is True

    for sql in ("SELECT worker_started_epoch FROM tasks WHERE id = ?",
                "SELECT worker_started_epoch FROM task_runs WHERE id = ?"):
        value = conn.execute(sql, (tid if "tasks" in sql else run_id,)).fetchone()[0]
        assert isinstance(value, int) and before <= value <= int(time.time()) + 1


def test_column_exists_on_a_migrated_database(tmp_path, monkeypatch):
    """An existing board (created before this column) gains it on connect, not only fresh DBs."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    db_path = tmp_path / "kanban.db"
    legacy = sqlite3.connect(db_path)
    legacy.executescript(
        """
        CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL,
                            worker_pid INTEGER, worker_started_at INTEGER);
        CREATE TABLE task_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                                status TEXT NOT NULL, started_at INTEGER, ended_at INTEGER,
                                worker_pid INTEGER, worker_started_at INTEGER);
        INSERT INTO tasks (id, title, status, worker_pid, worker_started_at)
             VALUES ('t_legacy', 'old job', 'done', 4242, 179617287855);
        INSERT INTO task_runs (task_id, status, started_at, ended_at, worker_pid, worker_started_at)
             VALUES ('t_legacy', 'ok', 1796172878, 1796172900, 4242, '|179617287855');
        """
    )
    legacy.commit()
    legacy.close()

    for attempt in (1, 2):  # idempotent: a second connect must not re-add or fail
        conn = kbc.connect(db_path)
        try:
            for table in ("tasks", "task_runs"):
                columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                assert "worker_started_epoch" in columns, f"{table} missed the migration (pass {attempt})"
            # Legacy rows survive untouched: no backfill is invented by the migration.
            value = conn.execute("SELECT worker_started_epoch FROM tasks WHERE id = 't_legacy'").fetchone()[0]
            assert value is None
        finally:
            conn.close()
