"""Reparación y medida de `worker_started_epoch` (t_7628b424).

Contexto — por qué existe este módulo
------------------------------------
`worker_started_at` **no es un instante**: es el *fingerprint* de proceso que el dispatcher usa para
distinguir a su worker de un PID reciclado. Su forma depende de la plataforma:

* con *boot witness* (Linux/contenedor): ``"<instantiation>:<boot>|<start>"`` — la parte final son
  *clock ticks desde el arranque*, no un instante absoluto;
* sin *boot witness* (macOS): el campo quedaba como ``"|<centésimas>"`` — texto con el pipe delante
  y epoch en **centésimas**;
* en la era anterior al fingerprint se guardaba un entero que, por suerte de la plataforma, son
  **epoch en segundos**.

Restar cualquiera de esas formas de `completed_at` produce duraciones del año 58888 o de 29 millones
de minutos. Por eso la medida vive en su propia columna, `worker_started_epoch` (epoch en SEGUNDOS,
entero), escrita junto al fingerprint en cada spawn (`kanban_db_dispatch._set_worker_pid`,
`adopt_worker_pid`) y que **sobrevive** al limpiado de `worker_pid`, de modo que las ejecuciones
cerradas siguen siendo medibles.

Reglas de esta reparación
-------------------------
1. **No se toca `worker_started_at`** salvo para quitarle el pipe vacío ``"|<centésimas>"`` →
   ``int(centésimas)``, que es *exactamente* el valor que ya escribe el escritor nuevo en macOS
   (misma forma, sin el artefacto de serialización). Se hace sólo en filas **sin `worker_pid`**: una
   fila con worker vivo puede estar siendo comparada por un gateway antiguo aún en memoria, que
   contrasta ``str`` con ``int`` y leería el cambio como PID reciclado. Reescribirlo inventaría hechos de
   proceso (podría hacer que un PID vivo se lea como ajeno, o al contrario).
2. **No se toca `worker_pid`**.
3. Un epoch sólo se escribe si hay **fuente verificable**, en este orden:
   a. el fingerprint de la propia fila, si es convertible sin ambigüedad (``|<centésimas>`` o un
      entero de centésimas);
   b. `started_at` de la misma fila (el claim es el instante en que el worker empezó a existir para
      la tarjeta), exigiendo ``ended_at >= started_at`` para no crear duraciones negativas;
   c. para una tarjeta, el `worker_started_epoch` de su ejecución actual o de la última que lo tenga.
   Si no hay fuente, la fila se queda en `NULL` y se informa: no se inventa.
4. Idempotente: una segunda pasada escribe 0 filas.

Uso: `scripts/kanban_worker_epoch_repair.py --board himex [--apply]`.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Callable, Iterable, Optional, TypeGuard

# Un epoch razonable: 2017-07-14 en adelante (el board no es anterior) y no más de un día en el futuro
# (holgura de reloj entre hosts). Fuera de ahí, el valor no es un instante y no se escribe.
SANE_MIN = 1_500_000_000
SANE_MAX_SKEW = 86_400

# Frontera entre "epoch en segundos" (10 dígitos) y "epoch en centésimas" (12 dígitos).
_CENTISECONDS_FLOOR = 100_000_000_000


def _sane(epoch: Optional[int], now: int) -> TypeGuard[int]:
    return isinstance(epoch, int) and SANE_MIN <= epoch <= now + SANE_MAX_SKEW


def epoch_from_fingerprint(raw: Any) -> tuple[Optional[int], str]:
    """Convierte un fingerprint en epoch de segundos **sólo** si la conversión es inequívoca.

    Devuelve ``(epoch, motivo)``. `epoch` es ``None`` cuando la forma es un fingerprint con *boot
    witness* (ticks relativos al arranque) o cualquier cosa no reconocible: ahí no hay instante que
    recuperar y quien llame debe buscar otra fuente.
    """
    if raw is None:
        return None, "sin fingerprint"
    text = str(raw).strip()
    if not text:
        return None, "fingerprint vacío"

    if "|" in text:
        head, _, tail = text.rpartition("|")
        if head:
            # "<instantiation>:<boot>|<start>": la cola son ticks desde el arranque del host, no un
            # instante absoluto. No convertible (y el bug original nació justo de intentarlo).
            return None, "fingerprint con boot witness (ticks)"
        digits = tail
        if not digits.isdigit():
            return None, "fingerprint compuesto no numérico"
        value = int(digits)
        if value >= _CENTISECONDS_FLOOR:
            return value // 100, "fingerprint '|<centésimas>'"
        return None, "fingerprint con pipe y cola en unidades desconocidas"

    if not text.isdigit():
        return None, "fingerprint no numérico"

    value = int(text)
    if value >= _CENTISECONDS_FLOOR:
        return value // 100, "fingerprint en centésimas"
    if value >= SANE_MIN:
        # Era previa al fingerprint: el entero ya era epoch en segundos.
        return value, "entero en segundos (legacy)"
    return None, "entero fuera de rango"


def _columns(conn: sqlite3.Connection, table: str) -> set:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def plan_runs(conn: sqlite3.Connection, now: int) -> list[tuple[int, int, str]]:
    """Filas de `task_runs` sin epoch que pueden rellenarse: ``(id, epoch, fuente)``."""
    plan: list[tuple[int, int, str]] = []
    rows = conn.execute(
        """
        SELECT id, worker_started_at, started_at, ended_at, worker_started_epoch
          FROM task_runs
         WHERE worker_started_epoch IS NULL
        """
    ).fetchall()
    for run_id, fingerprint, started_at, ended_at, _current in rows:
        epoch, why = epoch_from_fingerprint(fingerprint)
        if _sane(epoch, now) and (ended_at is None or epoch <= ended_at):
            plan.append((run_id, epoch, why))
            continue
        # Fuente 2: el propio claim de la ejecución. Es el instante en que la tarjeta pasó a tener
        # worker; sirve para medir y no se adelanta al cierre (se exige ended_at >= started_at).
        if isinstance(started_at, int) and _sane(started_at, now) and (ended_at is None or started_at <= ended_at):
            plan.append((run_id, started_at, "task_runs.started_at"))
    return plan


def plan_tasks(conn: sqlite3.Connection, now: int) -> list[tuple[str, int, str]]:
    """Tarjetas sin epoch que pueden rellenarse: ``(id, epoch, fuente)``."""
    plan: list[tuple[str, int, str]] = []
    rows = conn.execute(
        """
        SELECT id, worker_started_at, started_at, completed_at
          FROM tasks
         WHERE worker_started_epoch IS NULL
        """
    ).fetchall()
    for task_id, fingerprint, started_at, completed_at in rows:
        epoch, why = epoch_from_fingerprint(fingerprint)
        if _sane(epoch, now) and (completed_at is None or epoch <= completed_at):
            plan.append((task_id, epoch, why))
            continue
        # Fuente 2: la ejecución actual (o la última que sí tenga epoch). Preferimos esto a
        # `tasks.started_at`, que es de la tarjeta y no del proceso.
        row = conn.execute(
            """
            SELECT worker_started_epoch, started_at, ended_at
              FROM task_runs
             WHERE task_id = ?
             ORDER BY (id = (SELECT current_run_id FROM tasks WHERE id = ?)) DESC, id DESC
             LIMIT 1
            """,
            (task_id, task_id),
        ).fetchone()
        if row:
            run_epoch, run_started, run_ended = row
            for candidate, source in ((run_epoch, "task_runs.worker_started_epoch"),
                                      (run_started, "task_runs.started_at")):
                if _sane(candidate, now) and (run_ended is None or candidate <= run_ended) \
                        and (completed_at is None or candidate <= completed_at):
                    plan.append((task_id, candidate, source))
                    break
    return plan


def plan_fingerprint_normalization(conn: sqlite3.Connection, table: str,
                                   is_alive: Optional[Callable[[int], bool]] = None
                                   ) -> list[tuple[Any, int]]:
    """Filas con ``"|<centésimas>"`` en `worker_started_at` normalizables: ``(id, valor_int)``.

    El escritor anterior a t_7628b424 componía ``f"{instantiation}|{start}"``; sin *boot witness*
    (macOS) la primera parte era vacía y quedaba el pipe delante. El escritor nuevo emite el entero
    desnudo, así que quitar el pipe no cambia el hecho, sólo el formato. Una fila con `worker_pid` sólo
    entra si `is_alive` demuestra que ese proceso ya no existe: un gateway antiguo todavía en memoria
    compara ``str`` contra ``int`` y leería la normalización de un worker VIVO como PID reciclado.
    """
    out: list[tuple[Any, int]] = []
    for row_id, pid, raw in conn.execute(
        "SELECT id, worker_pid, worker_started_at FROM " + table +
        " WHERE typeof(worker_started_at) = 'text'"
    ).fetchall():
        if pid is not None and not (is_alive is not None and not _alive(is_alive, pid)):
            continue
        text = str(raw or "").strip()
        if not text.startswith("|"):
            continue
        tail = text[1:]
        if not tail.isdigit():
            continue
        value = int(tail)
        if value < _CENTISECONDS_FLOOR:
            continue
        out.append((row_id, value))
    return out


def _alive(is_alive: Callable[[int], bool], pid: Any) -> bool:
    """``is_alive`` a prueba de PIDs basura: ante cualquier duda (no entero, sonda que revienta) se
    responde que SÍ vive, porque el coste de equivocarse es reescribir la fila de un worker sano."""
    try:
        return bool(is_alive(int(pid)))
    except (TypeError, ValueError, OSError):
        return True


def repair(conn: sqlite3.Connection, apply: bool = False, now: Optional[int] = None,
           is_alive: Optional[Callable[[int], bool]] = None) -> dict[str, Any]:
    """Rellena `worker_started_epoch` desde fuentes verificables. Sin `apply` sólo informa.

    `is_alive` (opcional) permite normalizar también los fingerprints `"|<centésimas>"` de filas cuyo
    `worker_pid` ya no existe; sin sonda, esas filas se dejan como están.
    """
    now = int(now if now is not None else time.time())
    report: dict[str, Any] = {"applied": False, "now": now, "tables": {}}

    for table, planner, key in (("task_runs", plan_runs, "id"), ("tasks", plan_tasks, "id")):
        total = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        missing_before = conn.execute(
            f"SELECT count(*) FROM {table} WHERE worker_started_epoch IS NULL"
        ).fetchone()[0]
        plan = planner(conn, now)

        by_source: dict[str, int] = {}
        for _id, _epoch, source in plan:
            by_source[source] = by_source.get(source, 0) + 1

        written = 0
        if apply and plan:
            # Una sola transacción para toda la tabla: el board lo lee el motor mientras tanto y no
            # debe ver medias reparaciones. `commit/rollback` en vez de `BEGIN` porque quien abre la
            # conexión puede venir ya dentro de una transacción implícita.
            try:
                for row_id, epoch, _source in plan:
                    cur = conn.execute(
                        f"UPDATE {table} SET worker_started_epoch = ? "
                        f"WHERE {key} = ? AND worker_started_epoch IS NULL",
                        (epoch, row_id),
                    )
                    written += cur.rowcount
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        missing_after = conn.execute(
            f"SELECT count(*) FROM {table} WHERE worker_started_epoch IS NULL"
        ).fetchone()[0]

        fingerprint_plan = plan_fingerprint_normalization(conn, table, is_alive=is_alive)
        normalized = 0
        if apply and fingerprint_plan:
            try:
                for row_id, value in fingerprint_plan:
                    # `typeof = 'text'` en el WHERE: si el worker volvió a arrancar entre el plan y el
                    # UPDATE, la fila ya lleva un entero y no se pisa.
                    cur = conn.execute(
                        f"UPDATE {table} SET worker_started_at = ? "
                        f"WHERE {key} = ? AND typeof(worker_started_at) = 'text'",
                        (value, row_id),
                    )
                    normalized += cur.rowcount
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        pipe_left = conn.execute(
            f"SELECT count(*) FROM {table} "
            "WHERE typeof(worker_started_at) = 'text' AND worker_started_at LIKE '|%'"
        ).fetchone()[0]

        report["tables"][table] = {
            "rows": total,
            "missing_before": missing_before,
            "planned": len(plan),
            "written": written,
            "missing_after": missing_after,
            "by_source": by_source,
            "fingerprints": {
                "planned": len(fingerprint_plan),
                "normalized": normalized,
                "pipe_left": pipe_left,
            },
        }

    report["applied"] = bool(apply)
    report["anomalies"] = anomalies(conn)
    return report


def anomalies(conn: sqlite3.Connection, now: Optional[int] = None) -> dict[str, Any]:
    """Comprobaciones de cordura después de reparar: tipos, rango y duraciones imposibles."""
    now = int(now if now is not None else time.time())
    out: dict[str, Any] = {}
    for table, end_col in (("tasks", "completed_at"), ("task_runs", "ended_at")):
        row = conn.execute(
            f"""
            SELECT count(*)                                              AS filled,
                   sum(typeof(worker_started_epoch) <> 'integer')        AS wrong_type,
                   sum(worker_started_epoch < {SANE_MIN})                AS too_old,
                   sum(worker_started_epoch > {now + SANE_MAX_SKEW})     AS in_future,
                   sum({end_col} - worker_started_epoch < 0)             AS negative,
                   sum({end_col} - worker_started_epoch < -60)           AS negative_over_1min,
                   sum({end_col} - worker_started_epoch > 86400)         AS over_a_day
              FROM {table}
             WHERE worker_started_epoch IS NOT NULL AND {end_col} IS NOT NULL
            """
        ).fetchone()
        keys = ("filled_and_closed", "wrong_type", "too_old", "in_future", "negative",
                "negative_over_1min", "over_a_day")
        out[table] = dict(zip(keys, [value or 0 for value in row]))
        # Fingerprints que aún llevan el pipe vacío del escritor anterior (`"|<centésimas>"`). Debería
        # bajar a 0 en cuanto ningún gateway antiguo registre workers; mientras quede alguno es una fila
        # que un lector viejo podría no reconocer.
        out[table]["pipe_fingerprints"] = conn.execute(
            f"SELECT count(*) FROM {table} "
            "WHERE typeof(worker_started_at) = 'text' AND worker_started_at LIKE '|%'"
        ).fetchone()[0]
    return out


def profile_durations(conn: sqlite3.Connection, since: Optional[int] = None,
                      profile_col: str = "profile") -> list[dict[str, Any]]:
    """Duración medida por perfil: `ended_at - worker_started_epoch` de ejecuciones cerradas.

    Sólo entran filas con las dos puntas conocidas: la cobertura (cuántas de las cerradas son
    medibles) se devuelve junto a las cifras para no leer una mediana sobre una muestra sesgada.
    """
    where = ["ended_at IS NOT NULL"]
    args: list[Any] = []
    if since is not None:
        where.append("ended_at >= ?")
        args.append(since)
    rows = conn.execute(
        f"""
        SELECT coalesce({profile_col}, '?')                              AS profile,
               count(*)                                                  AS closed,
               sum(worker_started_epoch IS NOT NULL)                      AS measurable,
               avg(CASE WHEN worker_started_epoch IS NOT NULL AND ended_at >= worker_started_epoch
                        THEN ended_at - worker_started_epoch END)        AS mean_s,
               max(CASE WHEN worker_started_epoch IS NOT NULL
                        THEN ended_at - worker_started_epoch END)        AS max_s,
               sum(CASE WHEN worker_started_epoch IS NOT NULL
                        THEN ended_at - worker_started_epoch END)        AS total_s
          FROM task_runs
         WHERE {' AND '.join(where)}
         GROUP BY profile
        """,
        args,
    ).fetchall()

    out: list[dict[str, Any]] = []
    for profile, closed, measurable, mean_s, max_s, total_s in rows:
        samples = [
            row[0]
            for row in conn.execute(
                f"""
                SELECT ended_at - worker_started_epoch
                  FROM task_runs
                 WHERE {' AND '.join(where)}
                   AND coalesce({profile_col}, '?') = ?
                   AND worker_started_epoch IS NOT NULL
                   AND ended_at >= worker_started_epoch
                 ORDER BY 1
                """,
                args + [profile],
            )
        ]
        out.append({
            "profile": profile,
            "closed": closed,
            "measurable": measurable,
            "median_s": _quantile(samples, 0.5),
            "p90_s": _quantile(samples, 0.9),
            "mean_s": mean_s,
            "max_s": max_s,
            "total_s": total_s,
        })
    out.sort(key=lambda item: item["median_s"] or -1, reverse=True)
    return out


def _quantile(sorted_values: Iterable[float], q: float) -> Optional[float]:
    values = list(sorted_values)
    if not values:
        return None
    if len(values) == 1:
        return float(values[0])
    position = q * (len(values) - 1)
    low = int(position)
    high = min(low + 1, len(values) - 1)
    weight = position - low
    return float(values[low] * (1 - weight) + values[high] * weight)


def open_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def report_markdown(report: dict[str, Any], minutes: bool = True) -> str:
    """Informe legible del resultado de `repair` (para el board y para adjuntar a la tarjeta)."""
    unit = "min" if minutes else "s"
    lines = ["# Reparación de `worker_started_epoch`", ""]
    lines.append(f"- modo: **{'aplicado' if report.get('applied') else 'simulación (sin escribir)'}**")
    lines.append(f"- ahora: `{report['now']}`")
    lines.append("")
    lines.append("| tabla | filas | NULL antes | rellenables | escritas | NULL después |")
    lines.append("|---|---|---|---|---|---|")
    for table, data in report["tables"].items():
        lines.append(
            f"| `{table}` | {data['rows']} | {data['missing_before']} | {data['planned']} | "
            f"{data['written']} | {data['missing_after']} |"
        )
    lines.append("")
    lines.append("Fingerprints con el pipe vacío en `worker_started_at` (se respetan los de un worker vivo):")
    lines.append("")
    lines.append("| tabla | normalizables | normalizados | pipe restante |")
    lines.append("|---|---|---|---|")
    for table, data in report["tables"].items():
        fp = data.get("fingerprints") or {}
        lines.append(
            f"| `{table}` | {fp.get('planned', 0)} | {fp.get('normalized', 0)} | {fp.get('pipe_left', 0)} |"
        )
    lines.append("")
    for table, data in report["tables"].items():
        if not data["by_source"]:
            continue
        lines.append(f"Fuentes usadas en `{table}`:")
        lines.append("")
        for source, count in sorted(data["by_source"].items(), key=lambda item: -item[1]):
            lines.append(f"- {source}: **{count}**")
        lines.append("")
    lines.append("## Comprobaciones")
    lines.append("")
    lines.append("| tabla | cerradas con epoch | tipo ≠ integer | demasiado antiguo | en el futuro | "
                 "inversión < 1 min | inversión > 1 min | > 24 h |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for table, data in report["anomalies"].items():
        lines.append(
            f"| `{table}` | {data['filled_and_closed']} | {data['wrong_type']} | {data['too_old']} | "
            f"{data['in_future']} | {data['negative'] - data['negative_over_1min']} | "
            f"{data['negative_over_1min']} | {data['over_a_day']} |"
        )
    lines.append("")
    lines.append(f"Duraciones en {unit} (`ended_at - worker_started_epoch`):")
    lines.append("")
    return "\n".join(lines)


def dumps(report: dict[str, Any]) -> str:
    return json.dumps(report, indent=2, sort_keys=True)
