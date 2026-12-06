"""Shared validation and correctness rules for saved rehearsal reports."""
import math
import statistics

from .config import RehearsalError, name, unique_names, validate_index, validate_weight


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
    try:
        valid = type(value) in (int, float) and math.isfinite(value) and value >= 0
    except OverflowError:
        valid = False
    if not valid:
        fail(f"{label}: ожидается конечное неотрицательное число")
    return value


def flag(value, label):
    if type(value) is not bool:
        fail(f"{label}: ожидается логическое значение")
    return value


def digest(value, label):
    if not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        fail(f"некорректный {label}")


def count(value, label):
    if type(value) is not int or value < 0:
        fail(f"{label}: ожидается неотрицательное целое число")
    return value


def validate_stats(times, runs):
    times = mapping(times, "замеры")
    median = number(times.get("median_ms"), "median_ms")
    upper = number(times.get("p95_ms"), "p95_ms")
    if median > upper:
        fail("p95_ms меньше median_ms")
    if "min_ms" in times and number(times["min_ms"], "min_ms") > median:
        fail("min_ms больше median_ms")
    if "p99_ms" in times and number(times["p99_ms"], "p99_ms") < upper:
        fail("p99_ms меньше p95_ms")
    validate_interval(times.get("median_ci95_ms"), "median_ci95_ms")
    if "samples_ms" in times:
        samples = times["samples_ms"]
        if not isinstance(samples, list) or len(samples) != runs:
            fail("число samples_ms не совпадает с runs")
        for sample in samples:
            number(sample, "samples_ms")
        ordered = sorted(samples)
        # Match the engine's nearest-rank definition and median calculation.
        expected = {"min_ms": ordered[0], "median_ms": statistics.median(samples),
                    "p95_ms": ordered[math.ceil(runs * 0.95) - 1],
                    "p99_ms": ordered[math.ceil(runs * 0.99) - 1]}
        for key, value in expected.items():
            if key in times and times[key] != value:
                fail(f"{key} не согласуется с samples_ms")


def validate_interval(value, label):
    if value is not None:
        if not isinstance(value, list) or len(value) != 2:
            fail(f"{label}: ожидается интервал")
        if number(value[0], label) > number(value[1], label):
            fail(f"{label}: нижняя граница больше верхней")


def validate_check(item, keyed):
    for key in ("baseline_stable", "candidate_stable"):
        if key in item:
            flag(item[key], key)
    flag(item.get("result_match"), "result_match")
    for key in ("rows", "candidate_rows"):
        if key in item:
            count(item[key], key)
    if "ordered" in item:
        flag(item["ordered"], "ordered")
    if keyed or "result_fingerprints" in item:
        if keyed and not all(key in item for key in ("rows", "candidate_rows", "ordered")):
            fail("неполные метаданные защищённой проверки")
        if not keyed:
            fail("отпечатки результатов без result_key_id")
        fingerprints = mapping(item.get("result_fingerprints"), "result_fingerprints")
        if set(fingerprints) != {"baseline", "candidate"}:
            fail("некорректные поля result_fingerprints")
        for key, value in fingerprints.items():
            digest(value, key)


def verified_check(item):
    if not item["result_match"] or not all(item.get(k, True) for k in ("baseline_stable", "candidate_stable")):
        return False
    if "rows" in item and "candidate_rows" in item and item["rows"] != item["candidate_rows"]:
        return False
    if "result_fingerprints" in item:
        fingerprints = item["result_fingerprints"]
        if fingerprints["baseline"] != fingerprints["candidate"]:
            return False
    return True


def verified(item, kind):
    if kind == "queries":
        return verified_check(item)
    if not item["result_match"]:
        return False
    if kind == "writes":
        if not all(item.get(key, True) for key in ("changes_match", "baseline_stable", "candidate_stable")):
            return False
        if "baseline_changes" in item and "candidate_changes" in item:
            if item["baseline_changes"] != item["candidate_changes"]:
                return False
        if not all(verified_check(check) for check in item.get("verification", [])):
            return False
    return True


def validate_write(item, keyed):
    flag(item.get("result_match"), "result_match")
    for key in ("changes_match", "baseline_stable", "candidate_stable"):
        if key in item:
            flag(item[key], key)
    if "statement_count" in item:
        if count(item["statement_count"], "statement_count") == 0:
            fail("statement_count должен быть положительным")
    for key in ("baseline_changes", "candidate_changes"):
        if key in item:
            changes = item[key]
            if not isinstance(changes, list) or not changes:
                fail(f"некорректный {key}")
            if "statement_count" in item and len(changes) != item["statement_count"]:
                fail(f"число изменений {key} не совпадает с statement_count")
            for value in changes:
                count(value, key)
    if "baseline_changes" in item and "candidate_changes" in item:
        if len(item["baseline_changes"]) != len(item["candidate_changes"]):
            fail("число команд записи различается")
    for key in ("baseline_used_growth_bytes", "candidate_used_growth_bytes",
                "baseline_allocated_growth_bytes", "candidate_allocated_growth_bytes"):
        if key in item and type(item[key]) is not int:
            fail(f"некорректный {key}")
    if "result_fingerprints" in item:
        fail("отпечатки записи должны находиться внутри verification")
    if keyed or "verification" in item:
        checks = named(item.get("verification"), "verification")
        if not checks:
            fail("нет проверок записи")
        for check in checks.values():
            validate_check(check, keyed)


def validate_report(report):
    mapping(report, "отчёт")
    if report.get("report_type") == "concurrency":
        fail("Конкурентный отчёт использует отдельную методику; compare/rank предназначены для последовательной репетиции")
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
    for key in ("source_sha256", "workload_sha256", "result_key_id"):
        if key in report:
            digest(report[key], key)
    keyed = "result_key_id" in report
    if "environment" in report:
        env = mapping(report["environment"], "environment")
        if not all(isinstance(env.get(key), str) for key in ("python", "system", "release", "machine")):
            fail("некорректные метаданные среды")
    if "tool_version" in report and not isinstance(report["tool_version"], str):
        fail("некорректная версия утилиты")
    if "measurement_version" in report and type(report["measurement_version"]) is not int:
        fail("некорректная версия методики")
    candidates = named(report.get("candidates"), "candidates")
    if "complete" in report:
        complete = flag(report["complete"], "complete")
        statuses = named(report.get("candidate_statuses"), "candidate_statuses")
        if not statuses or any(s.get("status") not in ("pending", "running", "completed", "failed", "timeout") for s in statuses.values()):
            fail("некорректные статусы вариантов")
        completed = {n for n, s in statuses.items() if s["status"] == "completed"}
        if completed != set(candidates) or complete != (completed == set(statuses)):
            fail("статусы не согласуются с вариантами")
        if not complete and report.get("result_match") is not False:
            fail("неполный отчёт не может пройти проверку")
    elif not candidates:
        fail("отчёт не содержит вариантов")
    if settings.get("read_mode", "warm") not in ("warm", "cold"):
        fail("неизвестный режим чтения")
    weights = {}
    for candidate in candidates.values():
        if "indexes" not in candidate:
            fail("отсутствует список индексов")
        if "extra_used_bytes" in candidate and type(candidate["extra_used_bytes"]) is not int:
            fail("некорректный extra_used_bytes")
        if "build_ms" in candidate:
            number(candidate["build_ms"], "build_ms")
        for key in ("baseline_size", "candidate_size"):
            if key in candidate:
                size = mapping(candidate[key], key)
                used = count(size.get("used_bytes"), "used_bytes")
                allocated = count(size.get("allocated_bytes"), "allocated_bytes")
                if used > allocated:
                    fail("used_bytes больше allocated_bytes")
        if all(key in candidate for key in ("baseline_size", "candidate_size", "extra_used_bytes")):
            if candidate["extra_used_bytes"] != (candidate["candidate_size"]["used_bytes"] -
                                                 candidate["baseline_size"]["used_bytes"]):
                fail("extra_used_bytes не согласуется с размерами базы")
        for key in ("indexes", "drop_indexes"):
            if not isinstance(candidate.get(key, []), list):
                fail(f"некорректный {key}")
        for index in candidate["indexes"]:
            validate_index(index)
        unique_names(candidate["indexes"])
        drops = candidate.get("drop_indexes", [])
        for index_name in drops:
            name(index_name)
        if len({index_name.casefold() for index_name in drops}) != len(drops):
            fail("повторяющийся удаляемый индекс")
        items = []
        for kind in ("queries", "writes"):
            group = named(candidate.get(kind, []), kind)
            items.extend(group.values())
            for item in group.values():
                validate_weight(item)
                key = (kind, item["name"])
                weight = item.get("weight", 1)
                if key in weights and weights[key] != weight:
                    fail("веса сценариев различаются между вариантами")
                weights[key] = weight
                validate_interval(item.get("paired_ratio_ci95"), "paired_ratio_ci95")
                if kind == "queries":
                    validate_check(item, keyed)
                else:
                    validate_write(item, keyed)
                metric = "speedup" if kind == "queries" else "slowdown"
                if metric in item and item[metric] is not None:
                    number(item[metric], metric)
                for side in ("baseline", "candidate"):
                    if kind == "queries" and side + "_plan" in item:
                        plan = item[side + "_plan"]
                        if not isinstance(plan, list) or any(not isinstance(row, dict) or not isinstance(row.get("detail"), str) for row in plan):
                            fail("некорректный план запроса")
                    validate_stats(item.get(side), settings["runs"])
        if not items:
            fail("вариант не содержит измерений")
    flag(report.get("result_match"), "result_match")
    return report
