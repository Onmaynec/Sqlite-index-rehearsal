"""Validate saved concurrent measurements without trusting summary flags."""
import json
import math
from pathlib import Path

from .concurrency import MAX_OPERATIONS, MAX_STATEMENTS, aggregate, totals
from .config import RehearsalError, array, integer, name, object_fields
from .report_validation import digest, flag, invalid_constant, number, unique_pairs

MAX_REPORT_BYTES = 128 * 1024 * 1024
KINDS = ("read", "write")
SIDES = ("baseline", "candidate")
WORKER_COUNT = {"read": "readers", "write": "writers"}
STATUSES = ("ok", "busy", "timeout", "error")
MAX_TIME_MS = 10**15
MAX_COUNT = 2**63 - 1


def require(condition, message):
    if not condition:
        raise RehearsalError("Конкурентный отчёт: " + message)


def fields(value, keys, optional=()):
    object_fields(value, tuple(keys.split()), optional)


def string(value):
    require(isinstance(value, str), "ожидается строка")
    return value


def bounded_number(value, label, minimum=0):
    number(value, label)
    require(minimum <= value <= MAX_TIME_MS, f"{label}: число вне допустимого диапазона")
    return value


def names(items, maximum):
    array(items, 0, maximum)
    for value in items:
        name(value)
    require(len({v.casefold() for v in items}) == len(items), "повторяющиеся имена сценариев")


def validate_settings(report):
    opt = report["settings"]
    fields(opt, "readers writers operations rounds journal synchronous busy_timeout_ms wal_autocheckpoint timeout_ms max_rows analyze")
    for kind in ("readers", "writers"):
        integer(opt[kind], 0, 8)
    require(opt["readers"] + opt["writers"] > 0, "нет активных потоков")
    integer(opt["operations"], 1, 1000)
    integer(opt["rounds"], 1, 10)
    integer(opt["timeout_ms"], 1, 300000)
    integer(opt["max_rows"], 1, 1_000_000)
    integer(opt["busy_timeout_ms"], 0, opt["timeout_ms"])
    flag(opt["analyze"], "analyze")
    require(opt["journal"] in ("WAL", "DELETE"), "неизвестный journal")
    require(opt["synchronous"] in ("NORMAL", "FULL"), "неизвестный synchronous")
    if opt["journal"] == "WAL":
        integer(opt["wal_autocheckpoint"], 0, 100000)
    else:
        require(opt["wal_autocheckpoint"] is None, "checkpoint без WAL")
    scenarios = report["scenarios"]
    fields(scenarios, "read write")
    for kind, maximum in (("read", 50), ("write", 16)):
        names(scenarios[kind], maximum)
        if opt[WORKER_COUNT[kind]]:
            require(0 < len(scenarios[kind]) <= opt["operations"], "сценарии не покрываются нагрузкой")
    return opt, scenarios


def validate_run(run, opt, scenarios, statement_lengths):
    fields(run, "elapsed_ms workers summary wal_bytes checkpoint")
    elapsed = bounded_number(run["elapsed_ms"], "elapsed_ms", 0.000001)
    workers = array(run["workers"], opt["readers"] + opt["writers"], opt["readers"] + opt["writers"])
    expected = {(kind, i) for kind in KINDS for i in range(1, opt[WORKER_COUNT[kind]] + 1)}
    statements = 0
    for worker in workers:
        fields(worker, "kind worker operations")
        kind = worker["kind"]
        require(kind in KINDS, "неизвестный тип потока")
        index = integer(worker["worker"], 1, 8)
        require((kind, index) in expected, "лишний или повторный поток")
        expected.remove((kind, index))
        durations = []
        for i, op in enumerate(array(worker["operations"], opt["operations"], opt["operations"])):
            fields(op, "scenario status ms", ("changes", "detail"))
            require(type(op["scenario"]) is int and op["scenario"] == (index - 1 + i) % len(scenarios[kind]),
                    "нарушено расписание сценариев")
            status = op["status"]
            require(status in STATUSES, "неизвестный статус попытки")
            require(bounded_number(op["ms"], "ms") <= elapsed, "попытка длиннее раунда")
            durations.append(op["ms"])
            if status == "ok" and kind == "write":
                changes = array(op.get("changes"), 1, 1000)
                for value in changes:
                    integer(value, 0, MAX_COUNT)
                n = statement_lengths.setdefault(op["scenario"], len(changes))
                require(n == len(changes), "разная длина DML-сценария")
                statements += n
            else:
                require("changes" not in op, "изменения у неподтверждённой транзакции или SELECT")
            if "detail" in op:
                require(status == "error" and len(string(op["detail"])) <= 512, "некорректные детали ошибки")
        require(math.fsum(durations) <= elapsed + max(0.000001, elapsed * 1e-12),
                "суммарная длительность потока превышает раунд")
    fields(run["summary"], "read write")
    recalculated = aggregate(workers, elapsed)
    for kind in KINDS:
        stats = run["summary"][kind]
        fields(stats, "attempted ok busy timeout error operations_per_second median_ms p95_ms p99_ms")
        for key in ("attempted", *STATUSES):
            integer(stats[key], 0, 8000)
        bounded_number(stats["operations_per_second"], "operations_per_second")
        for key in ("median_ms", "p95_ms", "p99_ms"):
            if stats[key] is not None:
                bounded_number(stats[key], key)
        require(stats == recalculated[kind], "сводка не согласуется с попытками")
    integer(run["wal_bytes"], 0, MAX_COUNT)
    checkpoint = run["checkpoint"]
    if opt["journal"] == "WAL":
        fields(checkpoint, "busy log_frames checkpointed_frames ms")
        integer(checkpoint["busy"], 0, 1)
        integer(checkpoint["log_frames"], -1, MAX_COUNT)
        integer(checkpoint["checkpointed_frames"], -1, MAX_COUNT)
        require(checkpoint["checkpointed_frames"] <= checkpoint["log_frames"], "число кадров checkpoint")
        bounded_number(checkpoint["ms"], "checkpoint.ms")
    else:
        require(checkpoint is None and run["wal_bytes"] == 0, "WAL-метрики в DELETE")
    return statements


def validate_checks(checks, opt, scenarios):
    # Workload permits up to 50 SELECT and 16 × 20 verification queries.
    array(checks, 1, 370)
    keys = []
    allowed = []
    if opt["readers"]:
        allowed += [("read", q) for q in scenarios["read"]]
    groups = {"write:" + q for q in scenarios["write"]} if opt["writers"] else set()
    actual_reads = []
    actual_groups = set()
    group_counts = {}
    for check in checks:
        fields(check, "group name baseline_rows candidate_rows baseline_stable candidate_stable baseline_error candidate_error match")
        group, label = string(check["group"]), name(check["name"])
        keys.append((group, label))
        if group == "read":
            actual_reads.append((group, label))
        else:
            require(group in groups, "неизвестная группа итоговой проверки")
            actual_groups.add(group)
            group_counts[group] = group_counts.get(group, 0) + 1
            require(group_counts[group] <= 20, "слишком много проверок сценария записи")
        for side in SIDES:
            error, rows, stable = check[side + "_error"], check[side + "_rows"], flag(check[side + "_stable"], "stable")
            require(error in (None, "busy", "timeout", "error"), "неизвестная ошибка проверки")
            if error is not None:
                require(rows is None and not stable, "проверка с ошибкой помечена успешной")
            else:
                integer(rows, 0, opt["max_rows"])
        if flag(check["match"], "match"):
            require(check["baseline_error"] is None and check["candidate_error"] is None
                    and check["baseline_stable"] and check["candidate_stable"]
                    and check["baseline_rows"] == check["candidate_rows"], "ложный флаг совпадения")
    require(len({(g, n.casefold()) for g, n in keys}) == len(keys), "повторяющаяся проверка")
    require(actual_reads == allowed and actual_groups == groups, "неполный набор итоговых проверок")
    return keys


def evidence(run, checks, side):
    return ([(c[side + "_rows"], c[side + "_stable"], c[side + "_error"]) for c in checks], totals(run))


def validate_concurrency_report(report):
    fields(report, "report_type schema_version concurrency_method_version tool_version sqlite_version database source_sha256 workload_sha256 environment settings scenarios preparation complete result_match candidates")
    require(report["report_type"] == "concurrency", "требуется отчёт concurrency")
    integer(report["schema_version"], 1, 2)
    integer(report["concurrency_method_version"], 1, 1)
    for key in ("tool_version", "sqlite_version", "database"):
        string(report[key])
    for key in ("source_sha256", "workload_sha256"):
        digest(report[key], key)
    fields(report["environment"], "python system release machine")
    for value in report["environment"].values():
        string(value)
    opt, scenarios = validate_settings(report)
    prep = report["preparation"]
    fields(prep, "copy_ms logical_copy_bytes methods")
    bounded_number(prep["copy_ms"], "copy_ms")
    integer(prep["logical_copy_bytes"], 0, MAX_COUNT)
    require(isinstance(prep["methods"], dict), "неверные методы копирования")
    for value in prep["methods"].values():
        integer(value, 0, MAX_COUNT)
    require(report["complete"] is True, "неполный отчёт")
    candidates = array(report["candidates"], 1, 16)
    require((opt["readers"] + opt["writers"]) * opt["operations"] * opt["rounds"] * 2 * len(candidates) <= MAX_OPERATIONS,
            "превышен бюджет попыток")
    seen, lengths, statement_total = set(), {}, 0
    roster, baseline_size = None, None
    for candidate in candidates:
        extra = " definition_sha256 baseline_used_bytes candidate_used_bytes" if report["schema_version"] == 2 else ""
        fields(candidate, "name warnings rounds result_match" + extra)
        label = name(candidate["name"]).casefold()
        require(label != "baseline" and label not in seen, "повторный вариант")
        seen.add(label)
        if extra:
            digest(candidate["definition_sha256"], "definition_sha256")
            integer(candidate["baseline_used_bytes"], 0, MAX_COUNT)
            integer(candidate["candidate_used_bytes"], 0, MAX_COUNT)
            if baseline_size is None:
                baseline_size = candidate["baseline_used_bytes"]
            require(baseline_size == candidate["baseline_used_bytes"], "разный размер шаблона baseline")
        for warning in array(candidate["warnings"], 0, 16):
            string(warning)
        rounds = array(candidate["rounds"], opt["rounds"], opt["rounds"])
        reference = None
        for i, row in enumerate(rounds, 1):
            fields(row, "round order baseline candidate all_operations_succeeded changes_match checks stable_across_rounds result_match")
            require(type(row["round"]) is int and row["round"] == i
                    and row["order"] == ("baseline_first" if i % 2 else "candidate_first"), "нарушен порядок раундов")
            for side in SIDES:
                statement_total += validate_run(row[side], opt, scenarios, lengths)
                require(statement_total <= MAX_STATEMENTS, "превышен бюджет зафиксированных DML")
            keys = validate_checks(row["checks"], opt, scenarios)
            if roster is None:
                roster = keys
            require(roster == keys, "разный набор итоговых проверок")
            all_ok = all(s["ok"] == s["attempted"] for side in SIDES for s in row[side]["summary"].values())
            changed = totals(row["baseline"]) == totals(row["candidate"])
            require(flag(row["all_operations_succeeded"], "all_operations_succeeded") == all_ok
                    and flag(row["changes_match"], "changes_match") == changed, "ложный флаг операций")
            left, right = (evidence(row[side], row["checks"], side) for side in SIDES)
            if reference is None:
                reference = left
            stable = flag(row["stable_across_rounds"], "stable_across_rounds")
            require(not stable or left == right == reference, "флаг стабильности противоречит доступным проверкам")
            matched = all(c["match"] for c in row["checks"])
            require(not (i == 1 and changed and matched) or stable,
                    "первый раунд с совпавшими проверками обязан быть стабилен")
            require(not stable or all(c["match"] or not (c["baseline_stable"] and c["candidate_stable"])
                                      for c in row["checks"]), "стабильность противоречит несовпадению")
            correct = all_ok and changed and stable and matched
            require(flag(row["result_match"], "result_match") == correct, "ложный итог раунда")
        require(flag(candidate["result_match"], "result_match") == all(r["result_match"] for r in rounds), "ложный итог варианта")
    require(opt["writers"] * opt["operations"] * opt["rounds"] * 2 * len(candidates)
            * max(lengths.values(), default=0) <= MAX_STATEMENTS, "превышен бюджет DML по известной длине сценария")
    require(flag(report["result_match"], "result_match") == all(c["result_match"] for c in candidates), "ложный итог отчёта")
    return report


def load_concurrency_report(path):
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_REPORT_BYTES + 1)
    require(len(raw) <= MAX_REPORT_BYTES, "файл больше 128 MiB")
    return validate_concurrency_report(json.loads(raw.decode("utf-8"), object_pairs_hook=unique_pairs, parse_constant=invalid_constant))
