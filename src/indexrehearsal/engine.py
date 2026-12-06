import hashlib
import hmac
import re
import json
import platform
import math
import sqlite3
import statistics
import struct
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path

from . import __version__
from .config import RehearsalError, validate_index
from .resources import CURRENT, check_disk, preparation


def ident(value):
    return '"' + value.replace('"', '""') + '"'


@contextmanager
def deadline(conn, timeout_ms):
    end = time.monotonic() + timeout_ms / 1000

    def check():
        if time.monotonic() >= end:
            raise RehearsalError("operation timed out", code="timeout")

    conn.set_progress_handler(lambda: int(time.monotonic() >= end), 1000)
    try:
        check()
        yield check
        check()
    except sqlite3.OperationalError as error:
        if time.monotonic() >= end:
            raise RehearsalError("operation timed out", code="timeout") from error
        raise
    finally:
        conn.set_progress_handler(None, 0)


def configure(conn):
    conn.execute("PRAGMA trusted_schema=OFF")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-16384")
    conn.execute("PRAGMA busy_timeout=1000")


def snapshot(source, dest, timeout_ms):
    end = time.monotonic() + timeout_ms / 1000

    def progress(status, remaining, total):
        if time.monotonic() >= end:
            raise RehearsalError("database backup timed out", code="timeout")

    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as original:
        with closing(sqlite3.connect(dest)) as copy:
            context = CURRENT.get()
            if context is not None:
                size = original.execute("PRAGMA page_count").fetchone()[0] * original.execute("PRAGMA page_size").fetchone()[0]
                check_disk(context["root"], max_temp_mib=context["max_temp_mib"],
                           min_free_mib=context["min_free_mib"], additional=size)
            original.backup(copy, pages=256, progress=progress, sleep=0.02)
            progress(0, 0, 0)


def page_usage(conn):
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    page_count = conn.execute("PRAGMA page_count").fetchone()[0]
    free = conn.execute("PRAGMA freelist_count").fetchone()[0]
    return {"allocated_bytes": page_size * page_count, "used_bytes": page_size * (page_count - free)}


def key_sql(key):
    term = ident(key["column"]) if "column" in key else "(" + key["expression"] + ")"
    if "collation" in key:
        term += " COLLATE " + ident(key["collation"])
    if "order" in key:
        term += " " + key["order"]
    return term


def ordinary_tables(conn):
    if sqlite3.sqlite_version_info >= (3, 37, 0):
        return {row[1] for row in conn.execute("PRAGMA main.table_list")
                if row[0] == "main" and row[2] == "table" and not row[1].lower().startswith("sqlite_")}
    rows = conn.execute("SELECT name, sql FROM main.sqlite_schema WHERE type='table'").fetchall()
    # Older SQLite cannot reliably distinguish virtual-table shadow tables.
    if any((sql or "").lstrip().upper().startswith("CREATE VIRTUAL TABLE") for _, sql in rows):
        raise RehearsalError("SQLite 3.37+ required for index changes in databases with virtual tables")
    return {name for name, _ in rows if not name.lower().startswith("sqlite_")}


# Match complete SQLite tokens so quotes inside literals/comments are left alone.
_SQL_TOKEN = re.compile(
    r"""--[^\n]*|/\*[\s\S]*?(?:\*/|$)|'(?:''|[^'])*'|\[[^\]]*\]|`(?:``|[^`])*`|"(?:""|[^"])*" """
    .rstrip()
)

def strict_fragment(fragment):
    # Backtick-quoted identifiers have no double-quoted-string fallback.
    # This also works on Python versions without Connection.setconfig().
    def replace(match):
        token = match.group()
        if token.startswith('"'):
            value = token[1:-1].replace('""', '"')
            return "`" + value.replace("`", "``") + "`"
        return token
    return _SQL_TOKEN.sub(replace, fragment)


@contextmanager
def strict_ddl(conn):
    """Disable DQS for DDL where sqlite3 exposes the option; otherwise rewrite tokens."""
    option = getattr(sqlite3, "SQLITE_DBCONFIG_DQS_DDL", None)
    if option is not None and hasattr(conn, "setconfig"):
        try:
            previous = conn.getconfig(option)
            conn.setconfig(option, False)
        except sqlite3.Error:
            pass
        else:
            try:
                yield lambda fragment: fragment
            finally:
                conn.setconfig(option, previous)
            return
    yield strict_fragment


def create_index(conn, spec):
    validate_index(spec)
    table = conn.execute("SELECT name FROM main.sqlite_schema WHERE type='table' AND name=? COLLATE NOCASE", (spec["table"],)).fetchone()
    if not table or table[0] not in ordinary_tables(conn):
        raise RehearsalError(f"unsupported or missing table: {spec['table']}")
    columns = {row[1] for row in conn.execute("PRAGMA main.table_xinfo(" + ident(table[0]) + ")") if row[6] in (0, 2, 3)}
    keys = spec["keys"] if "keys" in spec else [{"column": column} for column in spec["columns"]]
    with strict_ddl(conn) as normalize:
        chosen = []
        for key in keys:
            if "column" in key and key["column"] not in columns:
                raise RehearsalError(f"unknown ordinary column: {table[0]}.{key['column']}")
            strict_key = dict(key)
            if "expression" in strict_key:
                strict_key["expression"] = normalize(strict_key["expression"])
            chosen.append(key_sql(strict_key))
        sql = f"CREATE INDEX main.{ident(spec['name'])} ON {ident(table[0])} ({', '.join(chosen)})"
        if "where" in spec:
            sql += " WHERE " + normalize(spec["where"])
        conn.execute(sql)


def drop_index(conn, index_name):
    row = conn.execute(
        "SELECT name, sql, tbl_name FROM main.sqlite_schema WHERE type='index' AND name=? COLLATE NOCASE",
        (index_name,),
    ).fetchone()
    if not row:
        raise RehearsalError(f"index to remove does not exist: {index_name}")
    if row[1] is None or row[0].lower().startswith("sqlite_"):
        raise RehearsalError(f"cannot remove a reserved SQLite index: {index_name}")
    if row[2] not in ordinary_tables(conn):
        raise RehearsalError(f"unsupported table for index removal: {row[2]}")
    conn.execute("DROP INDEX main." + ident(row[0]))


def read_authorizer(action, arg1, arg2, db, source):
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
               sqlite3.SQLITE_RECURSIVE}
    if action not in allowed:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() in {"load_extension", "writefile", "readfile", "fts3_tokenizer"}:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def lock_reads(conn):
    conn.execute("PRAGMA query_only=ON")
    conn.set_authorizer(read_authorizer)


def row_digest(row):
    h = hashlib.sha256()
    for value in row:
        if value is None:
            tag, data = b"n", b""
        elif isinstance(value, int):
            tag, data = b"i", str(value).encode("ascii")
        elif isinstance(value, float):
            tag, data = b"f", struct.pack(">d", value)
        elif isinstance(value, bytes):
            tag, data = b"b", value
        else:
            tag, data = b"s", value.encode("utf-8")
        h.update(tag + struct.pack(">Q", len(data)) + data)
    return h.digest()


def verify_result(conn, query, cfg):
    hashes = []
    with deadline(conn, cfg["timeout_ms"]) as check:
        cur = conn.execute(query["sql"], query["params"])
        check()
        if cur.description is None:
            raise RehearsalError("only result-returning read queries are supported")
        names = [col[0] for col in cur.description]
        for row in cur:
            check()
            if len(hashes) >= cfg["max_rows"]:
                raise RehearsalError(f"row limit exceeded for {query['name']}")
            hashes.append(row_digest(row))
        if not query["ordered"]:
            hashes.sort()
        digest = hashlib.sha256()
        for value in hashes:
            digest.update(value)
        return names, len(hashes), digest.digest()


def measure(conn, query, cfg):
    with deadline(conn, cfg["timeout_ms"]):
        start = time.perf_counter_ns()
        cur = conn.execute(query["sql"], query["params"])
        rows = 0
        for _ in cur:
            rows += 1
            if rows > cfg["max_rows"]:
                raise RehearsalError(f"row limit exceeded for {query['name']}")
        return (time.perf_counter_ns() - start) / 1_000_000


def plan(conn, query, cfg):
    with deadline(conn, cfg["timeout_ms"]):
        return [{"id": row[0], "parent": row[1], "detail": row[3]} for row in conn.execute("EXPLAIN QUERY PLAN " + query["sql"], query["params"])]


def median_interval(samples):
    """Distribution-free two-sided >=95% order-statistic interval, or None."""
    ordered = sorted(samples)
    n = len(ordered)
    k = 0
    for i in range(1, (n + 1) // 2 + 1):
        if 2 * sum(math.comb(n, j) for j in range(i)) / (2 ** n) <= 0.05:
            k = i
        else:
            break
    return [ordered[k - 1], ordered[n - k]] if k else None


def paired_interval(baseline, candidate):
    ratios = [b / a for a, b in zip(baseline, candidate) if a > 0]
    return median_interval(ratios) if len(ratios) == len(baseline) and all(math.isfinite(x) for x in ratios) else None


def stats(samples):
    ordered = sorted(samples)
    return {
        "median_ms": statistics.median(samples),
        "p95_ms": ordered[math.ceil(len(ordered) * 0.95) - 1],
        "min_ms": min(samples),
        "p99_ms": ordered[math.ceil(len(ordered) * 0.99) - 1],
        "median_ci95_ms": median_interval(samples),
        "samples_ms": samples,
    }


def execute_statements(conn, workload, allowed_tables, check):
    """Guard all DML, including triggers, on a private main database."""
    dml = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}
    wrote = False

    def authorize(action, arg1, arg2, db, source):
        nonlocal wrote
        if action in dml:
            if db != "main" or arg1 not in allowed_tables:
                return sqlite3.SQLITE_DENY
            wrote = True
            return sqlite3.SQLITE_OK
        return read_authorizer(action, arg1, arg2, db, source)

    changes = []
    conn.set_authorizer(authorize)
    try:
        for statement in workload["statements"]:
            check()
            wrote = False
            count = conn.total_changes
            with closing(conn.execute(statement["sql"], statement["params"])) as cursor:
                if not wrote or cursor.description is not None:
                    raise RehearsalError("write statements must be INSERT, UPDATE or DELETE without RETURNING")
                changes.append(conn.total_changes - count)
        return changes
    finally:
        conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)


def run_write_sample(template, workload, cfg):
    with tempfile.TemporaryDirectory(dir=template.parent, prefix="write-") as temp:
        target = Path(temp) / "sample.sqlite"
        preparation(template, target, max(30000, cfg["timeout_ms"]), backup=snapshot)
        with closing(sqlite3.connect(target, isolation_level=None, cached_statements=0)) as conn:
            configure(conn)
            if conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0].lower() != "delete":
                raise RehearsalError("cannot select DELETE journal mode")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA foreign_keys=ON")
            if sqlite3.sqlite_version_info < (3, 37, 0):
                raise RehearsalError("write workloads require SQLite 3.37 or newer")
            allowed_tables = ordinary_tables(conn)
            before = page_usage(conn)
            changes = []
            try:
                with deadline(conn, cfg["timeout_ms"]) as check:
                    start = time.perf_counter_ns()
                    conn.execute("BEGIN IMMEDIATE")
                    changes = execute_statements(conn, workload, allowed_tables, check)
                    check()
                    conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
                    conn.commit()
                    elapsed = (time.perf_counter_ns() - start) / 1_000_000
            except BaseException:
                conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
                if conn.in_transaction:
                    conn.rollback()
                raise
            after = page_usage(conn)
            lock_reads(conn)
            checks = [verify_result(conn, query, cfg) for query in workload["verify"]]
            return {
                "ms": elapsed,
                "changes": changes,
                "checks": checks,
                "used_growth": after["used_bytes"] - before["used_bytes"],
                "allocated_growth": after["allocated_bytes"] - before["allocated_bytes"],
            }


def result_fingerprint(key, result):
    names, count, digest = result
    meta = json.dumps([names, count], ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return hmac.new(key, b"indexrehearsal/result/v1\0" + meta + b"\0" + digest, hashlib.sha256).hexdigest()


def fingerprint_fields(key, left, right):
    if key is None:
        return {}
    return {"result_fingerprints": {"baseline": result_fingerprint(key, left),
                                    "candidate": result_fingerprint(key, right)}}


def compare_writes(baseline, candidate, workload, cfg, result_key=None):
    templates = (baseline, candidate)
    references = [run_write_sample(template, workload, cfg) for template in templates]
    samples = [[], []]
    stable = [True, True]
    check_matches = [a == b for a, b in zip(references[0]["checks"], references[1]["checks"])]
    changes_match = references[0]["changes"] == references[1]["changes"]
    for i in range(cfg["warmup"] + cfg["runs"]):
        for j in (0, 1) if i % 2 == 0 else (1, 0):
            sample = run_write_sample(templates[j], workload, cfg)
            reference = references[j]
            same_changes = sample["changes"] == reference["changes"]
            same_checks = [a == b for a, b in zip(sample["checks"], reference["checks"])]
            stable[j] &= same_changes and all(same_checks)
            changes_match &= same_changes
            check_matches = [old and new for old, new in zip(check_matches, same_checks)]
            if i >= cfg["warmup"]:
                samples[j].append(sample["ms"])
    a, b = map(stats, samples)
    return {
        "name": workload["name"],
        **({"weight": workload["weight"]} if "weight" in workload else {}),
        "paired_ratio_ci95": paired_interval(*samples),
        "statement_count": len(workload["statements"]),
        "baseline": a, "candidate": b,
        "slowdown": b["median_ms"] / a["median_ms"] if a["median_ms"] else None,
        "baseline_changes": references[0]["changes"],
        "candidate_changes": references[1]["changes"],
        "changes_match": changes_match,
        "baseline_stable": stable[0], "candidate_stable": stable[1],
        "baseline_used_growth_bytes": references[0]["used_growth"],
        "candidate_used_growth_bytes": references[1]["used_growth"],
        "baseline_allocated_growth_bytes": references[0]["allocated_growth"],
        "candidate_allocated_growth_bytes": references[1]["allocated_growth"],
        "verification": [
            {"name": query["name"], "rows": left[1], "candidate_rows": right[1],
             "ordered": query["ordered"], "result_match": match,
             **fingerprint_fields(result_key, left, right)}
            for query, left, right, match in zip(workload["verify"], references[0]["checks"],
                                                  references[1]["checks"], check_matches)
        ],
        "result_match": changes_match and all(check_matches),
    }



def run_candidate(baseline, candidate_path, candidate, cfg, result_key=None):
    preparation(baseline, candidate_path, max(30000, cfg["timeout_ms"]), backup=snapshot)
    with closing(sqlite3.connect(baseline)) as original, closing(sqlite3.connect(candidate_path)) as trial:
        configure(original)
        configure(trial)
        start = time.perf_counter_ns()
        with deadline(trial, max(30000, cfg["timeout_ms"])):
            trial.execute("BEGIN")
            for index_name in candidate.get("drop_indexes", []):
                drop_index(trial, index_name)
            for spec in candidate["indexes"]:
                create_index(trial, spec)
            if cfg["analyze"]:
                trial.execute("ANALYZE")
            trial.commit()
        build_ms = (time.perf_counter_ns() - start) / 1_000_000
        base_size, trial_size = page_usage(original), page_usage(trial)
        lock_reads(original)
        lock_reads(trial)
        queries = []
        for query in cfg["queries"]:
            before = verify_result(original, query, cfg)
            after = verify_result(trial, query, cfg)
            baseline_plan, trial_plan = plan(original, query, cfg), plan(trial, query, cfg)
            samples = [[], []]
            stable = [True, True]
            connections = (original, trial)
            paths = (baseline, candidate_path)
            references = (before, after)
            prep_ms = 0.0
            for i in range(cfg["warmup"] + cfg["runs"]):
                for j in (0, 1) if i % 2 == 0 else (1, 0):
                    conn = connections[j]
                    if cfg.get("read_mode", "warm") == "cold":
                        started = time.perf_counter_ns()
                        with closing(sqlite3.connect(paths[j], cached_statements=0)) as fresh:
                            configure(fresh)
                            lock_reads(fresh)
                            prep_ms += (time.perf_counter_ns() - started) / 1_000_000
                            elapsed = measure(fresh, query, cfg)
                    else:
                        elapsed = measure(conn, query, cfg)
                    # Independent execution: verification is never part of timed samples.
                    stable[j] &= verify_result(conn, query, cfg) == references[j]
                    if i >= cfg["warmup"]:
                        samples[j].append(elapsed)
            a, b = map(stats, samples)
            queries.append({
                "name": query["name"], "rows": before[1], "candidate_rows": after[1],
                **({"weight": query["weight"]} if "weight" in query else {}),
                "ordered": query["ordered"], "result_match": before == after and all(stable),
                "baseline_stable": stable[0], "candidate_stable": stable[1],
                **fingerprint_fields(result_key, before, after),
                "baseline": a, "candidate": b,
                "paired_ratio_ci95": paired_interval(*samples),
                "connection_prep_ms": prep_ms,
                "speedup": a["median_ms"] / b["median_ms"] if b["median_ms"] else None,
                "baseline_plan": baseline_plan, "candidate_plan": trial_plan,
            })
    writes = []
    for workload in cfg.get("writes", []):
        try:
            writes.append(compare_writes(baseline, candidate_path, workload, cfg, result_key))
        except (sqlite3.Error, sqlite3.Warning, RehearsalError, OverflowError) as error:
            raise RehearsalError(f"{workload['name']}: {error}") from error
    return {
        "name": candidate["name"], "indexes": candidate["indexes"],
        "drop_indexes": candidate.get("drop_indexes", []), "build_ms": build_ms,
        "baseline_size": base_size, "candidate_size": trial_size,
        "extra_used_bytes": trial_size["used_bytes"] - base_size["used_bytes"],
        "queries": queries, "writes": writes,
    }


def file_sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def workload_sha256(cfg):
    data = {"queries": cfg["queries"], "writes": cfg.get("writes", [])}
    raw = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def rehearse(source, cfg, *, result_key=None, temp_dir=None, max_temp_mib=None,
             min_free_mib=0, continue_on_error=False, checkpoint=None):
    if result_key is not None and (not isinstance(result_key, bytes) or len(result_key) != 32):
        raise RehearsalError("result key must contain exactly 32 random bytes")
    source = Path(source)
    if not source.is_file():
        raise RehearsalError(f"database not found: {source}")
    with tempfile.TemporaryDirectory(prefix="indexrehearsal-", dir=temp_dir) as temp:
        root = Path(temp)
        accounting = {"root": root, "max_temp_mib": max_temp_mib, "min_free_mib": min_free_mib,
                      "copy_ms": 0.0, "logical_copy_bytes": 0, "methods": {}}
        token = CURRENT.set(accounting)
        try:
            return _rehearse(source, cfg, root, accounting, result_key, continue_on_error, checkpoint)
        finally:
            CURRENT.reset(token)


def _rehearse(source, cfg, root, accounting, result_key, continue_on_error, checkpoint):
    base = root / "baseline.sqlite"
    preparation(source, base, max(30000, cfg["timeout_ms"]), backup=snapshot, live=True)
    source_sha256 = file_sha256(base)
    with closing(sqlite3.connect(base)) as conn:
        configure(conn)
        if cfg["analyze"]:
            with deadline(conn, max(30000, cfg["timeout_ms"])):
                conn.execute("ANALYZE")
                conn.commit()
        base_size = page_usage(conn)["allocated_bytes"]
    copy_count = 1 + len(cfg["candidates"]) * (1 + 2 * len(cfg.get("writes", [])) *
                                                 (1 + cfg["warmup"] + cfg["runs"]))
    report = {
        "schema_version": 1, "sqlite_version": sqlite3.sqlite_version,
        "tool_version": __version__, "measurement_version": 2,
        "source_sha256": source_sha256, "workload_sha256": workload_sha256(cfg),
        **({"result_key_id": hmac.new(result_key, b"indexrehearsal/key-id/v1", hashlib.sha256).hexdigest()}
           if result_key is not None else {}),
        "environment": {"python": platform.python_version(), "system": platform.system(),
                        "release": platform.release(), "machine": platform.machine()},
        "database": source.name, "settings": {**{k: cfg[k] for k in ("runs", "warmup", "timeout_ms", "max_rows", "analyze")},
                                               "read_mode": cfg.get("read_mode", "warm")},
        "candidates": [], "candidate_statuses": [{"name": c["name"], "status": "pending"} for c in cfg["candidates"]],
        "complete": False, "result_match": False,
        "preparation": {"estimated_logical_copy_bytes": copy_count * base_size},
        "warnings": ["p99 is a nearest-rank estimate; fewer than 100 samples give very limited tail resolution."] if cfg["runs"] < 100 else [],
    }

    def publish():
        report["complete"] = all(s["status"] == "completed" for s in report["candidate_statuses"])
        report["result_match"] = report["complete"] and all(q["result_match"] for c in report["candidates"] for q in c["queries"] + c["writes"])
        report["preparation"].update({k: accounting[k] for k in ("copy_ms", "logical_copy_bytes", "methods")})
        if checkpoint:
            checkpoint(report)

    publish()
    for i, candidate in enumerate(cfg["candidates"]):
        candidate_path = root / f"candidate-{i}.sqlite"
        status = report["candidate_statuses"][i]
        status["status"] = "running"
        publish()
        try:
            # Catalog preflight avoids copying a known-invalid variant.
            with closing(sqlite3.connect(base)) as conn:
                existing = {row[0].lower(): row for row in conn.execute("SELECT name, type, sql FROM main.sqlite_schema")}
                tables = {name.lower() for name in ordinary_tables(conn)}
                for index_name in candidate.get("drop_indexes", []):
                    row = existing.get(index_name.lower())
                    if not row or row[1] != "index" or row[2] is None:
                        raise RehearsalError(f"index to remove does not exist or is reserved: {index_name}")
                    if re.match(r"CREATE\s+UNIQUE\s+INDEX", row[2], re.IGNORECASE):
                        report["warnings"].append(f"UNIQUE index removal in {candidate['name']}: {index_name}; integrity semantics may change.")
                    del existing[index_name.lower()]
                for spec in candidate["indexes"]:
                    if spec["name"].lower() in existing or spec["table"].lower() not in tables:
                        raise RehearsalError(f"index name conflict or unsupported table: {spec['name']}")
            report["candidates"].append(run_candidate(base, candidate_path, candidate, cfg, result_key))
            status["status"] = "completed"
        except (sqlite3.Error, sqlite3.Warning, RehearsalError, OverflowError, OSError) as error:
            status.update(status="timeout" if "timed out" in str(error).lower() else "failed", error=str(error))
            publish()
            if not continue_on_error:
                raise RehearsalError(f"{candidate['name']}: {error}", code=getattr(error, "code", "sqlite_error" if isinstance(error, sqlite3.Error) else "invalid_input")) from error
        finally:
            for suffix in ("", "-wal", "-shm", "-journal"):
                Path(str(candidate_path) + suffix).unlink(missing_ok=True)
        publish()
    return report
