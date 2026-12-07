"""Safe text and HTML views of offline concurrent comparisons and rankings."""
import json
from pathlib import Path

from .cli_support import Parser, failure, reserve_outputs, safe_text, write_new
from .concurrency_analysis import compare_concurrency, rank_concurrency, THROUGHPUT
from .concurrency_validation import load_concurrency_report
from .config import RehearsalError
from .html_report import attrs, document, e

LABELS = {"read": "Чтение", "write": "Запись", "operations_per_second": "Оп/с",
          "median_ms": "Медиана, мс", "p95_ms": "p95, мс", "p99_ms": "p99, мс"}
STATUS = {"passed": "Пройдено", "failed": "Не пройдено", "incomparable": "Несопоставимо",
          "frontier": "Парето", "excluded": "Исключён", "dominated": "Доминируется"}


def fmt(value):
    return "—" if value is None else f"{value:.3g}"


def group_name(group):
    return LABELS[group["kind"]] + (" / " + group["scenario"] if group["scenario"] is not None else " / все")


def comparison_text(result):
    lines = ["Сравнение конкурентных запусков: " + STATUS[result["gate_status"]],
             f"Регрессии по заданным порогам: {result['regression_count']}"]
    lines.extend(safe_text(s) for s in result["reasons"] + result["warnings"])
    for c in result["candidates"]:
        lines.append(safe_text(c["name"]) + (" — проверки пройдены" if c["checks_match"] else " — проверки НЕ пройдены"))
        for g in c["groups"]:
            lines.append("  " + safe_text(group_name(g)) + ": " + "; ".join(
                f"{LABELS[key]} {fmt(v['before'])} → {fmt(v['after'])} ({fmt(v['change_pct'])} %; "
                f"отн. {fmt(v['relative_change_pct'])} %)" for key, v in g["metrics"].items()))
            if g["regressions"]:
                lines.append("    Регрессии: " + ", ".join(g["regressions"]))
            lines.append("    Успех " + " → ".join(f"{g[k]['ok']}/{g[k]['attempted']}" for k in ("before_counts", "after_counts")))
    return "\n".join(lines)


def rank_text(result):
    lines = ["Ранжирование конкурентных вариантов",
             "Парето: " + safe_text(", ".join(result["frontier"]) or "нет"),
             "Baseline на фронте: " + ("да" if result["baseline"]["frontier"] else "нет"),
             "Устойчивые рекомендации без прироста размера: " + safe_text(", ".join(result["recommended_candidates"]) or "нет")]
    lines.extend(safe_text(s) for s in result["warnings"])
    for v in result["variants"]:
        lines.append(f"{safe_text(v['name'])}: {STATUS[v['status']]} · размер Δ {fmt(v['extra_used_bytes'])} байт")
        lines.extend("  " + safe_text(s) for s in v["reasons"] + v["warnings"])
        for g in v["groups"]:
            r = g["paired_ratios"]
            lines.append(f"  {safe_text(group_name(g))}: оп/с ×{fmt(r[THROUGHPUT]['median'] if r[THROUGHPUT] else None)}, "
                         f"p95 ×{fmt(r['p95_ms']['median'] if r['p95_ms'] else None)}; "
                         f"успех {g['candidate']['ok']}/{g['candidate']['attempted']}")
        if v["wal"]:
            for side, data in v["wal"].items():
                lines.append(f"  WAL {side}: максимум {fmt(data['wal_bytes']['max'])} байт, "
                             f"checkpoint медиана {fmt(data['checkpoint_ms']['median'])} мс")
    return "\n".join(lines)


def table(headers, rows, title, description=""):
    return (f"<section><h2>{e(title)}</h2><p>{e(description)}</p><div class=\"scroll\"><table><thead><tr>"
            + "".join(f"<th>{e(h)}</th>" for h in headers)
            + "</tr></thead><tbody data-report-list>" + "".join(rows) + "</tbody></table></div></section>")


def tr(values, label, status="", numeric=None):
    return f"<tr {attrs(label, status=status, number=numeric)}>" + "".join(f"<td>{e(v)}</td>" for v in values) + "</tr>"


def comparison_html(result):
    rows = []
    wal_rows = []
    meta_rows = []
    for c in result["candidates"]:
        status = "failed" if not c["checks_match"] else result["gate_status"]
        meta_rows.append(tr([c["name"], "да" if c["checks_match"] else "нет", fmt(c["extra_used_before_bytes"]),
                             fmt(c["extra_used_after_bytes"])], c["name"], status))
        for g in c["groups"]:
            label = c["name"] + " / " + group_name(g)
            for key, v in g["metrics"].items():
                regressed = key in g["regressions"] or ("relative_" + key) in g["regressions"]
                rows.append(tr([c["name"], group_name(g), LABELS[key], fmt(v["before"]), fmt(v["after"]),
                                fmt(v["change_pct"]), fmt(v["relative_change_pct"]),
                                f"{g['before_counts']['ok']}/{g['before_counts']['attempted']} → "
                                f"{g['after_counts']['ok']}/{g['after_counts']['attempted']}",
                                "Регрессия" if regressed else ("Проверки не пройдены" if not c["checks_match"] else "—")],
                               label, "failed" if regressed else status, v["change_pct"]))
        for phase in ("before", "after"):
            if c["wal_" + phase]:
                for side, data in c["wal_" + phase].items():
                    wal_rows.append(wal_row(c["name"], phase + " / " + side, data))
    warnings = "".join(f"<p>{e(s)}</p>" for s in result["reasons"] + result["warnings"])
    if result["added"] or result["removed"]:
        warnings += f"<p>Добавлены: {e(', '.join(result['added']))}; удалены: {e(', '.join(result['removed']))}</p>"
    return document("Сравнение конкуренции",
                    f"<h1>Сравнение конкурентных запусков</h1><p>{e(STATUS[result['gate_status']])} · "
                    f"регрессий: {result['regression_count']}</p>{warnings}"
                    + table(["Вариант", "Проверки", "Размер Δ до", "Размер Δ после"], meta_rows, "Варианты")
                    + table(["Вариант", "Сценарий", "Метрика", "До", "После", "Δ, %", "Отн. Δ, %", "Успех", "Gate"],
                            rows, "Метрики", "Изменение кандидатских метрик и медианы парных отношений.")
                    + (wal_table(wal_rows) if wal_rows else ""))


def wal_row(candidate, side, data):
    return tr([candidate, side, fmt(data["wal_bytes"]["median"]), fmt(data["wal_bytes"]["max"]),
               fmt(data["checkpoint_ms"]["median"]), fmt(data["log_frames"]["median"]),
               fmt(data["checkpointed_frames"]["median"]), data["busy_rounds"]], candidate, numeric=data["wal_bytes"]["max"])


def wal_table(rows):
    return table(["Вариант", "Сторона", "WAL, медиана", "WAL, максимум", "Checkpoint, мс",
                  "Кадры", "Перенесено", "BUSY-раунды"], rows, "WAL", "Размеры после измерения, не пиковый объём записи.")


def rank_html(result):
    candidates, groups, wal = [], [], []
    for v in result["variants"]:
        candidates.append(tr([v["name"], STATUS[v["status"]], fmt(v["extra_used_bytes"]),
                              ", ".join(v["dominated_by"]), "; ".join(v["reasons"] + v["warnings"])], v["name"],
                             v["status"], v["extra_used_bytes"]))
        for g in v["groups"]:
            for key, stats in g["paired_ratios"].items():
                groups.append(tr([v["name"], group_name(g), LABELS[key], fmt(g["baseline"][key]), fmt(g["candidate"][key]),
                                  fmt(stats["median"] if stats else None),
                                  fmt(stats["min"] if stats else None), fmt(stats["max"] if stats else None),
                                  f"{g['candidate']['ok']}/{g['candidate']['attempted']}",
                                  g["candidate"]["busy"], g["candidate"]["timeout"], g["candidate"]["error"]],
                                 v["name"] + " / " + group_name(g), v["status"], stats["median"] if stats else None))
        if v["wal"]:
            wal.extend(wal_row(v["name"], side, data) for side, data in v["wal"].items())
    warnings = "".join(f"<p>{e(s)}</p>" for s in result["warnings"])
    return document("Ранжирование конкуренции",
                    f"<h1>Ранжирование конкурентных вариантов</h1><p>Парето: {e(', '.join(result['frontier']) or 'нет')} · "
                    f"baseline на фронте: {'да' if result['baseline']['frontier'] else 'нет'}</p>"
                    f"<p>Рекомендации без роста размера: {e(', '.join(result['recommended_candidates']) or 'нет')}</p>{warnings}"
                    + table(["Вариант", "Статус", "Размер Δ, байт", "Доминируется", "Причины и предупреждения"], candidates, "Варианты")
                    + table(["Вариант", "Сценарий", "Метрика", "База", "Кандидат", "Медиана ×", "Мин ×", "Макс ×",
                             "Успех", "BUSY", "Таймаут", "Ошибка"], groups, "Парные отношения", "Диапазон по раундам, не доверительный интервал.")
                    + (wal_table(wal) if wal else ""))


def analysis_main(command, argv):
    compare = command == "concurrency-compare"
    parser = Parser(prog=f"indexrehearsal {command}", description="Анализ сохранённых конкурентных отчётов без доступа к БД.")
    if compare:
        parser.add_argument("before", type=Path)
        parser.add_argument("after", type=Path)
        parser.add_argument("--throughput-loss-pct", type=float, default=10.0)
        parser.add_argument("--p95-growth-pct", type=float, default=20.0)
        parser.add_argument("--p99-growth-pct", type=float, default=20.0)
        parser.add_argument("--min-growth-ms", type=float, default=0.1)
        parser.add_argument("--relative-threshold-pct", type=float)
    else:
        parser.add_argument("report", type=Path)
        parser.add_argument("--max-extra-bytes", type=int)
        parser.add_argument("--max-throughput-loss-pct", type=float)
        parser.add_argument("--max-p95-growth-pct", type=float)
        parser.add_argument("--noise-pct", type=float, default=5.0)
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--html", type=Path)
    args = parser.parse_args(argv)
    try:
        if compare:
            reserve_outputs([args.html], inputs=[args.before, args.after])
            result = compare_concurrency(load_concurrency_report(args.before), load_concurrency_report(args.after),
                                         throughput_loss_pct=args.throughput_loss_pct, p95_growth_pct=args.p95_growth_pct,
                                         p99_growth_pct=args.p99_growth_pct, min_growth_ms=args.min_growth_ms,
                                         relative_threshold_pct=args.relative_threshold_pct)
            renderer, html = comparison_text, comparison_html
            code = {"passed": 0, "failed": 1, "incomparable": 2}[result["gate_status"]]
        else:
            reserve_outputs([args.html], inputs=[args.report])
            result = rank_concurrency(load_concurrency_report(args.report), max_extra_bytes=args.max_extra_bytes,
                                      max_throughput_loss_pct=args.max_throughput_loss_pct,
                                      max_p95_growth_pct=args.max_p95_growth_pct, noise_pct=args.noise_pct)
            renderer, html = rank_text, rank_html
            code = 0 if result["frontier"] else 1
        if args.html:
            write_new(args.html, html(result))
        print(json.dumps(result, ensure_ascii=True, indent=2, allow_nan=False) if args.format == "json" else renderer(result))
        return code
    except (RehearsalError, OSError, ValueError, OverflowError, RecursionError) as error:
        return failure(error)
