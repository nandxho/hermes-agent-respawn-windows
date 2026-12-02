"""An attempt STOPPED from outside must not spend the card's retry budget.

Measured on the himex board: a host freeze made every liveness watchdog fire in the same
second, so ~10 ``running`` cards came back as ``pid N exited with code 130 [owner admission
settled interrupted]``. With ``effective_limit=1`` the breaker parked all of them
``blocked`` with ``block_kind IS NULL`` on ONE crash — nobody was waiting on a human, and
only an operator ``unblock`` moved them again.

The class is now booked ``infra_interrupted`` and requeued without counting:

  I1  an owner receipt settled ``interrupted`` leaves the card ``ready``, counter intact,
      and says why in the run + event;
  I2  the same for a worker the engine killed (exit 130/143, signal);
  I3  a real failure (nonzero exit of the worker's own code) still charges the breaker and
      parks the card, and the parked card is still CLASSIFIABLE: the kernel leaves
      ``block_kind`` NULL on purpose (#117363 — ``block_task(kind=...)`` is a one-shot
      classification that refuses a card already typed), so the test spends it the way a
      supervisor does instead of demanding the engine burn it;
  I4  a run that burned ``max_runtime_seconds`` is the card's own wall clock, not a victim;
  I5  free requeues are bounded — a card interrupted over and over is parked typed.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import psutil
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_admission, seed_session

NOW = int(time.time())
HOST = kb._claimer_id().split(":", 1)[0]
FINGERPRINT = "6a232414-2dbf-40ab-a534-d9b71db05658:116|4162240"


def _absent_pid(base: int = 3_800_000) -> int:
    pid = base
    while psutil.pid_exists(pid):
        pid += 1
    return pid


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    conn = kbc.connect()
    ledger = tmp_path / "state.db"
    # HEAD reads an owner receipt through the persistence store (``open_persistence_reader``),
    # so the ledger must be a real store: a hand-rolled ``session_admissions`` table is
    # invisible to it and the fixture would then test nothing.
    store = open_persistence(profile_scope(home=tmp_path), eager=True)
    seed_session(store, "sess-1", "cli")
    scratch = _Board(conn, ledger, store)
    yield scratch
    conn.close()
    store.close()


class _Board:
    def __init__(self, conn, ledger: Path, store):
        self.conn = conn
        self.ledger = ledger
        self.store = store

    # --- seeding ----------------------------------------------------------------------
    def running(
        self, tid: str = "t_card", *, worker_pid=None, claim_expires_in: int = 900,
        heartbeat_age=30, owner: bool = False, admission=("terminal", "interrupted"),
        worker_lost=None, dead_seconds: int = 120, owner_pid=None,
        max_runtime_seconds=None,
    ) -> int:
        worker_pid = _absent_pid() if worker_pid is None else int(worker_pid)
        lock = f"{HOST}:{_absent_pid(base=3_900_000)}"
        started = NOW - dead_seconds
        run_id = int(self.conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, claim_lock, claim_expires, "
            "worker_pid, started_at) VALUES (?, 'fan', 'running', ?, ?, ?, ?)",
            (tid, lock, NOW + claim_expires_in, worker_pid, started),
        ).lastrowid)
        self.conn.execute(
            "INSERT INTO tasks (id, title, assignee, status, created_at, claim_lock, claim_expires, "
            "worker_pid, worker_started_at, last_heartbeat_at, current_run_id, started_at, "
            "max_runtime_seconds, priority) "
            "VALUES (?, ?, 'fan', 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?, 5)",
            (tid, tid, NOW - 86400, lock, NOW + claim_expires_in, worker_pid, FINGERPRINT,
             NOW - heartbeat_age if heartbeat_age is not None else None, run_id, started,
             max_runtime_seconds),
        )
        self.event(tid, run_id, "claimed", {"lock": lock, "expires": NOW + claim_expires_in}, started)
        self.event(tid, run_id, "spawned", {"pid": worker_pid, "started_at": FINGERPRINT}, started)
        if owner:
            request_id = f'kanban:["default","{tid}",{run_id}]'
            self.event(tid, run_id, "owner_admitted",
                       {"db": str(self.ledger), "session_id": "sess-1",
                        "pid": owner_pid or _absent_pid(base=3_950_000),
                        "request_id": request_id}, started + 3)
            if admission:
                seed_admission(self.store, "sess-1", request_id, *admission)
        if worker_lost:
            self.event(tid, run_id, "worker_lost",
                       {"reason": worker_lost, "claim_lock": lock, "run_id": run_id,
                        "pid": worker_pid, "bound": False}, started + 24)
        self.conn.commit()
        return run_id

    def trailer(self, tid: str, code: int, text: str = "worker output") -> None:
        """The worker's own exit epilogue: how the dispatcher learns its exit code."""
        log = kb.worker_log_path(tid)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(f"{text}\n{KANBAN_WORKER_EXIT_TRAILER}{code}\n", encoding="utf-8")

    def interrupted_history(self, tid: str, count: int) -> None:
        """``count`` already-ended attempts booked as infrastructure interruptions."""
        for i in range(count):
            self.conn.execute(
                "INSERT INTO task_runs (task_id, profile, status, outcome, started_at, ended_at) "
                "VALUES (?, 'fan', 'done', ?, ?, ?)",
                (tid, kbd.INFRA_INTERRUPTED, NOW - 3600 + i, NOW - 3500 + i),
            )
        self.conn.commit()

    def event(self, tid: str, run: int, kind: str, payload: dict, ts: int) -> None:
        self.conn.execute(
            "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?)", (tid, run, kind, json.dumps(payload), ts))

    # --- reading ---------------------------------------------------------------------
    def state(self, tid: str) -> dict:
        return dict(self.conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone())

    def run(self, run_id: int) -> dict:
        return dict(self.conn.execute("SELECT * FROM task_runs WHERE id = ?", (run_id,)).fetchone())

    def kinds(self, tid: str, run_id: int | None = None) -> list[str]:
        sql = "SELECT kind FROM task_events WHERE task_id = ?"
        args: tuple = (tid,)
        if run_id is not None:
            sql += " AND run_id = ?"
            args += (run_id,)
        return [r[0] for r in self.conn.execute(sql + " ORDER BY id", args)]

    def event_payloads(self, tid: str, kind: str) -> list[dict]:
        return [json.loads(r[0]) for r in self.conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id",
            (tid, kind))]

    def tick(self, *, failure_limit: int | None = None) -> kbd.DispatchResult:
        return kbd.dispatch_once(self.conn, max_spawn=0, failure_limit=failure_limit,
                                 stale_timeout_seconds=0)


# --- I1: the measured defect — an owner reclaim must not park the card --------------------

def test_an_owner_interrupted_attempt_leaves_the_card_ready_and_the_budget_intact(board):
    """``exit 130 [owner admission settled interrupted]`` with ``effective_limit=1``.

    This is the himex shape verbatim: one crash, a settled ``interrupted`` admission, a
    breaker that gives up on the first one.
    """
    import os
    run_id = board.running("t_reclaim", owner=True, owner_pid=os.getpid())
    board.tick(failure_limit=1)
    row, run = board.state("t_reclaim"), board.run(run_id)
    assert row["status"] == "ready"                        # NOT blocked
    assert row["consecutive_failures"] == 0                # budget untouched
    assert row["block_kind"] is None                       # nothing parked
    assert run["outcome"] == kbd.INFRA_INTERRUPTED         # typed, not ``crashed``
    assert "owner admission settled interrupted" in run["error"]
    assert "requeued without counting a failure" in run["error"]
    assert kbd.INFRA_INTERRUPTED in board.kinds("t_reclaim", run_id)
    assert "gave_up" not in board.kinds("t_reclaim")
    assert json.loads(run["metadata"] or "{}")["attempt_note"] == "owner admission settled interrupted"


def test_the_interruption_is_reported_not_dressed_up_as_a_crash(board):
    """``detect_crashed_workers`` stays crashed-only; the requeue rides a side channel."""
    import os
    board.running("t_channel", owner=True, owner_pid=os.getpid())
    result = board.tick(failure_limit=1)
    assert result.infra_interrupted == ["t_channel"]
    assert result.crashed == [] and result.auto_blocked == []


# --- I2: killed by the engine, or an interrupted turn ------------------------------------

@pytest.mark.parametrize("code", [130, 143], ids=["interrupted-turn", "sigterm"])
def test_an_exit_code_that_only_a_signal_produces_is_an_interruption(board, code):
    """No Kanban worker has a TTY, so 130/143 cannot be a local Ctrl-C."""
    board.running("t_signal", dead_seconds=5)
    board.trailer("t_signal", code)
    board.tick(failure_limit=1)
    row = board.state("t_signal")
    assert (row["status"], row["consecutive_failures"]) == ("ready", 0)
    assert "turn interrupted" in row["last_failure_error"]


def test_a_kill_signal_beats_a_nonzero_exit_reading(board):
    """The classifier refuses to blame the card for a death it cannot attribute to work."""
    dead = kbd._DeadWorker("signaled", 15, "pid 1 killed by signal 15", "crashed", {})
    assert kbd._infra_interruption_reason(dead) == "killed by signal 15"
    assert kbd._infra_interruption_reason(
        kbd._DeadWorker("nonzero_exit", 130, "pid 1 exited with code 130", "crashed", {})
    ) == "turn interrupted (exit 130)"


# --- I3: real failures keep the breaker, and the card it parks is TYPED -------------------

def test_a_real_failure_still_charges_the_breaker_and_parks_a_classifiable_card(board):
    """One failure short of the limit: the next real crash parks the card for a human.

    ``_account_crashes`` resolves the sweep's threshold against ``DEFAULT_FAILURE_LIMIT``
    (not the dispatcher's ``failure_limit``), so the card is seeded one failure short.
    """
    board.running("t_real", dead_seconds=5)
    board.conn.execute("UPDATE tasks SET consecutive_failures = ? WHERE id = 't_real'",
                       (kbd.DEFAULT_FAILURE_LIMIT - 1,))
    board.conn.commit()
    board.trailer("t_real", 1)
    board.tick()
    row = board.state("t_real")
    assert row["status"] == "blocked"
    assert row["consecutive_failures"] == kbd.DEFAULT_FAILURE_LIMIT
    assert row["block_kind"] is None                       # the kernel parks untyped on purpose
    assert "gave_up" in board.kinds("t_real")
    assert board.event_payloads("t_real", "gave_up")[-1]["trigger_outcome"] == "crashed"
    # ...and the supervisor's one-shot classification still lands (that is what #117363 wants).
    assert kb.block_task(board.conn, "t_real", reason="host-side crash", kind="transient")
    assert board.state("t_real")["block_kind"] == "transient"


def test_a_below_budget_real_failure_is_requeued_and_charged(board):
    board.running("t_below", dead_seconds=5)
    board.trailer("t_below", 1)
    board.tick(failure_limit=3)
    row = board.state("t_below")
    assert (row["status"], row["consecutive_failures"], row["block_kind"]) == ("ready", 1, None)


def test_a_terminal_provider_error_is_classifiable_as_capability(board):
    """An operator must change the configuration first — the supervisor's reading."""
    board.running("t_provider", dead_seconds=5)
    board.trailer("t_provider", kb.KANBAN_TERMINAL_PROVIDER_EXIT_CODE)
    board.tick(failure_limit=5)
    row = board.state("t_provider")
    assert row["status"] == "blocked"
    assert kb.block_task(board.conn, "t_provider", reason="provider is gone", kind="capability")
    assert board.state("t_provider")["block_kind"] == "capability"


# --- I4: the card's own wall clock is not a victim ----------------------------------------

def test_a_run_that_burned_its_runtime_budget_is_not_an_interruption(board):
    """``max_runtime_seconds`` is the card's contract; a 130 after it is its own timeout."""
    board.running("t_timeout", dead_seconds=600, max_runtime_seconds=60)
    board.trailer("t_timeout", 130)
    board.tick(failure_limit=2)
    row = board.state("t_timeout")
    assert row["status"] == "ready" and row["consecutive_failures"] == 1


# --- I5: a card interrupted five times in a row is stuck, not unlucky ---------------------

def test_free_requeues_are_bounded_and_the_parked_card_is_typed(board):
    limit = kbd.DEFAULT_INFRA_INTERRUPTION_FREE_LIMIT
    board.running("t_stuck", dead_seconds=5)
    board.interrupted_history("t_stuck", limit)
    board.trailer("t_stuck", 130)
    board.tick(failure_limit=1)
    row = board.state("t_stuck")
    assert row["status"] == "blocked"
    assert row["block_kind"] == "transient"
    assert "attempts in a row were interrupted" in row["last_failure_error"]
    assert "not a verdict about this card" in row["last_failure_error"]


def test_the_free_requeue_budget_is_read_from_the_environment(board, monkeypatch):
    """The loop guard is configurable: a limit of 2 parks on the SECOND interruption."""
    monkeypatch.setenv("HERMES_KANBAN_INFRA_INTERRUPTION_FREE_LIMIT", "2")
    assert kbd._infra_interruption_free_limit() == 2
    board.running("t_stuck", dead_seconds=5)
    board.trailer("t_stuck", 130)
    board.tick(failure_limit=1)
    assert board.state("t_stuck")["status"] == "ready"     # 1st interruption is free

    board.running("t_twice", dead_seconds=5)
    board.interrupted_history("t_twice", 1)
    board.trailer("t_twice", 130)
    board.tick(failure_limit=1)
    assert board.state("t_twice")["status"] == "blocked"   # 2nd reaches the limit


# --- the reclaim path in ``kanban_db.release_stale_claims`` reads the same receipt ---------

def test_a_stale_claim_behind_an_interrupted_receipt_keeps_the_budget(board):
    import os
    run_id = board.running("t_stale", owner=True, owner_pid=os.getpid(), claim_expires_in=-1800)
    board.tick(failure_limit=1)
    row, run = board.state("t_stale"), board.run(run_id)
    assert row["status"] == "ready"
    assert row["consecutive_failures"] == 0
    assert run["outcome"] == "reclaimed"
    assert "owner admission settled interrupted" in run["error"]
    events = board.event_payloads("t_stale", "reclaimed")
    assert events and events[-1]["infrastructure"] is True


def test_a_stale_claim_without_a_receipt_still_charges_the_breaker(board):
    board.running("t_plain_stale", claim_expires_in=-1800)
    board.tick(failure_limit=1)
    row = board.state("t_plain_stale")
    assert row["status"] == "blocked"
    assert row["consecutive_failures"] == 1
    assert row["block_kind"] is None                       # untyped trip, typed by a supervisor

