"""Fixed-work concurrent rehearsal, separate from the sequential methodology."""
import hashlib
import json
import math
import platform
import re
import sqlite3
import statistics
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from . import __version__
from .config import RehearsalError, integer
from .cli_support import safe_text
from .engine import (configure, create_index, deadline, drop_index, execute_statements,
                     file_sha256, lock_reads, ordinary_tables, page_usage, snapshot, verify_result,
                     workload_sha256)
from .resources import CURRENT, check_disk, preparation

SCHEMA_VERSION = 2
METHOD_VERSION = 1
MAX_OPERATIONS = 100_000
MAX_STATEMENTS = 1_000_000
SYNC_CODES = {"NORMAL": 1, "FULL": 2}


def settings(cfg, *, readers=2, writers=1, operations=20, rounds=3,
             journal="WAL", synchronous="NORMAL", busy_timeout_ms=None, wal_autocheckpoint=None):
    """Validate all limits before any database is opened."""
    integer(readers, 0, 8)
    integer(writers, 0, 8)
    integer(operations, 1, 1000)
    integer(rounds, 1, 10)
    if not readers + writers:
        raise RehearsalError("Нужен хотя бы один читатель или писатель")
    if (readers and not cfg["queries"]) or (writers and not cfg["writes"]):
        raise RehearsalError("Для каждого активного типа потока нужна соответствующая нагрузка")
    if readers and operations < len(cfg["queries"]) or writers and operations < len(cfg["writes"]):
        raise RehearsalError("Число операций на поток должно покрывать все его сценарии")
    if (readers + writers) * operations * rounds * 2 * len(cfg["candidates"]) > MAX_OPERATIONS:
        raise RehearsalError(f"Бюджет конкурентных операций превышает {MAX_OPERATIONS}")
    if writers and writers * operations * rounds * 2 * len(cfg["candidates"]) * max(len(w["statements"]) for w in cfg["writes"]) > MAX_STATEMENTS:
        raise RehearsalError(f"Верхняя граница числа DML-команд превышает {MAX_STATEMENTS}")
    if cfg["read_mode"] != "warm":
        raise RehearsalError("Конкурентная методика использует постоянные соединения; read_mode=cold не поддерживается")
    if journal not in ("DELETE", "WAL") or synchronous not in SYNC_CODES:
        raise RehearsalError("Допустимы DELETE/WAL и NORMAL/FULL")
    if busy_timeout_ms is None:
        busy_timeout_ms = min(1000, cfg["timeout_ms"])
    integer(busy_timeout_ms, 0, cfg["timeout_ms"])
    if wal_autocheckpoint is not None and journal != "WAL":
        raise RehearsalError("wal_autocheckpoint применим только к WAL")
    if journal == "WAL":
        wal_autocheckpoint = 1000 if wal_autocheckpoint is None else wal_autocheckpoint
        integer(wal_autocheckpoint, 0, 100000)
    if sqlite3.sqlite_version_info < (3, 37, 0) or not sqlite3.threadsafety:
        raise RehearsalError("Конкурентная методика требует SQLite 3.37+ с поддержкой потоков")
    return {"readers": readers, "writers": writers, "operations": operations, "rounds": rounds,
            "journal": journal, "synchronous": synchronous, "busy_timeout_ms": busy_timeout_ms,
            "wal_autocheckpoint": wal_autocheckpoint}


def open_connection(path, options):
    """Each worker owns one connection; no connections cross thread boundaries."""
    conn = sqlite3.connect(path, isolation_level=None, cached_statements=0, timeout=0)
    try:
        configure(conn)
        conn.execute(f'PRAGMA busy_timeout={options["busy_timeout_ms"]}')
        conn.execute(f'PRAGMA synchronous={options["synchronous"]}')
        conn.execute("PRAGMA foreign_keys=ON")
        if options["journal"] == "WAL":
            conn.execute(f'PRAGMA wal_autocheckpoint={options["wal_autocheckpoint"]}')
        if conn.execute("PRAGMA synchronous").fetchone()[0] != SYNC_CODES[options["synchronous"]]:
            raise RehearsalError("Не удалось установить synchronous")
        return conn
    except BaseException:
        conn.close()
        raise


def error_kind(error):
    if isinstance(error, RehearsalError) and error.code == "timeout":
        return "timeout"
    if isinstance(error, sqlite3.OperationalError):
        code = getattr(error, "sqlite_errorcode", None)
        if isinstance(code, int):
            if code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return "busy"
        # Python 3.10 has no sqlite_errorcode.
        elif str(error).lower() in ("database is locked", "database table is locked", "database schema is locked"):
            return "busy"
    return "error"


def consume(conn, query, cfg):
    with deadline(conn, cfg["timeout_ms"]) as check:
        with closing(conn.execute(query["sql"], query["params"])) as cursor:
            if cursor.description is None:
                raise RehearsalError("Ожидается SELECT с результатом")
            for number, _ in enumerate(cursor, 1):
                check()
                if number > cfg["max_rows"]:
                    raise RehearsalError("Превышен лимит строк SELECT")


def transaction(conn, workload, cfg, allowed_tables):
    """Commit only after the statement deadline; never report a committed write as failed.

    SQLite's busy handler also bounds lock waiting in COMMIT. A successful
    COMMIT remains successful even if a filesystem sync crossed the deadline.
    """
    try:
        with deadline(conn, cfg["timeout_ms"]) as check:
            conn.execute("BEGIN IMMEDIATE")
            changes = execute_statements(conn, workload, allowed_tables, check)
        conn.commit()
        return changes
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


def worker(path, kind, index, cfg, options, start_gate):
    workloads = cfg["queries"] if kind == "read" else cfg["writes"]
    # Setup exceptions abort the gate, so siblings cannot wait indefinitely.
    try:
        with closing(open_connection(path, options)) as conn:
            allowed_tables = ordinary_tables(conn) if kind == "write" else None
            if kind == "read":
                lock_reads(conn)
            start_gate.wait(timeout=30)
            samples = []
            for i in range(options["operations"]):
                task = (index + i) % len(workloads)
                workload = workloads[task]
                started = time.perf_counter_ns()
                detail = None
                try:
                    if kind == "read":
                        consume(conn, workload, cfg)
                        changes = None
                    else:
                        changes = transaction(conn, workload, cfg, allowed_tables)
                    status = "ok"
                except (sqlite3.Error, sqlite3.Warning, RehearsalError, OverflowError, ValueError) as error:
                    status = error_kind(error)
                    changes = None
                    if status == "error":
                        detail = safe_text(error)[:512]
                duration = (time.perf_counter_ns() - started) / 1_000_000
                sample = {"scenario": task, "status": status, "ms": duration}
                if changes is not None:
                    sample["changes"] = changes
                if detail is not None:
                    sample["detail"] = detail
                samples.append(sample)
            finished = time.perf_counter_ns()
            return {"kind": kind, "worker": index + 1, "operations": samples}, finished
    except BaseException:
        start_gate.abort()
        raise


def sidecar_bytes(path, suffix):
    file = Path(str(path) + suffix)
    return file.stat().st_size if file.exists() else 0


def aggregate(workers, elapsed_ms):
    summary = {}
    for kind in ("read", "write"):
        samples = [sample for worker_report in workers if worker_report["kind"] == kind
                   for sample in worker_report["operations"]]
        counts = {status: sum(s["status"] == status for s in samples)
                  for status in ("ok", "busy", "timeout", "error")}
        ordered = sorted(s["ms"] for s in samples if s["status"] == "ok")
        summary[kind] = {"attempted": len(samples), **counts,
                         "operations_per_second": counts["ok"] * 1000 / elapsed_ms,
                         "median_ms": statistics.median(ordered) if ordered else None,
                         "p95_ms": ordered[math.ceil(0.95 * len(ordered)) - 1] if ordered else None,
                         "p99_ms": ordered[math.ceil(0.99 * len(ordered)) - 1] if ordered else None}
    return summary


def final_checks(conn, cfg, options):
    # No read result data/digests are exported. Observe final state after all
    # writers stop, including each configured read and write verification.
    lock_reads(conn)
    checks = []
    queries = [("read", q["name"], q) for q in cfg["queries"]] if options["readers"] else []
    if options["writers"]:
        queries += [("write:" + w["name"], q["name"], q) for w in cfg["writes"] for q in w["verify"]]
    for group, name, query in queries:
        try:
            result = verify_result(conn, query, cfg)
            repeat = verify_result(conn, query, cfg)
            checks.append((group, name, result, result == repeat, None))
        except (sqlite3.Error, sqlite3.Warning, RehearsalError, OverflowError, ValueError) as error:
            checks.append((group, name, None, False, error_kind(error)))
    return checks


def run_round(template, cfg, options):
    # An anchor connection stays open until measurement and WAL observation
    # finish. Each measured phase has a freshly restored, private database.
    with tempfile.TemporaryDirectory(prefix="round-", dir=template.parent) as temp:
        path = Path(temp) / "load.sqlite"
        preparation(template, path, max(30000, cfg["timeout_ms"]), backup=snapshot)
        with closing(open_connection(path, options)) as anchor:
            actual = anchor.execute(f'PRAGMA journal_mode={options["journal"]}').fetchone()[0].upper()
            if actual != options["journal"]:
                raise RehearsalError("Не удалось установить выбранный journal_mode")
            anchor.execute(f'PRAGMA synchronous={options["synchronous"]}')
            if actual == "WAL":
                anchor.execute(f'PRAGMA wal_autocheckpoint={options["wal_autocheckpoint"]}')
                # A real schema read opens the WAL connection, without holding
                # a read transaction that would inhibit checkpoints.
                anchor.execute("SELECT count(*) FROM main.sqlite_schema").fetchall()
            accounting = CURRENT.get()
            if accounting is not None:
                check_disk(accounting["root"], max_temp_mib=accounting["max_temp_mib"],
                           min_free_mib=accounting["min_free_mib"])
            workers = [(kind, i) for kind, count in (("read", options["readers"]), ("write", options["writers"]))
                       for i in range(count)]
            timing = []
            gate = threading.Barrier(len(workers) + 1, action=lambda: timing.append(time.perf_counter_ns()))
            with ThreadPoolExecutor(max_workers=len(workers)) as pool:
                futures = [pool.submit(worker, path, kind, i, cfg, options, gate) for kind, i in workers]
                try:
                    gate.wait(timeout=30)
                except threading.BrokenBarrierError as error:
                    # Surface the real setup error rather than a sibling barrier failure.
                    for future in futures:
                        try:
                            future.result()
                        except threading.BrokenBarrierError:
                            continue
                    raise RehearsalError("Не удалось синхронизировать потоки", code="timeout") from error
                results = [f.result() for f in futures]
            elapsed = max(1, max(end for _, end in results) - timing[0]) / 1_000_000
            records = [record for record, _ in results]
            wal_bytes = sidecar_bytes(path, "-wal")
            checkpoint = None
            if actual == "WAL":
                started = time.perf_counter_ns()
                busy, log, done = anchor.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                checkpoint = {"busy": busy, "log_frames": log, "checkpointed_frames": done,
                              "ms": (time.perf_counter_ns() - started) / 1_000_000}
            checks = final_checks(anchor, cfg, options)
        return {"elapsed_ms": elapsed, "workers": records, "summary": aggregate(records, elapsed),
                "wal_bytes": wal_bytes, "checkpoint": checkpoint}, checks


def totals(run):
    """Compare committed changes by scenario/statement, not thread schedule."""
    result = {}
    for work in run["workers"]:
        if work["kind"] != "write":
            continue
        for op in work["operations"]:
            if op["status"] == "ok":
                scenario = op["scenario"]
                counts = result.setdefault(scenario, [0] * len(op["changes"]))
                for i, count in enumerate(op["changes"]):
                    counts[i] += count
    return result


def compare_round(left, right, left_checks, right_checks):
    checks = [{"group": a[0], "name": a[1], "baseline_rows": a[2][1] if a[2] else None,
               "candidate_rows": b[2][1] if b[2] else None,
               "baseline_stable": a[3], "candidate_stable": b[3],
               "baseline_error": a[4], "candidate_error": b[4],
               "match": a[2] is not None and a[2] == b[2] and a[3] and b[3]}
              for a, b in zip(left_checks, right_checks)]
    all_ok = all(s["attempted"] == s["ok"] for run in (left, right) for s in run["summary"].values())
    changes_match = totals(left) == totals(right)
    return {"all_operations_succeeded": all_ok, "changes_match": changes_match, "checks": checks,
            "result_match": all_ok and changes_match and all(c["match"] for c in checks)}


def prepare_template(path, cfg, candidate=None):
    warnings = []
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        configure(conn)
        if conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0].upper() != "DELETE":
            raise RehearsalError("Не удалось подготовить закрытый снимок DELETE")
        with deadline(conn, max(30000, cfg["timeout_ms"])):
            conn.execute("BEGIN")
            if candidate:
                for index in candidate["drop_indexes"]:
                    row = conn.execute("SELECT sql FROM main.sqlite_schema WHERE type='index' AND name=? COLLATE NOCASE", (index,)).fetchone()
                    if row and row[0] and re.match(r"CREATE\s+UNIQUE\s+INDEX", row[0], re.IGNORECASE):
                        warnings.append(f"Удаление UNIQUE-индекса {index} может изменить ограничения целостности")
                    drop_index(conn, index)
                for spec in candidate["indexes"]:
                    create_index(conn, spec)
            if cfg["analyze"]:
                conn.execute("ANALYZE")
            conn.commit()
    return warnings


def definition_sha256(candidate):
    definition = {key: candidate[key] for key in ("indexes", "drop_indexes")}
    raw = json.dumps(definition, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def template_used_bytes(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        return page_usage(conn)["used_bytes"]


def run_concurrency(source, cfg, options, *, temp_dir=None, max_temp_mib=None, min_free_mib=0):
    options = settings(cfg, **options)
    source = Path(source)
    if not source.is_file():
        raise RehearsalError("Исходная база не найдена")
    with tempfile.TemporaryDirectory(prefix="sir-concurrent-", dir=temp_dir) as temp:
        root = Path(temp)
        accounting = {"root": root, "max_temp_mib": max_temp_mib, "min_free_mib": min_free_mib,
                      "copy_ms": 0.0, "logical_copy_bytes": 0, "methods": {}}
        token = CURRENT.set(accounting)
        try:
            base = root / "baseline.sqlite"
            preparation(source, base, max(30000, cfg["timeout_ms"]), backup=snapshot, live=True)
            source_digest = file_sha256(base)
            prepare_template(base, cfg)
            baseline_used = template_used_bytes(base)
            candidates = []
            for candidate in cfg["candidates"]:
                with tempfile.TemporaryDirectory(prefix="candidate-", dir=root) as ctemp:
                    trial = Path(ctemp) / "candidate.sqlite"
                    preparation(base, trial, max(30000, cfg["timeout_ms"]), backup=snapshot)
                    warnings = prepare_template(trial, cfg, candidate)
                    candidate_used = template_used_bytes(trial)
                    rounds = []
                    reference = None
                    for j in range(options["rounds"]):
                        runs = [None, None]
                        for side in (0, 1) if j % 2 == 0 else (1, 0):
                            runs[side] = run_round((base, trial)[side], cfg, options)
                        (left, a), (right, b) = runs
                        comparison = compare_round(left, right, a, b)
                        signature = (a, totals(left))
                        if reference is None:
                            reference = signature
                        stable = signature == reference and (b, totals(right)) == reference
                        rounds.append({"round": j + 1, "order": "baseline_first" if j % 2 == 0 else "candidate_first",
                                       "baseline": left, "candidate": right, **comparison,
                                       "stable_across_rounds": stable,
                                       "result_match": comparison["result_match"] and stable})
                    candidates.append({"name": candidate["name"], "definition_sha256": definition_sha256(candidate),
                                       "baseline_used_bytes": baseline_used, "candidate_used_bytes": candidate_used,
                                       "warnings": warnings, "rounds": rounds,
                                       "result_match": all(r["result_match"] for r in rounds)})
            return {"report_type": "concurrency", "schema_version": SCHEMA_VERSION,
                    "concurrency_method_version": METHOD_VERSION, "tool_version": __version__,
                    "sqlite_version": sqlite3.sqlite_version, "database": source.name,
                    "source_sha256": source_digest, "workload_sha256": workload_sha256(cfg),
                    "environment": {"python": platform.python_version(), "system": platform.system(),
                                    "release": platform.release(), "machine": platform.machine()},
                    "settings": {**options, "timeout_ms": cfg["timeout_ms"], "max_rows": cfg["max_rows"],
                                 "analyze": cfg["analyze"]},
                    "scenarios": {"read": [q["name"] for q in cfg["queries"]],
                                  "write": [w["name"] for w in cfg["writes"]]},
                    "preparation": {k: accounting[k] for k in ("copy_ms", "logical_copy_bytes", "methods")},
                    "complete": True, "result_match": all(c["result_match"] for c in candidates),
                    "candidates": candidates}
        finally:
            CURRENT.reset(token)
