import hashlib
import json
import re
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from itertools import permutations, zip_longest, islice
from pathlib import Path

from . import __version__
from .audit import ASCII_UPPER, exportable, index_catalog, signature
from .config import RehearsalError, integer
from .advisor import hints, key_id, sample_selectivity
from .engine import configure, create_index, deadline, file_sha256, ident, key_sql, plan, read_authorizer, snapshot, workload_sha256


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
                         if row[6] in (0, 2, 3) and row[1] != rowid_alias and exportable(row[1])}
    return result


def query_evidence(conn, queries, columns, timeout_ms, *, partial=False):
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
            groups = [{"table": table, "columns": sorted(values, key=columns[table].get)}
                      for table, values in sorted(accessed.items())]
            roles, predicates = hints(query["sql"], groups, partial=partial)
            evidence.append({"name": query["name"], "weight": query.get("weight", 1), "plan": result,
                             "tables": groups, "hints": roles, "partial_predicates": predicates})
    finally:
        conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
        conn.execute("PRAGMA query_only=OFF")
    return evidence


ROLE_PRIORITY = {"equality": 8, "join": 7, "range": 5, "group": 4, "order": 4, "where": 2}


def enumerate_candidates(evidence, max_key_columns, selectivity, generation_limit):
    # Structured keys are canonical JSON, so direction/collation/expression
    # participate in identity and deterministic ordering.
    frequency = {}
    local = {}
    for query in evidence:
        weight = query["weight"]
        for group in query["tables"]:
            table = group["table"]
            terms = {key_id({"column": col}): ({"column": col}, 1, 100000) for col in group["columns"]}
            for hint in query["hints"]:
                if hint["table"] != table:
                    continue
                key = hint["key"]
                strength = max(ROLE_PRIORITY[role] for role in hint["roles"])
                terms[key_id(key)] = (key, strength, hint["position"])
            local[query["name"], table] = terms
            for key, (_, strength, _) in terms.items():
                frequency[table, key] = frequency.get((table, key), 0) + weight * strength

    choices = {}
    truncated_groups = 0
    generation_truncated = False
    # High-frequency workloads get priority, but widths and query groups
    # are interleaved before consuming the global generation budget.
    streams = []

    def stream(table, keys, width, predicate, name, terms):
        combinations = (ks for ks in permutations(keys, width)
                        if len({terms[k][0].get("column", terms[k][0].get("expression")) for k in ks}) == len(ks))
        if predicate:
            combinations = islice(combinations, 4)
        return ((table, ks, predicate, name) for ks in combinations)
    for query in sorted(evidence, key=lambda q: (-q["weight"], q["name"])):
        for group in query["tables"]:
            table = group["table"]
            terms = local[query["name"], table]
            def score(k):
                key, role, position = terms[k]
                fraction = selectivity.get(table, {}).get(key.get("column"), {}).get("distinct_fraction") or 0
                return (-role, -frequency[table,k], -fraction, position, k)
            keys = sorted(terms, key=score)
            if len(keys) > COLUMN_LIMIT:
                truncated_groups += 1
            keys = keys[:COLUMN_LIMIT]
            predicates = [p["where"] for p in query["partial_predicates"] if p["table"] == table][:4]
            for width in range(1, max_key_columns + 1):
                if width > len(keys):
                    continue
                streams.append(stream(table, keys, width, None, query["name"], terms))
                for predicate in predicates:
                    streams.append(stream(table, keys, width, predicate, query["name"], terms))
    examined = 0
    for batch in zip_longest(*streams):
        for entry in batch:
            if entry is None:
                continue
            examined += 1
            if examined > generation_limit * 16:
                generation_truncated = True
                break
            table, keys, predicate, query = entry
            identity = (table, keys, predicate)
            if identity not in choices and len(choices) >= generation_limit:
                generation_truncated = True
                break
            choices.setdefault(identity, set()).add(query)
        if generation_truncated:
            break

    weights = {q["name"]: q["weight"] for q in evidence}
    def priority(item):
        table, keys, predicate = item
        score = sum(frequency[table,key] / (i + 1) for i,key in enumerate(keys))
        diversity = sum((selectivity.get(table, {}).get(json.loads(key).get("column"), {}).get("distinct_fraction") or 0)
                        / (i + 1) for i, key in enumerate(keys))
        return (-sum(weights[q] for q in choices[item]), -score, -diversity, table, keys, predicate or "")
    # Round-robin width/type: small budgets still test compound and partial keys.
    buckets = [sorted((item for item in choices if len(item[1]) == width and bool(item[2]) == partial), key=priority)
               for width in range(1,max_key_columns+1) for partial in (False, True)]
    ordered = [item for group in zip_longest(*buckets) for item in group if item is not None]
    return [(table, keys, predicate, sorted(choices[table,keys,predicate])) for table,keys,predicate in ordered], truncated_groups, generation_truncated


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
        if "where" not in spec and all("column" in key for key in spec["keys"]) and any(other[:len(sig)] == sig for other in existing.get(spec["table"], [])):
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
            evidence.append({"query": query["name"], "weight": query.get("weight", 1), "baseline_plan": before, "candidate_plan": candidate_plan,
                             "search": any(detail.startswith("SEARCH ") for detail in uses),
                             "covering": any(" USING COVERING INDEX " in detail for detail in uses),
                             "temporary_sort_delta": sort_delta})
        if not evidence:
            return None, "not_selected"
        return {"index": spec, "evidence": evidence,
                "weighted_coverage": sum(item["weight"] for item in evidence),
                "weighted_search": sum(item["weight"] for item in evidence if item["search"]),
                "weighted_sort_delta": sum(item["weight"] * item["temporary_sort_delta"] for item in evidence),
                "weighted_covering": sum(item["weight"] for item in evidence if item["covering"]),
                "search_count": sum(item["search"] for item in evidence),
                "covering_count": sum(item["covering"] for item in evidence),
                "sort_delta": sum(item["temporary_sort_delta"] for item in evidence)}, "selected"


def suggest(source, workload, *, limit=8, probe_limit=32, max_key_columns=2, generation_limit=2048, sample_rows=256, partial_indexes=False):
    integer(limit, 1, 16)
    integer(probe_limit, 1, 64)
    integer(max_key_columns, 1, 4)
    integer(generation_limit, 1, 4096)
    integer(sample_rows, 0, 4096)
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
            evidence = query_evidence(conn, workload["queries"], columns, timeout_ms, partial=partial_indexes)
            sampling_warning = False
            try:
                selectivity = sample_selectivity(conn, evidence, rows=sample_rows, timeout_ms=timeout_ms)
            except (sqlite3.Error, RehearsalError, OverflowError):
                selectivity = {}
                sampling_warning = True

        baseline = {query["name"]: query["plan"] for query in evidence}
        observed = {query["name"]: {group["table"] for group in query["tables"]} for query in evidence}
        choices, truncated_groups, generation_truncated = enumerate_candidates(evidence, max_key_columns, selectivity, generation_limit)
        status = {"covered": 0, "not_selected": 0, "selected": 0, "failed": 0, "timeout": 0}
        failures = []
        selected = []
        for table, keys, predicate, names in choices[:probe_limit]:
            spec = {"name": next_index_name(table, (keys, predicate), reserved), "table": table,
                    "keys": [json.loads(k) for k in keys]}
            if predicate:
                spec["where"] = predicate
            relevant = [query for query in workload["queries"] if table in observed[query["name"]]]
            try:
                with closing(sqlite3.connect(copy, cached_statements=0)) as trial:
                    configure(trial)
                    item, reason = probe(trial, spec, relevant, baseline, existing, timeout_ms, workload["analyze"])
            except (sqlite3.Error, sqlite3.Warning, OverflowError, RehearsalError) as error:
                reason = "timeout" if "timed out" in str(error).lower() else "failed"
                status[reason] += 1
                failures.append({"index": spec, "status": reason, "error_type": type(error).__name__,
                                 **({"sqlite_error": error.sqlite_errorname} if hasattr(error, "sqlite_errorname") else {})})
                continue
            status[reason] += 1
            if item is not None:
                item["generated_from"] = names
                selected.append(item)
        selected.sort(key=lambda item: (-item["weighted_coverage"], -item["weighted_search"], -item["weighted_sort_delta"],
                                        -item["weighted_covering"], len(item["index"]["keys"]), item["index"]["table"],
                                        tuple(key_id(key) for key in item["index"]["keys"]), item["index"].get("where","")))
        return {
            "schema_version": 1, "report_type": "suggest", "tool_version": __version__,
            "sqlite_version": sqlite3.sqlite_version, "database": source.name, "source_sha256": digest,
            "workload_sha256": workload_sha256(workload), "performance_measured": False,
            "settings": {"limit": limit, "probe_limit": probe_limit, "max_key_columns": max_key_columns,
                         "column_limit": COLUMN_LIMIT, "analyze": workload["analyze"],
                         "generation_limit": generation_limit, "sample_rows": sample_rows, "partial_indexes": partial_indexes},
            "available": len(choices), "probed": sum(status.values()), "status": status,
            "truncated_groups": truncated_groups, "generation_truncated": generation_truncated,
            "selectivity": selectivity, "sampling_warning": sampling_warning, "failed_probes": failures, "queries": evidence, "suggestions": selected[:limit],
        }


def suggestion_config(report, workload):
    if not report["suggestions"]:
        raise RehearsalError("Нет подходящих вариантов для экспорта")
    return dict(workload, candidates=[
        {"name": f"Подбор {i}: {item['index']['table']} ({', '.join(key_sql(key) for key in item['index']['keys'])})",
         "indexes": [item["index"]]}
        for i, item in enumerate(report["suggestions"], 1)
    ])
