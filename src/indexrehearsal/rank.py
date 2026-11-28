import math

from .compare import flag, named, number, ratio, validate_report
from .config import RehearsalError


GROUPS = ("queries", "writes")
METRICS = ("median", "p95")
LABELS = {"queries": "Чтение", "writes": "Запись"}


def measured_ratio(new, old):
    if new == 0 or old == 0:
        return None
    value = ratio(new, old)
    if not value or not math.isfinite((value - 1) * 100):
        return None
    return value


def verified(item, kind):
    matches = [item["result_match"]]
    if kind == "writes":
        for key in ("changes_match", "baseline_stable", "candidate_stable"):
            if key in item:
                matches.append(flag(item[key], key))
        if "verification" in item:
            checks = named(item["verification"], "verification")
            matches.extend(flag(check.get("result_match"), "result_match") for check in checks.values())
    return all(matches)


def summarize(items, kind, expected):
    rows = []
    for item in sorted(items, key=lambda item: item["name"]):
        row = {"name": item["name"], "result_match": verified(item, kind)}
        for metric in METRICS:
            key = metric + "_ms"
            before, after = item["baseline"][key], item["candidate"][key]
            value = measured_ratio(after, before)
            row[metric] = {"baseline_ms": before, "candidate_ms": after, "ratio": value,
                           "change_pct": (value - 1) * 100 if value is not None else None}
        rows.append(row)
    missing = sorted(expected - {row["name"] for row in rows})
    summary = {"count": len(rows), "missing": missing, "items": rows}
    for metric in METRICS:
        known = all(row[metric]["ratio"] is not None for row in rows)
        if rows and not missing and known:
            worst = max(rows, key=lambda row: row[metric]["ratio"])
            largest = worst[metric]["ratio"]
            mean = largest * (math.fsum(row[metric]["ratio"] / largest for row in rows) / len(rows))
            summary[metric] = {"mean_ratio": mean, "mean_change_pct": (mean - 1) * 100,
                               "worst_name": worst["name"], "worst_ratio": worst[metric]["ratio"],
                               "worst_change_pct": worst[metric]["change_pct"]}
        else:
            summary[metric] = None
    return summary


def reason(code, message, **details):
    return {"code": code, "message": message, **details}


def objectives(variant, coverage):
    return tuple(variant[kind]["median"]["mean_ratio"] for kind in GROUPS if coverage[kind]) + (
        variant["extra_used_bytes"],)


def dominates(left, right):
    return all(a <= b for a, b in zip(left, right)) and any(a < b for a, b in zip(left, right))


def rank_report(report, *, max_extra_bytes=None, max_read_slowdown_pct=None, max_write_slowdown_pct=None):
    validate_report(report)
    if max_extra_bytes is not None and type(max_extra_bytes) is not int:
        raise RehearsalError("max_extra_bytes: ожидается целое число")
    limits = {"queries": max_read_slowdown_pct, "writes": max_write_slowdown_pct}
    for kind, limit in limits.items():
        if limit is not None:
            number(limit, f"{LABELS[kind]}: предел замедления")
    coverage = {kind: {item["name"] for c in report["candidates"] for item in c.get(kind, [])}
                for kind in GROUPS}
    variants = []
    for candidate in sorted(report["candidates"], key=lambda c: c["name"]):
        variant = {"name": candidate["name"], "extra_used_bytes": candidate.get("extra_used_bytes"),
                   "reasons": [], "dominated_by": []}
        reasons = variant["reasons"]
        for kind in GROUPS:
            group = summarize(candidate.get(kind, []), kind, coverage[kind])
            variant[kind] = group
            for row in group["items"]:
                if not row["result_match"]:
                    reasons.append(reason("result_mismatch", f"{LABELS[kind]}: проверка не пройдена",
                                          kind=kind, name=row["name"]))
                for metric in METRICS:
                    if row[metric]["ratio"] is None:
                        reasons.append(reason("unknown_time", f"{LABELS[kind]}: отношение времени не определено",
                                              kind=kind, name=row["name"], metric=metric))
            if group["missing"]:
                reasons.append(reason("missing_items", f"{LABELS[kind]}: неполный набор измерений",
                                      kind=kind, names=group["missing"]))
            limit = limits[kind]
            if limit is not None:
                if group["median"] is None:
                    reasons.append(reason("unknown_limit", f"{LABELS[kind]}: нельзя проверить предел замедления",
                                          kind=kind, limit=limit))
                else:
                    worst = group["median"]
                    if worst["worst_ratio"] > 1 + limit / 100:
                        reasons.append(reason("slowdown_limit", f"{LABELS[kind]}: превышен предел замедления",
                                              kind=kind, name=worst["worst_name"],
                                              value=worst["worst_change_pct"], limit=limit))
        size = variant["extra_used_bytes"]
        if size is None:
            reasons.append(reason("unknown_size", "Нет измерения изменения занятого места"))
        elif max_extra_bytes is not None and size > max_extra_bytes:
            reasons.append(reason("size_limit", "Превышен предел занятого места", value=size, limit=max_extra_bytes))
        variants.append(variant)
    warnings = []
    failed = any(r["code"] == "result_mismatch" for v in variants for r in v["reasons"])
    if report["result_match"] == failed:
        warnings.append("Общий флаг совпадения результатов не согласуется с отдельными проверками.")
        if not report["result_match"]:
            for variant in variants:
                variant["reasons"].append(reason("unattributed_mismatch", "Общая проверка не пройдена, вариант не установлен"))
    eligible = [v for v in variants if not v["reasons"]]
    vectors = {v["name"]: objectives(v, coverage) for v in eligible}
    for variant in eligible:
        vector = vectors[variant["name"]]
        variant["dominated_by"] = [name for name, other in vectors.items() if dominates(other, vector)]
    for variant in variants:
        variant["status"] = ("excluded" if variant["reasons"] else
                             "dominated" if variant["dominated_by"] else "frontier")
    frontier = [v["name"] for v in variants if v["status"] == "frontier"]
    return {
        "schema_version": 1, "report_type": "rank", "database": report["database"],
        "sqlite_version": report["sqlite_version"], "source_tool_version": report.get("tool_version"),
        "source_result_match": report["result_match"],
        "constraints": {"max_extra_bytes": max_extra_bytes, "max_read_slowdown_pct": max_read_slowdown_pct,
                        "max_write_slowdown_pct": max_write_slowdown_pct},
        "coverage": {kind: sorted(coverage[kind]) for kind in GROUPS},
        "objectives": [kind + "_median_mean_ratio" for kind in GROUPS if coverage[kind]] + ["extra_used_bytes"],
        "eligible_count": len(eligible), "frontier": frontier, "warnings": warnings, "variants": variants,
    }
