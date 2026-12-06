"""Bounded, exact aggregation of explicitly supplied, sanitized SQL profiles."""
import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from .advisor import tokens, word
from .config import RehearsalError, array, integer, name, object_fields, read_query
from .engine import configure, lock_reads, plan, snapshot

MAX_BYTES = 8 * 1024 * 1024
MAX_RECORDS = 10000
MAX_SQL = 32768
MAX_PARAMS = 128


def pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise RehearsalError("Повторяющееся поле в профиле")
        result[key] = value
    return result


def invalid_constant(_):
    raise RehearsalError("Неконечное число в профиле")


def decode(value):
    try:
        return json.loads(value, object_pairs_hook=pairs, parse_constant=invalid_constant)
    except (ValueError, RecursionError) as error:
        raise RehearsalError("Некорректный JSON профиля") from error


def records(path, input_format):
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise RehearsalError("Профиль превышает 8 МиБ")
    try:
        data = raw.decode("utf-8-sig")
    except UnicodeError as error:
        raise RehearsalError("Профиль должен быть в UTF-8") from error
    if input_format == "jsonl":
        items = []
        for line in data.split("\n"):
            if not line.strip():
                continue
            if len(items) >= MAX_RECORDS:
                raise RehearsalError("Слишком много записей профиля")
            items.append(decode(line))
    elif input_format == "json":
        envelope = decode(data)
        object_fields(envelope, ("schema_version", "queries"))
        if type(envelope["schema_version"]) is not int or envelope["schema_version"] != 1:
            raise RehearsalError("Неподдерживаемая версия профиля")
        items = envelope["queries"]
    else:
        raise RehearsalError("Неподдерживаемый формат профиля")
    return array(items, 1, MAX_RECORDS)


def aggregate(items, limit):
    grouped = {}
    total = 0
    for pos, entry in enumerate(items, 1):
        try:
            object_fields(entry, ("sql",), ("params", "count", "ordered", "name"))
            query = {"name": "profile", "sql": entry["sql"], "params": entry.get("params", []),
                     "ordered": entry.get("ordered", False)}
            read_query(query)
            if "name" in entry:
                name(entry["name"])
            integer(entry.get("count", 1), 1, 100_000_000)
            if len(query["sql"]) > MAX_SQL or len(query["params"]) > MAX_PARAMS:
                raise RehearsalError("Слишком длинный запрос или слишком много параметров")
            if any(type(p) is int and not -(2**63) <= p < 2**63 or isinstance(p, str) and len(p) > 65536 for p in query["params"]):
                raise RehearsalError("Недопустимый параметр")
            ts = tokens(query["sql"])
            if not ts or word(ts[0]) not in {"SELECT", "WITH"}:
                raise RehearsalError("Поддерживаются только SELECT/CTE")
        except (RehearsalError, ValueError, OverflowError) as error:
            raise RehearsalError(f"Недопустимая запись профиля №{pos}") from error
        count = entry.get("count", 1)
        # Exact identity: do not normalize literals, whitespace, types,
        # parameter values or ordering semantics.
        key = json.dumps([query["sql"], query["params"], query["ordered"]], ensure_ascii=True,
                         separators=(",", ":"), allow_nan=False)
        if key not in grouped:
            grouped[key] = [query, 0]
        grouped[key][1] += count
        total += count
    selected = sorted(grouped.items(), key=lambda item: (-item[1][1], item[0]))[:limit]
    scale = max(1, selected[0][1][1] / 1_000_000)
    queries = []
    for i, (_, (query, count)) in enumerate(selected, 1):
        queries.append({**query, "name": f"profile-{i:03d}", "weight": min(1_000_000, max(0.000001, count / scale))})
    summary = {"records": len(items), "distinct_queries": len(grouped), "imported_queries": len(queries),
               "omitted_queries": len(grouped) - len(queries), "total_calls": total,
               "imported_calls": sum(value[1] for _, value in selected), "weight_scale": scale,
               "omitted_preflight": len(grouped) - len(queries)}
    return queries, summary


def import_profile(source, profile, *, input_format="json", limit=50, timeout_ms=5000):
    integer(limit, 1, 50)
    integer(timeout_ms, 1, 300000)
    items = records(profile, input_format)
    queries, summary = aggregate(items, limit)
    source = Path(source)
    if not source.is_file():
        raise RehearsalError("База данных не найдена")
    with tempfile.TemporaryDirectory(prefix="indexrehearsal-profile-") as temp:
        target = Path(temp) / "snapshot.sqlite"
        snapshot(source, target, max(30000, timeout_ms))
        with closing(sqlite3.connect(target, cached_statements=0)) as conn:
            configure(conn)
            lock_reads(conn)
            for query in queries:
                try:
                    plan(conn, query, {"timeout_ms": timeout_ms})
                except (sqlite3.Error, sqlite3.Warning, RehearsalError, ValueError, OverflowError) as error:
                    # Do not expose SQL, bindings, or object names in a rejected profile.
                    raise RehearsalError(f"Не удалось безопасно подготовить {query['name']}") from error
    return {"queries": queries, "timeout_ms": timeout_ms}, {"report_type": "profile_import", **summary}
