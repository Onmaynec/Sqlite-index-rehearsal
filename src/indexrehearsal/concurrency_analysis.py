"""Offline concurrency analysis. Ratios are paired, never mixed with sequential timings."""
import math
import statistics

from .concurrency import aggregate, totals
from .concurrency_validation import KINDS, SIDES, validate_concurrency_report
from .config import RehearsalError
from .rank import dominates
from .report_validation import number

METRICS = ("operations_per_second", "median_ms", "p95_ms", "p99_ms")
THROUGHPUT = METRICS[0]


def ratio(candidate, baseline):
    if candidate is None or baseline is None or candidate <= 0 or baseline <= 0:
        return None
    result = candidate / baseline
    return result if result > 0 and math.isfinite(result) and math.isfinite(result * 100) else None


def distribution(values):
    return {"median": statistics.median(values), "min": min(values), "max": max(values),
            "samples": values} if values else None


def collect(run, kind, scenario):
    return [op for worker in run["workers"] if worker["kind"] == kind
            for op in worker["operations"] if scenario is None or op["scenario"] == scenario]


def stats(kind, samples, elapsed):
    return aggregate([{"kind": kind, "operations": samples}], elapsed)[kind]


def metric_group(rounds, kind, scenario, label):
    samples = {side: [] for side in SIDES}
    elapsed = dict.fromkeys(SIDES, 0.0)
    pairs = {key: [] for key in METRICS}
    for r in rounds:
        measurements = {}
        for side in SIDES:
            run = r[side]
            ops = collect(run, kind, scenario)
            samples[side].extend(ops)
            elapsed[side] += run["elapsed_ms"]
            measurements[side] = stats(kind, ops, run["elapsed_ms"])
        for key in METRICS:
            pairs[key].append(ratio(measurements["candidate"][key], measurements["baseline"][key]))
    return {"kind": kind, "scenario": label,
            **{side: stats(kind, samples[side], elapsed[side]) for side in SIDES},
            "paired_ratios": {key: distribution(values) if all(v is not None for v in values) else None
                              for key, values in pairs.items()}}


def summarize_candidate(report, candidate):
    groups = []
    for kind, active in zip(KINDS, ("readers", "writers")):
        if report["settings"][active]:
            groups.append(metric_group(candidate["rounds"], kind, None, None))
            for i, label in enumerate(report["scenarios"][kind]):
                groups.append(metric_group(candidate["rounds"], kind, i, label))
    wal = None
    if report["settings"]["journal"] == "WAL":
        wal = {}
        for side in SIDES:
            runs = [r[side] for r in candidate["rounds"]]
            wal[side] = {"wal_bytes": distribution([run["wal_bytes"] for run in runs]),
                         "checkpoint_ms": distribution([run["checkpoint"]["ms"] for run in runs]),
                         "log_frames": distribution([run["checkpoint"]["log_frames"] for run in runs]),
                         "checkpointed_frames": distribution([run["checkpoint"]["checkpointed_frames"] for run in runs]),
                         "busy_rounds": sum(run["checkpoint"]["busy"] for run in runs)}
    size = (candidate["candidate_used_bytes"] - candidate["baseline_used_bytes"]
            if report["schema_version"] == 2 else None)
    return {"name": candidate["name"], "result_match": candidate["result_match"],
            "round_count": len(candidate["rounds"]), "extra_used_bytes": size,
            "warnings": candidate["warnings"], "groups": groups, "wal": wal}


def source_info(report):
    return {**{key: report[key] for key in ("database", "schema_version", "tool_version", "sqlite_version",
                                           "concurrency_method_version", "settings", "environment",
                                           "source_sha256", "workload_sha256", "scenarios")},
            "definitions": {c["name"]: c.get("definition_sha256") for c in report["candidates"]}}


def comparable_reasons(before, after):
    reasons = []
    for key, title in (
        ("source_sha256", "Снимки базы"), ("workload_sha256", "Нагрузки"), ("settings", "Настройки"),
        ("scenarios", "Сценарии"), ("environment", "Среда исполнения"),
        ("sqlite_version", "Версии SQLite"), ("concurrency_method_version", "Методики"),
    ):
        if before[key] != after[key]:
            reasons.append(f"{title} различаются.")
    if [c["name"] for c in before["candidates"]] != [c["name"] for c in after["candidates"]]:
        reasons.append("Состав или порядок вариантов различается.")
    if before["schema_version"] != 2 or after["schema_version"] != 2:
        reasons.append("Схема 1 не содержит отпечатков определений индексов: необходим новый запуск.")
    elif [c["definition_sha256"] for c in before["candidates"]] != [c["definition_sha256"] for c in after["candidates"]]:
        reasons.append("Определения вариантов различаются.")
    return reasons


def cross_evidence(candidate):
    # Only exported row counts and changes can be compared across launches.
    return [
        ([(c["group"], c["name"], c["baseline_rows"], c["candidate_rows"]) for c in r["checks"]],
         totals(r["baseline"]), totals(r["candidate"]))
        for r in candidate["rounds"]
    ]


def percentage(new, old):
    rel = ratio(new, old)
    return (rel - 1) * 100 if rel is not None else None


def compare_concurrency(before, after, *, throughput_loss_pct=10.0, p95_growth_pct=20.0,
                        p99_growth_pct=20.0, min_growth_ms=0.1, relative_threshold_pct=None):
    validate_concurrency_report(before)
    validate_concurrency_report(after)
    thresholds = {"throughput_loss_pct": throughput_loss_pct, "p95_growth_pct": p95_growth_pct,
                  "p99_growth_pct": p99_growth_pct, "min_growth_ms": min_growth_ms,
                  "relative_threshold_pct": relative_threshold_pct}
    for key, value in thresholds.items():
        if key != "relative_threshold_pct" or value is not None:
            number(value, key)
    if throughput_loss_pct > 100:
        raise RehearsalError("throughput_loss_pct: максимум 100")
    reasons = comparable_reasons(before, after)
    comparable = not reasons
    warnings = ["Совпадение содержимого между запусками не доказано: доступны только итоговые счётчики и флаги.",
                "Пороги описательные, не статистический тест; повторите замеры при малой выборке."]
    if before["tool_version"] != after["tool_version"]:
        warnings.append("Версии утилиты различаются; методика проверяется отдельно.")
    if before["database"] != after["database"]:
        warnings.append("Имена файлов базы различаются.")
    left = {c["name"]: c for c in before["candidates"]}
    right = {c["name"]: c for c in after["candidates"]}
    summaries = [{c["name"]: summarize_candidate(report, c) for c in report["candidates"]}
                 for report in (before, after)]
    rows = []
    unknown = False
    cross_mismatch = False
    for name in sorted(left.keys() & right.keys()):
        old, new = (side[name] for side in summaries)
        checks_match = old["result_match"] and new["result_match"]
        if comparable and checks_match and cross_evidence(left[name]) != cross_evidence(right[name]):
            cross_mismatch = True
            checks_match = False
        groups = []
        old_groups, new_groups = ({(g["kind"], g["scenario"]): g for g in c["groups"]} for c in (old, new))
        for key, a in old_groups.items():
            if key not in new_groups:
                continue
            b = new_groups[key]
            metrics = {}
            regressions = []
            for metric in METRICS:
                v1, v2 = a["candidate"][metric], b["candidate"][metric]
                change = percentage(v2, v1)
                r1, r2 = a["paired_ratios"][metric], b["paired_ratios"][metric]
                normalized = percentage(r2["median"], r1["median"]) if r1 and r2 else None
                metrics[metric] = {"before": v1, "after": v2, "change_pct": change,
                                   "relative_change_pct": normalized}
                if not comparable or not checks_match or metric == "median_ms":
                    continue
                limit = {THROUGHPUT: throughput_loss_pct, "p95_ms": p95_growth_pct, "p99_ms": p99_growth_pct}[metric]
                if change is None:
                    unknown = True
                elif metric == THROUGHPUT:
                    if change < 0 and -change >= limit:
                        regressions.append(metric)
                elif change > 0 and change >= limit and v2 - v1 >= min_growth_ms:
                    regressions.append(metric)
                if relative_threshold_pct is not None:
                    if normalized is None:
                        unknown = True
                    elif (normalized < 0 and -normalized >= relative_threshold_pct if metric == THROUGHPUT
                          else normalized > 0 and normalized >= relative_threshold_pct):
                        regressions.append("relative_" + metric)
            groups.append({"kind": key[0], "scenario": key[1], "metrics": metrics,
                           "before_counts": {k: a["candidate"][k] for k in ("attempted", "ok", "busy", "timeout", "error")},
                           "after_counts": {k: b["candidate"][k] for k in ("attempted", "ok", "busy", "timeout", "error")},
                           "regressions": regressions})
        rows.append({"name": name, "checks_match": checks_match, "groups": groups,
                     "extra_used_before_bytes": old["extra_used_bytes"], "extra_used_after_bytes": new["extra_used_bytes"],
                     "wal_before": old["wal"], "wal_after": new["wal"]})
    if cross_mismatch:
        warnings.append("Итоговые счётчики или изменения строк между запусками различаются.")
    if unknown:
        reasons.append("Запрошенные метрики не определены (например, нулевая длительность).")
    checks_match = before["result_match"] and after["result_match"] and not cross_mismatch
    count = sum(len(g["regressions"]) for row in rows for g in row["groups"])
    status = ("incomparable" if not comparable else "failed" if not checks_match else
              "incomparable" if unknown else "failed" if count else "passed")
    return {"report_type": "concurrency_comparison", "schema_version": 1,
            "before": source_info(before), "after": source_info(after), "thresholds": thresholds,
            "comparable": comparable and not unknown, "gate_status": status, "checks_match": checks_match,
            "regression_count": count, "reasons": reasons, "warnings": warnings, "candidates": rows,
            "added": sorted(right.keys() - left.keys()), "removed": sorted(left.keys() - right.keys())}


def rank_concurrency(report, *, max_extra_bytes=None, max_throughput_loss_pct=None,
                     max_p95_growth_pct=None, noise_pct=5.0):
    validate_concurrency_report(report)
    for key, value in (("noise_pct", noise_pct), ("max_throughput_loss_pct", max_throughput_loss_pct),
                       ("max_p95_growth_pct", max_p95_growth_pct)):
        if key == "noise_pct" or value is not None:
            number(value, key)
    if noise_pct > 100 or max_throughput_loss_pct is not None and max_throughput_loss_pct > 100:
        raise RehearsalError("Процент потери пропускной способности и noise_pct: 0–100")
    if max_extra_bytes is not None and type(max_extra_bytes) is not int:
        raise RehearsalError("max_extra_bytes: ожидается целое число")
    has_storage = report["schema_version"] == 2
    active = [k for k, field in zip(KINDS, ("readers", "writers")) if report["settings"][field]]
    objectives = [f"{kind}_{metric}" for kind in active for metric in (THROUGHPUT, "p95_ms")]
    if has_storage:
        objectives.append("extra_used_bytes")
    variants = []
    vectors = {}
    baseline_vector = tuple(v for _ in active for v in (-1.0, 1.0)) + ((0,) if has_storage else ())
    baseline_eligible = max_extra_bytes is None or max_extra_bytes >= 0
    if baseline_eligible:
        vectors["baseline"] = baseline_vector
    for candidate in sorted(report["candidates"], key=lambda c: c["name"]):
        v = summarize_candidate(report, candidate)
        reasons = []
        if not v["result_match"]:
            reasons.append("Итоговая корректность или успешность попыток не подтверждена.")
        if max_extra_bytes is not None and (v["extra_used_bytes"] is None or v["extra_used_bytes"] > max_extra_bytes):
            reasons.append("Размер неизвестен или превышает предел.")
        vector = []
        clear = False
        no_regression = True
        tol = noise_pct / 100
        for g in v["groups"]:
            label = g["kind"] + (" / " + g["scenario"] if g["scenario"] is not None else "")
            rs = g["paired_ratios"]
            throughput, p95 = rs[THROUGHPUT], rs["p95_ms"]
            if throughput is None or p95 is None:
                reasons.append(f"{label}: отношение метрик не определено.")
                continue
            if max_throughput_loss_pct is not None and throughput["min"] < 1 - max_throughput_loss_pct / 100:
                reasons.append(f"{label}: превышена потеря пропускной способности.")
            if max_p95_growth_pct is not None and p95["max"] > 1 + max_p95_growth_pct / 100:
                reasons.append(f"{label}: превышен рост p95.")
            no_regression &= throughput["min"] >= 1 - tol and p95["max"] <= 1 + tol
            if g["scenario"] is None:
                vector += [-throughput["median"], p95["median"]]
                clear |= throughput["min"] > 1 + tol or p95["max"] < 1 - tol
        if has_storage:
            vector.append(v["extra_used_bytes"])
        if not reasons:
            vectors[v["name"]] = tuple(vector)
        v.update(reasons=reasons, dominated_by=[],
                 consistent_gain=not reasons and v["round_count"] >= 3 and clear and no_regression)
        variants.append(v)
    for v in variants:
        if v["name"] in vectors:
            v["dominated_by"] = [name for name, vec in vectors.items() if dominates(vec, vectors[v["name"]])]
        v["status"] = "excluded" if v["reasons"] else "dominated" if v["dominated_by"] else "frontier"
    frontier = [v["name"] for v in variants if v["status"] == "frontier"]
    baseline_dominated_by = [name for name, vec in vectors.items() if dominates(vec, baseline_vector)] if baseline_eligible else []
    # Storage increases remain explicit tradeoffs, never an unqualified recommendation.
    recommended = [v["name"] for v in variants if v["status"] == "frontier" and v["consistent_gain"]
                   and has_storage and v["extra_used_bytes"] <= 0]
    warnings = ["Парето использует медианы парных отношений: throughput максимизируется, p95 и размер минимизируются.",
                "Это описательная оценка. Малое число раундов и зависимые попытки не дают статистической гарантии."]
    if not has_storage:
        warnings.append("Схема 1: размер и определения индексов неизвестны; фронт только по времени, рекомендации отключены.")
    if baseline_eligible and not recommended:
        warnings.append("Нет убедительного преимущества без компромисса по размеру; сохраните baseline или повторите измерения.")
    return {"report_type": "concurrency_rank", "schema_version": 1, "source": source_info(report),
            "source_result_match": report["result_match"], "objectives": objectives,
            "constraints": {"max_extra_bytes": max_extra_bytes, "max_throughput_loss_pct": max_throughput_loss_pct,
                            "max_p95_growth_pct": max_p95_growth_pct, "noise_pct": noise_pct},
            "frontier": frontier, "recommended_candidates": recommended,
            "baseline": {"eligible": baseline_eligible, "frontier": baseline_eligible and not baseline_dominated_by,
                         "dominated_by": baseline_dominated_by},
            "variants": variants, "warnings": warnings}
