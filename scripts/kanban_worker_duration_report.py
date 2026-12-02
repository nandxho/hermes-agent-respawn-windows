#!/usr/bin/env python3
"""Duración real de las ejecuciones por perfil, medida con `worker_started_epoch` (t_7628b424).

    scripts/kanban_worker_duration_report.py --board himex            # últimos 7 días
    scripts/kanban_worker_duration_report.py --board himex --days 30 --json

`ended_at - worker_started_epoch` es la única resta con sentido: `worker_started_at` es el
fingerprint del proceso (centésimas en macOS, ticks desde el arranque en Linux), no un instante.
Cada bloque trae su cobertura —cuántas ejecuciones cerradas son medibles— para no leer una mediana
sobre una muestra que se quedó corta.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hermes_cli import kanban_worker_epoch as kwe


def resolve_db(board: str | None, db: str | None) -> Path:
    if db:
        return Path(db).expanduser()
    roots = [Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")) / "kanban" / "boards",
             Path.home() / ".hermes" / "kanban" / "boards"]
    if board:
        for root in roots:
            candidate = root / board / "kanban.db"
            if candidate.exists():
                return candidate
        raise SystemExit(f"no existe el board {board!r}; probé: " + ", ".join(str(r / board / 'kanban.db') for r in roots))
    raise SystemExit("indica --board o --db")


def minutes(value: float | None) -> str:
    return "—" if value is None else f"{value / 60.0:.1f}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--board", help="slug del board (p.ej. himex)")
    parser.add_argument("--db", help="ruta explícita a kanban.db")
    parser.add_argument("--days", type=int, default=7, help="ventana hacia atrás en días (0 = todo)")
    parser.add_argument("--json", action="store_true", help="salida JSON")
    args = parser.parse_args(argv)

    since = None if args.days == 0 else int(time.time()) - args.days * 86400
    conn = kwe.open_db(str(resolve_db(args.board, args.db)))
    try:
        rows = kwe.profile_durations(conn, since=since)
    finally:
        conn.close()

    if args.json:
        print(json.dumps({"since": since, "profiles": rows}, indent=2, sort_keys=True))
        return 0

    total_closed = sum(row["closed"] for row in rows)
    total_measurable = sum(row["measurable"] for row in rows)
    window = "todo el histórico" if since is None else f"últimos {args.days} días"
    print(f"# Duración por perfil — {window}")
    print()
    print(f"Ejecuciones cerradas: {total_closed} · medibles: {total_measurable} "
          f"({(100.0 * total_measurable / total_closed) if total_closed else 0:.1f} %)")
    print()
    print("| perfil | cerradas | medibles | mediana (min) | p90 (min) | media (min) | máx (min) | total (h) |")
    print("|---|---|---|---|---|---|---|---|")
    for row in rows:
        total_h = "—" if row["total_s"] is None else f"{row['total_s'] / 3600.0:.1f}"
        print(
            f"| {row['profile']} | {row['closed']} | {row['measurable']} | {minutes(row['median_s'])} | "
            f"{minutes(row['p90_s'])} | {minutes(row['mean_s'])} | {minutes(row['max_s'])} | {total_h} |"
        )
    print()
    print("Duración = `ended_at - worker_started_epoch` (segundos). Las no medibles son ejecuciones")
    print("anteriores al campo y sin fuente verificable para derivarlo; se informan, no se inventan.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
