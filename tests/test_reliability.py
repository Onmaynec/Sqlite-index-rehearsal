"""Regression cases for the 0.9.1 reliability patch."""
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
from indexrehearsal.compare import compare_reports, exit_code
from indexrehearsal.config import RehearsalError, load_config
from indexrehearsal.engine import create_index, deadline, rehearse, strict_fragment, verify_result
from indexrehearsal.rank import rank_report
from indexrehearsal.report_validation import validate_report


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "source.sqlite"
        self.path = self.root / "workload.json"
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, value TEXT)")
            conn.executemany("INSERT INTO t VALUES (?, ?)", [(1, "secret-data"), (2, "other")])
            conn.commit()
        self.raw = {
            "runs": 1, "warmup": 0, "analyze": False,
            "queries": [{"name": "read", "sql": "SELECT value FROM t ORDER BY id", "ordered": True}],
            "candidates": [{"name": "test", "indexes": [{"name": "ix", "table": "t", "columns": ["value"]}]}],
        }

    def config(self):
        self.path.write_text(json.dumps(self.raw), encoding="utf-8")
        return load_config(self.path)

    def report(self, **kwargs):
        return rehearse(self.db, self.config(), **kwargs)

    def write_workload(self):
        self.raw["writes"] = [{"name": "write", "statements": [{"sql": "UPDATE t SET value='new' WHERE id=2"}],
                              "verify": [{"name": "state", "sql": "SELECT * FROM t ORDER BY id", "ordered": True}]}]

    def test_compare_different_counts_same_input(self):
        one = self.report()
        two = copy.deepcopy(one)
        two["candidates"][0]["queries"][0].update(rows=999, candidate_rows=999)
        result = compare_reports(one, two)
        self.assertEqual(exit_code(result), 1)
        self.assertEqual(result["items"][0]["cross_result_status"], "mismatch")
        self.assertIn("cross_result_mismatch", {w["code"] for w in result["warnings"]})

    def test_compare_counts_only_not_content_proof(self):
        one = self.report()
        result = compare_reports(one, one)
        self.assertEqual(exit_code(result), 0)
        self.assertEqual(result["items"][0]["cross_result_status"], "counts_only")
        self.assertIn("cross_results_partial", {w["code"] for w in result["warnings"]})
        self.assertNotIn("result_fingerprints", one["candidates"][0]["queries"][0])

    def test_changed_input_does_not_claim_result_regression(self):
        one = self.report()
        two = copy.deepcopy(one)
        two["workload_sha256"] = "0" * 64
        two["candidates"][0]["queries"][0].update(rows=999, candidate_rows=999)
        result = compare_reports(one, two, allow_incomparable=True)
        self.assertEqual(exit_code(result), 0)
        self.assertEqual(result["items"][0]["cross_result_status"], "unknown")

    def test_keyed_fingerprints_detect_same_count_different_content(self):
        key = b"k" * 32  # deterministic fixture; real key is random
        one = self.report(result_key=key)
        two = self.report(result_key=key)
        first = one["candidates"][0]["queries"][0]
        second = two["candidates"][0]["queries"][0]
        self.assertEqual(first["result_fingerprints"], second["result_fingerprints"])
        self.assertEqual(compare_reports(one, two)["items"][0]["cross_result_status"], "matched")
        self.assertNotIn("secret-data", json.dumps(one))
        self.assertNotIn(key.decode(), json.dumps(one))
        second["result_fingerprints"] = {"baseline": "f" * 64, "candidate": "f" * 64}
        result = compare_reports(one, two)
        self.assertEqual(exit_code(result), 1)
        self.assertEqual(result["items"][0]["cross_result_status"], "mismatch")

    def test_result_key_mismatch_blocks_gate(self):
        one = self.report(result_key=b"a" * 32)
        two = self.report(result_key=b"b" * 32)
        result = compare_reports(one, two)
        self.assertEqual(exit_code(result), 2)
        self.assertIn("result_keys_different", {w["code"] for w in result["warnings"]})
        self.assertNotEqual(one["result_key_id"], two["result_key_id"])

    def test_cli_key_file_exact_length(self):
        self.config()
        key = self.root / "key"
        key.write_bytes(b"x" * 32)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main([str(self.db), str(self.path), "--result-key-file", str(key),
                                   "--format", "json"]), 0)
        self.assertIn("result_key_id", json.loads(output.getvalue()))
        for invalid in (b"", b"x" * 31, b"x" * 33):
            key.write_bytes(invalid)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main([str(self.db), str(self.path), "--result-key-file", str(key)]), 2)

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 37, 0), "SQLite table_list required")
    def test_write_fingerprints_and_counts(self):
        self.write_workload()
        one = self.report(result_key=b"k" * 32)
        two = copy.deepcopy(one)
        check = two["candidates"][0]["writes"][0]["verification"][0]
        self.assertIn("result_fingerprints", check)
        self.assertEqual(exit_code(compare_reports(one, two)), 0)
        check["result_fingerprints"] = {"baseline": "f" * 64, "candidate": "f" * 64}
        self.assertEqual(exit_code(compare_reports(one, two)), 1)
        two = copy.deepcopy(one)
        two["candidates"][0]["writes"][0].update(baseline_changes=[2], candidate_changes=[2])
        self.assertEqual(exit_code(compare_reports(one, two)), 1)

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 37, 0), "SQLite table_list required")
    def test_shared_write_invariants(self):
        self.write_workload()
        one = self.report()
        for field in ("changes_match", "baseline_stable", "candidate_stable", "verification", "candidate_changes"):
            with self.subTest(field=field):
                two = copy.deepcopy(one)
                write = two["candidates"][0]["writes"][0]
                if field == "verification":
                    write[field][0]["result_match"] = False
                elif field == "candidate_changes":
                    write[field] = [999]
                else:
                    write[field] = False
                self.assertEqual(exit_code(compare_reports(one, two)), 1)
                self.assertEqual(rank_report(two)["frontier"], [])

    def test_shared_read_result_invariants(self):
        one = self.report()
        two = copy.deepcopy(one)
        two["candidates"][0]["queries"][0]["candidate_rows"] = 999
        self.assertEqual(exit_code(compare_reports(one, two)), 1)
        self.assertEqual(rank_report(two)["frontier"], [])

    def test_invalid_statistics_and_report_structures(self):
        data = self.report()
        for mutation in (
            lambda item: item["candidate"].update(p95_ms=0, median_ms=1),
            lambda item: item["candidate"].update(min_ms=1, median_ms=0),
            lambda item: item["candidate"].update(samples_ms=[]),
            lambda item: item["candidate"].update(samples_ms=[-1]),
            lambda item: item["candidate"].update(samples_ms=[1000000]),
            lambda item: item.update(rows=-1),
            lambda item: item.update(ordered="yes"),
        ):
            with self.subTest(mutation=mutation):
                bad = copy.deepcopy(data)
                mutation(bad["candidates"][0]["queries"][0])
                with self.assertRaises(RehearsalError):
                    rank_report(bad)
                with self.assertRaises(RehearsalError):
                    compare_reports(data, bad)
        bad = copy.deepcopy(data)
        bad["candidates"][0]["indexes"] = [None]
        with self.assertRaises(RehearsalError):
            validate_report(bad)
        bad = copy.deepcopy(data)
        bad["candidates"][0]["queries"][0]["result_fingerprints"] = {}
        with self.assertRaises(RehearsalError):
            validate_report(bad)

    def test_deadline_postcheck_even_without_sql_instructions(self):
        with contextlib.closing(sqlite3.connect(":memory:")) as conn:
            with patch("indexrehearsal.engine.time.monotonic", side_effect=[0, 0, 0.1]):
                with self.assertRaisesRegex(RehearsalError, "timed out"):
                    with deadline(conn, 1):
                        pass
            self.assertEqual(conn.execute("SELECT 1").fetchone(), (1,))

    def test_expensive_single_instruction_timeout(self):
        with contextlib.closing(sqlite3.connect(":memory:")) as conn:
            with self.assertRaisesRegex(RehearsalError, "timed out"):
                verify_result(conn, {"name": "blob", "sql": "SELECT randomblob(20000000)",
                                     "params": [], "ordered": False},
                              {"timeout_ms": 1, "max_rows": 1})

    def test_dqs_unknown_column_and_predicate_rejected(self):
        for spec in ({"keys": [{"expression": '"nonexistent"'}]},
                     {"columns": ["value"], "where": '"nonexistent" = 1'}):
            with self.subTest(spec=spec):
                self.raw["candidates"][0]["indexes"] = [dict(spec, name="ix", table="t")]
                before = self.db.read_bytes()
                with self.assertRaises(RehearsalError):
                    self.report()
                self.assertEqual(self.db.read_bytes(), before)

    def test_legacy_quote_normalization(self):
        # Python 3.10/3.11 may not offer SQLITE_DBCONFIG_DQS_DDL.
        expression = """replace("a""b", '"double"', '') /* "comment" */"""
        self.assertEqual(strict_fragment(expression), """replace(`a"b`, '"double"', '') /* "comment" */""")
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            with patch("indexrehearsal.engine.sqlite3.SQLITE_DBCONFIG_DQS_DDL", None, create=True):
                with self.assertRaises(sqlite3.Error):
                    create_index(conn, {"name": "bad", "table": "t", "keys": [{"expression": '"missing"'}]})
                create_index(conn, {"name": "good", "table": "t", "keys": [{"expression": 'lower("value")'}]})
                self.assertIsNotNone(conn.execute("SELECT sql FROM sqlite_schema WHERE name='good'").fetchone())

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 37, 0), "SQLite table_list required")
    def test_shadow_index_create_and_drop_denied(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            try:
                conn.execute("CREATE VIRTUAL TABLE f USING fts5(body)")
            except sqlite3.Error:
                self.skipTest("FTS5 not available")
            conn.execute("CREATE INDEX old_shadow ON f_content(c0)")
            conn.commit()
        before = self.db.read_bytes()
        for candidate in (
            {"name": "shadow", "indexes": [{"name": "new_shadow", "table": "f_content", "columns": ["c0"]}]},
            {"name": "shadow", "drop_indexes": ["old_shadow"]},
        ):
            with self.subTest(candidate=candidate):
                self.raw["candidates"] = [candidate]
                with self.assertRaisesRegex(RehearsalError, "unsupported"):
                    self.report()
                self.assertEqual(self.db.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
