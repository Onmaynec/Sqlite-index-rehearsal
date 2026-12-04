import contextlib
import copy
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from indexrehearsal.cli import main
from indexrehearsal.combine import combine
from indexrehearsal.config import load_config, RehearsalError
from indexrehearsal.rank import rank_report


def addition(label, index, col):
    return {"name": label, "indexes": [{"name": index, "table": "events", "columns": [col]}]}


class CombineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "source.json"
        self.cfg = {
            "runs": 2, "warmup": 0, "timeout_ms": 1000, "max_rows": 100,
            "analyze": True,
            "queries": [{"name": "lookup", "sql": "SELECT count(*) FROM events WHERE account = ?", "params": [1]}],
            "writes": [{"name": "insert", "statements": [{"sql": "INSERT INTO events VALUES (?, ?, ?)", "params": [1001, 1, "new"]}],
                        "verify": [{"name": "count", "sql": "SELECT count(*) FROM events"}]}],
            "candidates": [addition("A", "idx_account", "account"),
                           addition("B", "idx_kind", "kind"),
                           addition("C", "idx_kind", "kind")],
        }

    def config(self, changes=None):
        data = copy.deepcopy(self.cfg)
        if changes:
            data.update(changes)
        self.path.write_text(json.dumps(data), encoding="utf-8")
        return load_config(self.path)

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(map(str, args)))
        return code, out.getvalue(), err.getvalue()

    def test_determinism_duplicates_limits_and_settings(self):
        cfg = self.config()
        result, report = combine(cfg, ["C", "B", "A"], max_members=3)
        self.assertEqual((result, report), combine(cfg, ["A", "C", "B"], max_members=3))
        self.assertEqual(report["counts"], {"included": 2, "conflict": 0, "duplicate": 2,
                                            "index_limit": 0, "variant_limit": 0})
        self.assertEqual([x["members"] for x in report["combinations"]], [["A", "B"], ["A", "C"], ["B", "C"], ["A", "B", "C"]])
        self.assertEqual(report["combinations"][1]["duplicate_of"], ["A", "B"])
        self.assertFalse(report["measured"])
        for key in cfg.keys() - {"candidates"}:
            self.assertEqual(result[key], cfg[key])
        self.assertEqual(len(result["candidates"][0]["indexes"]), 2)
        self.assertEqual(len(result["candidates"][1]["indexes"]), 1)
        self.assertEqual(len(cfg["candidates"]), 3)
        result, report = combine(cfg, ["A", "B", "C"], limit=1, max_members=2)
        self.assertEqual(report["counts"]["variant_limit"], 1)
        self.assertEqual(report["outside_member_limit"], 1)
        self.assertEqual(len(result["candidates"]), 1)
        self.assertEqual(report["combinations"][2]["status"], "variant_limit")
        result, report = combine(cfg, ["A", "B"], max_indexes=1)
        self.assertFalse(result["candidates"])
        self.assertEqual(report["counts"]["index_limit"], 1)

    def test_conflicting_changes_and_equivalent_structured_keys(self):
        a = addition("A", "idx_x", "account")
        b = addition("B", "IDX_X", "kind")
        c = {"name": "C", "drop_indexes": ["idx_x"]}
        cfg = self.config({"candidates": [a, b, c]})
        result, report = combine(cfg, ["A", "B", "C"])
        self.assertFalse(result["candidates"])
        self.assertEqual(report["counts"]["conflict"], 4)
        self.assertTrue(all("idx_x" in e["reason"] for e in report["combinations"]))
        replacement = copy.deepcopy(a)
        replacement["name"] = "D"
        replacement["drop_indexes"] = ["idx_x"]
        cfg = self.config({"candidates": [replacement, c]})
        result, report = combine(cfg, ["C", "D"])
        self.assertEqual(report["counts"]["conflict"], 1)
        eq = {"name": "E", "indexes": [{"name": "idx_x", "table": "events", "keys": [{"column": "account", "order": "ASC"}]}]}
        cfg = self.config({"candidates": [a, eq]})
        result, report = combine(cfg, ["A", "E"])
        self.assertEqual(len(result["candidates"][0]["indexes"]), 1)
        cfg = self.config({"candidates": [replacement, {**copy.deepcopy(replacement), "name": "F"}]})
        result, report = combine(cfg, ["D", "F"])
        self.assertEqual(len(result["candidates"][0]["drop_indexes"]), 1)
        self.assertEqual(len(result["candidates"][0]["indexes"]), 1)

    def test_invalid_selection_and_no_overwrite(self):
        cfg = self.config()
        for names in (["A"], ["A", "a"], ["A", "missing"]):
            with self.assertRaises(RehearsalError):
                combine(cfg, names)
        for args in ({"max_members": 5}, {"max_indexes": 17}, {"limit": 0}):
            with self.assertRaises(RehearsalError):
                combine(cfg, ["A", "B"], **args)
        original = self.path.read_bytes()
        code, _, err = self.cli("combine", self.path, "--candidate", "A", "--candidate", "B",
                                "--rehearsal-config", self.path)
        self.assertEqual(code, 2, err)
        self.assertEqual(original, self.path.read_bytes())
        out = self.root / "not-created.json"
        code, result, err = self.cli("combine", self.path, "--candidate", "A", "--candidate", "B",
                                      "--max-indexes", "1", "--rehearsal-config", out, "--format", "json")
        self.assertEqual(code, 1, err)
        self.assertEqual(json.loads(result)["counts"]["index_limit"], 1)
        self.assertFalse(out.exists())

    def test_real_rehearsal_and_rank_preserve_source(self):
        cfg = self.config()
        db = self.root / "demo.sqlite"
        with contextlib.closing(sqlite3.connect(db)) as conn:
            conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, account INTEGER, kind TEXT)")
            conn.executemany("INSERT INTO events VALUES (?, ?, ?)", [(i, i % 7, str(i % 3)) for i in range(100)])
            conn.commit()
        before = hashlib.sha256(db.read_bytes()).digest()
        out = self.root / "combinations.json"
        code, report, err = self.cli("combine", self.path, "--candidate", "A", "--candidate", "B",
                                      "--rehearsal-config", out, "--format", "json")
        self.assertEqual(code, 0, err)
        saved = load_config(out)
        for key in cfg.keys() - {"candidates"}:
            self.assertEqual(saved[key], cfg[key])
        code, measurements, err = self.cli(db, out, "--format", "json")
        self.assertEqual(code, 0, err)
        measured = json.loads(measurements)
        self.assertTrue(measured["result_match"])
        candidate = measured["candidates"][0]
        self.assertEqual(len(candidate["indexes"]), 2)
        self.assertTrue(candidate["queries"][0]["result_match"])
        self.assertTrue(candidate["writes"][0]["result_match"])
        self.assertTrue(candidate["queries"][0]["candidate_plan"])
        self.assertIn("extra_used_bytes", candidate)
        self.assertIn(candidate["name"], rank_report(measured)["frontier"])
        path = self.root / "measurements.json"
        path.write_text(measurements, encoding="utf-8")
        code, ranked, err = self.cli("rank", path, "--format", "json")
        self.assertEqual(code, 0, err)
        self.assertIn(candidate["name"], json.loads(ranked)["frontier"])
        self.assertEqual(before, hashlib.sha256(db.read_bytes()).digest())
        with contextlib.closing(sqlite3.connect(db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM events").fetchone()[0], 100)
            self.assertEqual(conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='index'").fetchone()[0], 0)
