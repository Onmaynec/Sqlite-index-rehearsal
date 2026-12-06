import json
import math
from pathlib import Path
from typing import cast

from .models import Workload


class RehearsalError(Exception):
    def __init__(self, message: str, *, code: str = "invalid_input") -> None:
        super().__init__(message)
        self.code = code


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


def validate_weight(item):
    if "weight" in item:
        value = item["weight"]
        if type(value) not in (int, float) or not 0 < value <= 1_000_000 or value < 0.000001:
            raise RehearsalError("weight must be a finite number between 0.000001 and 1000000")


def read_query(query):
    object_fields(query, ("name", "sql"), ("params", "ordered", "weight"))
    validate_weight(query)
    name(query["name"])
    sql_params(query)
    query.setdefault("ordered", False)
    if type(query["ordered"]) is not bool:
        raise RehearsalError("ordered must be boolean")


def sql_fragment(value, field):
    if not isinstance(value, str) or not value.strip() or "\x00" in value or len(value) > 10000:
        raise RehearsalError(f"{field}: ожидается непустое SQL-выражение длиной до 10000 символов")


def index_expression(value):
    sql_fragment(value, "expression")
    depth = 0
    i = 0
    while i < len(value):
        char = value[i]
        if char in ("'", '"', "`", "["):
            close = "]" if char == "[" else char
            i += 1
            while i < len(value):
                if value[i] == close:
                    if close != "]" and i + 1 < len(value) and value[i + 1] == close:
                        i += 2
                        continue
                    break
                i += 1
            if i == len(value):
                raise RehearsalError("expression: незакрытая строка или идентификатор")
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                raise RehearsalError("expression: несбалансированные скобки")
        elif char == ";" or value[i:i + 2] in ("--", "/*", "*/") or (char == "," and depth == 0):
            raise RehearsalError("expression: допускается одно выражение без SQL-комментариев")
        i += 1
    if depth:
        raise RehearsalError("expression: несбалансированные скобки")


def validate_index(index):
    object_fields(index, ("name", "table"), ("columns", "keys", "where"))
    name(index["name"])
    name(index["table"])
    if ("columns" in index) == ("keys" in index):
        raise RehearsalError("Укажите ровно одно из полей columns и keys")
    if "where" in index:
        sql_fragment(index["where"], "where")
    if "columns" in index:
        columns = array(index["columns"], 1, 32)
        for column in columns:
            name(column)
        if len({c.casefold() for c in columns}) != len(columns):
            raise RehearsalError("duplicate index column")
        return
    for key in array(index["keys"], 1, 32):
        object_fields(key, (), ("column", "expression", "order", "collation"))
        if ("column" in key) == ("expression" in key):
            raise RehearsalError("Ключ индекса должен содержать ровно одно из полей column и expression")
        if "column" in key:
            name(key["column"])
        else:
            index_expression(key["expression"])
        if "order" in key and key["order"] not in ("ASC", "DESC"):
            raise RehearsalError("order: допустимы только ASC и DESC")
        if "collation" in key:
            name(key["collation"])


def load_config(path, *, require_candidates=True) -> Workload:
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
    return validate_config(cfg, require_candidates=require_candidates)


def validate_config(cfg, *, require_candidates=True) -> Workload:
    """Normalize and validate a workload from any source."""
    fields = ("queries", "writes", "runs", "warmup", "timeout_ms", "max_rows", "analyze", "read_mode")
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
    cfg.setdefault("read_mode", "warm")
    if cfg["read_mode"] not in ("warm", "cold"):
        raise RehearsalError("read_mode must be warm or cold")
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
        object_fields(write, ("name", "statements", "verify"), ("weight",))
        validate_weight(write)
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
            validate_index(index)
        unique_names(candidate["indexes"])
    unique_names(cfg["candidates"], reserved=("baseline",))
    return cast(Workload, cfg)
