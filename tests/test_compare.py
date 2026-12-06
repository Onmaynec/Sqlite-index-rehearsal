import contextlib
import copy
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from indexrehearsal.cli import main
from indexrehearsal.compare import compare_reports, exit_code, load_report
from indexrehearsal.compare_render import compare_html, compare_text
from indexrehearsal.config import RehearsalError, load_config
from indexrehearsal.engine import rehearse


def measurement(name="lookup", baseline=10.0, candidate=2.0):
    return {
        "name": name, "result_match": True,
        "baseline": {"median_ms": baseline, "p95_ms": baseline * 1.2},
        "candidate": {"median_ms": candidate, "p95_ms": candidate * 1.2},
        "baseline_plan": [{"id": 1, "parent": 0, "detail": "SCAN events"}],
        "candidate_plan": [{"id": 2, "parent": 0, "detail": "SEARCH events USING INDEX ix"}],
    }


def report():
    return {
        "schema_version": 1, "measurement_version": 1, "tool_version": "0.4.0",
        "sqlite_version": "3.40.0", "database": "db.sqlite",
        "environment": {"system": "Linux", "release": "6", "machine": "x86_64", "python": "3.12.0"},
        "source_sha256": "a" * 64, "workload_sha256": "b" * 64,
        "settings": {"runs": 7, "warmup": 2, "timeout_ms": 5000, "max_rows": 100000, "analyze": True},
        "result_match": True,
        "candidates": [{"name": "account", "indexes": [{"name": "ix", "table": "events", "columns": ["account"]}],
                        "drop_indexes": [], "queries": [measurement()], "writes": []}],
    }


class CompareTests(unittest.TestCase):
    def setUp(self):
        self.before = report()
        self.after = copy.deepcopy(self.before)
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def changed_time(self, value):
        times = self.after["candidates"][0]["queries"][0]["candidate"]
        times["median_ms"] = value
        if type(value) in (float, int):
            times["p95_ms"] = value * 1.2

    def run_compare(self, **kwargs):
        return compare_reports(self.before, self.after, **kwargs)

    def cli(self, *args):
        before = self.root / "before.json"
        after = self.root / "after.json"
        before.write_text(json.dumps(self.before), encoding="utf-8")
        after.write_text(json.dumps(self.after), encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["compare", str(before), str(after), *map(str, args)])
        return code, out.getvalue(), err.getvalue()

    def test_regression_and_relative_metric(self):
        self.changed_time(3.0)
        self.after["candidates"][0]["queries"][0]["baseline"].update(median_ms=15.0, p95_ms=18.0)
        result = self.run_compare()
        item = result["items"][0]
        self.assertEqual(exit_code(result), 1)
        self.assertAlmostEqual(item["change_pct"], 50)
        self.assertAlmostEqual(item["relative_change_pct"], 0)
        self.assertEqual(item["delta_ms"], 1)
        self.assertTrue(item["threshold_exceeded"])

    def test_thresholds_both_required(self):
        self.changed_time(2.12)
        self.assertEqual(exit_code(self.run_compare()), 0)
        self.changed_time(2.3)
        self.assertEqual(exit_code(self.run_compare(threshold_ms=0.5)), 0)
        self.assertEqual(exit_code(self.run_compare(threshold_pct=20)), 0)
        self.assertEqual(exit_code(self.run_compare(threshold_pct=10, threshold_ms=0.1)), 1)
        self.changed_time(1.0)
        self.assertEqual(exit_code(self.run_compare(threshold_pct=0, threshold_ms=0)), 0)

    def test_zero_timings(self):
        self.before["candidates"][0]["queries"][0]["candidate"]["median_ms"] = 0
        self.after["candidates"][0]["queries"][0]["baseline"]["median_ms"] = 0
        result = self.run_compare()
        self.assertEqual(exit_code(result), 1)
        self.assertIsNone(result["items"][0]["change_pct"])
        self.assertIsNone(result["items"][0]["relative_after"])

    def test_metadata_mismatch_blocks_gate(self):
        self.changed_time(9)
        for key, value in (("source_sha256", "c" * 64), ("workload_sha256", "d" * 64),
                           ("measurement_version", 2), ("settings", dict(self.before["settings"], runs=3)),
                           ("environment", {"system": "Windows", "release": "11", "machine": "x86_64", "python": "3.12.0"})):
            with self.subTest(key=key):
                original = self.after[key]
                self.after[key] = value
                result = self.run_compare()
                self.assertEqual(exit_code(result), 2)
                self.assertFalse(result["gate_enabled"])
                self.assertEqual(exit_code(self.run_compare(allow_incomparable=True)), 1)
                self.after[key] = original

    def test_legacy_report_is_readable_but_unknown(self):
        for key in ("source_sha256", "workload_sha256", "environment", "tool_version", "measurement_version"):
            self.before.pop(key)
        self.before["candidates"][0].pop("writes")
        self.before["candidates"][0].pop("drop_indexes")
        result = self.run_compare()
        self.assertEqual(exit_code(result), 2)
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(exit_code(self.run_compare(allow_incomparable=True)), 0)

    def test_sqlite_change_and_plan(self):
        self.after["sqlite_version"] = "3.53.1"
        self.after["candidates"][0]["queries"][0]["candidate_plan"][0]["detail"] = "SCAN events"
        result = self.run_compare()
        self.assertEqual(exit_code(result), 0)
        self.assertTrue(result["items"][0]["candidate_plan_changed"])
        self.assertFalse(result["items"][0]["baseline_plan_changed"])
        self.assertIn("sqlite_different", [w["code"] for w in result["warnings"]])
        self.assertIn("План варианта изменился", compare_html(result))

    def test_storage_difference(self):
        self.before["candidates"][0]["extra_used_bytes"] = -4096
        self.after["candidates"][0]["extra_used_bytes"] = 8192
        result = self.run_compare()
        self.assertEqual(result["storage"][0]["delta_bytes"], 12288)
        self.assertIn("12,288", compare_html(result))
        self.assertEqual(exit_code(result), 0)

    def test_indexes_changed(self):
        self.after["candidates"][0]["indexes"][0]["columns"] = ["kind"]
        self.assertEqual(exit_code(self.run_compare()), 2)
        self.assertIn("indexes_different", [w["code"] for w in self.run_compare()["warnings"]])

    def test_missing_and_added(self):
        self.before["candidates"][0]["queries"].append(measurement("removed"))
        self.after["candidates"][0]["queries"].append(measurement("added"))
        result = self.run_compare()
        self.assertEqual(exit_code(result), 2)
        self.assertEqual({d["status"] for d in result["differences"]}, {"added", "removed"})
        self.assertEqual(len(result["items"]), 1)
        self.after["candidates"][0]["name"] = "other"
        self.assertEqual(exit_code(self.run_compare(allow_incomparable=True)), 2)

    def test_checks_failure_overrides_comparability(self):
        self.after["result_match"] = False
        self.after["source_sha256"] = "c" * 64
        self.assertEqual(exit_code(self.run_compare()), 1)

    def test_nested_checks_failure(self):
        self.after["candidates"][0]["queries"][0]["result_match"] = False
        self.assertEqual(exit_code(self.run_compare()), 1)

    def test_read_write_same_name_are_distinct(self):
        for r in (self.before, self.after):
            r["candidates"][0]["writes"] = [measurement()]
        result = self.run_compare()
        self.assertEqual({i["kind"] for i in result["items"]}, {"queries", "writes"})
        self.assertEqual(exit_code(result), 0)

    def test_bad_report(self):
        for value in (None, "wrong", -1, True, float("inf"), float("nan")):
            with self.subTest(value=value):
                self.changed_time(value)
                with self.assertRaises(RehearsalError):
                    self.run_compare()
        self.changed_time(2)
        self.after["candidates"][0]["queries"].append(measurement())
        with self.assertRaises(RehearsalError):
            self.run_compare()
        self.after["candidates"][0]["queries"].pop()
        self.after["schema_version"] = 42
        with self.assertRaises(RehearsalError):
            self.run_compare()

    def test_duplicate_json_keys(self):
        path = self.root / "bad.json"
        path.write_text('{"schema_version": 1, "schema_version": 1}', encoding="utf-8")
        with self.assertRaises(RehearsalError):
            load_report(path)

    def test_cli_json_and_html(self):
        self.before["candidates"][0]["queries"][0]["name"] = "<script>name</script>"
        self.after["candidates"][0]["queries"][0]["name"] = "<script>name</script>"
        self.after["candidates"][0]["queries"][0]["candidate_plan"][0]["detail"] = "<script>plan</script>"
        self.changed_time(3)
        html = self.root / "compare.html"
        code, stdout, err = self.cli("--format", "json", "--html", html)
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertEqual(json.loads(stdout)["gate_status"], "failed")
        content = html.read_text(encoding="utf-8")
        self.assertIn("&lt;script&gt;", content)
        self.assertNotIn("<script>", content)
        self.assertEqual(self.cli("--html", html)[0], 2)
        self.assertIn("Медиана", compare_text(self.run_compare()))

    def test_cli_invalid_threshold(self):
        for value in ("-1", "inf", "nan"):
            self.assertEqual(self.cli("--threshold-pct", value)[0], 2)

    def test_real_reports_fingerprint(self):
        db = self.root / "db.sqlite"
        path = self.root / "workload.json"
        with contextlib.closing(sqlite3.connect(db)) as conn:
            conn.execute("CREATE TABLE events(account INTEGER)")
            conn.executemany("INSERT INTO events VALUES (?)", [(1,), (2,), (3,)])
            conn.commit()
        cfg = {"runs": 1, "warmup": 0, "queries": [
            {"name": "lookup", "sql": "SELECT account FROM events WHERE account = ?", "params": [1]},
        ], "candidates": [{"name": "account", "indexes": [{"name": "ix", "table": "events", "columns": ["account"]}]}]}
        path.write_text(json.dumps(cfg), encoding="utf-8")
        one = rehearse(db, load_config(path))
        two = rehearse(db, load_config(path))
        self.assertEqual(one["source_sha256"], two["source_sha256"])
        self.assertEqual(one["workload_sha256"], two["workload_sha256"])
        self.assertTrue(compare_reports(one, two)["comparable"])
        cfg["queries"][0]["params"] = [2]
        path.write_text(json.dumps(cfg), encoding="utf-8")
        three = rehearse(db, load_config(path))
        self.assertNotEqual(one["workload_sha256"], three["workload_sha256"])
        self.assertEqual(one["source_sha256"], three["source_sha256"])
        with contextlib.closing(sqlite3.connect(db)) as conn:
            conn.execute("INSERT INTO events VALUES (4)")
            conn.commit()
        four = rehearse(db, load_config(path))
        self.assertNotEqual(three["source_sha256"], four["source_sha256"])


if __name__ == "__main__":
    unittest.main()
