"""Install wheel and sdist separately in new venvs; exercise zipapp too."""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(command, cwd):
    return subprocess.check_output(command, cwd=cwd,
                                   env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
                                   text=True)


def smoke(command, root, expected):
    assert run(command + ["--version"], root).strip() == f"indexrehearsal {expected}"
    db = root / "fixture.sqlite"
    with sqlite3.connect(db) as conn:
        conn.executescript("CREATE TABLE t(x INT); INSERT INTO t VALUES(1),(2),(3);")
    conn.close()
    checksum = hashlib.sha256(db.read_bytes()).digest()
    cfg = root / "workload.json"
    assert json.loads(run(command + ["doctor", "--format", "json"], root))["version"] == expected
    run(command + ["init", str(db), "--workload", str(cfg)], root)
    run(command + ["validate", str(cfg), "--database", str(db)], root)
    report = json.loads(run(command + [str(db), str(cfg), "--format", "json"], root))
    assert report["complete"] and report["result_match"]
    workload = json.loads(cfg.read_text(encoding="utf-8"))
    workload["writes"] = [{"name": "increment", "statements": [{"sql": "UPDATE t SET x=x+1"}],
                          "verify": [{"name": "final", "sql": "SELECT x FROM t ORDER BY x", "ordered": True}]}]
    cfg.write_text(json.dumps(workload), encoding="utf-8")
    concurrent = json.loads(run(command + ["concurrency", str(db), str(cfg), "--readers", "1",
                                           "--writers", "1", "--operations", "2", "--rounds", "1",
                                           "--journal", "WAL", "--format", "json"], root))
    assert concurrent["report_type"] == "concurrency" and concurrent["result_match"]
    path = root / "concurrent.json"
    path.write_text(json.dumps(concurrent), encoding="utf-8")
    assert json.loads(run(command + ["validate", str(path), "--kind", "concurrency", "--format", "json"], root))["valid"]
    compared = json.loads(run(command + ["concurrency-compare", str(path), str(path), "--format", "json"], root))
    assert compared["gate_status"] == "passed"
    ranked = subprocess.run(command + ["concurrency-rank", str(path), "--format", "json"],
                            cwd=root, env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
                            text=True, capture_output=True)
    assert ranked.returncode in (0, 1), ranked.stderr
    assert json.loads(ranked.stdout)["report_type"] == "concurrency_rank"
    assert hashlib.sha256(db.read_bytes()).digest() == checksum


def main():
    expected = sys.argv[1]
    dist = ROOT / "dist"
    with tempfile.TemporaryDirectory(prefix="sir-smoke-") as tmp:
        for i, pattern in enumerate(("*.whl", "*.tar.gz", "*.pyz")):
            root = Path(tmp) / str(i)
            root.mkdir()
            artifact = next(dist.glob(pattern))
            if pattern == "*.pyz":
                command = [sys.executable, str(artifact)]
            else:
                environment = root / "venv"
                venv.EnvBuilder(with_pip=True).create(environment)
                python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
                run([str(python), "-m", "pip", "install", "--no-deps", str(artifact)], root)
                command = [str(python), "-m", "indexrehearsal"]
            smoke(command, root, expected)
    print("Wheel, sdist and zipapp smoke tests passed")


if __name__ == "__main__":
    main()
