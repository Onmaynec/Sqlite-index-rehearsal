import json
import math
from pathlib import Path

from .config import RehearsalError


def fail(message):
    raise RehearsalError(message)


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            fail(f"повторяющийся ключ отчёта: {key}")
        result[key] = value
    return result


def invalid_constant(value):
    fail(f"недопустимое число в отчёте: {value}")


def mapping(value, label):
    if not isinstance(value, dict):
        fail(f"{label}: ожидается объект")
    return value


def named(items, label):
    if not isinstance(items, list):
        fail(f"{label}: ожидается массив")
    out = {}
    for item in items:
        mapping(item, label)
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            fail(f"{label}: отсутствует название")
        if name in out:
            fail(f"{label}: повторяющееся название {name}")
        out[name] = item
    return out


def number(value, label):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        fail(f"{label}: ожидается конечное неотрицательное число")
    return value


def flag(value, label):
    if type(value) is not bool:
        fail(f"{label}: ожидается логическое значение")
    return value


def validate_report(report):
    mapping(report, "отчёт")
    if type(report.get("schema_version")) is not int or report["schema_version"] != 1:
        fail("неподдерживаемая схема отчёта")
    for key in ("sqlite_version", "database"):
        if not isinstance(report.get(key), str):
            fail(f"отсутствует {key}")
    settings = mapping(report.get("settings"), "settings")
    for key, low, high in (("runs", 1, 100), ("warmup", 0, 20), ("timeout_ms", 1, 300000), ("max_rows", 1, 1000000)):
        if type(settings.get(key)) is not int or not low <= settings[key] <= high:
            fail(f"некорректный параметр {key}")
    flag(settings.get("analyze"), "analyze")
    for key in ("source_sha256", "workload_sha256"):
        if key in report and (not isinstance(report[key], str) or len(report[key]) != 64
                              or any(c not in "0123456789abcdef" for c in report[key])):
            fail(f"некорректный {key}")
    if "environment" in report:
        env = mapping(report["environment"], "environment")
        if not all(isinstance(env.get(key), str) for key in ("python", "system", "release", "machine")):
            fail("некорректные метаданные среды")
    if "tool_version" in report and not isinstance(report["tool_version"], str):
        fail("некорректная версия утилиты")
    if "measurement_version" in report and type(report["measurement_version"]) is not int:
        fail("некорректная версия методики")
    candidates = named(report.get("candidates"), "candidates")
    if not candidates:
        fail("отчёт не содержит вариантов")
    for candidate in candidates.values():
        if "indexes" not in candidate:
            fail("отсутствует список индексов")
        if "extra_used_bytes" in candidate and type(candidate["extra_used_bytes"]) is not int:
            fail("некорректный extra_used_bytes")
        if "build_ms" in candidate:
            number(candidate["build_ms"], "build_ms")
        for key in ("indexes", "drop_indexes"):
            if not isinstance(candidate.get(key, []), list):
                fail(f"некорректный {key}")
        items = []
        for kind in ("queries", "writes"):
            group = named(candidate.get(kind, []), kind)
            items.extend(group.values())
            for item in group.values():
                flag(item.get("result_match"), "result_match")
                for side in ("baseline", "candidate"):
                    if kind == "queries" and side + "_plan" in item:
                        plan = item[side + "_plan"]
                        if not isinstance(plan, list) or any(not isinstance(row, dict) or not isinstance(row.get("detail"), str) for row in plan):
                            fail("некорректный план запроса")
                    times = mapping(item.get(side), side)
                    number(times.get("median_ms"), "median_ms")
                    number(times.get("p95_ms"), "p95_ms")
        if not items:
            fail("вариант не содержит измерений")
    flag(report.get("result_match"), "result_match")
    return report


def load_report(path):
    with Path(path).open(encoding="utf-8") as stream:
        return validate_report(json.load(stream, object_pairs_hook=unique_pairs, parse_constant=invalid_constant))


def ratio(new, old):
    if not old:
        return None
    result = new / old
    return result if math.isfinite(result) else None


def percent(new, old):
    value = ratio(new, old)
    if value is None:
        return None
    result = (value - 1) * 100
    return result if math.isfinite(result) else None


def item_comparison(candidate, kind, name, old, new, threshold_pct, threshold_ms):
    old_base, new_base = old["baseline"]["median_ms"], new["baseline"]["median_ms"]
    old_time, new_time = old["candidate"]["median_ms"], new["candidate"]["median_ms"]
    delta = new_time - old_time
    change = percent(new_time, old_time)
    old_relative, new_relative = ratio(old_time, old_base), ratio(new_time, new_base)
    relative_change = percent(new_relative, old_relative) if old_relative and new_relative is not None else None
    above_absolute = delta >= threshold_ms and delta > 0
    above_relative = delta >= old_time * (threshold_pct / 100)
    result = {
        "candidate": candidate, "kind": kind, "name": name,
        "baseline_before_ms": old_base, "baseline_after_ms": new_base,
        "candidate_before_ms": old_time, "candidate_after_ms": new_time,
        "p95_before_ms": old["candidate"]["p95_ms"], "p95_after_ms": new["candidate"]["p95_ms"],
        "delta_ms": delta, "change_pct": change,
        "relative_before": old_relative, "relative_after": new_relative,
        "relative_change_pct": relative_change,
        "result_match": old["result_match"] and new["result_match"],
        "threshold_exceeded": above_absolute and above_relative,
    }
    if kind == "queries":
        for side in ("baseline", "candidate"):
            key = side + "_plan"
            earlier = [row["detail"] for row in old[key]] if key in old else None
            later = [row["detail"] for row in new[key]] if key in new else None
            result[key + "_before"] = earlier
            result[key + "_after"] = later
            result[key + "_changed"] = earlier != later if earlier is not None and later is not None else None
    return result


def compare_reports(before, after, threshold_pct=10.0, threshold_ms=0.1, allow_incomparable=False):
    validate_report(before)
    validate_report(after)
    number(threshold_pct, "threshold_pct")
    number(threshold_ms, "threshold_ms")
    warnings = []
    differences = []

    def warn(code, message, blocking=True):
        warnings.append({"code": code, "message": message, "blocking": blocking})

    for key, code, message in (
        ("source_sha256", "source", "Снимки исходной базы"),
        ("workload_sha256", "workload", "Нагрузки"),
        ("measurement_version", "method", "Версии методики измерений"),
        ("environment", "environment", "Среды исполнения"),
    ):
        if key not in before or key not in after:
            warn(code + "_unknown", message + ": нет метаданных для проверки.")
        elif before[key] != after[key]:
            warn(code + "_different", message + " различаются.")
    if before["settings"] != after["settings"]:
        warn("settings_different", "Параметры измерений различаются.")
    if before["sqlite_version"] != after["sqlite_version"]:
        warn("sqlite_different", "Версии SQLite различаются. Это может изменить планы и время выполнения.", False)
    if before.get("tool_version") != after.get("tool_version"):
        warn("tool_different", "Версии утилиты различаются.", False)
    if before["database"] != after["database"]:
        warn("database_name_different", "Имена файлов базы различаются.", False)

    left = named(before["candidates"], "candidates")
    right = named(after["candidates"], "candidates")
    items = []
    storage = []
    for cname in sorted(left.keys() | right.keys()):
        if cname not in left or cname not in right:
            differences.append({"candidate": cname, "kind": "candidate", "name": cname,
                                "status": "added" if cname in right else "removed"})
            continue
        a, b = left[cname], right[cname]
        if "extra_used_bytes" in a and "extra_used_bytes" in b:
            storage.append({
                "candidate": cname, "extra_used_before_bytes": a["extra_used_bytes"],
                "extra_used_after_bytes": b["extra_used_bytes"],
                "delta_bytes": b["extra_used_bytes"] - a["extra_used_bytes"],
                "build_before_ms": a.get("build_ms"), "build_after_ms": b.get("build_ms"),
            })
        if (a.get("indexes", []), a.get("drop_indexes", [])) != (b.get("indexes", []), b.get("drop_indexes", [])):
            warn("indexes_different", f"Состав индексов варианта «{cname}» изменился.")
        for kind in ("queries", "writes"):
            older = named(a.get(kind, []), kind)
            newer = named(b.get(kind, []), kind)
            for name in sorted(older.keys() | newer.keys()):
                if name not in older or name not in newer:
                    differences.append({"candidate": cname, "kind": kind, "name": name,
                                        "status": "added" if name in newer else "removed"})
                    continue
                items.append(item_comparison(cname, kind, name, older[name], newer[name], threshold_pct, threshold_ms))
    if differences:
        warn("coverage_different", "Набор вариантов или измерений изменился.")
    if not items:
        warn("no_overlap", "Нет общих измерений для сравнения.")
    comparable = not any(w["blocking"] for w in warnings)
    gate_enabled = bool(items) and (comparable or allow_incomparable)
    checks_match = before["result_match"] and after["result_match"] and all(
        item["result_match"] for report in (before, after) for candidate in report["candidates"]
        for item in candidate.get("queries", []) + candidate.get("writes", [])
    )
    regression_count = sum(item["threshold_exceeded"] for item in items)
    status = ("failed" if not checks_match or (gate_enabled and regression_count) else
              "incomparable" if not gate_enabled else "passed")
    return {
        "comparison_schema_version": 1,
        "before": {"database": before["database"], "sqlite_version": before["sqlite_version"],
                   "tool_version": before.get("tool_version")},
        "after": {"database": after["database"], "sqlite_version": after["sqlite_version"],
                  "tool_version": after.get("tool_version")},
        "threshold_pct": threshold_pct, "threshold_ms": threshold_ms,
        "comparable": comparable, "gate_enabled": gate_enabled, "allow_incomparable": allow_incomparable,
        "checks_match": checks_match, "gate_status": status,
        "threshold_exceeded_count": regression_count, "items": items,
        "storage": storage, "differences": differences, "warnings": warnings,
    }


def exit_code(result):
    return {"passed": 0, "failed": 1, "incomparable": 2}[result["gate_status"]]
