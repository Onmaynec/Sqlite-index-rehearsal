import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import __version__
from .config import RehearsalError, load_config
from .engine import rehearse
from .render import render_html, text


def main(argv=None):
    parser = argparse.ArgumentParser(prog="indexrehearsal", description="Try indexes on a disposable copy of a SQLite database.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("database", type=Path)
    parser.add_argument("config", type=Path)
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
        report = rehearse(args.database, cfg)
        if args.html:
            with args.html.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(render_html(report))
        print(json.dumps(report, ensure_ascii=True, indent=2) if args.format == "json" else text(report))
        return 0 if report["result_match"] else 1
    except (RehearsalError, OSError, ValueError, sqlite3.Error, sqlite3.Warning, OverflowError) as error:
        print(f"indexrehearsal: {error}", file=sys.stderr)
        return 2
