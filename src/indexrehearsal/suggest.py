import hashlib
import re
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from itertools import permutations, zip_longest
from pathlib import Path

from . import __version__
from .audit import ASCII_UPPER, exportable, index_catalog, signature
from .config import RehearsalError, integer
from .engine import configure, create_index, deadline, file_sha256, ident, plan, read_authorizer, snapshot, workload_sha256


COLUMN_LIMIT = 8


def ordinary_columns(conn, tables, indexes):
    pk_tables = {index["table"] for index in indexes if index["origin"] == "pk"}
    result = {}
    for table in tables:
        if not exportable(table):
            continue
        rows = conn.execute("PRAGMA main.table_xinfo(" + ident(table) + ")").fetchall()
        rowid_alias = next((row[1] for row in rows if row[5] == 1 and row[2].upper() == "INTEGER"), None)
        if table in pk_tables or sum(bool(row[5]) for row in rows) != 1:
            rowid_alias = None
        result[table] = {row[1]: row[0] for row in rows
                         if row[6] == 0 and row[1] != rowid_alias and exportable(row[1])}
    return result


def query_evidence(conn, queries, columns, timeout_ms):
    evidence = []
    conn.execute("PRAGMA query_only=ON")
    try:
        for query in queries:
            accessed = {}

            def authorize(action, arg1, arg2, db, source):
                if action == sqlite3.SQLITE_READ and db == "main" and arg1 in columns:
                    accessed.setdefault(arg1, set())
                    if arg2 in columns[arg1]:
                        accessed[arg1].add(arg2)
                return read_authorizer(action, arg1, arg2, db, source)

            conn.set_authorizer(authorize)
            try:
                result = plan(conn, query, {"timeout_ms": timeout_ms})
            except (sqlite3.Error, sqlite3.Warning, OverflowError) as error:
                raise RehearsalError(f"{query['name']}: {error}") from error
            evidence.append({"name": query["name"], "plan": result,
                             "tables": [{"table": table, "columns": sorted(values, key=columns[table].get)}
                                        for table, values in sorted(accessed.items())]})
    finally:
        conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
        conn.execute("PRAGMA query_only=OFF")
    return evidence


def enumerate_candidates(evidence, max_key_columns):
    frequency = {}
    for query in evidence:
        for group in query["tables"]:
            for col in group["columns"]:
                key = (group["table"], col)
                frequency[key] = frequency.get(key, 0) + 1
    choices = {}
    truncated_groups = 0
    for query in evidence:
        for group in query["tables"]:
            table = group["table"]
            columns = sorted(group["columns"], key=lambda col: (-frequency[table, col], col))
            if len(columns) > COLUMN_LIMIT:
                truncated_groups += 1
            columns = columns[:COLUMN_LIMIT]
            for width in range(1, max_key_columns + 1):
                for keys in permutations(columns, width):
                    choices.setdefault((table, keys), set()).add(query["name"])
    widths = [sorted((item for item in choices if len(item[1]) == width),
                     key=lambda item: (-len(choices[item]), item[0], item[1]))
              for width in range(1, max_key_columns + 1)]
    ordered = [item for group in zip_longest(*widths) for item in group if item is not None]
    return [(table, keys, sorted(choices[table, keys])) for table, keys in ordered], truncated_groups


def next_index_name(table, keys, reserved):
    fingerprint = hashlib.sha256(repr((table, keys)).encode("utf-8")).hexdigest()[:16]
    base = "ix_rehearsal_" + fingerprint
    name = base
    i = 1
    while name.casefold() in reserved:
        name = f"{base}_{i}"
        i += 1
    reserved.add(name.casefold())
    return name


@contextmanager
def trial_index(conn, spec, timeout_ms, analyze):
    conn.execute("SAVEPOINT suggested_index")
    try:
        with deadline(conn, max(30000, timeout_ms)):
            create_index(conn, spec)
            if analyze:
                conn.execute("ANALYZE main." + ident(spec["name"]))
        yield
    finally:
        conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
        conn.execute("PRAGMA query_only=OFF")
        if conn.in_transaction:
            conn.execute("ROLLBACK TO suggested_index")
            conn.execute("RELEASE suggested_index")


def index_signature(conn, name):
    keys = tuple((cid, collation.translate(ASCII_UPPER), bool(desc))
                 for _, cid, _, desc, collation, key in conn.execute("PRAGMA main.index_xinfo(" + ident(name) + ")")
                 if key)
    return keys


def plan_uses_index(rows, name):
    pattern = re.compile(r"\bUSING (?:COVERING )?INDEX " + re.escape(name) + r"(?= \(|$)")
    return [row["detail"] for row in rows if row["detail"].startswith(("SEARCH ", "SCAN ")) and pattern.search(row["detail"])]


def probe(conn, spec, queries, baseline, existing, timeout_ms, analyze):
    with trial_index(conn, spec, timeout_ms, analyze):
        sig = index_signature(conn, spec["name"])
        if any(other[:len(sig)] == sig for other in existing.get(spec["table"], [])):
            return None, "covered"
        conn.execute("PRAGMA query_only=ON")
        conn.set_authorizer(read_authorizer)
        evidence = []
        for query in queries:
            candidate_plan = plan(conn, query, {"timeout_ms": timeout_ms})
            uses = plan_uses_index(candidate_plan, spec["name"])
            before = baseline[query["name"]]
            if not uses or plan_uses_index(before, spec["name"]):
                continue
            sort_delta = sum("TEMP B-TREE" in row["detail"] for row in before) - sum(
                "TEMP B-TREE" in row["detail"] for row in candidate_plan)
            evidence.append({"query": query["name"], "baseline_plan": before, "candidate_plan": candidate_plan,
                             "search": any(detail.startswith("SEARCH ") for detail in uses),
                             "covering": any(" USING COVERING INDEX " in detail for detail in uses),
                             "temporary_sort_delta": sort_delta})
        if not evidence:
            return None, "not_selected"
        return {"index": spec, "evidence": evidence,
                "search_count": sum(item["search"] for item in evidence),
                "covering_count": sum(item["covering"] for item in evidence),
                "sort_delta": sum(item["temporary_sort_delta"] for item in evidence)}, "selected"


def suggest(source, workload, *, limit=8, probe_limit=32, max_key_columns=2):
    integer(limit, 1, 16)
    integer(probe_limit, 1, 64)
    integer(max_key_columns, 1, 2)
    if not workload["queries"]:
        raise RehearsalError("Для подбора нужен хотя бы один запрос чтения")
    if sqlite3.sqlite_version_info < (3, 37, 0):
        raise RehearsalError("Для подбора требуется SQLite 3.37 или новее")
    source = Path(source)
    if not source.is_file():
        raise RehearsalError(f"База не найдена: {source}")
    timeout_ms = workload["timeout_ms"]
    with tempfile.TemporaryDirectory(prefix="indexrehearsal-suggest-") as temp:
        copy = Path(temp) / "snapshot.sqlite"
        snapshot(source, copy, max(30000, timeout_ms))
        digest = file_sha256(copy)
        with closing(sqlite3.connect(copy, cached_statements=0)) as conn:
            configure(conn)
            with deadline(conn, max(30000, timeout_ms)):
                if workload["analyze"]:
                    conn.execute("ANALYZE")
                    conn.commit()
                tables, indexes = index_catalog(conn)
                columns = ordinary_columns(conn, tables, indexes)
                reserved = {row[0].casefold() for row in conn.execute("SELECT name FROM main.sqlite_schema")}
            existing = {}
            for index in indexes:
                if index["comparable"]:
                    existing.setdefault(index["table"], []).append(signature(index))
            evidence = query_evidence(conn, workload["queries"], columns, timeout_ms)

        baseline = {query["name"]: query["plan"] for query in evidence}
        observed = {query["name"]: {group["table"] for group in query["tables"]} for query in evidence}
        choices, truncated_groups = enumerate_candidates(evidence, max_key_columns)
        status = {"covered": 0, "not_selected": 0, "selected": 0}
        selected = []
        for table, keys, names in choices[:probe_limit]:
            spec = {"name": next_index_name(table, keys, reserved), "table": table,
                    "keys": [{"column": col} for col in keys]}
            relevant = [query for query in workload["queries"] if table in observed[query["name"]]]
            try:
                with closing(sqlite3.connect(copy, cached_statements=0)) as trial:
                    configure(trial)
                    item, reason = probe(trial, spec, relevant, baseline, existing, timeout_ms, workload["analyze"])
            except (sqlite3.Error, sqlite3.Warning, OverflowError, RehearsalError) as error:
                raise RehearsalError(f"{table} ({', '.join(keys)}): {error}") from error
            status[reason] += 1
            if item is not None:
                item["generated_from"] = names
                selected.append(item)
        selected.sort(key=lambda item: (-len(item["evidence"]), -item["search_count"], -item["sort_delta"],
                                        -item["covering_count"], len(item["index"]["keys"]), item["index"]["table"],
                                        tuple(key["column"] for key in item["index"]["keys"])))
        return {
            "schema_version": 1, "report_type": "suggest", "tool_version": __version__,
            "sqlite_version": sqlite3.sqlite_version, "database": source.name, "source_sha256": digest,
            "workload_sha256": workload_sha256(workload), "performance_measured": False,
            "settings": {"limit": limit, "probe_limit": probe_limit, "max_key_columns": max_key_columns,
                         "column_limit": COLUMN_LIMIT, "analyze": workload["analyze"]},
            "available": len(choices), "probed": sum(status.values()), "status": status,
            "truncated_groups": truncated_groups, "queries": evidence, "suggestions": selected[:limit],
        }


def suggestion_config(report, workload):
    if not report["suggestions"]:
        raise RehearsalError("Нет подходящих вариантов для экспорта")
    return dict(workload, candidates=[
        {"name": f"Подбор {i}: {item['index']['table']} ({', '.join(key['column'] for key in item['index']['keys'])})",
         "indexes": [item["index"]]}
        for i, item in enumerate(report["suggestions"], 1)
    ])
