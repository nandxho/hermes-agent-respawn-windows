"""El reparador de `worker_started_epoch` no inventa instantes (t_7628b424).

La columna de medida faltaba en las filas históricas. Repararlas está bien **sólo** si cada valor
sale de una fuente verificable: el fingerprint cuando es convertible, el `started_at` de la misma
ejecución, o la ejecución de la tarjeta. Este fichero fija esas condiciones, y las dos que no se
negocian: `worker_started_at` (token de liveness) y `worker_pid` no se tocan nunca.
"""

import sqlite3
import time

import pytest

from hermes_cli import kanban_worker_epoch as kwe

NOW = 1_796_174_000


SCHEMA = """
CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, worker_pid INTEGER, worker_started_at,
                    worker_started_epoch INTEGER, started_at INTEGER, completed_at INTEGER,
                    current_run_id INTEGER);
CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, profile TEXT, status TEXT,
                        worker_pid INTEGER, worker_started_at, worker_started_epoch INTEGER,
                        started_at INTEGER, ended_at INTEGER);
"""


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    yield conn
    conn.close()


def _run(conn, run_id, fingerprint, started_at=None, ended_at=None, profile="ops", epoch=None,
         task_id="t_x"):
    conn.execute(
        "INSERT INTO task_runs (id, task_id, profile, status, worker_started_at, worker_started_epoch,"
        " started_at, ended_at) VALUES (?,?,?,?,?,?,?,?)",
        (run_id, task_id, profile, "done" if ended_at else "running", fingerprint, epoch, started_at, ended_at),
    )


def _task(conn, task_id, fingerprint, started_at=None, completed_at=None, epoch=None, run_id=None):
    conn.execute(
        "INSERT INTO tasks (id, status, worker_started_at, worker_started_epoch, started_at,"
        " completed_at, current_run_id) VALUES (?,?,?,?,?,?,?)",
        (task_id, "done" if completed_at else "running", fingerprint, epoch, started_at, completed_at, run_id),
    )


class TestEpochFromFingerprint:
    def test_pipe_centiseconds_become_seconds(self):
        # La forma que rompió la medida: texto con pipe delante y centésimas.
        epoch, why = kwe.epoch_from_fingerprint("|179617287855")
        assert epoch == 1796172878
        assert "centésimas" in why

    def test_bare_centiseconds_become_seconds(self):
        # macOS sin boot witness: el fingerprint es un número de centésimas "desnudo".
        assert kwe.epoch_from_fingerprint(179617287855)[0] == 1796172878

    def test_legacy_integer_seconds_are_kept(self):
        assert kwe.epoch_from_fingerprint(1793059625)[0] == 1793059625

    def test_fingerprint_with_boot_witness_is_not_a_timestamp(self):
        # "<instantiation>:<boot>|<start>": la cola son ticks desde el arranque del host.
        epoch, why = kwe.epoch_from_fingerprint(
            "82f35b61-61e9-4fe5-be5d-6d8eaf42e4bf:719305067|719307909"
        )
        assert epoch is None
        assert "boot witness" in why

    @pytest.mark.parametrize("raw", [None, "", "   ", "unverified", "|", "abc|def", 42, "999"])
    def test_unrecognisable_shapes_yield_nothing(self, raw):
        assert kwe.epoch_from_fingerprint(raw)[0] is None


class TestRepairNeverInvents:
    def test_pipe_row_is_repaired_from_its_own_fingerprint(self, db):
        _run(db, 1, "|179617287855", started_at=1796172878, ended_at=1796172900)

        report = kwe.repair(db, apply=True, now=NOW)

        assert report["tables"]["task_runs"]["written"] == 1
        assert db.execute("SELECT worker_started_epoch FROM task_runs WHERE id = 1").fetchone()[0] \
            == 1796172878

    def test_boot_witness_row_falls_back_to_its_own_started_at(self, db):
        _run(db, 1, "82f35b61:719305067|719307909", started_at=1790124458, ended_at=1790125878)

        kwe.repair(db, apply=True, now=NOW)

        assert db.execute("SELECT worker_started_epoch FROM task_runs WHERE id = 1").fetchone()[0] \
            == 1790124458

    def test_a_row_without_any_source_stays_null_and_is_reported(self, db):
        _run(db, 1, None, started_at=None, ended_at=None)

        report = kwe.repair(db, apply=True, now=NOW)

        assert db.execute("SELECT worker_started_epoch FROM task_runs WHERE id = 1").fetchone()[0] is None
        assert report["tables"]["task_runs"]["missing_after"] == 1
        assert report["tables"]["task_runs"]["planned"] == 0

    def test_a_source_that_would_land_after_the_close_is_refused(self, db):
        # Un `started_at` posterior al cierre no es el arranque de esa ejecución: se descarta antes
        # que fabricar una duración negativa.
        _run(db, 1, None, started_at=1796172900, ended_at=1796172899)

        report = kwe.repair(db, apply=True, now=NOW)

        assert db.execute("SELECT worker_started_epoch FROM task_runs WHERE id = 1").fetchone()[0] is None
        assert report["tables"]["task_runs"]["planned"] == 0

    def test_task_is_repaired_from_its_run(self, db):
        _task(db, "t_1", None, started_at=1796170000, completed_at=1796173000, run_id=7)
        _run(db, 7, None, started_at=1796172878, ended_at=1796173000, task_id="t_1")

        report = kwe.repair(db, apply=True, now=NOW)

        assert db.execute("SELECT worker_started_epoch FROM tasks WHERE id = 't_1'").fetchone()[0] \
            == 1796172878
        # `task_runs` se repara antes, así que la tarjeta hereda el epoch ya verificado de su
        # ejecución: la procedencia es la ejecución, no el claim de la tarjeta.
        assert report["tables"]["tasks"]["by_source"] == {"task_runs.worker_started_epoch": 1}

    def test_liveness_columns_are_never_rewritten(self, db):
        db.execute("INSERT INTO tasks (id, status, worker_pid, worker_started_at, worker_started_epoch,"
                   " started_at, completed_at) VALUES ('t_1','running',4242,'|179617287855',NULL,"
                   "1796172878,NULL)")

        kwe.repair(db, apply=True, now=NOW)

        row = db.execute("SELECT worker_pid, worker_started_at FROM tasks WHERE id = 't_1'").fetchone()
        assert tuple(row) == (4242, "|179617287855")

    def test_a_second_pass_writes_nothing(self, db):
        _run(db, 1, "|179617287855", started_at=1796172878, ended_at=1796172900)
        kwe.repair(db, apply=True, now=NOW)

        again = kwe.repair(db, apply=True, now=NOW)

        assert again["tables"]["task_runs"]["written"] == 0
        assert again["tables"]["task_runs"]["planned"] == 0

    def test_dry_run_writes_nothing(self, db):
        _run(db, 1, "|179617287855", started_at=1796172878, ended_at=1796172900)

        report = kwe.repair(db, apply=False, now=NOW)

        assert report["tables"]["task_runs"]["planned"] == 1
        assert report["tables"]["task_runs"]["written"] == 0
        assert db.execute("SELECT worker_started_epoch FROM task_runs WHERE id = 1").fetchone()[0] is None


class TestAnomalies:
    def test_a_repaired_run_has_a_sane_duration(self, db):
        _run(db, 1, "|179617287855", started_at=1796172878, ended_at=1796172878 + 600)
        kwe.repair(db, apply=True, now=NOW)

        data = kwe.anomalies(db, now=NOW)["task_runs"]

        assert data["filled_and_closed"] == 1
        assert data["wrong_type"] == 0
        assert data["negative"] == 0
        assert data["over_a_day"] == 0

    def test_an_inversion_beyond_a_minute_is_flagged_apart(self, db):
        # El caso que delataba el bug: año 58888 como "inicio" → inversión de siglos, no de segundos.
        _run(db, 1, None, started_at=1796172878, ended_at=1796173000, epoch=58888_0000_0000)

        data = kwe.anomalies(db, now=NOW)["task_runs"]

        assert data["in_future"] == 1
        assert data["negative_over_1min"] == 1


class TestProfileDurations:
    def test_median_and_coverage_per_profile(self, db):
        for run_id, seconds in enumerate((60, 120, 180, 600), start=1):
            _run(db, run_id, None, started_at=1796170000, ended_at=1796170000 + seconds, profile="reviewer")
        _run(db, 9, None, started_at=None, ended_at=1796170000, profile="reviewer")  # no medible
        _run(db, 10, None, started_at=1796170000, ended_at=1796170060, profile="ops")
        kwe.repair(db, apply=True, now=NOW)  # la medida sale del campo reparado, no del fingerprint

        rows = {row["profile"]: row for row in kwe.profile_durations(db)}

        assert rows["reviewer"]["closed"] == 5
        assert rows["reviewer"]["measurable"] == 4
        assert rows["reviewer"]["median_s"] == pytest.approx(150)   # mediana de 60,120,180,600
        assert rows["ops"]["median_s"] == pytest.approx(60)

    def test_since_filters_by_end_of_run(self, db):
        _run(db, 1, None, started_at=1780000000, ended_at=1780000600)
        _run(db, 2, None, started_at=1796000000, ended_at=1796000600)

        rows = kwe.profile_durations(db, since=1790000000)

        assert sum(row["closed"] for row in rows) == 1

    def test_empty_board_reports_nothing_rather_than_zero(self, db):
        assert kwe.profile_durations(db) == []


class TestFingerprintNormalization:
    """El pipe vacío `"|<centésimas>"` es formato, no un hecho: se quita donde no hay worker vivo."""

    def test_the_empty_pipe_goes_away_on_a_finished_row(self, db):
        _run(db, 1, "|179617287855", started_at=1796172878, ended_at=1796172900)

        report = kwe.repair(db, apply=True, now=NOW)

        assert report["tables"]["task_runs"]["fingerprints"]["normalized"] == 1
        assert report["tables"]["task_runs"]["fingerprints"]["pipe_left"] == 0
        kind, value = db.execute(
            "SELECT typeof(worker_started_at), worker_started_at FROM task_runs WHERE id = 1"
        ).fetchone()
        assert (kind, value) == ("integer", 179617287855)

    def test_a_row_with_a_live_worker_keeps_its_recorded_value(self, db):
        # Un gateway antiguo todavía en memoria compara `str` contra el valor nuevo: normalizar la fila
        # de un worker vivo la haría leer como PID reciclado (claim suelto o señal a un proceso sano).
        db.execute(
            "INSERT INTO tasks (id, status, worker_pid, worker_started_at)"
            " VALUES ('t_live', 'running', 4242, '|179617287855')"
        )

        report = kwe.repair(db, apply=True, now=NOW)

        assert report["tables"]["tasks"]["fingerprints"]["normalized"] == 0
        assert db.execute("SELECT worker_started_at FROM tasks WHERE id = 't_live'").fetchone()[0] \
            == "|179617287855"

    def test_a_dead_pid_does_not_block_normalization(self, db):
        # Con sonda del host: la fila es de un proceso que ya no existe, así que quitarlo del formato no
        # puede confundir a ningún lector con un worker vivo.
        db.execute(
            "INSERT INTO tasks (id, status, worker_pid, worker_started_at)"
            " VALUES ('t_dead', 'running', 4242, '|179617287855')"
        )

        report = kwe.repair(db, apply=True, now=NOW, is_alive=lambda pid: False)

        assert report["tables"]["tasks"]["fingerprints"]["normalized"] == 1
        assert db.execute("SELECT worker_started_at FROM tasks WHERE id = 't_dead'").fetchone()[0] \
            == 179617287855

    def test_a_probe_that_fails_counts_as_alive(self, db):
        # Ante la duda no se toca: reescribir la fila de un worker sano cuesta más que dejar el pipe.
        db.execute(
            "INSERT INTO tasks (id, status, worker_pid, worker_started_at)"
            " VALUES ('t_unknown', 'running', 4242, '|179617287855')"
        )

        report = kwe.repair(
            db, apply=True, now=NOW,
            is_alive=lambda pid: (_ for _ in ()).throw(OSError("ps no responde")),
        )

        assert report["tables"]["tasks"]["fingerprints"]["normalized"] == 0
        assert db.execute("SELECT worker_started_at FROM tasks WHERE id = 't_unknown'").fetchone()[0] \
            == "|179617287855"

    def test_a_boot_witnessed_fingerprint_is_not_touched(self, db):
        # `"<instanciación>|<ticks>"`: la cola son ticks desde el arranque, no un instante. Ahí el pipe
        # es el formato correcto y quitarlo destruiría la identidad.
        _run(db, 1, "deadbeef-boot:1|724889948", started_at=1796172878, ended_at=1796172900)

        kwe.repair(db, apply=True, now=NOW)

        assert db.execute("SELECT worker_started_at FROM task_runs WHERE id = 1").fetchone()[0] \
            == "deadbeef-boot:1|724889948"
