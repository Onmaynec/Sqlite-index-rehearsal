import hashlib
import math
import sqlite3
import statistics
import struct
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path

from .config import RehearsalError


def ident(value):
    return '"' + value.replace('"', '""') + '"'


@contextmanager
def deadline(conn, timeout_ms):
    end = time.monotonic() + timeout_ms / 1000
    conn.set_progress_handler(lambda: int(time.monotonic() >= end), 1000)
    try:
        yield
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
            raise RehearsalError("database backup timed out")

    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as original:
        with closing(sqlite3.connect(dest)) as copy:
            original.backup(copy, pages=256, progress=progress, sleep=0.02)


def page_usage(conn):
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    page_count = conn.execute("PRAGMA page_count").fetchone()[0]
    free = conn.execute("PRAGMA freelist_count").fetchone()[0]
    return {"allocated_bytes": page_size * page_count, "used_bytes": page_size * (page_count - free)}


def create_index(conn, spec):
    table = conn.execute("SELECT name, sql FROM sqlite_schema WHERE type='table' AND name=? COLLATE NOCASE", (spec["table"],)).fetchone()
    if not table or table[0].lower().startswith("sqlite_") or (table[1] or "").lstrip().upper().startswith("CREATE VIRTUAL TABLE"):
        raise RehearsalError(f"unsupported or missing table: {spec['table']}")
    columns = {row[1]: row[1] for row in conn.execute("PRAGMA table_xinfo(" + ident(table[0]) + ")") if row[6] == 0}
    chosen = []
    for column in spec["columns"]:
        if column not in columns:
            raise RehearsalError(f"unknown ordinary column: {table[0]}.{column}")
        chosen.append(ident(columns[column]))
    sql = f"CREATE INDEX {ident(spec['name'])} ON {ident(table[0])} ({', '.join(chosen)})"
    if "where" in spec:
        sql += " WHERE " + spec["where"]
    conn.execute(sql)


def drop_index(conn, index_name):
    row = conn.execute(
        "SELECT name, sql FROM main.sqlite_schema WHERE type='index' AND name=? COLLATE NOCASE",
        (index_name,),
    ).fetchone()
    if not row:
        raise RehearsalError(f"index to remove does not exist: {index_name}")
    if row[1] is None or row[0].lower().startswith("sqlite_"):
        raise RehearsalError(f"cannot remove a reserved SQLite index: {index_name}")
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
    with deadline(conn, cfg["timeout_ms"]):
        cur = conn.execute(query["sql"], query["params"])
        if cur.description is None:
            raise RehearsalError("only result-returning read queries are supported")
        names = [col[0] for col in cur.description]
        for row in cur:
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


def stats(samples):
    ordered = sorted(samples)
    return {
        "median_ms": statistics.median(samples),
        "p95_ms": ordered[math.ceil(len(ordered) * 0.95) - 1],
        "min_ms": min(samples),
        "samples_ms": samples,
    }


def run_candidate(baseline, candidate_path, candidate, cfg):
    snapshot(baseline, candidate_path, max(30000, cfg["timeout_ms"]))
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
            for i in range(cfg["warmup"]):
                for conn in (original, trial) if i % 2 == 0 else (trial, original):
                    measure(conn, query, cfg)
            samples = [[], []]
            for i in range(cfg["runs"]):
                for j in (0, 1) if i % 2 == 0 else (1, 0):
                    samples[j].append(measure((original, trial)[j], query, cfg))
            a, b = map(stats, samples)
            queries.append({
                "name": query["name"], "rows": before[1], "candidate_rows": after[1],
                "ordered": query["ordered"], "result_match": before == after,
                "baseline": a, "candidate": b,
                "speedup": a["median_ms"] / b["median_ms"] if b["median_ms"] else None,
                "baseline_plan": baseline_plan, "candidate_plan": trial_plan,
            })
        return {
            "name": candidate["name"], "indexes": candidate["indexes"],
            "drop_indexes": candidate.get("drop_indexes", []), "build_ms": build_ms,
            "baseline_size": base_size, "candidate_size": trial_size,
            "extra_used_bytes": trial_size["used_bytes"] - base_size["used_bytes"],
            "queries": queries,
        }


def rehearse(source, cfg):
    source = Path(source)
    if not source.is_file():
        raise RehearsalError(f"database not found: {source}")
    with tempfile.TemporaryDirectory(prefix="indexrehearsal-") as temp:
        root = Path(temp)
        base = root / "baseline.sqlite"
        snapshot(source, base, max(30000, cfg["timeout_ms"]))
        with closing(sqlite3.connect(base)) as conn:
            configure(conn)
            if cfg["analyze"]:
                with deadline(conn, max(30000, cfg["timeout_ms"])):
                    conn.execute("ANALYZE")
                    conn.commit()
        candidates = []
        for i, candidate in enumerate(cfg["candidates"]):
            try:
                candidate_path = root / f"candidate-{i}.sqlite"
                candidates.append(run_candidate(base, candidate_path, candidate, cfg))
                candidate_path.unlink()
            except (sqlite3.Error, sqlite3.Warning, RehearsalError, OverflowError) as error:
                raise RehearsalError(f"{candidate['name']}: {error}") from error
        return {
            "schema_version": 1, "sqlite_version": sqlite3.sqlite_version,
            "database": source.name, "settings": {k: cfg[k] for k in ("runs", "warmup", "timeout_ms", "max_rows", "analyze")},
            "candidates": candidates, "result_match": all(q["result_match"] for c in candidates for q in c["queries"]),
        }
