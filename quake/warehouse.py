"""Warehouse: a real DuckDB database file built from the lake.

The lake (Parquet / JSON files) stays the source of truth. After every run the warehouse is
rebuilt from it into a temp file and swapped in atomically, so the rebuild is idempotent and a
crash never leaves a half-written database. Schemas: raw (file catalog), stage, final, ops.
Constraints (primary keys, NOT NULL) are enforced on load: a duplicate event_id fails the build.

    python -m quake warehouse          # build / refresh
    python -m quake sql "SELECT ..."   # query it
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import duckdb

from . import config, storage

SCHEMA_SQL = Path(__file__).parent / "sql" / "warehouse.sql"
TABLES = ["raw.files", "stage.cities", "stage.usgs_events", "stage.emsc_events",
          "final.events", "ops.runs", "ops.task_runs", "ops.checks"]


def _ts(iso: str | None) -> datetime | None:
    if not iso:
        return None
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)


def _has(folder: Path, pattern: str) -> bool:
    return folder.exists() and any(folder.glob(pattern))


def _load_raw_catalog(con: duckdb.DuckDBPyConnection) -> None:
    rows = []
    for meta in sorted(config.RAW_DIR.glob("*/dt=*/*.meta.json")):
        m = json.loads(meta.read_text(encoding="utf-8"))
        data_file = meta.name.removesuffix(".meta.json") + ".json.gz"
        rows.append((meta.parent.joinpath(data_file).relative_to(config.DATA_DIR).as_posix(), m["source"],
                     m.get("run_id"), _ts(m.get("fetched_at")), m.get("bytes"), m.get("sha256"),
                     json.dumps(m.get("params", {}), sort_keys=True)))
    for z in sorted(config.RAW_DIR.glob("geonames/dt=*/*.zip")):  # the file source has no sidecar
        day = datetime.strptime(z.parent.name.removeprefix("dt="), "%Y-%m-%d")
        rows.append((z.relative_to(config.DATA_DIR).as_posix(), "geonames", None, day, z.stat().st_size,
                     hashlib.sha256(z.read_bytes()).hexdigest(), "{}"))
    if rows:
        con.executemany("INSERT INTO raw.files VALUES (?,?,?,?,?,?,?)", rows)


def _load_ops(con: duckdb.DuckDBPyConnection) -> None:
    runs, tasks, checks = [], [], []
    for r in storage.read_runs():
        rid = r["run_id"]
        rows = r.get("rows_raw", {})
        runs.append((rid, r.get("mode"), _ts(r.get("started_at")), _ts(r.get("finished_at")), r.get("duration_s"),
                     r.get("status"), rows.get("usgs"), rows.get("emsc"), r.get("bytes_raw"), r.get("final_rows"),
                     r.get("error")))
        for name, t in r.get("tasks", {}).items():
            tasks.append((rid, name, t.get("status"), t.get("duration_s"), t.get("error")))
        for c in r.get("checks", []):
            checks.append((rid, c["name"], c["passed"], c["failing_rows"], c.get("detail")))
    if runs:
        con.executemany("INSERT INTO ops.runs VALUES (?,?,?,?,?,?,?,?,?,?,?)", runs)
    if tasks:
        con.executemany("INSERT INTO ops.task_runs VALUES (?,?,?,?,?)", tasks)
    if checks:
        con.executemany("INSERT INTO ops.checks VALUES (?,?,?,?,?)", checks)


def build() -> dict[str, int]:
    """Full, atomic rebuild. Returns row counts per table."""
    path = config.WAREHOUSE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    for leftover in (tmp, tmp.with_name(tmp.name + ".wal")):
        leftover.unlink(missing_ok=True)

    con = duckdb.connect(str(tmp))
    try:
        con.execute(SCHEMA_SQL.read_text(encoding="utf-8").format(
            ALERT_NEAR_KM=config.ALERT_NEAR_KM, ALERT_NEAR_MAG=config.ALERT_NEAR_MAG,
            ALERT_REGION_MAG=config.ALERT_REGION_MAG))

        _load_raw_catalog(con)
        if (config.STAGE_DIR / "cities.parquet").exists():
            con.execute(f"INSERT INTO stage.cities SELECT * FROM read_parquet('{(config.STAGE_DIR / 'cities.parquet').as_posix()}')")
        for source in ("usgs", "emsc"):
            folder = config.STAGE_DIR / source
            if _has(folder, "*.parquet"):  # latest revision wins if an event ever sits in two month files
                con.execute(f"""INSERT INTO stage.{source}_events BY NAME
                    SELECT * FROM read_parquet('{(folder / '*.parquet').as_posix()}')
                    QUALIFY row_number() OVER (PARTITION BY source_event_id ORDER BY updated_at DESC NULLS LAST) = 1""")
        folder = config.FINAL_DIR / "events"
        if _has(folder, "*.parquet"):
            con.execute(f"""INSERT INTO final.events BY NAME
                SELECT * FROM read_parquet('{(folder / '*.parquet').as_posix()}')
                QUALIFY row_number() OVER (PARTITION BY event_id ORDER BY updated_at DESC NULLS LAST) = 1""")
        _load_ops(con)

        counts = {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in TABLES}
        con.execute("INSERT INTO ops.build_info VALUES (?, ?)",
                    [datetime.now(timezone.utc).replace(tzinfo=None), json.dumps(counts)])
        con.execute("CHECKPOINT")
    except Exception:
        con.close()
        tmp.unlink(missing_ok=True)
        raise
    con.close()
    os.replace(tmp, path)
    tmp.with_name(tmp.name + ".wal").unlink(missing_ok=True)
    return counts


def query(sql: str) -> tuple[list[str], list[tuple]]:
    """Read-only query against the warehouse file."""
    if not config.WAREHOUSE_PATH.exists():
        raise FileNotFoundError(f"{config.WAREHOUSE_PATH} does not exist yet: run `python -m quake warehouse`")
    con = duckdb.connect(str(config.WAREHOUSE_PATH), read_only=True)
    try:
        cur = con.execute(sql)
        return [d[0] for d in cur.description], cur.fetchall()
    finally:
        con.close()
