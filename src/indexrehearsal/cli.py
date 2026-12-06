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
from .engine import rehearse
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
    parser.add_argument("--allow-incomparable", action="store_true", help="разрешить проверку при различиях метаданных")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--html", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.html and (args.html.exists() or args.html.is_symlink()):
            raise RehearsalError("HTML-отчёт уже существует; выберите другой путь")
        result = compare_reports(load_report(args.before), load_report(args.after),
                                 args.threshold_pct, args.threshold_ms, args.allow_incomparable)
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
    parser.add_argument("--max-key-columns", type=int, choices=(1, 2), default=2)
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
        report = suggest(args.database, workload, limit=args.limit, probe_limit=args.probe_limit,
                         max_key_columns=args.max_key_columns)
        if args.rehearsal_config:
            config = suggestion_config(report, workload)
            with args.rehearsal_config.open("x", encoding="utf-8", newline="\n") as stream:
                json.dump(config, stream, ensure_ascii=True, indent=2, allow_nan=False)
                stream.write("\n")
        if args.html:
            with args.html.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(suggest_html(report))
        print(json.dumps(report, ensure_ascii=True, indent=2, allow_nan=False) if args.format == "json" else suggest_text(report))
        return 0
    except (RehearsalError, OSError, ValueError, sqlite3.Error, sqlite3.Warning, OverflowError) as error:
        print(f"indexrehearsal: {error}", file=sys.stderr)
        return 2


def rank_main(argv):
    parser = argparse.ArgumentParser(prog="indexrehearsal rank",
                                     description="Выбор вариантов по сохранённым измерениям.")
    parser.add_argument("report", type=Path)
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
                             max_write_slowdown_pct=args.max_write_slowdown_pct)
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
    parser = argparse.ArgumentParser(prog="indexrehearsal", description="Проверка индексов на временной копии базы SQLite.", epilog="Наборы: indexrehearsal combine --help · Подбор: indexrehearsal suggest --help · Аудит: indexrehearsal audit --help · Сравнение: indexrehearsal compare --help · Выбор: indexrehearsal rank --help")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("database", type=Path)
    parser.add_argument("config", type=Path)
    parser.add_argument("--result-key-file", type=Path, help="файл с 32 случайными байтами для защищённых отпечатков результатов")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--html", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.html:
            if args.html.exists() or args.html.is_symlink():
                raise RehearsalError("HTML report already exists; choose a new path")
            source = args.database.resolve()
            if args.html.resolve() in {Path(str(source) + suffix) for suffix in ("", "-wal", "-shm", "-journal")}:
                raise RehearsalError("HTML report cannot use a database or sidecar path")
        cfg = load_config(args.config)
        result_key = None
        if args.result_key_file:
            with args.result_key_file.open("rb") as stream:
                result_key = stream.read(33)
        report = rehearse(args.database, cfg, result_key=result_key)
        if args.html:
            with args.html.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(render_html(report))
        print(json.dumps(report, ensure_ascii=True, indent=2) if args.format == "json" else text(report))
        return 0 if report["result_match"] else 1
    except (RehearsalError, OSError, ValueError, sqlite3.Error, sqlite3.Warning, OverflowError) as error:
        print(f"indexrehearsal: {error}", file=sys.stderr)
        return 2
