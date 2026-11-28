import contextlib
import copy
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from indexrehearsal.audit import audit
from indexrehearsal.cli import main
from indexrehearsal.compare import compare_reports
from indexrehearsal.config import RehearsalError, load_config
from indexrehearsal.engine import create_index, rehearse
from indexrehearsal.render import render_html, text


class IndexKeyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "data.sqlite"
        self.config = self.root / "workload.json"
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE events(id INTEGER PRIMARY KEY, account INTEGER, label TEXT, active INTEGER)")
            conn.executemany("INSERT INTO events VALUES (?, ?, ?, ?)",
                             ((i, i % 40, "Label" + str(i % 200), i % 2) for i in range(2000)))
            conn.commit()
        self.index = {"name": "ix", "table": "events", "keys": [{"column": "account"}]}
        self.cfg = {
            "runs": 1, "warmup": 0, "analyze": False,
            "queries": [{"name": "lookup", "sql": "SELECT id FROM events WHERE account = ?", "params": [12]}],
            "candidates": [{"name": "keys", "indexes": [self.index]}],
        }

    def tearDown(self):
        self.temp.cleanup()

    def load(self):
        self.config.write_text(json.dumps(self.cfg), encoding="utf-8")
        return load_config(self.config)

    def run_lab(self):
        return rehearse(self.db, self.load())

    def cli(self, *args):
        self.config.write_text(json.dumps(self.cfg), encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main([str(self.db), str(self.config), *map(str, args)])
        return code, out.getvalue(), err.getvalue()

    def query(self, sql, params=None, ordered=False):
        self.cfg["queries"] = [{"name": "lookup", "sql": sql, "params": params or [], "ordered": ordered}]

    def check_plans(self):
        report = self.run_lab()
        self.assertTrue(report["result_match"])
        query = report["candidates"][0]["queries"][0]
        self.assertIn("ix", " ".join(row["detail"] for row in query["candidate_plan"]))
        return query, report

    def test_mixed_sort_directions(self):
        self.index["keys"] = [{"column": "account", "order": "ASC"}, {"column": "id", "order": "DESC"}]
        self.query("SELECT account,id FROM events ORDER BY account ASC,id DESC LIMIT 60", ordered=True)
        query, report = self.check_plans()
        self.assertTrue(any("TEMP B-TREE" in p["detail"] for p in query["baseline_plan"]))
        self.assertFalse(any("TEMP B-TREE" in p["detail"] for p in query["candidate_plan"]))
        self.assertEqual(report["candidates"][0]["indexes"][0]["keys"], self.index["keys"])

    def test_nocase_search(self):
        self.index["keys"] = [{"column": "label", "collation": "NOCASE"}]
        self.query("SELECT id FROM events WHERE label COLLATE NOCASE = ?", ["LABEL15"])
        query, _ = self.check_plans()
        self.assertEqual(query["rows"], 10)

    def test_rtrim_and_desc(self):
        self.index["keys"] = [{"column": "label", "collation": "RTRIM", "order": "DESC"}]
        self.query("SELECT id FROM events WHERE label COLLATE RTRIM = ?", ["Label15 "])
        query, _ = self.check_plans()
        self.assertEqual(query["rows"], 10)

    def test_expression_search(self):
        self.index["keys"] = [{"expression": "lower(label)"}]
        self.query("SELECT id FROM events WHERE lower(label) = ?", ["label15"])
        query, report = self.check_plans()
        self.assertEqual(query["rows"], 10)
        self.assertIn("(lower(label))", text(report))

    def test_partial_expression_index(self):
        self.index["keys"] = [{"expression": "lower(label)", "collation": "NOCASE"}]
        self.index["where"] = "active = 1"
        self.query("SELECT id FROM events WHERE active=1 AND lower(label) COLLATE NOCASE = ?", ["LABEL15"])
        query, _ = self.check_plans()
        self.assertEqual(query["rows"], 10)

    def test_expression_and_column_combination(self):
        self.index["keys"] = [{"column": "account"}, {"expression": "length(label)", "order": "DESC"}, {"column": "id"}]
        self.query("SELECT id FROM events WHERE account=? ORDER BY length(label) DESC,id", [12], True)
        query, _ = self.check_plans()
        self.assertFalse(any("TEMP B-TREE" in p["detail"] for p in query["candidate_plan"]))

    def test_legacy_and_structured_candidates(self):
        self.cfg["candidates"].append({"name": "old", "indexes": [
            {"name": "ix", "table": "events", "columns": ["account"]}
        ]})
        before = self.db.read_bytes()
        report = self.run_lab()
        self.assertTrue(report["result_match"])
        self.assertEqual(report["candidates"][1]["indexes"][0]["columns"], ["account"])
        self.assertEqual(self.db.read_bytes(), before)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='index'").fetchone()[0], 0)

    def test_structured_write_workload(self):
        if sqlite3.sqlite_version_info < (3, 37, 0):
            self.skipTest("write workloads require SQLite 3.37")
        self.index["keys"] = [{"expression": "lower(label)"}, {"column": "account", "order": "DESC"}]
        self.cfg["writes"] = [{
            "name": "write", "statements": [
                {"sql": "INSERT INTO events VALUES (2000, 12, 'ABC', 1)"},
                {"sql": "UPDATE events SET label='XYZ' WHERE id=2000"},
                {"sql": "DELETE FROM events WHERE id=1"},
            ], "verify": [
                {"name": "result", "sql": "SELECT id,label FROM events WHERE lower(label)='xyz'"},
                {"name": "count", "sql": "SELECT count(*) FROM events"},
            ]
        }]
        before = self.db.read_bytes()
        report = self.run_lab()
        self.assertTrue(report["result_match"])
        self.assertTrue(report["candidates"][0]["writes"][0]["result_match"])
        self.assertEqual(self.db.read_bytes(), before)

    def test_native_catalog_and_audit(self):
        self.index["keys"] = [{"column": "label", "collation": "NOCASE", "order": "DESC"},
                              {"expression": "length(label)"}]
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            create_index(conn, self.index)
            conn.commit()
            keys = [row for row in conn.execute("PRAGMA index_xinfo(ix)") if row[5]]
        self.assertEqual((keys[0][2], keys[0][3], keys[0][4]), ("label", 1, "NOCASE"))
        self.assertEqual(keys[1][1], -2)
        if sqlite3.sqlite_version_info >= (3, 37, 0):
            result = audit(self.db)
            self.assertFalse(result["indexes"][0]["comparable"])
            self.assertEqual(result["recommendations"], [])

    def test_quoted_identifiers_and_literals(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute('CREATE TABLE "odd "" table" ("a b" TEXT, "x]y" INT, "z""z" INT)')
            conn.execute('INSERT INTO "odd "" table" VALUES (?, 2, 3)', ("a;--/*'x",))
            conn.commit()
        self.index.update(table='odd " table', name='ix "odd"', keys=[
            {"expression": "replace([a b], ';--/*''', '')"},
            {"column": "x]y", "order": "DESC"},
            {"expression": '"z""z" + 1'},
        ])
        self.query('SELECT "a b" FROM "odd "" table"')
        self.assertTrue(self.run_lab()["result_match"])

    def test_valid_nested_expression(self):
        self.index["keys"] = [{"expression": "substr(lower(label), 1, 5) || ';--/*)('"}]
        self.query("SELECT id FROM events WHERE substr(lower(label), 1, 5) || ';--/*)(' = ?", ["label;--/*)("])
        self.assertTrue(self.run_lab()["result_match"])

    def test_invalid_key_shapes(self):
        for keys in (
            [], "account", [None], [{"order": "ASC"}],
            [{"column": "account", "expression": "account"}],
            [{"column": "account", "order": "DESC; DROP TABLE events"}],
            [{"column": "account", "order": None}],
            [{"column": "account", "collation": 1}],
            [{"column": "account", "collation": ""}],
            [{"column": "account", "unknown": True}],
            [{"column": "account"}] * 33,
        ):
            with self.subTest(keys=keys):
                self.index["keys"] = keys
                with self.assertRaises(RehearsalError):
                    self.load()

    def test_both_or_neither_index_formats(self):
        self.index["columns"] = ["account"]
        with self.assertRaises(RehearsalError):
            self.load()
        del self.index["columns"]
        del self.index["keys"]
        with self.assertRaises(RehearsalError):
            self.load()

    def test_reject_expression_injection(self):
        before = self.db.read_bytes()
        for expression in (
            "", " ", 1, "x\x00y", "x" * 10001,
            "account, id", "account) , id --", "(account",
            "account); DROP TABLE events; --", "account; SELECT 1",
            "account /* comment */", "account -- comment",
            "account /*", "account*/", "'unclosed", '"unclosed', "`unclosed", "[unclosed",
        ):
            with self.subTest(expression=expression):
                self.index["keys"] = [{"expression": expression}]
                with self.assertRaises(RehearsalError):
                    self.load()
                self.assertEqual(self.cli()[0], 2)
                self.assertEqual(self.db.read_bytes(), before)

    def test_sqlite_rejects_invalid_expressions(self):
        before = self.db.read_bytes()
        for expression in ("missing", "random()", "?", "(SELECT account FROM events)", "account +", "sum(account)"):
            with self.subTest(expression=expression):
                self.index["keys"] = [{"expression": expression}]
                self.assertEqual(self.cli()[0], 2)
                self.assertEqual(self.db.read_bytes(), before)

    def test_unknown_column_and_collation(self):
        for key in ({"column": "missing"}, {"column": "account", "collation": "missing"},
                    {"column": "account", "collation": 'NOCASE"); DROP TABLE events; --'}):
            with self.subTest(key=key):
                self.index["keys"] = [key]
                self.assertEqual(self.cli()[0], 2)

    def test_where_cannot_execute_additional_statement(self):
        self.index["keys"] = [{"expression": "lower(label)"}]
        self.index["where"] = "active=1; DROP TABLE events"
        before = self.db.read_bytes()
        self.assertEqual(self.cli()[0], 2)
        self.assertEqual(self.db.read_bytes(), before)

    def test_declared_collation_is_preserved(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE words(label TEXT COLLATE NOCASE)")
            conn.execute("INSERT INTO words VALUES ('ABC')")
            conn.commit()
        self.index.update(table="words", keys=[{"column": "label"}])
        self.query("SELECT label FROM words WHERE label=?", ["abc"])
        report = self.run_lab()
        self.assertTrue(report["result_match"])
        self.assertEqual(report["candidates"][0]["queries"][0]["rows"], 1)

    def test_direct_index_creation_validates_expression(self):
        self.index["keys"] = [{"expression": "account), id); DROP TABLE events; --"}]
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            with self.assertRaises(RehearsalError):
                create_index(conn, self.index)
            self.assertEqual(conn.execute("SELECT count(*) FROM events").fetchone()[0], 2000)

    def test_render_and_json_escape_new_keys(self):
        self.index["keys"] = [{"expression": "label || '<script>'", "order": "DESC"}]
        html_path = self.root / "report.html"
        code, stdout, stderr = self.cli("--format", "json", "--html", html_path)
        self.assertEqual(code, 0, stderr)
        report = json.loads(stdout)
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["candidates"][0]["indexes"][0]["keys"], self.index["keys"])
        html = html_path.read_text(encoding="utf-8")
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<script>", html)
        self.assertIn("DESC", render_html(report))
        self.assertIn("DESC", text(report))

    def test_compare_detects_key_changes(self):
        report = self.run_lab()
        after = copy.deepcopy(report)
        result = compare_reports(report, after)
        self.assertTrue(result["comparable"])
        after["candidates"][0]["indexes"][0]["keys"][0]["order"] = "DESC"
        changed = compare_reports(report, after)
        self.assertFalse(changed["comparable"])
        self.assertIn("indexes_different", [w["code"] for w in changed["warnings"]])


if __name__ == "__main__":
    unittest.main()
