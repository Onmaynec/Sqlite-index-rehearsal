import contextlib
import copy
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from indexrehearsal.cli import main
from indexrehearsal.config import RehearsalError, load_config
from indexrehearsal.engine import rehearse
from indexrehearsal.rank import rank_report
from indexrehearsal.rank_render import rank_html, rank_text


def measurement(name, baseline=10, candidate=5, match=True):
    return {"name": name, "result_match": match,
            "baseline": {"median_ms": baseline, "p95_ms": baseline * 2},
            "candidate": {"median_ms": candidate, "p95_ms": candidate * 2}}


def variant(name, read=5, write=12, size=100, baseline=10):
    return {"name": name, "indexes": [], "extra_used_bytes": size,
            "queries": [measurement("lookup", baseline, read)],
            "writes": [measurement("insert", 10, write)]}


def report(*variants):
    return {"schema_version": 1, "sqlite_version": "3.40.0", "database": "sample.sqlite",
            "settings": {"runs": 7, "warmup": 2, "timeout_ms": 5000, "max_rows": 100000, "analyze": True},
            "result_match": all(i["result_match"] for v in variants for k in ("queries", "writes") for i in v[k]),
            "candidates": list(variants)}


class RankTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def cli(self, data, *args):
        source = self.root / "report.json"
        source.write_text(json.dumps(data), encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["rank", str(source), *map(str, args)])
        return code, out.getvalue(), err.getvalue()

    def test_pareto_equal_tradeoff_and_dominated(self):
        a = variant("a", read=2, write=15, size=100)
        b = variant("b", read=4, write=11, size=80)
        c = variant("c", read=5, write=12, size=90)
        d = variant("d", read=8, write=11, size=80, baseline=20)
        result = rank_report(report(d, c, b, a))
        self.assertEqual(result["frontier"], ["a", "b", "d"])
        self.assertEqual(result["eligible_count"], 4)
        self.assertEqual(result["variants"][2]["dominated_by"], ["b", "d"])
        self.assertEqual(result["variants"][2]["status"], "dominated")
        self.assertEqual(result["variants"][3]["queries"]["median"]["mean_ratio"], 0.4)

    def test_worst_not_mean_and_p95_independent(self):
        a = variant("a")
        a["queries"].append(measurement("slow", 10, 11))
        a["queries"][0]["candidate"]["p95_ms"] = 50
        result = rank_report(report(a), max_read_slowdown_pct=10, max_write_slowdown_pct=20)
        self.assertEqual(result["frontier"], ["a"])
        group = result["variants"][0]["queries"]
        self.assertAlmostEqual(group["median"]["mean_ratio"], 0.8)
        self.assertEqual(group["median"]["worst_name"], "slow")
        self.assertAlmostEqual(group["median"]["worst_change_pct"], 10)
        self.assertEqual(group["p95"]["worst_name"], "lookup")
        self.assertAlmostEqual(group["p95"]["worst_change_pct"], 150)
        result = rank_report(report(a), max_read_slowdown_pct=9)
        self.assertEqual(result["frontier"], [])
        self.assertEqual(result["variants"][0]["reasons"][0]["code"], "slowdown_limit")

    def test_signed_size_and_combined_limits(self):
        a = variant("a", size=-4096, write=10)
        b = variant("b", size=0, write=12)
        result = rank_report(report(a, b), max_extra_bytes=-4096, max_write_slowdown_pct=0)
        self.assertEqual(result["frontier"], ["a"])
        self.assertEqual({r["code"] for r in result["variants"][1]["reasons"]}, {"size_limit", "slowdown_limit"})

    def test_mismatches_exclude_only_failing_variant(self):
        a, b = variant("a"), variant("b")
        a["queries"][0]["result_match"] = False
        result = rank_report(report(a, b))
        self.assertEqual(result["frontier"], ["b"])
        self.assertFalse(result["source_result_match"])
        self.assertEqual(result["variants"][0]["reasons"][0]["code"], "result_mismatch")

    def test_write_checks_and_stability(self):
        for field in ("changes_match", "baseline_stable", "candidate_stable", "verification"):
            with self.subTest(field=field):
                a, b = variant("a"), variant("b")
                a["writes"][0][field] = [{"name": "check", "result_match": False}] if field == "verification" else False
                result = rank_report(report(a, b))
                self.assertEqual(result["frontier"], ["b"])
                self.assertFalse(result["variants"][0]["writes"]["items"][0]["result_match"])
                self.assertTrue(result["warnings"])

    def test_unattributed_mismatch_fails_closed(self):
        data = report(variant("a"), variant("b"))
        data["result_match"] = False
        result = rank_report(data)
        self.assertEqual(result["frontier"], [])
        self.assertTrue(result["warnings"])
        self.assertIn("unattributed_mismatch", [r["code"] for r in result["variants"][0]["reasons"]])

    def test_missing_coverage_not_silently_averaged(self):
        a, b = variant("a"), variant("b")
        a["queries"].append(measurement("second"))
        result = rank_report(report(a, b))
        self.assertEqual(result["frontier"], ["a"])
        self.assertEqual(result["variants"][1]["queries"]["missing"], ["second"])
        self.assertIsNone(result["variants"][1]["queries"]["median"])
        self.assertEqual(result["variants"][1]["reasons"][0]["code"], "missing_items")

    def test_unknown_timing_or_size_excludes(self):
        a, b, c, d = map(variant, ("a", "b", "c", "d"))
        a["queries"][0]["baseline"]["median_ms"] = 0
        b["writes"][0]["candidate"].update(median_ms=0, p95_ms=0)
        c.pop("extra_used_bytes")
        result = rank_report(report(a, b, c, d))
        self.assertEqual(result["frontier"], ["d"])
        self.assertIsNone(result["variants"][0]["queries"]["median"])
        self.assertIsNotNone(result["variants"][0]["queries"]["p95"])
        self.assertEqual([v["reasons"][0]["code"] for v in result["variants"][:3]],
                         ["unknown_time", "unknown_time", "unknown_size"])
        json.dumps(result, allow_nan=False)

    def test_extreme_ratio_is_unknown(self):
        a = variant("a")
        a["queries"][0]["baseline"]["median_ms"] = 1e-300
        a["queries"][0]["candidate"].update(median_ms=1e300, p95_ms=1e300)
        result = rank_report(report(a))
        self.assertEqual(result["frontier"], [])
        json.dumps(result, allow_nan=False)

    def test_absent_kind_is_not_an_objective(self):
        for absent, constraint in (("writes", "max_write_slowdown_pct"), ("queries", "max_read_slowdown_pct")):
            with self.subTest(absent=absent):
                a = variant("a")
                a[absent] = []
                result = rank_report(report(a))
                self.assertEqual(len(result["objectives"]), 2)
                self.assertNotIn(absent + "_median_mean_ratio", result["objectives"])
                self.assertEqual(result["frontier"], ["a"])
                self.assertIsNone(result["variants"][0][absent]["median"])
                self.assertEqual(rank_report(report(a), **{constraint: 100})["frontier"], [])

    def test_read_write_same_name(self):
        a = variant("a")
        a["writes"][0]["name"] = "lookup"
        result = rank_report(report(a))
        self.assertEqual(result["coverage"], {"queries": ["lookup"], "writes": ["lookup"]})
        self.assertEqual(len(result["objectives"]), 3)

    def test_invalid_inputs(self):
        for value in (-1, float("inf"), float("nan"), True, "10"):
            with self.subTest(value=value), self.assertRaises(RehearsalError):
                rank_report(report(variant("a")), max_read_slowdown_pct=value)
        with self.assertRaises(RehearsalError):
            rank_report(report(variant("a")), max_extra_bytes=2.5)
        a = variant("a")
        a["writes"][0]["baseline_stable"] = "false"
        with self.assertRaises(RehearsalError):
            rank_report(report(a))

    def test_order_and_no_mutation(self):
        a, b = variant("a"), variant("b")
        a["queries"].append(measurement("another"))
        b["queries"].append(measurement("another"))
        data = report(a, b)
        snapshot = copy.deepcopy(data)
        result = rank_report(data)
        self.assertEqual(data, snapshot)
        data["candidates"].reverse()
        a["queries"].reverse()
        self.assertEqual(result, rank_report(data))

    def test_html_and_terminal_escape(self):
        a = variant("<script>alert(1)</script>\x1b")
        a["queries"][0]["name"] = "<img src=x>"
        result = rank_report(report(a))
        html = rank_html(result)
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("&lt;img src=x&gt;", html)
        self.assertNotIn("\x1b", rank_text(result))
        self.assertIn("\\x1b", rank_text(result))

    def test_cli_json_html_and_exit_codes(self):
        data = report(variant("a"))
        html = self.root / "rank.html"
        code, out, err = self.cli(data, "--format", "json", "--html", html)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["report_type"], "rank")
        self.assertIn("Граница Парето", html.read_text(encoding="utf-8"))
        previous = html.read_bytes()
        self.assertEqual(self.cli(data, "--html", html)[0], 2)
        self.assertEqual(html.read_bytes(), previous)
        self.assertEqual(self.cli(data, "--max-extra-bytes", "0")[0], 1)
        self.assertEqual(self.cli(data, "--max-read-slowdown-pct", "nan")[0], 2)
        self.assertEqual(self.cli({"schema_version": 1, "report_type": "rank"})[0], 2)

    def test_actual_rehearsal_saved_report(self):
        database = self.root / "db.sqlite"
        with contextlib.closing(sqlite3.connect(database)) as conn:
            conn.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, value INTEGER)")
            conn.executemany("INSERT INTO t(value) VALUES (?)", ((i % 10,) for i in range(120)))
            conn.commit()
        config = self.root / "config.json"
        config.write_text(json.dumps({"runs": 2, "warmup": 0,
            "queries": [{"name": "q", "sql": "SELECT count(*) FROM t WHERE value = 3"}],
            "writes": [{"name": "w", "statements": [{"sql": "INSERT INTO t(value) VALUES (3)"}],
                        "verify": [{"name": "v", "sql": "SELECT count(*) FROM t"}]}],
            "candidates": [{"name": "value", "indexes": [{"name": "ix", "table": "t", "columns": ["value"]}]}]}),
            encoding="utf-8")
        before = database.read_bytes()
        data = rehearse(database, load_config(config))
        self.assertEqual(database.read_bytes(), before)
        code, out, err = self.cli(data, "--format", "json")
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        self.assertEqual(result["frontier"], ["value"])
        self.assertEqual(result["coverage"], {"queries": ["q"], "writes": ["w"]})
        self.assertEqual(database.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
