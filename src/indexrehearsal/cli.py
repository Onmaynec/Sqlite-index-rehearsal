import json
import sqlite3
import sys
from pathlib import Path

from . import __version__
from .config import RehearsalError, integer, load_config
from .cli_support import (ERROR_FORMAT, PROGRESS, REDACT, Parser, diagnostic, failure,
                          progress, reserve_outputs, write_json, write_new)
from .audit import audit, rehearsal_config
from .audit_render import audit_html, audit_text
from .compare import compare_reports, exit_code, load_report
from .compare_render import compare_html, compare_text
from .render import render_html, text
from .rank import rank_report
from .rank_render import rank_html, rank_text
from .suggest import suggest, suggestion_config
from .suggest_render import suggest_html, suggest_text


def compare_main(argv):
    parser = Parser(prog="indexrehearsal compare", description="Сравнить два сохранённых JSON-отчёта.")
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    parser.add_argument("--threshold-pct", type=float, default=10.0, help="порог роста медианы, проценты")
    parser.add_argument("--threshold-ms", type=float, default=0.1, help="абсолютный порог роста, миллисекунды")
    parser.add_argument("--relative-threshold-pct", type=float, help="порог роста нормализованного отношения")
    parser.add_argument("--p95-threshold-pct", type=float, help="порог роста p95")
    parser.add_argument("--p99-threshold-pct", type=float, help="порог роста p99")
    parser.add_argument("--allow-incomparable", action="store_true", help="разрешить проверку при различиях метаданных")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--html", type=Path)
    args = parser.parse_args(argv)
    try:
        reserve_outputs([args.html], inputs=[args.before, args.after])
        result = compare_reports(load_report(args.before), load_report(args.after),
                                 args.threshold_pct, args.threshold_ms, args.allow_incomparable,
                                 relative_threshold_pct=args.relative_threshold_pct, p95_threshold_pct=args.p95_threshold_pct,
                                 p99_threshold_pct=args.p99_threshold_pct)
        if args.html:
            write_new(args.html, compare_html(result))
        print(json.dumps(result, ensure_ascii=True, indent=2, allow_nan=False) if args.format == "json" else compare_text(result))
        return exit_code(result)
    except (RehearsalError, OSError, ValueError, OverflowError, RecursionError) as error:
        return failure(error)


def audit_main(argv):
    parser = Parser(prog="indexrehearsal audit",
                                     description="Аудит существующих индексов на копии базы SQLite.")
    parser.add_argument("database", type=Path)
    parser.add_argument("--workload", type=Path, help="JSON-нагрузка для планов чтения и экспорта")
    parser.add_argument("--sizes", action="store_true", help="размеры индексов через dbstat")
    parser.add_argument("--timeout-ms", type=int, help="ограничение времени операции, миллисекунды")
    parser.add_argument("--rehearsal-config", type=Path, help="создать конфигурацию независимых удалений")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--html", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.rehearsal_config and not args.workload:
            raise RehearsalError("--rehearsal-config требует --workload")
        reserve_outputs([args.html, args.rehearsal_config], inputs=[args.workload], database=args.database)
        workload = load_config(args.workload, require_candidates=False) if args.workload else None
        timeout = args.timeout_ms if args.timeout_ms is not None else (workload["timeout_ms"] if workload else 5000)
        integer(timeout, 1, 300000)
        report = audit(args.database, workload, sizes=args.sizes, timeout_ms=timeout)
        if args.rehearsal_config:
            print("Предупреждение: экспорт содержит SQL и метаданные схемы; проверьте перед передачей.", file=sys.stderr)
            config = rehearsal_config(report, workload)
            write_json(args.rehearsal_config, config)
        if args.html:
            write_new(args.html, audit_html(report))
        print(json.dumps(report, ensure_ascii=True, indent=2, allow_nan=False) if args.format == "json" else audit_text(report))
        return 0
    except (RehearsalError, OSError, ValueError, sqlite3.Error, sqlite3.Warning, OverflowError, RecursionError) as error:
        return failure(error)


def suggest_main(argv):
    parser = Parser(prog="indexrehearsal suggest",
                                     description="Подобрать варианты индексов по планам запросов SQLite.")
    parser.add_argument("database", type=Path)
    parser.add_argument("workload", type=Path)
    parser.add_argument("--limit", type=int, default=8, help="число предложений (1–16)")
    parser.add_argument("--probe-limit", type=int, default=32, help="число пробных индексов (1–64)")
    parser.add_argument("--max-key-columns", type=int, choices=(1, 2, 3, 4), default=2)
    parser.add_argument("--generation-limit", type=int, default=2048, help="бюджет генерации ключей (1–4096)")
    parser.add_argument("--sample-rows", type=int, default=256, help="строк на таблицу для оценки разнообразия (0–4096)")
    parser.add_argument("--partial-indexes", action="store_true", help="пробовать частичные индексы с явными литералами; отчёт может содержать значения")
    parser.add_argument("--rehearsal-config", type=Path, help="экспорт вариантов для репетиции")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--html", type=Path)
    args = parser.parse_args(argv)
    try:
        reserve_outputs([args.html, args.rehearsal_config], inputs=[args.workload], database=args.database)
        workload = load_config(args.workload, require_candidates=False)
        if args.partial_indexes:
            print("Предупреждение: частичные индексы могут содержать литералы из SQL.", file=sys.stderr)
        report = suggest(args.database, workload, limit=args.limit, probe_limit=args.probe_limit,
                         max_key_columns=args.max_key_columns, generation_limit=args.generation_limit,
                         sample_rows=args.sample_rows, partial_indexes=args.partial_indexes)
        if args.rehearsal_config:
            print("Предупреждение: экспорт содержит SQL и метаданные схемы; проверьте перед передачей.", file=sys.stderr)
            config = suggestion_config(report, workload)
            write_json(args.rehearsal_config, config)
        if args.html:
            write_new(args.html, suggest_html(report))
        print(json.dumps(report, ensure_ascii=True, indent=2, allow_nan=False) if args.format == "json" else suggest_text(report))
        return 2 if report["failed_probes"] else 0
    except (RehearsalError, OSError, ValueError, sqlite3.Error, sqlite3.Warning, OverflowError, RecursionError) as error:
        return failure(error)



def profile_main(argv):
    from .profile import import_profile

    parser = Parser(prog="indexrehearsal import-profile",
                                     description="Импорт отредактированного профиля SELECT без выполнения запросов.")
    parser.add_argument("database", type=Path)
    parser.add_argument("profile", type=Path)
    parser.add_argument("--workload", type=Path, required=True, help="новый JSON-файл нагрузки")
    parser.add_argument("--input-format", choices=("json", "jsonl"), default="json")
    parser.add_argument("--limit", type=int, default=50, help="максимум уникальных запросов (1–50)")
    parser.add_argument("--timeout-ms", type=int, default=5000)
    args = parser.parse_args(argv)
    try:
        reserve_outputs([args.workload], inputs=[args.profile], database=args.database)
        config, summary = import_profile(args.database, args.profile, input_format=args.input_format,
                                         limit=args.limit, timeout_ms=args.timeout_ms)
        write_json(args.workload, config)
        print("Предупреждение: файл нагрузки содержит исходные SQL и параметры. Проверьте его перед передачей.", file=sys.stderr)
        print(json.dumps(summary, ensure_ascii=True, indent=2, allow_nan=False))
        return 0
    except (RehearsalError, OSError, ValueError, sqlite3.Error, sqlite3.Warning, OverflowError, RecursionError) as error:
        return failure(error)

def rank_main(argv):
    parser = Parser(prog="indexrehearsal rank",
                                     description="Выбор вариантов по сохранённым измерениям.")
    parser.add_argument("report", type=Path)
    parser.add_argument("--noise-pct", type=float, default=5.0, help="зона шума для сравнения с baseline")
    parser.add_argument("--max-extra-bytes", type=int, help="предел прироста занятого места, байты")
    parser.add_argument("--max-read-slowdown-pct", type=float, help="предел худшего замедления медианы чтения, проценты")
    parser.add_argument("--max-write-slowdown-pct", type=float, help="предел худшего замедления медианы записи, проценты")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--html", type=Path)
    args = parser.parse_args(argv)
    try:
        reserve_outputs([args.html], inputs=[args.report])
        result = rank_report(load_report(args.report), max_extra_bytes=args.max_extra_bytes,
                             max_read_slowdown_pct=args.max_read_slowdown_pct,
                             max_write_slowdown_pct=args.max_write_slowdown_pct, noise_pct=args.noise_pct)
        if args.html:
            write_new(args.html, rank_html(result))
        print(json.dumps(result, ensure_ascii=True, indent=2, allow_nan=False) if args.format == "json" else rank_text(result))
        return 0 if result["frontier"] else 1
    except (RehearsalError, OSError, ValueError, OverflowError, RecursionError) as error:
        return failure(error)


def combine_main(argv):
    from .combine import combine, combine_text

    parser = Parser(prog="indexrehearsal combine",
                                     description="Подготовить независимые сочетания ранее предложенных индексов.")
    parser.add_argument("config", type=Path)
    parser.add_argument("--candidate", action="append", required=True, help="имя варианта; повторить для каждого")
    parser.add_argument("--max-indexes", type=int, default=8, help="предел числа изменяемых имён индексов (1–16)")
    parser.add_argument("--max-members", type=int, default=3, help="предел числа объединяемых вариантов (2–4)")
    parser.add_argument("--limit", type=int, default=16, help="предел числа подготовленных наборов (1–16)")
    parser.add_argument("--rehearsal-config", type=Path, required=True, help="новый JSON для обычной репетиции")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    try:
        reserve_outputs([args.rehearsal_config], inputs=[args.config])
        cfg = load_config(args.config)
        combined, report = combine(cfg, args.candidate, max_indexes=args.max_indexes,
                                   max_members=args.max_members, limit=args.limit)
        if combined["candidates"]:
            print("Предупреждение: экспорт содержит SQL и метаданные схемы; проверьте перед передачей.", file=sys.stderr)
            write_json(args.rehearsal_config, combined)
        print(json.dumps(report, ensure_ascii=True, indent=2, allow_nan=False) if args.format == "json" else combine_text(report))
        return 0 if combined["candidates"] else 1
    except (RehearsalError, OSError, ValueError, OverflowError, RecursionError) as error:
        return failure(error)


def _dispatch(argv):
    if argv and argv[0] in ("concurrency-compare", "concurrency-rank"):
        from .concurrency_analysis_cli import analysis_main
        return analysis_main(argv[0], argv[1:])
    if argv and argv[0] == "concurrency":
        from .concurrency_cli import concurrency_main
        return concurrency_main(argv[1:])
    if argv and argv[0] in ("doctor", "validate", "init"):
        from .diagnostics import diagnostic_main
        return diagnostic_main(argv[0], argv[1:])
    if argv and argv[0] == "__worker":
        from .worker import worker_main
        return worker_main()
    if argv and argv[0] == "import-profile":
        return profile_main(argv[1:])
    if argv and argv[0] == "combine":
        return combine_main(argv[1:])
    if argv and argv[0] == "rank":
        return rank_main(argv[1:])
    if argv and argv[0] == "suggest":
        return suggest_main(argv[1:])
    if argv and argv[0] == "audit":
        return audit_main(argv[1:])
    if argv and argv[0] == "compare":
        return compare_main(argv[1:])
    parser = Parser(prog="indexrehearsal", description="Проверка индексов на временной копии базы SQLite.", epilog="Конкурентная нагрузка: indexrehearsal concurrency --help · Анализ конкуренции: concurrency-compare · concurrency-rank · Диагностика: doctor · validate · init · Наборы: indexrehearsal combine --help · Импорт: indexrehearsal import-profile --help · Подбор: indexrehearsal suggest --help · Аудит: indexrehearsal audit --help · Сравнение: indexrehearsal compare --help · Выбор: indexrehearsal rank --help")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("database", type=Path)
    parser.add_argument("config", type=Path)
    parser.add_argument("--result-key-file", type=Path, help="файл с 32 случайными байтами для защищённых отпечатков результатов")
    parser.add_argument("--overall-timeout-ms", type=int, help="общий жёсткий таймаут процесса")
    parser.add_argument("--max-temp-mib", type=int, help="лимит логического размера временных файлов")
    parser.add_argument("--min-free-mib", type=int, default=0, help="резерв свободного места")
    parser.add_argument("--max-memory-mib", type=int, help="лимит адресного пространства (Unix)")
    parser.add_argument("--temp-dir", type=Path, help="каталог для приватных временных копий")
    parser.add_argument("--continue-on-error", action="store_true", help="сохранять успешные варианты при ошибках")
    parser.add_argument("--checkpoint", type=Path, help="новый JSON-файл контрольной точки")
    parser.add_argument("--redact-metadata", action="store_true", help="скрыть имена, SQL-планы и идентификаторы входных данных")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--html", type=Path)
    args = parser.parse_args(argv)
    try:
        reserve_outputs([args.html, args.checkpoint], inputs=[args.config, args.result_key_file], database=args.database)
        for value in (args.overall_timeout_ms, args.max_temp_mib, args.max_memory_mib):
            if value is not None:
                integer(value, 1, 2_147_483_647)
        integer(args.min_free_mib, 0, 2_147_483_647)
        cfg = load_config(args.config)
        result_key = None
        if args.result_key_file:
            with args.result_key_file.open("rb") as stream:
                result_key = stream.read(33)
        from .worker import supervised
        report = supervised(args.database, cfg, result_key=result_key, temp_dir=args.temp_dir,
                            max_temp_mib=args.max_temp_mib, min_free_mib=args.min_free_mib,
                            max_memory_mib=args.max_memory_mib, overall_timeout_ms=args.overall_timeout_ms,
                            continue_on_error=args.continue_on_error, checkpoint=args.checkpoint,
                            redact_metadata=args.redact_metadata, progress=progress if PROGRESS.get() else None)
        if args.html:
            write_new(args.html, render_html(report))
        print(json.dumps(report, ensure_ascii=True, indent=2) if args.format == "json" else text(report))
        return 2 if not report["complete"] else 0 if report["result_match"] else 1
    except (RehearsalError, OSError, ValueError, sqlite3.Error, sqlite3.Warning, OverflowError, RecursionError) as error:
        return failure(error)


def main(argv=None):
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] == "__worker":
        return _dispatch(raw)
    # Global opt-in flags can precede a subcommand or appear after its arguments.
    # Respect the end-of-options marker, including literal filenames.
    remain = []
    error_format, show_progress = "text", False
    invalid = False
    i = 0
    while i < len(raw):
        arg = raw[i]
        if arg == "--":
            remain.extend(raw[i:])
            break
        if arg == "--progress":
            show_progress = True
        elif arg == "--error-format":
            i += 1
            if i < len(raw) and raw[i] in ("text", "json"):
                error_format = raw[i]
            else:
                invalid = True
        elif arg.startswith("--error-format="):
            value = arg.split("=", 1)[1]
            if value in ("text", "json"):
                error_format = value
            else:
                invalid = True
        else:
            remain.append(arg)
        i += 1
    tokens = (ERROR_FORMAT.set(error_format), PROGRESS.set(show_progress),
              REDACT.set("--redact-metadata" in remain[:remain.index("--")] if "--" in remain else "--redact-metadata" in remain))
    try:
        if invalid:
            diagnostic("usage", "--error-format: text или json")
            raise SystemExit(2)
        progress("Начало операции")
        result = _dispatch(remain)
        progress(f"Операция завершена · код {result}")
        return result
    finally:
        ERROR_FORMAT.reset(tokens[0])
        PROGRESS.reset(tokens[1])
        REDACT.reset(tokens[2])
