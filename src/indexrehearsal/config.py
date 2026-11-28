import json
import math
from pathlib import Path


class RehearsalError(Exception):
    pass


def object_fields(value, required, optional=()):
    if not isinstance(value, dict):
        raise RehearsalError("expected a JSON object")
    keys = set(value)
    if set(required) - keys or keys - set(required) - set(optional):
        raise RehearsalError(f"invalid fields: expected {', '.join(required)}; optional {', '.join(optional)}")


def name(value):
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
        raise RehearsalError("expected a nonempty name without control characters")
    return value


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise RehearsalError(f"expected an integer from {low} to {high}")
    return value


def array(value, low, high):
    if not isinstance(value, list) or not low <= len(value) <= high:
        raise RehearsalError(f"expected an array with {low} to {high} entries")
    return value


def unique_names(items, reserved=()):
    seen = {s.casefold() for s in reserved}
    for item in items:
        key = name(item["name"]).casefold()
        if key in seen:
            raise RehearsalError(f"duplicate name: {item['name']}")
        seen.add(key)


def sql_params(statement):
    if not isinstance(statement["sql"], str) or not statement["sql"].strip():
        raise RehearsalError("query sql must be nonempty")
    statement.setdefault("params", [])
    if not isinstance(statement["params"], list) or any(
        type(p) not in (int, float, str, type(None)) or (type(p) is float and not math.isfinite(p))
        for p in statement["params"]
    ):
        raise RehearsalError("params must be an array of SQLite scalar values")


def read_query(query):
    object_fields(query, ("name", "sql"), ("params", "ordered"))
    name(query["name"])
    sql_params(query)
    query.setdefault("ordered", False)
    if type(query["ordered"]) is not bool:
        raise RehearsalError("ordered must be boolean")


def load_config(path, *, require_candidates=True):
    def pairs(items):
        out = {}
        for k, v in items:
            if k in out:
                raise RehearsalError(f"duplicate JSON field: {k}")
            out[k] = v
        return out

    def invalid_constant(value):
        raise RehearsalError(f"invalid JSON value: {value}")

    with Path(path).open(encoding="utf-8") as stream:
        cfg = json.load(stream, object_pairs_hook=pairs, parse_constant=invalid_constant)
    fields = ("queries", "writes", "runs", "warmup", "timeout_ms", "max_rows", "analyze")
    object_fields(cfg, ("candidates",) if require_candidates else (),
                  fields if require_candidates else fields + ("candidates",))
    cfg.setdefault("candidates", [])
    cfg.setdefault("queries", [])
    cfg.setdefault("writes", [])
    cfg.setdefault("runs", 7)
    cfg.setdefault("warmup", 2)
    cfg.setdefault("timeout_ms", 5000)
    cfg.setdefault("max_rows", 100000)
    cfg.setdefault("analyze", True)
    integer(cfg["runs"], 1, 100)
    integer(cfg["warmup"], 0, 20)
    integer(cfg["timeout_ms"], 1, 300000)
    integer(cfg["max_rows"], 1, 1000000)
    if type(cfg["analyze"]) is not bool:
        raise RehearsalError("analyze must be boolean")
    for query in array(cfg["queries"], 0, 50):
        read_query(query)
    unique_names(cfg["queries"])
    for write in array(cfg["writes"], 0, 16):
        object_fields(write, ("name", "statements", "verify"))
        name(write["name"])
        for statement in array(write["statements"], 1, 1000):
            object_fields(statement, ("sql",), ("params",))
            sql_params(statement)
        for query in array(write["verify"], 1, 20):
            read_query(query)
        unique_names(write["verify"])
    unique_names(cfg["writes"])
    if not cfg["queries"] and not cfg["writes"]:
        raise RehearsalError("at least one read query or write workload is required")
    for candidate in array(cfg["candidates"], 1 if require_candidates else 0, 16):
        object_fields(candidate, ("name",), ("indexes", "drop_indexes"))
        name(candidate["name"])
        candidate.setdefault("indexes", [])
        candidate.setdefault("drop_indexes", [])
        drops = array(candidate["drop_indexes"], 0, 16)
        for index_name in drops:
            name(index_name)
        if len({item.casefold() for item in drops}) != len(drops):
            raise RehearsalError("duplicate index removal")
        if any(item.casefold().startswith("sqlite_") for item in drops):
            raise RehearsalError("cannot remove a reserved SQLite index")
        indexes = array(candidate["indexes"], 0, 16)
        if not indexes and not drops:
            raise RehearsalError("candidate must add or remove at least one index")
        for index in indexes:
            object_fields(index, ("name", "table", "columns"), ("where",))
            name(index["name"])
            name(index["table"])
            if "where" in index:
                predicate = index["where"]
                if not isinstance(predicate, str) or not predicate.strip() or "\x00" in predicate or len(predicate) > 10000:
                    raise RehearsalError("where must be a nonempty SQL predicate of at most 10000 characters")
            columns = array(index["columns"], 1, 32)
            for column in columns:
                name(column)
            if len({c.casefold() for c in columns}) != len(columns):
                raise RehearsalError("duplicate index column")
        unique_names(candidate["indexes"])
    unique_names(cfg["candidates"], reserved=("baseline",))
    return cfg
