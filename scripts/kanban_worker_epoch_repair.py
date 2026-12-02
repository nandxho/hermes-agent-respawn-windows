#!/usr/bin/env python3
"""Repara `worker_started_epoch` en un board (t_7628b424). Por defecto NO escribe.

    scripts/kanban_worker_epoch_repair.py --board himex              # simulación, informe
    scripts/kanban_worker_epoch_repair.py --board himex --apply      # escribe y re-verifica

Qué hace: rellena el instante de arranque del worker (epoch en segundos) desde fuentes verificables
—el propio fingerprint cuando es convertible, `started_at` de la misma fila, o la ejecución de la
tarjeta— y deja en NULL lo que no tenga fuente, informándolo. Además quita el pipe vacío de los
fingerprints `"|<centésimas>"` (misma forma que ya emite el escritor nuevo) en filas sin worker vivo.
Nunca toca `worker_pid`. Ver `hermes_cli/kanban_worker_epoch.py` para el porqué.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hermes_cli import kanban_worker_epoch as kwe


def _pid_live(pid: int) -> bool:
    """Sonda de existencia real del PID (misma que usa el motor para el guard anti-reciclado).

    Se importa dentro de la función porque `kanban_db_dispatch` arrastra medio runtime; el reparador
    sólo lo necesita cuando hay fingerprints con pipe sobre filas con `worker_pid`.
    """
    from hermes_cli.kanban_db_dispatch import _pid_alive

    return _pid_alive(int(pid))


def board_roots() -> list[Path]:
    """Dónde pueden vivir los boards: bajo HERMES_HOME y bajo ~/.hermes.

    Con un perfil activo HERMES_HOME apunta al perfil, pero los boards son del usuario y viven en
    ~/.hermes/kanban; se prueban ambos antes de rendirse.
    """
    homes = [Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")), Path.home() / ".hermes"]
    roots: list[Path] = []
    for home in homes:
        candidate = home / "kanban" / "boards"
        if candidate not in roots:
            roots.append(candidate)
    return roots


def resolve_db(board: str | None, db: str | None) -> Path:
    if db:
        return Path(db).expanduser()
    if os.environ.get("KANBAN_DB") and not board:
        return Path(os.environ["KANBAN_DB"]).expanduser()
    tried: list[Path] = []
    for root in board_roots():
        if board:
            candidate = root / board / "kanban.db"
            if candidate.exists():
                return candidate
            tried.append(candidate)
        else:
            root_db = root.parent / "kanban.db"
            if root_db.exists():
                return root_db
    if board:
        raise SystemExit(f"no existe el board {board!r}; probé: " + ", ".join(str(path) for path in tried))
    raise SystemExit("indica --board o --db (no encontré un board por defecto)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--board", help="slug del board (p.ej. himex)")
    parser.add_argument("--db", help="ruta explícita a kanban.db")
    parser.add_argument("--apply", action="store_true", help="escribir los cambios (por defecto sólo simula)")
    parser.add_argument("--json", action="store_true", help="salida JSON en vez de markdown")
    args = parser.parse_args(argv)

    path = resolve_db(args.board, args.db)
    conn = kwe.open_db(str(path))
    try:
        if args.apply:
            # Copia de seguridad antes de la primera escritura: el board es la memoria del motor.
            backup = path.with_name(f"{path.name}.bak-worker-epoch-{os.path.getmtime(path):.0f}")
            if not backup.exists():
                dest = sqlite3.connect(str(backup))
                try:
                    conn.backup(dest)
                finally:
                    dest.close()
                print(f"respaldo: {backup}", file=sys.stderr)

        report = kwe.repair(conn, apply=args.apply, is_alive=_pid_live)
        report["db"] = str(path)
        if args.apply:
            # Re-verificación con el board ya escrito: la simulación no debe mentir.
            report["verify"] = kwe.repair(conn, apply=False)
    finally:
        conn.close()

    if args.json:
        print(kwe.dumps(report))
        return 0

    print(kwe.report_markdown(report))
    tables = report["tables"]
    written = sum(data["written"] for data in tables.values())
    remaining = sum(data["missing_after"] for data in tables.values())
    normalized = sum((data.get("fingerprints") or {}).get("normalized", 0) for data in tables.values())
    pipe_left = sum((data.get("fingerprints") or {}).get("pipe_left", 0) for data in tables.values())
    print(f"escritas: {written} · siguen en NULL: {remaining} (sin fuente verificable)")
    print(f"fingerprints normalizados: {normalized} · con pipe restante: {pipe_left}")
    if args.apply:
        again = report["verify"]["tables"]
        pending = sum(data["planned"] for data in again.values())
        print(f"verificación: {'OK — nada más que reparar' if pending == 0 else f'PENDIENTE — {pending} filas aún rellenables'}")
        bad = {table: data for table, data in report["anomalies"].items()
               if any(data[key] for key in ("wrong_type", "too_old", "in_future", "negative_over_1min"))}
        print("cordura: " + ("OK — sin tipos ni rangos imposibles" if not bad else f"REVISAR {bad}"))
        return 0 if pending == 0 else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
