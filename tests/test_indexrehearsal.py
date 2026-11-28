import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from indexrehearsal.cli import main
from indexrehearsal.config import RehearsalError, load_config
from indexrehearsal.engine import rehearse, row_digest, stats


class RehearsalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "test.sqlite"
        self.config = self.root / "workload.json"
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, account INTEGER, kind TEXT)")
            conn.executemany("INSERT INTO events VALUES (?, ?, ?)", ((i, i % 100, "view") for i in range(2000)))
            conn.commit()
        self.cfg = {
            "runs": 3, "warmup": 0,
            "queries": [{"name": "lookup", "sql": "SELECT id FROM events WHERE account=? ORDER BY id", "params": [12], "ordered": True}],
            "candidates": [{"name": "account", "indexes": [{"name": "ix_account", "table": "events", "columns": ["account"]}]}],
        }

    def tearDown(self):
        self.temp.cleanup()

    def write(self):
        self.config.write_text(json.dumps(self.cfg), encoding="utf-8")
        return load_config(self.config)

    def run_lab(self):
        return rehearse(self.db, self.write())

    def cli(self, *extra):
        self.write()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main([str(self.db), str(self.config), *map(str, extra)])
        return status, out.getvalue(), err.getvalue()

    def test_lookup(self):
        result = self.run_lab()
        candidate = result["candidates"][0]
        q = candidate["queries"][0]
        self.assertTrue(result["result_match"])
        self.assertEqual(q["rows"], 20)
        self.assertTrue(any("SCAN events" in p["detail"] for p in q["baseline_plan"]))
        self.assertTrue(any("ix_account" in p["detail"] for p in q["candidate_plan"]))
        self.assertGreater(candidate["extra_used_bytes"], 0)
        self.assertEqual(len(q["candidate"]["samples_ms"]), 3)

    def test_source_is_unchanged(self):
        before = self.db.read_bytes()
        self.run_lab()
        self.assertEqual(self.db.read_bytes(), before)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='index'").fetchone()[0], 0)

    def test_independent_candidates(self):
        self.cfg["candidates"].append({"name": "kind", "indexes": [{"name": "ix_kind", "table": "events", "columns": ["kind"]}]})
        result = self.run_lab()
        second = result["candidates"][1]["queries"][0]
        self.assertFalse(any("ix_account" in p["detail"] for p in second["candidate_plan"]))

    def test_partial_index(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE events SET kind='purchase' WHERE id % 2 = 0")
            conn.commit()
        self.cfg["queries"] = [
            {"name": "purchases", "sql": "SELECT id FROM events WHERE account=? AND kind='purchase'", "params": [12]},
            {"name": "all", "sql": "SELECT id FROM events WHERE account=?", "params": [12]},
        ]
        self.cfg["candidates"][0]["indexes"][0]["where"] = "kind='purchase'"
        result = self.run_lab()
        self.assertTrue(result["result_match"])
        queries = result["candidates"][0]["queries"]
        self.assertTrue(any("ix_account" in p["detail"] for p in queries[0]["candidate_plan"]))
        self.assertFalse(any("ix_account" in p["detail"] for p in queries[1]["candidate_plan"]))

    def test_drop_index_isolated(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE INDEX ix_existing ON events(account)")
            conn.commit()
        before = self.db.read_bytes()
        self.cfg["candidates"] = [
            {"name": "drop", "drop_indexes": ["IX_EXISTING"]},
            {"name": "keep", "indexes": [{"name": "ix_kind", "table": "events", "columns": ["kind"]}]},
        ]
        result = self.run_lab()
        removed, kept = result["candidates"]
        self.assertTrue(result["result_match"])
        self.assertEqual(removed["indexes"], [])
        self.assertEqual(removed["drop_indexes"], ["IX_EXISTING"])
        self.assertLess(removed["extra_used_bytes"], 0)
        self.assertTrue(any("ix_existing" in p["detail"] for p in removed["queries"][0]["baseline_plan"]))
        self.assertFalse(any("ix_existing" in p["detail"] for p in removed["queries"][0]["candidate_plan"]))
        self.assertTrue(any("ix_existing" in p["detail"] for p in kept["queries"][0]["candidate_plan"]))
        self.assertEqual(self.db.read_bytes(), before)

    def test_replace_index_with_same_name(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE INDEX ix_account ON events(kind)")
            conn.commit()
        before = self.db.read_bytes()
        self.cfg["candidates"][0]["drop_indexes"] = ["ix_account"]
        result = self.run_lab()
        self.assertTrue(result["result_match"])
        self.assertTrue(any("ix_account" in p["detail"] for p in result["candidates"][0]["queries"][0]["candidate_plan"]))
        self.assertEqual(self.db.read_bytes(), before)

    def test_missing_index_removal(self):
        self.cfg["candidates"] = [{"name": "missing", "drop_indexes": ["missing"]}]
        with self.assertRaisesRegex(RehearsalError, "index to remove does not exist"):
            self.run_lab()

    def test_invalid_index_changes(self):
        for candidate in (
            {"name": "empty"},
            {"name": "duplicate", "drop_indexes": ["ix", "IX"]},
            {"name": "auto", "drop_indexes": ["sqlite_autoindex_events_1"]},
            {"name": "wrong type", "drop_indexes": "ix"},
            {"name": "empty predicate", "indexes": [{"name": "ix", "table": "events", "columns": ["account"], "where": " "}]},
            {"name": "numeric predicate", "indexes": [{"name": "ix", "table": "events", "columns": ["account"], "where": 1}]},
        ):
            with self.subTest(candidate=candidate):
                self.cfg["candidates"] = [candidate]
                with self.assertRaises(RehearsalError):
                    self.write()

    def test_invalid_partial_predicates(self):
        for predicate in ("missing=1", "random()=1", "account=?", "account IN (SELECT account FROM events)", "account=1; DROP TABLE events"):
            with self.subTest(predicate=predicate):
                before = self.db.read_bytes()
                self.cfg["candidates"][0]["indexes"][0]["where"] = predicate
                self.assertEqual(self.cli()[0], 2)
                self.assertEqual(self.db.read_bytes(), before)

    def test_legacy_sqlite_warning(self):
        with patch("indexrehearsal.engine.create_index", side_effect=sqlite3.Warning("one statement at a time")):
            code, stdout, stderr = self.cli()
        self.assertEqual(code, 2)
        self.assertIn("one statement at a time", stderr)
        self.assertEqual(stdout, "")

    def test_quoted_index_removal(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute('CREATE INDEX "odd "" index" ON events(account)')
            conn.commit()
        self.cfg["candidates"] = [{"name": "drop", "drop_indexes": ['odd " index']}]
        self.assertTrue(self.run_lab()["result_match"])

    def test_report_index_operations(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE INDEX ix_old ON events(account)")
            conn.commit()
        candidate = self.cfg["candidates"][0]
        candidate["drop_indexes"] = ["ix_old"]
        candidate["indexes"][0]["where"] = "kind <> '<script>'"
        out = self.root / "report.html"
        code, stdout, stderr = self.cli("--html", out)
        self.assertEqual(code, 0)
        self.assertIn("Удалить: ix_old", stdout)
        self.assertIn("WHERE kind <> '<script>'", stdout)
        html = out.read_text(encoding="utf-8")
        self.assertIn("ix_old", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<script>", html)

    def test_wal_snapshot(self):
        with contextlib.closing(sqlite3.connect(self.db)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("INSERT INTO events VALUES (2000, 12, 'click')")
            writer.commit()
            self.assertEqual(self.run_lab()["candidates"][0]["queries"][0]["rows"], 21)

    def test_missing_column(self):
        self.cfg["candidates"][0]["indexes"][0]["columns"] = ["missing"]
        with self.assertRaisesRegex(RehearsalError, "unknown ordinary column"):
            self.run_lab()

    def test_identifier_quoting(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute('CREATE TABLE "odd "" table" ("a b" INTEGER)')
            conn.execute('INSERT INTO "odd "" table" VALUES (2)')
            conn.commit()
        self.cfg["queries"] = [{"name": "quoted", "sql": 'SELECT "a b" FROM "odd "" table"'}]
        self.cfg["candidates"][0]["indexes"] = [{"name": 'index "odd"', "table": 'odd " table', "columns": ["a b"]}]
        self.assertTrue(self.run_lab()["result_match"])

    def test_write_queries_denied(self):
        for sql in ("DELETE FROM events RETURNING id", "CREATE TABLE x(a)", "ATTACH DATABASE 'x.db' AS x", "PRAGMA writable_schema=ON", "SELECT load_extension('missing')", "SELECT 1; SELECT 2"):
            with self.subTest(sql=sql):
                self.cfg["queries"] = [{"name": "denied", "sql": sql}]
                self.assertEqual(self.cli()[0], 2)

    def test_missing_database(self):
        self.db.unlink()
        self.assertEqual(self.cli()[0], 2)
        self.assertFalse(self.db.exists())

    def test_duplicate_candidate(self):
        self.cfg["candidates"] *= 2
        with self.assertRaisesRegex(RehearsalError, "duplicate name"):
            self.write()

    def test_duplicate_json_keys(self):
        self.config.write_text('{"queries":[],"queries":[]}', encoding="utf-8")
        with self.assertRaisesRegex(RehearsalError, "duplicate JSON field"):
            load_config(self.config)

    def test_bool_not_integer(self):
        self.cfg["runs"] = True
        with self.assertRaises(RehearsalError):
            self.write()

    def test_row_limit(self):
        self.cfg["max_rows"] = 3
        self.assertEqual(self.cli()[0], 2)

    def test_timeout(self):
        self.cfg["timeout_ms"] = 1
        self.cfg["queries"] = [{"name": "long", "sql": "WITH RECURSIVE t(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM t WHERE x<100000000) SELECT sum(x) FROM t"}]
        self.assertEqual(self.cli()[0], 2)

    def test_result_mismatch(self):
        self.cfg["queries"] = [{"name": "nondeterministic", "sql": "SELECT random()"}]
        self.assertEqual(self.cli()[0], 1)

    def test_result_order(self):
        self.cfg["queries"] = [{"name": "order", "sql": "SELECT id FROM events INDEXED BY ix_account"}]
        self.assertEqual(self.cli()[0], 2)
        self.assertNotEqual(row_digest((1, "1")), row_digest(("1", 1)))
        self.assertNotEqual(row_digest(("ab", "c")), row_digest(("a", "bc")))
        self.assertNotEqual(row_digest((1,)), row_digest((1.0,)))

    def test_stats(self):
        self.assertEqual(stats([1, 2, 3, 4, 100])["median_ms"], 3)
        self.assertEqual(stats([1, 2, 3, 4, 100])["p95_ms"], 100)

    def test_html_json(self):
        self.cfg["queries"][0]["name"] = "<script>alert(1)</script>"
        out = self.root / "report.html"
        code, stdout, stderr = self.cli("--format", "json", "--html", out)
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(json.loads(stdout)["schema_version"], 1)
        self.assertIn("&lt;script&gt;", out.read_text(encoding="utf-8"))
        self.assertNotIn("<script>", out.read_text(encoding="utf-8"))
        self.assertEqual(self.cli("--html", out)[0], 2)

    def test_protect_database_sidecar(self):
        destination = Path(str(self.db) + "-wal")
        self.assertEqual(self.cli("--html", destination)[0], 2)
        self.assertFalse(destination.exists())


if __name__ == "__main__":
    unittest.main()
