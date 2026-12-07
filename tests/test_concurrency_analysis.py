"""Deterministic analysis fixtures plus a real round-trip regression."""
import contextlib
import copy
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from indexrehearsal.cli import main
from indexrehearsal.concurrency import aggregate, run_concurrency, definition_sha256
from indexrehearsal.concurrency_analysis import compare_concurrency, rank_concurrency, summarize_candidate
from indexrehearsal.concurrency_analysis_cli import comparison_html, rank_html, rank_text
from indexrehearsal.concurrency_validation import load_concurrency_report, validate_concurrency_report
from indexrehearsal.config import RehearsalError, validate_config
from indexrehearsal.html_report import CSP, SCRIPT


def make_run(read=2.0, write=3.0, elapsed=20.0, active=("read", "write")):
    workers = []
    for kind, ms in (("read", read), ("write", write)):
        if kind not in active:
            continue
        ops = [{"scenario": i % 2 if kind == "read" else 0, "ms": ms, "status": "ok",
                **({"changes": [2]} if kind == "write" else {})} for i in range(4)]
        workers.append({"kind": kind, "worker": 1, "operations": ops})
    return {"elapsed_ms": elapsed, "workers": workers, "summary": aggregate(workers, elapsed),
            "wal_bytes": 4096,
            "checkpoint": {"busy": 0, "log_frames": 4, "checkpointed_frames": 4, "ms": .5}}


def check(group, name):
    return {"group": group, "name": name, "baseline_rows": 2, "candidate_rows": 2,
            "baseline_stable": True, "candidate_stable": True, "baseline_error": None,
            "candidate_error": None, "match": True}


def fixture(*, specs=None, active=("read", "write"), legacy=False, rounds=3):
    specs = specs or [("fast", 1.0, 1.5, 10.0, 0), ("slow", 4.0, 6.0, 40.0, 4096)]
    candidates = []
    for name, read, write, elapsed, size in specs:
        candidate = {"name": name, "warnings": [], "result_match": True, "rounds": []}
        if not legacy:
            candidate.update(definition_sha256="b" * 64, baseline_used_bytes=8192, candidate_used_bytes=8192 + size)
        for i in range(rounds):
            checks = ([check("read", "a"), check("read", "b")] if "read" in active else [])
            if "write" in active:
                checks.append(check("write:inc", "final"))
            candidate["rounds"].append({"round": i + 1,
                "order": "baseline_first" if i % 2 == 0 else "candidate_first",
                "baseline": make_run(active=active), "candidate": make_run(read, write, elapsed, active),
                "all_operations_succeeded": True, "changes_match": True, "checks": checks,
                "stable_across_rounds": True, "result_match": True})
        candidates.append(candidate)
    return {"report_type": "concurrency", "schema_version": 1 if legacy else 2, "concurrency_method_version": 1,
            "tool_version": "1.1.0" if legacy else "1.2.0", "sqlite_version": "3.45.0", "database": "db.sqlite",
            "source_sha256": "a" * 64, "workload_sha256": "c" * 64,
            "environment": {"python": "3.12.0", "system": "test", "release": "test", "machine": "test"},
            "settings": {"readers": int("read" in active), "writers": int("write" in active), "operations": 4,
                         "rounds": rounds, "journal": "WAL", "synchronous": "NORMAL", "busy_timeout_ms": 1000,
                         "wal_autocheckpoint": 1000, "timeout_ms": 5000, "max_rows": 100, "analyze": False},
            "scenarios": {"read": ["a", "b"], "write": ["inc"]},
            "preparation": {"copy_ms": 3.0, "logical_copy_bytes": 100, "methods": {"backup": 1}},
            "complete": True, "result_match": True, "candidates": candidates}


def fail_round(report, kind="busy"):
    c = report["candidates"][0]
    row = c["rounds"][0]
    run = row["candidate"]
    worker = next(w for w in run["workers"] if w["kind"] == "write")
    op = worker["operations"][0]
    op["status"] = kind
    del op["changes"]
    run["summary"] = aggregate(run["workers"], run["elapsed_ms"])
    row.update(all_operations_succeeded=False, changes_match=False, stable_across_rounds=False, result_match=False)
    c["result_match"] = report["result_match"] = False


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        self.report = fixture()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(map(str, args)))
        return code, out.getvalue(), err.getvalue()

    def save(self, report, filename="report.json"):
        path = self.root / filename
        path.write_text(json.dumps(report), encoding="utf-8")
        return path

    def test_validate_round_trip_and_legacy(self):
        for report in (self.report, fixture(legacy=True), fixture(active=("write",)), fixture(active=("read",))):
            self.assertIs(validate_concurrency_report(report), report)
            self.assertEqual(load_concurrency_report(self.save(report)), report)

    def test_reject_forged_summaries_and_flags(self):
        for change in (
            lambda r: r["candidates"][0]["rounds"][0]["candidate"]["summary"]["read"].update(ok=3),
            lambda r: r["candidates"][0]["rounds"][0].update(changes_match=False),
            lambda r: r["candidates"][0].update(result_match=False),
            lambda r: r.update(result_match=False),
            lambda r: r["candidates"][0]["rounds"][0]["checks"][0].update(candidate_rows=3),
            lambda r: r["candidates"][0]["rounds"][1]["checks"][0].update(baseline_rows=3, candidate_rows=3),
            lambda r: r["candidates"][0]["rounds"][0]["checks"][0].update(baseline_stable=False),
            lambda r: r["candidates"][0]["rounds"][0]["candidate"]["summary"]["read"].update(attempted=True),
        ):
            report = copy.deepcopy(self.report)
            change(report)
            with self.subTest(change=change), self.assertRaises(RehearsalError):
                validate_concurrency_report(report)

    def test_reject_invalid_samples_workers_and_schedules(self):
        for change in (
            lambda run: run["workers"][0]["operations"][0].update(scenario=1),
            lambda run: run["workers"][0]["operations"][0].update(ms=float("nan")),
            lambda run: run["workers"][0]["operations"][0].update(ms=-1),
            lambda run: run["workers"][0]["operations"][0].update(changes=[1]),
            lambda run: run["workers"][1]["operations"][0].update(changes=[1, 2]),
            lambda run: run["workers"][1]["operations"][0].update(changes=[True]),
            lambda run: run["workers"][0]["operations"][0].update(status=[]),
            lambda run: run["workers"][0].update(worker=2),
            lambda run: run["workers"][0]["operations"].pop(),
            lambda run: run["workers"].append(run["workers"][0]),
            lambda run: run.update(elapsed_ms=0),
            lambda run: run.update(checkpoint=None),
        ):
            report = copy.deepcopy(self.report)
            change(report["candidates"][0]["rounds"][0]["candidate"])
            with self.subTest(change=change), self.assertRaises(RehearsalError):
                validate_concurrency_report(report)

    def test_reject_impossible_worker_elapsed_even_with_valid_summary(self):
        report = copy.deepcopy(self.report)
        run = report["candidates"][0]["rounds"][0]["candidate"]
        for op in run["workers"][0]["operations"]:
            op["ms"] = 5
        run["summary"] = aggregate(run["workers"], run["elapsed_ms"])
        with self.assertRaisesRegex(RehearsalError, "суммарная длительность"):
            validate_concurrency_report(report)

    def test_reject_invalid_metadata_and_limits(self):
        for change in (
            lambda r: r.update(complete=False), lambda r: r.update(schema_version=True),
            lambda r: r.update(workload_sha256="bad"), lambda r: r.update(report_type="rank"),
            lambda r: r["settings"].update(readers=9), lambda r: r["settings"].update(readers=0, writers=0),
            lambda r: r["settings"].update(readers=8, writers=8, operations=1000, rounds=10),
            lambda r: r["settings"].update(busy_timeout_ms=999999),
            lambda r: r["settings"].update(journal="DELETE"),
            lambda r: r["scenarios"].update(read=["A", "a"]),
            lambda r: r["candidates"][1].update(name="FAST"),
            lambda r: r["candidates"][1].update(baseline_used_bytes=1),
            lambda r: r["candidates"][0].update(definition_sha256=""),
            lambda r: r["candidates"][0]["rounds"][0].update(order="candidate_first"),
            lambda r: r["candidates"][0]["rounds"][0]["checks"].pop(),
        ):
            report = copy.deepcopy(self.report)
            change(report)
            with self.subTest(change=change), self.assertRaises(RehearsalError):
                validate_concurrency_report(report)

    def test_json_duplicate_nonfinite_size(self):
        path = self.root / "bad.json"
        for raw in ('{"a":1,"a":2}', '{"a":NaN}'):
            path.write_text(raw)
            with self.assertRaises(RehearsalError):
                load_concurrency_report(path)
        path.write_text("x" * 32)
        with patch("indexrehearsal.concurrency_validation.MAX_REPORT_BYTES", 16), self.assertRaises(RehearsalError):
            load_concurrency_report(path)

    def test_aggregate_pooled_scenarios_and_paired(self):
        report = self.report
        c = report["candidates"][0]
        # One slower candidate round: ratio median != ratio of pooled rates.
        run = c["rounds"][0]["candidate"]
        run["elapsed_ms"] = 40.0
        run["summary"] = aggregate(run["workers"], 40.0)
        data = summarize_candidate(report, c)
        first = data["groups"][0]
        self.assertEqual(first["candidate"]["attempted"], 12)
        self.assertEqual(first["candidate"]["operations_per_second"], 200)
        self.assertEqual(first["paired_ratios"]["operations_per_second"]["samples"], [.5, 2.0, 2.0])
        self.assertEqual(first["paired_ratios"]["operations_per_second"]["median"], 2)
        self.assertEqual(first["paired_ratios"]["operations_per_second"]["min"], .5)
        self.assertEqual(data["groups"][1]["candidate"]["attempted"], 6)
        self.assertEqual(data["groups"][1]["candidate"]["operations_per_second"], 100)
        self.assertEqual(data["wal"]["candidate"]["wal_bytes"]["max"], 4096)
        self.assertEqual(data["extra_used_bytes"], 0)

    def test_compare_identical(self):
        result = compare_concurrency(self.report, self.report)
        self.assertEqual(result["gate_status"], "passed")
        self.assertTrue(result["comparable"] and result["checks_match"])
        self.assertEqual(result["regression_count"], 0)
        self.assertEqual(result["candidates"][0]["groups"][0]["metrics"]["p95_ms"]["change_pct"], 0)

    def test_compare_changed_conditions_fail_closed(self):
        for change in (
            lambda r: r.update(source_sha256="d"*64), lambda r: r.update(workload_sha256="e"*64),
            lambda r: r.update(sqlite_version="3.46.0"),
            lambda r: r["environment"].update(machine="other"),
            lambda r: r["settings"].update(busy_timeout_ms=4),
            lambda r: r["candidates"][0].update(definition_sha256="f"*64),
            lambda r: r["candidates"].reverse(),
            lambda r: r["candidates"].pop(),
        ):
            after = copy.deepcopy(self.report)
            change(after)
            with self.subTest(change=change):
                result = compare_concurrency(self.report, after)
                self.assertEqual(result["gate_status"], "incomparable")
                self.assertEqual(result["regression_count"], 0)
        self.assertEqual(compare_concurrency(fixture(legacy=True), self.report)["gate_status"], "incomparable")

    def test_compare_regression_and_relative_normalization(self):
        after = fixture(specs=[("fast", 2, 3, 20, 0), ("slow", 4, 6, 40, 4096)])
        result = compare_concurrency(self.report, after, relative_threshold_pct=10)
        self.assertEqual(result["gate_status"], "failed")
        group = result["candidates"][0]["groups"][0]
        self.assertIn("operations_per_second", group["regressions"])
        self.assertIn("p95_ms", group["regressions"])
        self.assertIn("relative_p99_ms", group["regressions"])
        self.assertEqual(group["metrics"]["operations_per_second"]["change_pct"], -50)
        self.assertEqual(group["metrics"]["p95_ms"]["relative_change_pct"], 100)

    def test_compare_small_absolute_change_not_regression(self):
        before = fixture(specs=[("fast", .01, .01, 10, 0)])
        after = fixture(specs=[("fast", .02, .02, 10, 0)])
        self.assertEqual(compare_concurrency(before, after)["gate_status"], "passed")

    def test_cross_counts_and_failure(self):
        after = copy.deepcopy(self.report)
        for r in after["candidates"][0]["rounds"]:
            r["checks"][0].update(baseline_rows=3, candidate_rows=3)
        result = compare_concurrency(self.report, after)
        self.assertEqual(result["gate_status"], "failed")
        self.assertFalse(result["checks_match"])
        fail_round(after)
        self.assertFalse(validate_concurrency_report(after)["result_match"])
        self.assertEqual(compare_concurrency(self.report, after)["gate_status"], "failed")

    def test_undefined_latency_and_thresholds(self):
        after = fixture(specs=[("fast", 0, 0, 10, 0), ("slow", 4, 6, 40, 4096)])
        self.assertEqual(compare_concurrency(self.report, after)["gate_status"], "incomparable")
        for kwargs in ({"throughput_loss_pct": 101}, {"p95_growth_pct": float("inf")}, {"min_growth_ms": -1}):
            with self.assertRaises(RehearsalError):
                compare_concurrency(self.report, after, **kwargs)
        for kwargs in ({"noise_pct": 101}, {"max_throughput_loss_pct": 101}, {"max_extra_bytes": True}):
            with self.assertRaises(RehearsalError):
                rank_concurrency(self.report, **kwargs)

    def test_rank_frontier_baseline_and_recommendation(self):
        result = rank_concurrency(self.report)
        self.assertEqual(result["frontier"], ["fast"])
        self.assertEqual(result["recommended_candidates"], ["fast"])
        self.assertFalse(result["baseline"]["frontier"])
        self.assertIn("baseline", result["variants"][1]["dominated_by"])
        self.assertEqual(rank_concurrency(fixture(rounds=2))["recommended_candidates"], [])
        self.assertNotIn("extra_used_bytes", rank_concurrency(fixture(legacy=True))["objectives"])

    def test_rank_tradeoff_constraints_and_failed_attempts(self):
        report = fixture(specs=[("fast", 1, 1.5, 10, 4096), ("slow", 4, 6, 40, 0)])
        result = rank_concurrency(report)
        self.assertEqual(result["frontier"], ["fast"])
        self.assertTrue(result["baseline"]["frontier"])
        self.assertFalse(result["recommended_candidates"])
        self.assertEqual(rank_concurrency(report, max_extra_bytes=0)["frontier"], [])
        self.assertEqual(rank_concurrency(report, max_p95_growth_pct=0)["frontier"], ["fast"])
        self.assertEqual(rank_concurrency(report, max_throughput_loss_pct=0)["frontier"], ["fast"])
        fail_round(report)
        self.assertEqual(rank_concurrency(report)["frontier"], [])
        self.assertEqual(rank_concurrency(fixture(legacy=True), max_extra_bytes=0)["frontier"], [])

    def test_rank_size_savings_and_active_groups(self):
        report = fixture(specs=[("small", 2, 3, 20, -4096)], active=("read",))
        result = rank_concurrency(report, max_extra_bytes=-1)
        self.assertEqual(result["frontier"], ["small"])
        self.assertFalse(result["baseline"]["eligible"])
        self.assertEqual(result["objectives"], ["read_operations_per_second", "read_p95_ms", "extra_used_bytes"])

    def test_rank_delete_and_escaped_output(self):
        report = fixture(specs=[("<script>bad</script>", 1, 1.5, 10, 0)])
        report["settings"].update(journal="DELETE", wal_autocheckpoint=None)
        for r in report["candidates"][0]["rounds"]:
            for side in ("baseline", "candidate"):
                r[side].update(wal_bytes=0, checkpoint=None)
        ranking = rank_concurrency(report)
        self.assertIsNone(ranking["variants"][0]["wal"])
        for markup in (rank_html(ranking), comparison_html(compare_concurrency(report, report))):
            self.assertIn(CSP, markup)
            self.assertIn(SCRIPT, markup)
            self.assertNotIn("<script>bad</script>", markup)
            self.assertIn("&lt;script&gt;bad", markup)
        self.assertIn("Парето", rank_text(ranking))

    def test_cli_and_diagnostics(self):
        path = self.save(self.report)
        html = self.root / "rank.html"
        code, stdout, stderr = self.cli("validate", path, "--kind", "concurrency", "--format", "json")
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(json.loads(stdout)["kind"], "concurrency")
        code, stdout, stderr = self.cli("concurrency-rank", path, "--html", html, "--format", "json")
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(json.loads(stdout)["frontier"], ["fast"])
        self.assertTrue(html.exists())
        code, stdout, stderr = self.cli("concurrency-compare", path, path, "--format", "json")
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(json.loads(stdout)["gate_status"], "passed")
        code, _, _ = self.cli("concurrency-rank", path, "--html", path)
        self.assertEqual(code, 2)
        code, _, _ = self.cli("concurrency-rank", path, "--max-extra-bytes", "-1")
        self.assertEqual(code, 1)
        code, stdout, _ = self.cli("concurrency-compare", path, self.save(fixture(legacy=True), "legacy.json"))
        self.assertEqual(code, 2)
        self.assertIn("Несопоставимо", stdout)

    def test_real_report_new_definition_fingerprint_and_source(self):
        db = self.root / "source.sqlite"
        with sqlite3.connect(db) as conn:
            conn.executescript("CREATE TABLE t(id INTEGER PRIMARY KEY, x INT); INSERT INTO t(x) VALUES(1),(2);")
        conn.close()
        before = db.read_bytes()
        cfg = validate_config({"queries": [{"name": "q", "sql": "SELECT x FROM t ORDER BY id", "ordered": True}],
            "writes": [{"name": "inc", "statements": [{"sql": "UPDATE t SET x=x+1"}],
                        "verify": [{"name": "final", "sql": "SELECT x FROM t ORDER BY id", "ordered": True}]}],
            "candidates": [{"name": "index", "indexes": [{"name": "ix", "table": "t", "columns": ["x"]}]}]})
        report = run_concurrency(db, cfg, {"readers": 1, "writers": 1, "operations": 2, "rounds": 2})
        self.assertTrue(report["result_match"])
        self.assertEqual(report["schema_version"], 2)
        candidate = report["candidates"][0]
        self.assertEqual(candidate["definition_sha256"], definition_sha256(cfg["candidates"][0]))
        self.assertGreater(candidate["candidate_used_bytes"], candidate["baseline_used_bytes"])
        self.assertEqual(validate_concurrency_report(report), report)
        self.assertEqual(compare_concurrency(report, report)["gate_status"], "passed")
        self.assertEqual(db.read_bytes(), before)
        cfg["candidates"][0]["indexes"][0]["name"] = "other"
        self.assertNotEqual(candidate["definition_sha256"], definition_sha256(cfg["candidates"][0]))


if __name__ == "__main__":
    unittest.main()
