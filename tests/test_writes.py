import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from indexrehearsal.cli import main
from indexrehearsal.config import RehearsalError, load_config
from indexrehearsal.engine import rehearse
from indexrehearsal.render import render_html, text


@unittest.skipIf(sqlite3.sqlite_version_info < (3, 37, 0), "SQLite table_list required")
class WriteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "input.sqlite"
        self.path = self.root / "workload.json"
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE events(id INTEGER PRIMARY KEY, account INTEGER, kind TEXT)")
            conn.executemany("INSERT INTO events VALUES (?,?,?)", ((i, i % 5, "view") for i in range(30)))
            conn.commit()
        self.cfg = {
            "runs": 3, "warmup": 1,
            "candidates": [{"name": "account", "indexes": [
                {"name": "ix_account", "table": "events", "columns": ["account"]},
            ]}],
            "writes": [{
                "name": "batch",
                "statements": [
                    {"sql": "INSERT INTO events VALUES (?, ?, ?)", "params": [999, 1, "secret-value"]},
                    {"sql": "UPDATE events SET account=? WHERE id=?", "params": [2, 999]},
                    {"sql": "DELETE FROM events WHERE id=?", "params": [0]},
                ],
                "verify": [{"name": "state", "sql": "SELECT * FROM events ORDER BY id", "ordered": True}],
            }],
        }

    def tearDown(self):
        self.temp.cleanup()

    def config(self):
        self.path.write_text(json.dumps(self.cfg), encoding="utf-8")
        return load_config(self.path)

    def run_lab(self):
        return rehearse(self.db, self.config())

    def cli(self, *args):
        self.config()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main([str(self.db), str(self.path), *map(str, args)])
        return status, out.getvalue(), err.getvalue()

    def test_write_only_reset_and_source_unchanged(self):
        before = self.db.read_bytes()
        result = self.run_lab()
        self.assertTrue(result["result_match"])
        candidate = result["candidates"][0]
        self.assertEqual(candidate["queries"], [])
        write = candidate["writes"][0]
        self.assertEqual(write["baseline_changes"], [1, 1, 1])
        self.assertEqual(write["candidate_changes"], [1, 1, 1])
        self.assertEqual(write["verification"][0]["rows"], 30)
        self.assertEqual(write["verification"][0]["candidate_rows"], 30)
        self.assertTrue(write["baseline_stable"])
        self.assertTrue(write["candidate_stable"])
        self.assertEqual(len(write["baseline"]["samples_ms"]), 3)
        self.assertEqual(len(write["candidate"]["samples_ms"]), 3)
        self.assertGreater(write["slowdown"], 0)
        self.assertEqual(self.db.read_bytes(), before)

    def test_mixed_and_independent_workloads(self):
        self.cfg["queries"] = [{"name": "count", "sql": "SELECT count(*) FROM events"}]
        self.cfg["writes"].append(dict(self.cfg["writes"][0], name="another batch"))
        self.cfg["candidates"].append({"name": "kind", "indexes": [{"name": "ix_kind", "table": "events", "columns": ["kind"]}]})
        result = self.run_lab()
        self.assertTrue(result["result_match"])
        for candidate in result["candidates"]:
            self.assertEqual(len(candidate["queries"]), 1)
            self.assertEqual(len(candidate["writes"]), 2)
            self.assertEqual(candidate["writes"][1]["baseline_changes"], [1, 1, 1])

    def test_verification_mismatch_changes_exit_code(self):
        self.cfg["writes"][0]["statements"] = [{"sql": "UPDATE events SET kind=hex(randomblob(16)) WHERE id=1"}]
        self.assertEqual(self.cli()[0], 1)

    def test_write_timeout(self):
        self.cfg["timeout_ms"] = 1
        self.cfg["writes"][0]["statements"] = [{
            "sql": "WITH RECURSIVE n(x) AS (VALUES(1000) UNION ALL SELECT x+1 FROM n WHERE x<1000000) INSERT INTO events SELECT x, 1, 'view' FROM n",
        }]
        before = self.db.read_bytes()
        self.assertEqual(self.cli()[0], 2)
        self.assertEqual(self.db.read_bytes(), before)

    def test_virtual_and_shadow_tables_denied(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            try:
                conn.execute("CREATE VIRTUAL TABLE search USING fts5(value)")
            except sqlite3.OperationalError:
                self.skipTest("FTS5 unavailable")
            conn.commit()
        for sql in ("INSERT INTO search VALUES ('test')", "DELETE FROM search_data"):
            with self.subTest(sql=sql):
                self.cfg["writes"][0]["statements"] = [{"sql": sql}]
                self.assertEqual(self.cli()[0], 2)

    def test_unique_index_removal_changes_affected_rows(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE UNIQUE INDEX ix_unique ON events(kind, id)")
            conn.execute("CREATE TABLE items(code TEXT)")
            conn.execute("INSERT INTO items VALUES ('existing')")
            conn.execute("CREATE UNIQUE INDEX ix_code ON items(code)")
            conn.commit()
        self.cfg["candidates"] = [{"name": "drop", "drop_indexes": ["ix_code"]}]
        self.cfg["writes"][0]["statements"] = [{"sql": "INSERT OR IGNORE INTO items VALUES ('existing')"}]
        self.cfg["writes"][0]["verify"] = [{"name": "constant", "sql": "SELECT 1"}]
        result = self.run_lab()
        write = result["candidates"][0]["writes"][0]
        self.assertEqual(write["baseline_changes"], [0])
        self.assertEqual(write["candidate_changes"], [1])
        self.assertFalse(write["changes_match"])
        self.assertFalse(result["result_match"])

    def test_final_state_mismatch_with_equal_change_counts(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, code TEXT)")
            conn.execute("INSERT INTO items VALUES (1, 'existing')")
            conn.execute("CREATE UNIQUE INDEX ix_code ON items(code)")
            conn.commit()
        self.cfg["candidates"] = [{"name": "drop", "drop_indexes": ["ix_code"]}]
        self.cfg["writes"][0]["statements"] = [{"sql": "INSERT OR REPLACE INTO items VALUES (2, 'existing')"}]
        self.cfg["writes"][0]["verify"] = [{"name": "state", "sql": "SELECT * FROM items"}]
        result = self.run_lab()
        write = result["candidates"][0]["writes"][0]
        self.assertTrue(write["changes_match"])
        self.assertFalse(write["verification"][0]["result_match"])
        self.assertFalse(result["result_match"])

    def test_wal_snapshot_for_writes(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("INSERT INTO events VALUES (500, 3, 'view')")
            conn.commit()
            self.cfg["writes"][0]["statements"] = [{"sql": "DELETE FROM events WHERE id=500"}]
            result = self.run_lab()
            self.assertTrue(result["result_match"])
            self.assertEqual(result["candidates"][0]["writes"][0]["baseline_changes"], [1])
            self.assertEqual(conn.execute("SELECT count(*) FROM events WHERE id=500").fetchone()[0], 1)

    def test_reject_unsafe_and_non_dml(self):
        for sql in (
            "ATTACH DATABASE 'outside.sqlite' AS x", "PRAGMA journal_mode=WAL",
            "CREATE TABLE forbidden(x)", "DROP TABLE events", "COMMIT", "ROLLBACK",
            "SAVEPOINT a", "SELECT 1", "UPDATE events SET account=1 RETURNING id",
            "SELECT load_extension('missing')", "UPDATE sqlite_schema SET name='x'",
            "DELETE FROM events; SELECT 1", "EXPLAIN DELETE FROM events",
        ):
            with self.subTest(sql=sql):
                before = self.db.read_bytes()
                self.cfg["writes"][0]["statements"] = [{"sql": sql}]
                self.assertEqual(self.cli()[0], 2)
                self.assertEqual(self.db.read_bytes(), before)

    def test_failed_batch_does_not_change_source(self):
        before = self.db.read_bytes()
        self.cfg["writes"][0]["statements"].append({"sql": "INSERT INTO events VALUES (999, 7, 'duplicate')"})
        self.assertEqual(self.cli()[0], 2)
        self.assertEqual(self.db.read_bytes(), before)

    def test_foreign_keys_and_triggers(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE children(id INTEGER PRIMARY KEY AUTOINCREMENT, event_id INTEGER REFERENCES events(id) ON DELETE CASCADE)")
            conn.execute("CREATE TABLE audit(event_id INTEGER)")
            conn.execute("CREATE TRIGGER log_delete AFTER DELETE ON events BEGIN INSERT INTO audit VALUES (old.id); END")
            conn.execute("INSERT INTO children(event_id) VALUES (1)")
            conn.commit()
        self.cfg["writes"][0]["statements"] = [
            {"sql": "INSERT INTO children(event_id) VALUES (2)"},
            {"sql": "DELETE FROM events WHERE id=1"},
        ]
        self.cfg["writes"][0]["verify"] = [
            {"name": "children", "sql": "SELECT id, event_id FROM children"},
            {"name": "audit", "sql": "SELECT event_id FROM audit"},
        ]
        result = self.run_lab()
        self.assertTrue(result["result_match"])
        write = result["candidates"][0]["writes"][0]
        self.assertEqual(write["baseline_changes"], [1, 3])
        self.assertEqual([q["rows"] for q in write["verification"]], [1, 1])

    def test_foreign_key_violation(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE children(event_id INTEGER REFERENCES events(id))")
            conn.commit()
        self.cfg["writes"][0]["statements"] = [{"sql": "INSERT INTO children VALUES (9999)"}]
        self.assertEqual(self.cli()[0], 2)

    def test_verification_is_read_only(self):
        self.cfg["writes"][0]["verify"] = [{"name": "bad", "sql": "DELETE FROM events RETURNING id"}]
        self.assertEqual(self.cli()[0], 2)

    def test_verification_row_limit(self):
        self.cfg["max_rows"] = 1
        self.assertEqual(self.cli()[0], 2)

    def test_invalid_config(self):
        for changes in (
            {"writes": []},
            {"writes": [{"name": "empty", "statements": [], "verify": []}]},
            {"writes": [{"name": "no check", "statements": [{"sql": "DELETE FROM events"}], "verify": []}]},
            {"writes": self.cfg["writes"] * 2},
        ):
            with self.subTest(changes=changes):
                original = self.cfg
                self.cfg = dict(original, **changes)
                with self.assertRaises(RehearsalError):
                    self.config()
                self.cfg = original

    def test_html_and_text_report(self):
        self.cfg["writes"][0]["name"] = "<script>write</script>"
        self.cfg["writes"][0]["verify"][0]["name"] = "<script>check</script>"
        report = self.run_lab()
        html = render_html(report)
        summary = text(report)
        self.assertIn("Запись", summary)
        self.assertIn("Запись", html)
        self.assertIn("&lt;script&gt;write&lt;/script&gt;", html)
        self.assertIn("&lt;script&gt;check&lt;/script&gt;", html)
        self.assertNotIn("<script>", html)
        self.assertNotIn("secret-value", html)
        self.assertNotIn("secret-value", summary)

    def test_json_report_does_not_expose_parameters(self):
        code, stdout, _ = self.cli("--format", "json")
        self.assertEqual(code, 0)
        report = json.loads(stdout)
        self.assertNotIn("secret-value", stdout)
        self.assertNotIn("INSERT INTO", stdout)
        self.assertTrue(report["candidates"][0]["writes"][0]["result_match"])


if __name__ == "__main__":
    unittest.main()
