"""Common CLI diagnostics and safe, exclusive output creation."""
import argparse
import contextvars
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Optional, Sequence

from .config import RehearsalError

ERROR_FORMAT: contextvars.ContextVar[str] = contextvars.ContextVar("error_format", default="text")
PROGRESS: contextvars.ContextVar[bool] = contextvars.ContextVar("progress", default=False)
REDACT: contextvars.ContextVar[bool] = contextvars.ContextVar("redact", default=False)


def safe_text(value: object) -> str:
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in str(value))


def error_code(error: BaseException) -> str:
    if isinstance(error, RehearsalError):
        return error.code
    if isinstance(error, json.JSONDecodeError):
        return "invalid_json"
    if isinstance(error, (sqlite3.Error, sqlite3.Warning)):
        return "sqlite_error"
    if isinstance(error, FileExistsError):
        return "output_exists"
    if isinstance(error, OSError):
        return "io_error"
    return "invalid_input"


MESSAGES = {
    "invalid_input": "Некорректные входные данные",
    "invalid_json": "Некорректный JSON",
    "sqlite_error": "Ошибка SQLite",
    "output_exists": "Выходной файл уже существует или совпадает с входным",
    "io_error": "Ошибка файловой системы",
    "timeout": "Превышено ограничение времени",
    "resource_limit": "Превышено ограничение ресурсов",
    "worker_error": "Ошибка процесса репетиции",
    "usage": "Ошибка аргументов командной строки",
}


def diagnostic(code: str, message: object) -> None:
    detail = "Подробности скрыты" if REDACT.get() else safe_text(message)
    summary = MESSAGES.get(code, "Ошибка репетиции")
    if ERROR_FORMAT.get() == "json":
        print(json.dumps({"error": {"code": code, "message": summary, "detail": detail}},
                         ensure_ascii=True), file=sys.stderr)
    else:
        print(f"indexrehearsal: {summary}: {detail}", file=sys.stderr)


def failure(error: BaseException) -> int:
    diagnostic(error_code(error), error)
    return 2


def progress(message: str) -> None:
    if PROGRESS.get():
        print(f"indexrehearsal: {message}", file=sys.stderr)


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.add_argument("--error-format", choices=("text", "json"), default="text",
                          help="формат ошибок в stderr")
        self.add_argument("--progress", action="store_true", help="этапы выполнения в stderr")

    def error(self, message):
        if ERROR_FORMAT.get() != "json":
            self.print_usage(sys.stderr)
        diagnostic("usage", message)
        raise SystemExit(2)


def reserve_outputs(outputs: Sequence[Optional[Path]], *,
                    inputs: Sequence[Optional[Path]] = (), database: Optional[Path] = None) -> None:
    reserved = {path.resolve() for path in inputs if path is not None}
    if database is not None:
        reserved.update(Path(str(database.resolve()) + suffix).resolve()
                        for suffix in ("", "-wal", "-shm", "-journal"))
    for path in outputs:
        if path is None:
            continue
        resolved = path.resolve()
        if path.exists() or path.is_symlink() or resolved in reserved:
            raise RehearsalError(f"Выберите новый свободный путь: {path}", code="output_exists")
        reserved.add(resolved)


def write_new(path: Path, content: str) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(content)


def write_json(path: Path, value: object) -> None:
    write_new(path, json.dumps(value, ensure_ascii=True, indent=2, allow_nan=False) + "\n")
