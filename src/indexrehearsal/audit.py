import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from . import __version__
from .config import RehearsalError
from .engine import configure, deadline, file_sha256, ident, lock_reads, plan, snapshot


ASCII_UPPER = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")


def index_catalog(conn):
    tables = sorted(row[1] for row in conn.execute("PRAGMA main.table_list")
                    if row[0] == "main" and row[2] == "table" and not row[1].lower().startswith("sqlite_"))
    indexes = []
    for table in tables:
        for _, name, unique, origin, partial in conn.execute("PRAGMA main.index_list(" + ident(table) + ")"):
            keys = [
                {"cid": cid, "column": column, "descending": bool(desc), "collation": collation}
                for _, cid, column, desc, collation, key in
                conn.execute("PRAGMA main.index_xinfo(" + ident(name) + ")") if key
            ]
            ordinary = bool(keys) and all(k["cid"] >= 0 and k["column"] is not None and k["collation"] is not None
                                          for k in keys)
            protected = origin != "c" or bool(unique) or name.lower().startswith("sqlite_")
            eligible = ordinary and not partial
            indexes.append({
                "table": table, "name": name, "unique": bool(unique), "origin": origin,
                "partial": bool(partial), "keys": keys, "protected": protected,
                "comparable": eligible, "size_bytes": None, "pages": None,
            })
    return tables, sorted(indexes, key=lambda index: (index["table"], index["name"]))


def signature(index):
    return tuple((k["cid"], k["collation"].translate(ASCII_UPPER), k["descending"]) for k in index["keys"])


def exportable(name):
    return bool(name.strip()) and all(ord(c) >= 32 for c in name)


def find_candidates(indexes):
    groups = {}
    for index in indexes:
        if index["comparable"]:
            groups.setdefault(index["table"], []).append(index)
    candidates = []

    def recommend(index, cover, kind):
        candidates.append({
            "table": index["table"], "index": index["name"], "covered_by": cover["name"],
            "kind": kind, "size_bytes": index["size_bytes"],
            "exportable": exportable(index["name"]),
        })

    for group in groups.values():
        by_key = {}
        for index in group:
            by_key.setdefault(signature(index), []).append(index)
        representatives = []
        for same in by_key.values():
            ordered = sorted(same, key=lambda i: (not i["protected"], not i["unique"], i["name"]))
            keep = ordered[0]
            representatives.append(keep)
            for index in ordered[1:]:
                if index["protected"]:
                    representatives.append(index)
                else:
                    recommend(index, keep, "duplicate")
        retained = []
        for index in sorted(representatives, key=lambda i: (-len(i["keys"]), not i["protected"],
                                                             not i["unique"], i["name"])):
            sig = signature(index)
            covers = [other for other in retained if len(other["keys"]) > len(sig)
                      and signature(other)[:len(sig)] == sig]
            if index["protected"] or not covers:
                retained.append(index)
                continue
            cover = min(covers, key=lambda i: (len(i["keys"]), not i["protected"],
                                               not i["unique"], i["name"]))
            recommend(index, cover, "prefix")
    return sorted(candidates, key=lambda c: (c["kind"] != "duplicate", c["table"], c["index"]))


def collect_sizes(conn, indexes):
    if "dbstat" not in {row[0] for row in conn.execute("PRAGMA module_list")}:
        return "unavailable"
    conn.execute("CREATE VIRTUAL TABLE temp.rehearsal_dbstat USING dbstat(main)")
    sizes = {name: (pages, size) for name, pages, size in conn.execute(
        "SELECT name, count(*), sum(pgsize) FROM temp.rehearsal_dbstat GROUP BY name"
    )}
    for index in indexes:
        if index["name"] in sizes:
            index["pages"], index["size_bytes"] = sizes[index["name"]]
    return "collected"


def audit(source, workload=None, *, sizes=False, timeout_ms=5000):
    source = Path(source)
    if not source.is_file():
        raise RehearsalError(f"База не найдена: {source}")
    if sqlite3.sqlite_version_info < (3, 37, 0):
        raise RehearsalError("Для аудита требуется SQLite 3.37 или новее")
    with tempfile.TemporaryDirectory(prefix="indexrehearsal-audit-") as temp:
        copy = Path(temp) / "snapshot.sqlite"
        snapshot(source, copy, max(30000, timeout_ms))
        digest = file_sha256(copy)
        with closing(sqlite3.connect(copy)) as conn:
            configure(conn)
            with deadline(conn, timeout_ms):
                tables, indexes = index_catalog(conn)
                size_status = collect_sizes(conn, indexes) if sizes else "not_requested"
            lock_reads(conn)
            plans = []
            if workload is not None:
                for query in workload["queries"]:
                    try:
                        plans.append({"name": query["name"], "plan": plan(conn, query, {"timeout_ms": timeout_ms})})
                    except (sqlite3.Error, sqlite3.Warning, OverflowError) as error:
                        raise RehearsalError(f"{query['name']}: {error}") from error
        return {
            "schema_version": 1, "report_type": "audit", "tool_version": __version__,
            "sqlite_version": sqlite3.sqlite_version, "database": source.name,
            "source_sha256": digest, "tables": tables, "indexes": indexes,
            "recommendations": find_candidates(indexes), "size_status": size_status,
            "workload_supplied": workload is not None, "query_plans": plans,
        }


def rehearsal_config(report, workload):
    candidates = [item for item in report["recommendations"] if item["exportable"]]
    if not candidates:
        raise RehearsalError("Нет кандидатов, которые можно перенести в конфигурацию")
    if len(candidates) > 16:
        raise RehearsalError("Найдено более 16 кандидатов; выберите нужные индексы из отчёта вручную")
    return dict(workload, candidates=[
        {"name": f"Удаление {i}: {item['index']}", "drop_indexes": [item["index"]]}
        for i, item in enumerate(candidates, 1)
    ])
