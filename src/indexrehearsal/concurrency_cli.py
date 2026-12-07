"""CLI and renderers for concurrent rehearsal reports."""
import json
import sqlite3
from pathlib import Path

from .cli_support import Parser, failure, reserve_outputs, safe_text, write_new
from .concurrency import settings
from .config import RehearsalError, integer, load_config
from .html_report import attrs, document, e
from .worker import supervised


def exit_code(report):
    if any(side["summary"][kind]["error"]
           for c in report["candidates"] for r in c["rounds"]
           for side in (r["baseline"], r["candidate"]) for kind in ("read", "write")):
        return 2
    if any(check["baseline_error"] or check["candidate_error"]
           for c in report["candidates"] for r in c["rounds"] for check in r["checks"]):
        return 2
    return 0 if report["result_match"] else 1


def fmt(number):
    return "—" if number is None else f"{number:.3f}"


def summary_rows(report):
    for candidate in report["candidates"]:
        for r in candidate["rounds"]:
            for side, title in (("baseline", "База"), ("candidate", "Кандидат")):
                data = r[side]
                for kind, label in (("read", "Чтение"), ("write", "Запись")):
                    s = data["summary"][kind]
                    if s["attempted"]:
                        yield candidate, r, title, label, s, data


def render_text(report):
    opt = report["settings"]
    lines = [f"Конкурентная репетиция · {safe_text(report['database'])}",
             f"{opt['journal']}/{opt['synchronous']} · читатели {opt['readers']} · писатели {opt['writers']} · "
             f"{opt['operations']} операций/поток · {opt['rounds']} раундов",
             "Корректность: " + ("совпадает" if report["result_match"] else "НЕ ПОДТВЕРЖДЕНА"),
             "Успешные операции/с; медиана и p95 успешных операций (мс):"]
    for c in report["candidates"]:
        lines.extend(f"Предупреждение ({safe_text(c['name'])}): {safe_text(w)}" for w in c["warnings"])
    for c, r, title, label, s, data in summary_rows(report):
        lines.append(f"{safe_text(c['name'])} / {r['round']} / {title} / {label}: "
                     f"{s['operations_per_second']:.2f} оп/с, {fmt(s['median_ms'])} / {fmt(s['p95_ms'])} мс; "
                     f"успех {s['ok']}/{s['attempted']}, BUSY/LOCKED {s['busy']}, таймаут {s['timeout']}, "
                     f"ошибка {s['error']}; WAL {data['wal_bytes']} байт")
    lines.append("Сопоставляйте пропускную способность только при совпадении итогов и всех успешных операциях. "
                 "Подробности отдельных попыток, p99 и проверок — в JSON.")
    return "\n".join(lines)


def render_html(report):
    opt = report["settings"]
    rows = []
    for c, r, title, label, s, data in summary_rows(report):
        name = f"{c['name']} / {r['round']} / {title} / {label}"
        status = "Совпадает" if r["result_match"] else "Не подтверждено"
        rows.append(f'<tr {attrs(name, status=status, number=s["operations_per_second"])}><td>{e(c["name"])}</td>'
                    f'<td>{r["round"]}</td><td>{title}</td><td>{label}</td>'
                    f'<td>{s["operations_per_second"]:.2f}</td><td>{fmt(s["median_ms"])}</td>'
                    f'<td>{fmt(s["p95_ms"])}</td><td>{fmt(s["p99_ms"])}</td>'
                    f'<td>{s["ok"]}/{s["attempted"]}</td><td>{s["busy"]}</td><td>{s["timeout"]}</td>'
                    f'<td>{s["error"]}</td><td>{data["wal_bytes"]}</td><td>{status}</td></tr>')
    checks = []
    for c in report["candidates"]:
        for r in c["rounds"]:
            for check in r["checks"]:
                name = f'{check["group"]} / {check["name"]}'
                status = "Совпадает" if check["match"] else "Не подтверждено"
                checks.append(f'<tr {attrs(name, status=status)}><td>{e(c["name"])}</td><td>{r["round"]}</td>'
                              f'<td>{e(name)}</td><td>{e(check["baseline_rows"])}</td><td>{e(check["candidate_rows"])}</td>'
                              f'<td>{status}</td><td>{e(check["baseline_error"] or "—")} / {e(check["candidate_error"] or "—")}</td></tr>')
    warnings = "".join(f"<p>{e(c['name'])}: {e(w)}</p>" for c in report["candidates"] for w in c["warnings"])
    match = "Совпадает" if report["result_match"] else "Не подтверждено"
    return document("Конкурентная нагрузка", f"""<div class="hero"><div><div class="eyebrow">Методика конкуренции 1</div>
<h1>{e(report['database'])}</h1><p>{e(opt['journal'])}/{e(opt['synchronous'])} · {opt['readers']} читателей · {opt['writers']} писателей · {opt['operations']} операций/поток · {opt['rounds']} раундов</p></div><div class="tag {'ok' if report['result_match'] else 'bad'}">{match}</div></div>
{warnings}<section><h2>Пропускная способность и задержки</h2><p>Медиана, p95 и p99 успешных операций в миллисекундах; скорость учитывает всё время раунда, включая ошибки. WAL — размер файла перед контрольной точкой.</p>
<div class="scroll"><table><thead><tr><th>Вариант</th><th>Раунд</th><th>Сторона</th><th>Тип</th><th>Оп/с</th><th>Медиана</th><th>p95</th><th>p99</th><th>Успех</th><th>BUSY</th><th>Таймаут</th><th>Ошибка</th><th>WAL, байт</th><th>Итог</th></tr></thead><tbody data-report-list>{''.join(rows)}</tbody></table></div></section>
<section><h2>Проверки итогового состояния</h2><p>Проверки выполняются после завершения всех потоков. Совпадение отдельного запроса не доказывает совпадение всех состояний.</p>
<div class="scroll"><table><thead><tr><th>Вариант</th><th>Раунд</th><th>Проверка</th><th>База, строк</th><th>Кандидат, строк</th><th>Совпадение</th><th>Ошибка базы / кандидата</th></tr></thead><tbody data-report-list>{''.join(checks)}</tbody></table></div></section>
<footer>Для анализа используйте concurrency-compare и concurrency-rank, не последовательные compare/rank. Результаты моделируют заданное число операций и настройки SQLite; темп запросов, планирование потоков и файловая система влияют на измерения.</footer>""")


def concurrency_main(argv):
    parser = Parser(prog="indexrehearsal concurrency", description="Проверка конкурентной нагрузки на приватных копиях SQLite.")
    parser.add_argument("database", type=Path)
    parser.add_argument("config", type=Path)
    parser.add_argument("--readers", type=int, default=2, help="читатели на раунд (0–8)")
    parser.add_argument("--writers", type=int, default=1, help="писатели на раунд (0–8)")
    parser.add_argument("--operations", type=int, default=20, help="операции на поток (1–1000)")
    parser.add_argument("--rounds", type=int, default=3, help="парные раунды (1–10)")
    parser.add_argument("--journal", choices=("DELETE", "WAL"), default="WAL")
    parser.add_argument("--synchronous", choices=("NORMAL", "FULL"), default="NORMAL")
    parser.add_argument("--busy-timeout-ms", type=int, help="ожидание SQLite BUSY; не больше timeout_ms нагрузки")
    parser.add_argument("--wal-autocheckpoint", type=int, help="порог страниц WAL (0 — отключить автоматический checkpoint)")
    parser.add_argument("--overall-timeout-ms", type=int, default=300000, help="жёсткий общий дедлайн, мс")
    parser.add_argument("--max-temp-mib", type=int)
    parser.add_argument("--min-free-mib", type=int, default=0)
    parser.add_argument("--max-memory-mib", type=int)
    parser.add_argument("--temp-dir", type=Path)
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--html", type=Path)
    args = parser.parse_args(argv)
    try:
        reserve_outputs([args.html], inputs=[args.config], database=args.database)
        for value in (args.overall_timeout_ms, args.max_temp_mib, args.max_memory_mib):
            if value is not None:
                integer(value, 1, 2_147_483_647)
        integer(args.min_free_mib, 0, 2_147_483_647)
        cfg = load_config(args.config)
        opt = settings(cfg, readers=args.readers, writers=args.writers, operations=args.operations,
                       rounds=args.rounds, journal=args.journal, synchronous=args.synchronous,
                       busy_timeout_ms=args.busy_timeout_ms, wal_autocheckpoint=args.wal_autocheckpoint)
        report = supervised(args.database, cfg, concurrency=opt, temp_dir=args.temp_dir,
                            max_temp_mib=args.max_temp_mib, min_free_mib=args.min_free_mib,
                            max_memory_mib=args.max_memory_mib, overall_timeout_ms=args.overall_timeout_ms)
        if args.html:
            write_new(args.html, render_html(report))
        print(json.dumps(report, ensure_ascii=True, indent=2, allow_nan=False)
              if args.format == "json" else render_text(report))
        return exit_code(report)
    except (RehearsalError, OSError, ValueError, sqlite3.Error, sqlite3.Warning, OverflowError, RecursionError) as error:
        return failure(error)
