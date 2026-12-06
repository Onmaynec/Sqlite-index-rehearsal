import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import __version__
from .config import RehearsalError, integer, load_config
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
    parser = argparse.ArgumentParser(prog="indexrehearsal compare", description="Сравнить два сохранённых JSON-отчёта.")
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
        if args.html and (args.html.exists() or args.html.is_symlink()):
            raise RehearsalError("HTML-отчёт уже существует; выберите другой путь")
        result = compare_reports(load_report(args.before), load_report(args.after),
                                 args.threshold_pct, args.threshold_ms, args.allow_incomparable,
                                 relative_threshold_pct=args.relative_threshold_pct, p95_threshold_pct=args.p95_threshold_pct,
                                 p99_threshold_pct=args.p99_threshold_pct)
        if args.html:
            with args.html.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(compare_html(result))
        print(json.dumps(result, ensure_ascii=True, indent=2, allow_nan=False) if args.format == "json" else compare_text(result))
        return exit_code(result)
    except (RehearsalError, OSError, ValueError, OverflowError) as error:
        print(f"indexrehearsal: {error}", file=sys.stderr)
        return 2


def audit_main(argv):
    parser = argparse.ArgumentParser(prog="indexrehearsal audit",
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
        source = args.database.resolve()
        reserved = {Path(str(source) + suffix) for suffix in ("", "-wal", "-shm", "-journal")}
        if args.workload:
            reserved.add(args.workload.resolve())
        for path in (args.html, args.rehearsal_config):
            if path is None:
                continue
            if path.resolve() in reserved or path.exists() or path.is_symlink():
                raise RehearsalError(f"Выберите новый свободный путь для отчёта или конфигурации: {path}")
            reserved.add(path.resolve())
        workload = load_config(args.workload, require_candidates=False) if args.workload else None
        timeout = args.timeout_ms if args.timeout_ms is not None else (workload["timeout_ms"] if workload else 5000)
        integer(timeout, 1, 300000)
        report = audit(args.database, workload, sizes=args.sizes, timeout_ms=timeout)
        if args.rehearsal_config:
            print("Warning: exported configuration contains SQL and schema metadata; review before sharing.", file=sys.stderr)
            config = rehearsal_config(report, workload)
            with args.rehearsal_config.open("x", encoding="utf-8", newline="\n") as stream:
                json.dump(config, stream, ensure_ascii=True, indent=2, allow_nan=False)
                stream.write("\n")
        if args.html:
            with args.html.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(audit_html(report))
        print(json.dumps(report, ensure_ascii=True, indent=2, allow_nan=False) if args.format == "json" else audit_text(report))
        return 0
    except (RehearsalError, OSError, ValueError, sqlite3.Error, sqlite3.Warning, OverflowError) as error:
        print(f"indexrehearsal: {error}", file=sys.stderr)
        return 2


def suggest_main(argv):
    parser = argparse.ArgumentParser(prog="indexrehearsal suggest",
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
        source = args.database.resolve()
        reserved = {Path(str(source) + suffix) for suffix in ("", "-wal", "-shm", "-journal")}
        reserved.add(args.workload.resolve())
        for path in (args.html, args.rehearsal_config):
            if path is None:
                continue
            if path.resolve() in reserved or path.exists() or path.is_symlink():
                raise RehearsalError(f"Выберите новый свободный путь для отчёта или конфигурации: {path}")
            reserved.add(path.resolve())
        workload = load_config(args.workload, require_candidates=False)
        if args.partial_indexes:
            print("Предупреждение: частичные индексы могут содержать литералы из SQL.", file=sys.stderr)
        report = suggest(args.database, workload, limit=args.limit, probe_limit=args.probe_limit,
                         max_key_columns=args.max_key_columns, generation_limit=args.generation_limit,
                         sample_rows=args.sample_rows, partial_indexes=args.partial_indexes)
        if args.rehearsal_config:
            print("Warning: exported configuration contains SQL and schema metadata; review before sharing.", file=sys.stderr)
            config = suggestion_config(report, workload)
            with args.rehearsal_config.open("x", encoding="utf-8", newline="\n") as stream:
                json.dump(config, stream, ensure_ascii=True, indent=2, allow_nan=False)
                stream.write("\n")
        if args.html:
            with args.html.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(suggest_html(report))
        print(json.dumps(report, ensure_ascii=True, indent=2, allow_nan=False) if args.format == "json" else suggest_text(report))
        return 2 if report["failed_probes"] else 0
    except (RehearsalError, OSError, ValueError, sqlite3.Error, sqlite3.Warning, OverflowError) as error:
        print(f"indexrehearsal: {error}", file=sys.stderr)
        return 2



def profile_main(argv):
    from .profile import import_profile
    import os

    parser = argparse.ArgumentParser(prog="indexrehearsal import-profile",
                                     description="Импорт отредактированного профиля SELECT без выполнения запросов.")
    parser.add_argument("database", type=Path)
    parser.add_argument("profile", type=Path)
    parser.add_argument("--workload", type=Path, required=True, help="новый JSON-файл нагрузки")
    parser.add_argument("--input-format", choices=("json", "jsonl"), default="json")
    parser.add_argument("--limit", type=int, default=50, help="максимум уникальных запросов (1–50)")
    parser.add_argument("--timeout-ms", type=int, default=5000)
    args = parser.parse_args(argv)
    try:
        source = args.database.resolve()
        reserved = {Path(str(source) + suffix) for suffix in ("", "-wal", "-shm", "-journal")}
        reserved.add(args.profile.resolve())
        if args.workload.exists() or args.workload.is_symlink() or args.workload.resolve() in reserved:
            raise RehearsalError("Выберите новый свободный путь для нагрузки")
        config, summary = import_profile(args.database, args.profile, input_format=args.input_format,
                                         limit=args.limit, timeout_ms=args.timeout_ms)
        fd = os.open(args.workload, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(config, file, ensure_ascii=True, indent=2, allow_nan=False)
            file.write("\n")
        print("Предупреждение: файл нагрузки содержит исходные SQL и параметры. Проверьте его перед передачей.", file=sys.stderr)
        print(json.dumps(summary, ensure_ascii=True, indent=2, allow_nan=False))
        return 0
    except (RehearsalError, OSError, ValueError, sqlite3.Error, sqlite3.Warning, OverflowError) as error:
        print(f"indexrehearsal: {error}", file=sys.stderr)
        return 2

def rank_main(argv):
    parser = argparse.ArgumentParser(prog="indexrehearsal rank",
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
        if args.html and (args.html.exists() or args.html.is_symlink()):
            raise RehearsalError("HTML-отчёт уже существует; выберите другой путь")
        result = rank_report(load_report(args.report), max_extra_bytes=args.max_extra_bytes,
                             max_read_slowdown_pct=args.max_read_slowdown_pct,
                             max_write_slowdown_pct=args.max_write_slowdown_pct, noise_pct=args.noise_pct)
        if args.html:
            with args.html.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(rank_html(result))
        print(json.dumps(result, ensure_ascii=True, indent=2, allow_nan=False) if args.format == "json" else rank_text(result))
        return 0 if result["frontier"] else 1
    except (RehearsalError, OSError, ValueError, OverflowError) as error:
        print(f"indexrehearsal: {error}", file=sys.stderr)
        return 2


def combine_main(argv):
    from .combine import combine, combine_text

    parser = argparse.ArgumentParser(prog="indexrehearsal combine",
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
        if args.rehearsal_config.resolve() == args.config.resolve() or args.rehearsal_config.exists() or args.rehearsal_config.is_symlink():
            raise RehearsalError("Выберите новый свободный путь для конфигурации")
        cfg = load_config(args.config)
        combined, report = combine(cfg, args.candidate, max_indexes=args.max_indexes,
                                   max_members=args.max_members, limit=args.limit)
        if combined["candidates"]:
            print("Warning: exported configuration contains SQL and schema metadata; review before sharing.", file=sys.stderr)
            with args.rehearsal_config.open("x", encoding="utf-8", newline="\n") as stream:
                json.dump(combined, stream, ensure_ascii=True, indent=2, allow_nan=False)
                stream.write("\n")
        print(json.dumps(report, ensure_ascii=True, indent=2, allow_nan=False) if args.format == "json" else combine_text(report))
        return 0 if combined["candidates"] else 1
    except (RehearsalError, OSError, ValueError, OverflowError) as error:
        print(f"indexrehearsal: {error}", file=sys.stderr)
        return 2


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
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
    parser = argparse.ArgumentParser(prog="indexrehearsal", description="Проверка индексов на временной копии базы SQLite.", epilog="Наборы: indexrehearsal combine --help · Импорт: indexrehearsal import-profile --help · Подбор: indexrehearsal suggest --help · Аудит: indexrehearsal audit --help · Сравнение: indexrehearsal compare --help · Выбор: indexrehearsal rank --help")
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
        source = args.database.resolve()
        reserved = {Path(str(source) + suffix) for suffix in ("", "-wal", "-shm", "-journal")}
        reserved.add(args.config.resolve())
        if args.result_key_file:
            reserved.add(args.result_key_file.resolve())
        for path in (args.html, args.checkpoint):
            if path is not None:
                if path.exists() or path.is_symlink() or path.resolve() in reserved:
                    raise RehearsalError("Choose a new report/checkpoint path, not an input or sidecar")
                reserved.add(path.resolve())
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
                            redact_metadata=args.redact_metadata)
        if args.html:
            with args.html.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(render_html(report))
        print(json.dumps(report, ensure_ascii=True, indent=2) if args.format == "json" else text(report))
        return 2 if not report["complete"] else 0 if report["result_match"] else 1
    except (RehearsalError, OSError, ValueError, sqlite3.Error, sqlite3.Warning, OverflowError) as error:
        print(f"indexrehearsal: {error}", file=sys.stderr)
        return 2
