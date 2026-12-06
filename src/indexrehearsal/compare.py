import json
import math
from pathlib import Path

from .report_validation import (flag, invalid_constant, named, number, unique_pairs,
                                validate_report, verified)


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


def cross_check(old, new, keyed):
    """Compare available evidence without interpreting missing data as a match."""
    fields = ("rows", "candidate_rows", "ordered")
    for field in fields:
        if field in old and field in new and old[field] != new[field]:
            return "mismatch"
    if keyed:
        return ("matched" if old["result_fingerprints"] == new["result_fingerprints"]
                else "mismatch")
    if all(field in old and field in new for field in ("rows", "candidate_rows")):
        return "counts_only"
    return "unknown"


def cross_result(old, new, kind, keyed):
    if kind == "queries":
        return cross_check(old, new, keyed)
    for field in ("statement_count", "baseline_changes", "candidate_changes"):
        if field in old and field in new and old[field] != new[field]:
            return "mismatch"
    if "verification" not in old or "verification" not in new:
        return "unknown"
    earlier, later = named(old["verification"], "verification"), named(new["verification"], "verification")
    if earlier.keys() != later.keys():
        return "mismatch"
    states = [cross_check(earlier[key], later[key], keyed) for key in earlier]
    if "mismatch" in states:
        return "mismatch"
    if not states or "unknown" in states:
        return "unknown"
    return "matched" if all(state == "matched" for state in states) else "counts_only"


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
        "result_match": verified(old, kind) and verified(new, kind),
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


def compare_reports(before, after, threshold_pct=10.0, threshold_ms=0.1, allow_incomparable=False, *, relative_threshold_pct=None, p95_threshold_pct=None, p99_threshold_pct=None):
    validate_report(before)
    validate_report(after)
    number(threshold_pct, "threshold_pct")
    number(threshold_ms, "threshold_ms")
    tails = {"p95": p95_threshold_pct, "p99": p99_threshold_pct}
    for key, limit in {**tails, "relative": relative_threshold_pct}.items():
        if limit is not None:
            number(limit, key + "_threshold_pct")
    warnings = []
    differences = []
    required_metrics_missing = False

    def warn(code, message, blocking=True):
        warnings.append({"code": code, "message": message, "blocking": blocking})

    incomplete = before.get("complete") is False or after.get("complete") is False
    if incomplete:
        warn("incomplete", "Неполный эксперимент нельзя использовать для регрессионной проверки.")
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

    same_inputs = all(key in before and key in after and before[key] == after[key]
                      for key in ("source_sha256", "workload_sha256"))
    keyed = ("result_key_id" in before and before.get("result_key_id") == after.get("result_key_id"))
    if same_inputs and not keyed and ("result_key_id" in before or "result_key_id" in after):
        warn("result_keys_different", "Защищённые отпечатки отсутствуют с одной стороны или созданы разными ключами.")
    if not same_inputs:
        warn("cross_results_unavailable", "Проверка результатов между запусками требует одинаковых отпечатков снимка и нагрузки.", False)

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
                item = item_comparison(cname, kind, name, older[name], newer[name], threshold_pct, threshold_ms)
                item["regression_metrics"] = ["median"] if item["threshold_exceeded"] else []
                if relative_threshold_pct is not None:
                    value = item["relative_change_pct"]
                    if value is None:
                        required_metrics_missing = True
                    elif value > 0 and value >= relative_threshold_pct:
                        item["regression_metrics"].append("relative")
                for metric, limit in tails.items():
                    key = metric + "_ms"
                    old_value = older[name]["candidate"].get(key)
                    new_value = newer[name]["candidate"].get(key)
                    if metric == "p99":
                        item.update(p99_before_ms=old_value, p99_after_ms=new_value)
                    if limit is None:
                        continue
                    if old_value is None or new_value is None or old_value == 0:
                        required_metrics_missing = True
                    elif new_value > old_value and new_value - old_value >= threshold_ms and new_value - old_value >= old_value * (limit / 100):
                        item["regression_metrics"].append(metric)
                item["threshold_exceeded"] = bool(item["regression_metrics"])
                state = cross_result(older[name], newer[name], kind, keyed) if same_inputs else "unknown"
                item["cross_result_status"] = state
                if state == "mismatch":
                    item["result_match"] = False
                    warn("cross_result_mismatch", f"Результаты между запусками различаются: «{cname}» / «{name}».", False)
                items.append(item)
    if differences:
        warn("coverage_different", "Набор вариантов или измерений изменился.")
    if not items:
        warn("no_overlap", "Нет общих измерений для сравнения.")
    if same_inputs and any(item["cross_result_status"] in ("unknown", "counts_only") for item in items):
        warn("cross_results_partial", "Полное совпадение содержимого между запусками не установлено; доступны только сохранённые проверки и счётчики.", False)
    if required_metrics_missing:
        warn("required_metric_missing", "Запрошенная метрика отсутствует или не определена.")
    comparable = not any(w["blocking"] for w in warnings)
    gate_enabled = bool(items) and not incomplete and not required_metrics_missing and (comparable or allow_incomparable)
    checks_match = before["result_match"] and after["result_match"] and all(
        verified(item, kind) for report in (before, after) for candidate in report["candidates"]
        for kind in ("queries", "writes") for item in candidate.get(kind, [])
    ) and all(item["result_match"] for item in items)
    regression_count = sum(item["threshold_exceeded"] for item in items)
    status = ("incomparable" if incomplete or required_metrics_missing else "failed" if not checks_match or (gate_enabled and regression_count) else
              "incomparable" if not gate_enabled else "passed")
    return {
        "comparison_schema_version": 1,
        "before": {"database": before["database"], "sqlite_version": before["sqlite_version"],
                   "tool_version": before.get("tool_version")},
        "after": {"database": after["database"], "sqlite_version": after["sqlite_version"],
                  "tool_version": after.get("tool_version")},
        "threshold_pct": threshold_pct, "threshold_ms": threshold_ms,
        "relative_threshold_pct": relative_threshold_pct, "p95_threshold_pct": p95_threshold_pct, "p99_threshold_pct": p99_threshold_pct,
        "comparable": comparable, "gate_enabled": gate_enabled, "allow_incomparable": allow_incomparable,
        "checks_match": checks_match, "gate_status": status,
        "threshold_exceeded_count": regression_count, "items": items,
        "storage": storage, "differences": differences, "warnings": warnings,
    }


def exit_code(result):
    return {"passed": 0, "failed": 1, "incomparable": 2}[result["gate_status"]]
