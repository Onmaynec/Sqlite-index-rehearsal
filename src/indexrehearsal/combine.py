"""Generate bounded independent combinations of configured index changes."""
import copy
import itertools
import json
import math
from collections import Counter

from .config import RehearsalError, integer


def canonical_index(spec):
    # The simple and structured column syntax represent the same operation.
    # Do not normalize SQL expressions, collations, WHERE or column case:
    # without a database these cannot be proved equivalent.
    keys = spec.get("keys")
    if keys is None:
        keys = [{"column": col} for col in spec["columns"]]
    return json.dumps({
        "name": spec["name"].casefold(), "table": spec["table"],
        "keys": [dict(key, order=key.get("order", "ASC")) for key in keys],
        "where": spec.get("where"),
    }, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def operations(candidate):
    drops = {n.casefold(): n for n in candidate["drop_indexes"]}
    additions = {spec["name"].casefold(): spec for spec in candidate["indexes"]}
    return {key: (drops.get(key), additions.get(key)) for key in sorted(drops.keys() | additions.keys())}


def signature(operation):
    drop, spec = operation
    return (drop is not None, canonical_index(spec) if spec else None)


def union(members):
    merged = {}
    owners = {}
    for member in members:
        for key, op in operations(member).items():
            if key in merged and signature(merged[key]) != signature(op):
                return None, (f"Конфликт индекса {key!r}: варианты {owners[key]!r} и "
                              f"{member['name']!r} требуют разных изменений")
            if key not in merged:
                merged[key] = op
                owners[key] = member["name"]
    return merged, None


def combine(cfg, selected, *, max_indexes=8, max_members=3, limit=16):
    integer(max_indexes, 1, 16)
    integer(max_members, 2, 4)
    integer(limit, 1, 16)
    if not 2 <= len(selected) <= 16 or len({n.casefold() for n in selected}) != len(selected):
        raise RehearsalError("Укажите 2–16 различных имён вариантов")
    available = {candidate["name"].casefold(): candidate for candidate in cfg["candidates"]}
    for name in selected:
        if name.casefold() not in available:
            raise RehearsalError(f"Неизвестный вариант: {name}")
    ordered = [available[key] for key in sorted(n.casefold() for n in selected)]
    result_cfg = copy.deepcopy(cfg)
    result_cfg["candidates"] = []
    entries = []
    seen = {}
    counts = Counter()
    upper = min(max_members, len(ordered))
    for size in range(2, upper + 1):
        for members in itertools.combinations(ordered, size):
            entry = {"members": [m["name"] for m in members]}
            merged, reason = union(members)
            if reason:
                entry.update(status="conflict", reason=reason)
            elif len(merged) > max_indexes:
                entry.update(status="index_limit", index_count=len(merged),
                             reason="Число изменяемых имён индексов превышает --max-indexes")
            else:
                entry["index_count"] = len(merged)
                fingerprint = tuple((key, signature(merged[key])) for key in sorted(merged))
                if fingerprint in seen:
                    # Refer to the first identical combination, including one omitted by the limit.
                    entry.update(status="duplicate", duplicate_of=seen[fingerprint])
                else:
                    seen[fingerprint] = entry["members"].copy()
                    if len(result_cfg["candidates"]) >= limit:
                        entry.update(status="variant_limit", reason="Достигнут предел --limit; набор не включён в конфигурацию")
                    else:
                        label = f"Совместный набор {len(result_cfg['candidates']) + 1:02d}"
                        ordered_ops = [merged[key] for key in sorted(merged)]
                        result_cfg["candidates"].append({"name": label,
                            "indexes": [copy.deepcopy(spec) for _, spec in ordered_ops if spec is not None],
                            "drop_indexes": [drop for drop, _ in ordered_ops if drop is not None]})
                        entry.update(status="included", candidate=label)
            counts[entry["status"]] += 1
            entries.append(entry)
    excluded = sum(math.comb(len(ordered), size) for size in range(upper + 1, len(ordered) + 1))
    report = {
        "schema_version": 1, "command": "combine",
        "selected_variants": [c["name"] for c in ordered],
        "settings": {"max_indexes": max_indexes, "max_members": max_members, "limit": limit},
        "counts": {key: counts[key] for key in ("included", "conflict", "duplicate", "index_limit", "variant_limit")},
        "outside_member_limit": excluded,
        "combinations": entries,
        "measured": False,
    }
    return result_cfg, report


def combine_text(report):
    counts = report["counts"]
    lines = [
        f"Совместные наборы: {counts['included']} подготовлено; измерения ещё не выполнялись.",
        f"Конфликты: {counts['conflict']}; повторы: {counts['duplicate']}; "
        f"лимит индексов: {counts['index_limit']}; лимит вариантов: {counts['variant_limit']}.",
        f"Сочетаний за пределом --max-members: {report['outside_member_limit']}.",
    ]
    for entry in report["combinations"]:
        label = " + ".join(entry["members"])
        detail = entry.get("candidate") or entry.get("reason") or "Повтор: " + " + ".join(entry["duplicate_of"])
        lines.append(f"[{entry['status']}] {label}: {detail}")
    return "\n".join(lines)
