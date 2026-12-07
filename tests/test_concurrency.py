import contextlib
import hashlib
import io
import json
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from indexrehearsal.cli import main
from indexrehearsal.concurrency import (aggregate, error_kind, open_connection,
                                        run_concurrency, settings, transaction, worker)
from indexrehearsal.concurrency_cli import exit_code, render_html, render_text
from indexrehearsal.concurrency_validation import validate_concurrency_report
from indexrehearsal.config import RehearsalError, validate_config
from indexrehearsal.html_report import CSP, SCRIPT
from indexrehearsal.report_validation import validate_report


class ConcurrentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "source.sqlite"
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript("CREATE TABLE events(id INTEGER PRIMARY KEY, category INT, counter INT); "
                               "CREATE TABLE secret(payload TEXT); INSERT INTO secret VALUES('sensitive-row-value');")
            conn.executemany("INSERT INTO events VALUES(?,?,0)", ((i, i % 4) for i in range(1, 41)))
            conn.commit()
        self.before = self.db.read_bytes()
        self.config = validate_config({
            "queries": [{"name": "selection", "sql": "SELECT id,counter FROM events WHERE category=1 ORDER BY id", "ordered": True}],
            "writes": [{"name": "increment", "statements": [{"sql": "UPDATE events SET counter=counter+1 WHERE category=1"}],
                        "verify": [{"name": "final", "sql": "SELECT id,counter FROM events ORDER BY id", "ordered": True},
                                   {"name": "secret", "sql": "SELECT payload FROM secret"}]}],
            "candidates": [{"name": "index", "indexes": [{"name": "ix_category", "table": "events", "columns": ["category"]}]}],
            "timeout_ms": 10000,
        })
        self.options = {"readers": 2, "writers": 2, "operations": 4, "rounds": 2,
                        "busy_timeout_ms": 5000}

    def assert_source_unchanged(self):
        self.assertEqual(self.db.read_bytes(), self.before)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT sum(counter) FROM events").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM sqlite_schema WHERE name='ix_category'").fetchone()[0], 0)
        self.assertFalse(Path(str(self.db) + "-wal").exists())

    def run_mode(self, journal, synchronous):
        report = run_concurrency(self.db, self.config, {**self.options, "journal": journal, "synchronous": synchronous})
        validate_concurrency_report(report)
        self.assertEqual(report["report_type"], "concurrency")
        self.assertTrue(report["complete"] and report["result_match"], report)
        self.assertEqual(report["settings"]["journal"], journal)
        self.assertEqual(report["settings"]["synchronous"], synchronous)
        rounds = report["candidates"][0]["rounds"]
        self.assertEqual([r["order"] for r in rounds], ["baseline_first", "candidate_first"])
        for r in rounds:
            self.assertTrue(r["changes_match"] and r["stable_across_rounds"])
            for side in ("baseline", "candidate"):
                run = r[side]
                self.assertEqual(len(run["workers"]), 4)
                self.assertGreater(run["elapsed_ms"], 0)
                for k in ("read", "write"):
                    data = run["summary"][k]
                    self.assertEqual((data["attempted"], data["ok"], data["busy"], data["error"]), (8, 8, 0, 0))
                    self.assertGreater(data["operations_per_second"], 0)
                    self.assertLessEqual(data["median_ms"], data["p95_ms"])
                    self.assertLessEqual(data["p95_ms"], data["p99_ms"])
                for record in run["workers"]:
                    self.assertEqual(len(record["operations"]), 4)
                    if record["kind"] == "write":
                        self.assertTrue(all(op["changes"] == [10] for op in record["operations"]))
                if journal == "WAL":
                    self.assertGreater(run["wal_bytes"], 0)
                    self.assertIsNotNone(run["checkpoint"])
                    self.assertGreaterEqual(run["checkpoint"]["log_frames"], run["checkpoint"]["checkpointed_frames"])
                else:
                    self.assertEqual(run["wal_bytes"], 0)
                    self.assertIsNone(run["checkpoint"])
            self.assertTrue(all(check["match"] for check in r["checks"]))
        self.assertNotIn("sensitive-row-value", json.dumps(report))
        self.assert_source_unchanged()
        return report

    def test_wal_normal_concurrent(self):
        self.run_mode("WAL", "NORMAL")

    def test_delete_full_concurrent(self):
        self.run_mode("DELETE", "FULL")

    def test_read_only_and_write_only(self):
        for readers, writers in ((2, 0), (0, 2)):
            report = run_concurrency(self.db, self.config, {**self.options, "readers": readers, "writers": writers})
            self.assertTrue(report["result_match"])
            side = report["candidates"][0]["rounds"][0]["baseline"]["summary"]
            self.assertEqual(side["write"]["attempted"], writers * 4)
            self.assertEqual(side["read"]["attempted"], readers * 4)
            self.assertIsNone(side["write" if not writers else "read"]["p95_ms"])
        self.assert_source_unchanged()

    def test_live_wal_source_snapshot_committed_only(self):
        with closing(sqlite3.connect(self.db, isolation_level=None)) as live:
            self.assertEqual(live.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            live.execute("PRAGMA wal_autocheckpoint=0")
            live.execute("INSERT INTO events VALUES(101,1,0)")
            live.execute("BEGIN IMMEDIATE")
            live.execute("INSERT INTO events VALUES(102,1,0)")
            original = self.db.read_bytes()
            wal = Path(str(self.db) + "-wal")
            wal_before = wal.read_bytes()
            report = run_concurrency(self.db, self.config, {**self.options, "writers": 0, "rounds": 1})
            self.assertTrue(report["result_match"])
            check = report["candidates"][0]["rounds"][0]["checks"][0]
            self.assertEqual(check["baseline_rows"], 11)
            self.assertEqual(check["candidate_rows"], 11)
            self.assertEqual(self.db.read_bytes(), original)
            self.assertEqual(wal.read_bytes(), wal_before)
            self.assertEqual(live.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertTrue(live.in_transaction)
            live.rollback()

    def test_busy_classification_and_rollback(self):
        path = self.root / "private.sqlite"
        path.write_bytes(self.before)
        options = settings(self.config, **{**self.options, "busy_timeout_ms": 0, "operations": 1})
        gate = threading.Barrier(2)
        with closing(open_connection(path, options)) as anchor:
            anchor.execute("PRAGMA journal_mode=WAL")
            anchor.execute("BEGIN IMMEDIATE")
            with ThreadPoolExecutor(max_workers=1) as pool:
                f = pool.submit(worker, path, "write", 0, self.config, options, gate)
                gate.wait(timeout=10)
                result, _ = f.result(timeout=10)
            self.assertEqual(result["operations"][0]["status"], "busy")
            anchor.rollback()
            self.assertEqual(anchor.execute("SELECT sum(counter) FROM events").fetchone()[0], 0)
        self.assert_source_unchanged()

    def test_reject_unsafe_dml_and_roll_back_entire_transaction(self):
        path = self.root / "private.sqlite"
        path.write_bytes(self.before)
        options = settings(self.config, **self.options)
        with closing(open_connection(path, options)) as conn:
            for bad in ("ATTACH DATABASE ':memory:' AS other", "DROP TABLE events", "SELECT 1",
                        "UPDATE events SET counter=9 RETURNING counter", "COMMIT"):
                w = {"statements": [{"sql": "UPDATE events SET counter=counter+1", "params": []},
                                   {"sql": bad, "params": []}]}
                with self.subTest(bad=bad), self.assertRaises((sqlite3.Error, RehearsalError)):
                    transaction(conn, w, self.config, {"events", "secret"})
                self.assertFalse(conn.in_transaction)
                self.assertEqual(conn.execute("SELECT sum(counter) FROM events").fetchone()[0], 0)
        self.assert_source_unchanged()

    def test_failed_operations_are_not_successful(self):
        self.config["writes"][0]["statements"].append({"sql": "SELECT 1", "params": []})
        report = run_concurrency(self.db, self.config, {**self.options, "rounds": 1})
        self.assertFalse(report["result_match"])
        self.assertEqual(exit_code(report), 2)
        validate_concurrency_report(report)
        r = report["candidates"][0]["rounds"][0]
        self.assertFalse(r["all_operations_succeeded"])
        self.assertEqual(r["baseline"]["summary"]["write"]["error"], 8)
        self.assertEqual(r["candidate"]["summary"]["write"]["ok"], 0)
        self.assertTrue(all(c["match"] for c in r["checks"]))
        self.assert_source_unchanged()

    def test_read_authorizer_and_verification_failure(self):
        self.config["queries"][0]["sql"] = "DELETE FROM events"
        report = run_concurrency(self.db, self.config, {**self.options, "writers": 0, "rounds": 1})
        self.assertFalse(report["result_match"])
        self.assertEqual(exit_code(report), 2)
        validate_concurrency_report(report)
        r = report["candidates"][0]["rounds"][0]
        self.assertEqual(r["baseline"]["summary"]["read"]["error"], 8)
        self.assertEqual(r["checks"][0]["baseline_error"], "error")
        self.assertIsNone(r["checks"][0]["baseline_rows"])
        self.assert_source_unchanged()

    def test_nondeterministic_final_results_rejected(self):
        self.config["writes"][0]["verify"][0]["sql"] = "SELECT random()"
        report = run_concurrency(self.db, self.config, {**self.options, "rounds": 1})
        self.assertFalse(report["result_match"])
        self.assertEqual(exit_code(report), 1)
        validate_concurrency_report(report)
        self.assert_source_unchanged()

    def test_cross_round_stability(self):
        # A matched pair in each round is insufficient when the second pair
        # reaches a different final result. Simulate scheduling-dependent states.
        good = run_concurrency(self.db, self.config, {**self.options, "rounds": 1})
        r = good["candidates"][0]["rounds"][0]
        checks_a = [("read", "selection", (["x"], 1, b"a"), True, None)]
        checks_b = [("read", "selection", (["x"], 1, b"b"), True, None)]
        with patch("indexrehearsal.concurrency.run_round", side_effect=[
            (r["baseline"], checks_a), (r["candidate"], checks_a),
            (r["candidate"], checks_b), (r["baseline"], checks_b)
        ]):
            report = run_concurrency(self.db, self.config, self.options)
        self.assertTrue(report["candidates"][0]["rounds"][0]["result_match"])
        second = report["candidates"][0]["rounds"][1]
        self.assertTrue(second["checks"][0]["match"])
        self.assertFalse(second["stable_across_rounds"])
        self.assertFalse(report["result_match"])

    def test_unique_warning(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE UNIQUE INDEX ix_unique ON events(id)")
            conn.commit()
        self.config["candidates"][0]["drop_indexes"] = ["ix_unique"]
        report = run_concurrency(self.db, self.config, {**self.options, "rounds": 1})
        self.assertIn("UNIQUE", report["candidates"][0]["warnings"][0])

    def test_settings_limits(self):
        for options in ({"readers": 0, "writers": 0}, {"readers": 9}, {"rounds": 11},
                        {"operations": 0}, {"journal": "OFF"}, {"synchronous": "OFF"},
                        {"journal": "DELETE", "wal_autocheckpoint": 0},
                        {"busy_timeout_ms": 10001}, {"wal_autocheckpoint": -1},
                        {"readers": 8, "writers": 8, "rounds": 10, "operations": 1000}):
            with self.subTest(options=options), self.assertRaises(RehearsalError):
                settings(self.config, **options)
        self.config["read_mode"] = "cold"
        with self.assertRaises(RehearsalError):
            settings(self.config)
        self.config["read_mode"] = "warm"
        self.config["writes"] = []
        with self.assertRaises(RehearsalError):
            settings(self.config)

    def test_aggregate_empty_and_busy(self):
        workers = [{"kind": "read", "operations": [{"status": "ok", "ms": 2}, {"status": "busy", "ms": 40}]}]
        info = aggregate(workers, 100)
        self.assertEqual(info["read"]["p99_ms"], 2)
        self.assertEqual(info["read"]["operations_per_second"], 10)
        self.assertEqual(info["read"]["busy"], 1)
        self.assertIsNone(info["write"]["median_ms"])
        self.assertEqual(error_kind(RehearsalError("deadline", code="timeout")), "timeout")
        self.assertEqual(error_kind(sqlite3.OperationalError("database is locked")), "busy")
        self.assertEqual(error_kind(sqlite3.OperationalError("no such column")), "error")

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(map(str, args)))
        return code, out.getvalue(), err.getvalue()

    def test_cli_json_html_and_distinct_schema(self):
        self.config["candidates"][0]["name"] = '<img src=x onerror="bad">'
        path = self.root / "load.json"
        path.write_text(json.dumps(self.config), encoding="utf-8")
        html = self.root / "report.html"
        code, stdout, stderr = self.cli("concurrency", self.db, path, "--readers", 1, "--writers", 1,
                                       "--operations", 2, "--rounds", 1, "--format", "json", "--html", html)
        self.assertEqual((code, stderr), (0, ""))
        report = json.loads(stdout)
        markup = html.read_text(encoding="utf-8")
        self.assertIn(CSP, markup)
        self.assertIn(SCRIPT, markup)
        self.assertNotIn('<img src=x onerror="bad">', markup)
        self.assertIn("&lt;img", markup)
        self.assertIn("оп/с", render_text(report))
        self.assertIn("Пропускная способность", render_html(report))
        with self.assertRaisesRegex(RehearsalError, "отдельную методику"):
            validate_report(report)
        self.assert_source_unchanged()

    def test_cli_protects_sidecars_and_hard_deadline(self):
        path = self.root / "load.json"
        path.write_text(json.dumps(self.config), encoding="utf-8")
        code, _, err = self.cli("concurrency", self.db, path, "--html", str(self.db) + "-wal", "--error-format", "json")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err)["error"]["code"], "output_exists")
        code, _, err = self.cli("concurrency", self.db, path, "--overall-timeout-ms", 1, "--error-format", "json")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err)["error"]["code"], "timeout")
        self.assert_source_unchanged()

    def test_timeout_during_process_start_closes_input_pipe(self):
        from indexrehearsal.worker import supervised
        original = subprocess.Popen
        spawned = []

        def slow_start(*args, **kwargs):
            proc = original(*args, **kwargs)
            spawned.append(proc)
            time.sleep(0.02)
            return proc

        with patch("indexrehearsal.worker.subprocess.Popen", side_effect=slow_start):
            with self.assertRaises(RehearsalError) as raised:
                supervised(self.db, self.config, concurrency=self.options, overall_timeout_ms=1)
        self.assertEqual(raised.exception.code, "timeout")
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll())
        self.assertTrue(spawned[0].stdin.closed)
        self.assert_source_unchanged()

    def test_disk_budget(self):
        cfg = self.config
        with self.assertRaises(RehearsalError) as err:
            run_concurrency(self.db, cfg, self.options, min_free_mib=2_147_483_647)
        self.assertEqual(err.exception.code, "resource_limit")

    def test_source_hash(self):
        self.assertEqual(hashlib.sha256(self.before).digest(), hashlib.sha256(self.db.read_bytes()).digest())


if __name__ == "__main__":
    unittest.main()
