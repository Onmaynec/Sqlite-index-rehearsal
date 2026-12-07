"""Generate and run deterministic SQLite scenarios; no timing thresholds."""
import argparse
import hashlib
import json
import platform
import sqlite3
from contextlib import closing
from pathlib import Path

from indexrehearsal import __version__
from indexrehearsal.audit import audit
from indexrehearsal.config import validate_config
from indexrehearsal.concurrency import run_concurrency
from indexrehearsal.concurrency_analysis import compare_concurrency, rank_concurrency
from indexrehearsal.concurrency_validation import validate_concurrency_report
from indexrehearsal.engine import rehearse
from indexrehearsal.report_validation import validate_report


def fixture(path, rows):
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
        CREATE TABLE events(id INTEGER PRIMARY KEY, category INTEGER NOT NULL,
                            state INTEGER NOT NULL, payload TEXT NOT NULL);
        CREATE INDEX ix_category ON events(category);
        CREATE INDEX ix_category_duplicate ON events(category);
        """)
        conn.executemany("INSERT INTO events VALUES(?,?,?,?)",
                         ((i, i % 100, int(i % 17 == 0), f"payload-{i:08d}") for i in range(1, rows + 1)))
        conn.commit()


def index(name, columns, **extra):
    return {"name": name, "table": "events", "columns": columns, **extra}


def query(name, sql, params=()):
    return {"name": name, "sql": sql, "params": list(params), "ordered": True}


def scenarios(rows):
    return {
        "selectivity": {
            "queries": [query("rare", "SELECT id FROM events WHERE payload=? ORDER BY id", ["payload-00000001"]),
                        query("broad", "SELECT id FROM events WHERE state=0 ORDER BY id")],
            "candidates": [{"name": "payload", "indexes": [index("ix_payload", ["payload"])]},
                           {"name": "state", "indexes": [index("ix_state", ["state"])]}]},
        "duplicates": {
            "queries": [query("category", "SELECT id FROM events WHERE category=? ORDER BY id", [4])],
            "candidates": [{"name": "drop_duplicate", "drop_indexes": ["ix_category_duplicate"]}]},
        "partial-covering": {
            "queries": [query("active", "SELECT payload FROM events WHERE state=1 AND category=? ORDER BY payload", [0])],
            "candidates": [{"name": "partial", "indexes": [index("ix_active", ["category", "payload"], where="state=1")]},
                           {"name": "covering", "indexes": [index("ix_covering", ["state", "category", "payload"])]}]},
        "write-amplification": {
            "queries": [query("lookup", "SELECT id FROM events WHERE payload=? ORDER BY id", ["payload-00000001"])],
            "writes": [{"name": "insert_update_delete",
                        "statements": [{"sql": "INSERT INTO events VALUES(?,?,?,?)", "params": [rows+1, 0, 1, "new"]},
                                       {"sql": "UPDATE events SET payload='changed' WHERE id=1"},
                                       {"sql": "DELETE FROM events WHERE id=2"}],
                        "verify": [query("verify", "SELECT id,category,state,payload FROM events WHERE id IN (1,2,?) ORDER BY id", [rows+1])]}],
            "candidates": [{"name": "more_indexes", "indexes": [index("ix_payload", ["payload"]), index("ix_state", ["state"])]},
                           {"name": "drop_duplicate", "drop_indexes": ["ix_category_duplicate"]}]},
    }


def save(path, data):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=True, indent=2, allow_nan=False)
        stream.write("\n")


def run(output, rows=5000, runs=7):
    if not 100 <= rows <= 100000 or not 1 <= runs <= 100:
        raise ValueError("rows: 100–100000; runs: 1–100")
    output.mkdir(parents=True, exist_ok=False)
    db = output / "fixture.sqlite"
    fixture(db, rows)
    digest = hashlib.sha256(db.read_bytes()).hexdigest()
    results = {}
    for name, cfg in scenarios(rows).items():
        cfg = validate_config({**cfg, "runs": runs, "warmup": 1})
        save(output / f"{name}.workload.json", cfg)
        report = validate_report(rehearse(db, cfg))
        if not report["complete"] or not report["result_match"]:
            raise RuntimeError(f"Result mismatch: {name}")
        for candidate in report["candidates"]:
            for item in candidate["queries"] + candidate["writes"]:
                for side in ("baseline", "candidate"):
                    if len(item[side]["samples_ms"]) != runs:
                        raise RuntimeError(f"Missing samples: {name}")
        save(output / f"{name}.report.json", report)
        results[name] = {"candidates": len(report["candidates"]), "result_match": True}
    # Same logical workload; each mode is a separate competitive experiment,
    # never mixed into sequential compare/rank or constrained by absolute timing.
    concurrent = validate_config({
        "queries": [query("lookup", "SELECT id,payload FROM events WHERE category=? ORDER BY id", [4])],
        "writes": [{"name": "increment", "statements": [{"sql": "UPDATE events SET state=state+1 WHERE category=4"}],
                    "verify": [query("state", "SELECT id,state FROM events ORDER BY id")]}],
        "candidates": [{"name": "covering", "indexes": [index("ix_category_payload", ["category", "payload"])]}],
        "timeout_ms": 10000,
    })
    save(output / "concurrency.workload.json", concurrent)
    for journal, synchronous in (("DELETE", "FULL"), ("WAL", "NORMAL")):
        name = f"concurrency-{journal.lower()}-{synchronous.lower()}"
        report = validate_concurrency_report(run_concurrency(db, concurrent, {"journal": journal, "synchronous": synchronous,
                                                 "readers": 2, "writers": 2, "operations": 4,
                                                 "rounds": 2, "busy_timeout_ms": 5000}))
        if not report["result_match"]:
            raise RuntimeError(f"Concurrent result mismatch: {name}")
        save(output / f"{name}.concurrency.json", report)
        # Self-comparison checks contracts and deterministic gate behavior without
        # making stochastic wall-clock performance a CI requirement.
        comparison = compare_concurrency(report, report)
        ranking = rank_concurrency(report)
        if comparison["gate_status"] != "passed" or len(ranking["variants"]) != len(report["candidates"]):
            raise RuntimeError(f"Concurrent analysis mismatch: {name}")
        save(output / f"{name}.concurrency-comparison.json", comparison)
        save(output / f"{name}.concurrency-rank.json", ranking)
        results[name] = {"candidates": len(report["candidates"]), "result_match": True,
                         "analysis_gate": comparison["gate_status"]}
    audit_report = audit(db)
    if not audit_report["recommendations"]:
        raise RuntimeError("Expected duplicate index recommendation")
    save(output / "audit.json", audit_report)
    if hashlib.sha256(db.read_bytes()).hexdigest() != digest:
        raise RuntimeError("Original fixture changed")
    summary = {"fixture_version": 1, "rows": rows, "runs": runs, "fixture_sha256": digest,
               "tool_version": __version__, "sqlite": sqlite3.sqlite_version,
               "python": platform.python_version(), "platform": platform.platform(),
               "scenarios": results}
    save(output / "manifest.json", summary)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--rows", type=int, default=5000)
    parser.add_argument("--runs", type=int, default=7)
    args = parser.parse_args()
    print(json.dumps(run(args.output_dir, args.rows, args.runs), indent=2))
