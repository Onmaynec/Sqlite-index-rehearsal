"""Preflight without executing workload queries against the source."""
import json
import platform
import shutil
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Iterator

from . import __version__
from .cli_support import Parser, failure, reserve_outputs, write_json
from .compare import load_report
from .config import RehearsalError, integer, load_config, validate_config
from .engine import configure, create_index, deadline, drop_index, ident, lock_reads, ordinary_tables, plan, snapshot


@contextmanager
def private_db(source: Path, timeout: int) -> Iterator[sqlite3.Connection]:
    with tempfile.TemporaryDirectory(prefix="sir-preflight-") as root:
        path = Path(root) / "snapshot.sqlite"
        snapshot(source, path, timeout)
        with closing(sqlite3.connect(path, isolation_level=None)) as conn:
            configure(conn)
            yield conn


def doctor(temp_dir: Path | None) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="sir-doctor-", dir=temp_dir) as root:
        with closing(sqlite3.connect(":memory:")) as conn:
            options = {row[0] for row in conn.execute("PRAGMA compile_options")}
            conn.execute("SELECT 1").fetchone()
        return {"version": __version__, "python": platform.python_version(),
                "sqlite": sqlite3.sqlite_version, "python_supported": True,
                "write_workloads_supported": sqlite3.sqlite_version_info >= (3, 37, 0),
                "dbstat_compiled": "ENABLE_DBSTAT_VTAB" in options,
                "temporary_directory_writable": True, "free_bytes": shutil.disk_usage(root).free}


def validate_database(source: Path, cfg: dict) -> None:
    with private_db(source, cfg["timeout_ms"]) as conn:
        for candidate in cfg["candidates"]:
            conn.execute("SAVEPOINT candidate")
            try:
                with deadline(conn, cfg["timeout_ms"]):
                    for name in candidate["drop_indexes"]:
                        drop_index(conn, name)
                    for index in candidate["indexes"]:
                        create_index(conn, index)
            finally:
                conn.execute("ROLLBACK TO candidate")
                conn.execute("RELEASE candidate")
        lock_reads(conn)
        for query in cfg["queries"] + [q for w in cfg["writes"] for q in w["verify"]]:
            plan(conn, query, cfg)


def scaffold(source: Path, timeout: int) -> dict:
    with private_db(source, timeout) as conn:
        tables = sorted(ordinary_tables(conn))
        names = {row[0].casefold() for row in conn.execute("SELECT name FROM main.sqlite_schema")}
        for table in tables:
            cols = [row[1] for row in conn.execute("PRAGMA main.table_xinfo(" + ident(table) + ")") if row[6] == 0]
            if cols:
                column = cols[0]
                name, suffix = "sir_example_idx", 1
                while name.casefold() in names:
                    name = f"sir_example_idx_{suffix}"
                    suffix += 1
                cfg = {"queries": [{"name": "count_non_null",
                                    "sql": f"SELECT count(*) FROM {ident(table)} WHERE {ident(column)} IS NOT NULL"}],
                       "candidates": [{"name": "example_index", "indexes": [{"name": name, "table": table, "columns": [column]}]}]}
                return validate_config(cfg)
    raise RehearsalError("В базе нет обычной таблицы с доступными столбцами")


def diagnostic_main(command: str, argv: list[str]) -> int:
    parser = Parser(prog=f"indexrehearsal {command}")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    if command == "doctor":
        parser.add_argument("--temp-dir", type=Path)
    elif command == "validate":
        parser.add_argument("file", type=Path)
        parser.add_argument("--kind", choices=("workload", "report", "concurrency"), default="workload")
        parser.add_argument("--database", type=Path)
        parser.add_argument("--allow-no-candidates", action="store_true")
    else:
        parser.add_argument("database", type=Path)
        parser.add_argument("--workload", type=Path, required=True)
        parser.add_argument("--timeout-ms", type=int, default=5000)
    args = parser.parse_args(argv)
    try:
        if command == "doctor":
            result = doctor(args.temp_dir)
        elif command == "validate":
            if args.kind in ("report", "concurrency"):
                if args.database or args.allow_no_candidates:
                    raise RehearsalError("Параметры --database и --allow-no-candidates применимы только к нагрузке")
                if args.kind == "concurrency":
                    from .concurrency_validation import load_concurrency_report
                    load_concurrency_report(args.file)
                else:
                    load_report(args.file)
                result = {"valid": True, "kind": args.kind}
            else:
                cfg = load_config(args.file, require_candidates=not args.allow_no_candidates)
                if args.database:
                    validate_database(args.database, cfg)
                result = {"valid": True, "kind": "workload", "candidates": len(cfg["candidates"]),
                          "read_queries": len(cfg["queries"]), "write_workloads": len(cfg["writes"]),
                          "database_checked": args.database is not None, "writes_executed": False}
        else:
            integer(args.timeout_ms, 1, 300000)
            reserve_outputs([args.workload], database=args.database)
            cfg = scaffold(args.database, args.timeout_ms)
            write_json(args.workload, cfg)
            result = {"created": str(args.workload), "candidates": 1, "read_queries": 1}
        if args.format == "json":
            print(json.dumps(result, ensure_ascii=True, indent=2))
        else:
            labels = {"version":"Версия", "python":"Python", "sqlite":"SQLite", "python_supported":"Python поддерживается",
                      "write_workloads_supported":"Запись поддерживается", "dbstat_compiled":"dbstat включён",
                      "temporary_directory_writable":"Временный каталог доступен", "free_bytes":"Свободно байт",
                      "valid":"Формат корректен", "kind":"Формат", "candidates":"Варианты", "read_queries":"SELECT",
                      "write_workloads":"Нагрузки записи", "database_checked":"Проверена копия базы", "writes_executed":"Выполнялись DML",
                      "created":"Создан файл нагрузки"}
            for key, value in result.items():
                print(f"{labels[key]}: {('да' if value else 'нет') if isinstance(value, bool) else value}")
        return 0
    except (RehearsalError, OSError, ValueError, sqlite3.Error, OverflowError, RecursionError) as error:
        return failure(error)
