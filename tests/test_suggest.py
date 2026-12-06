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
from indexrehearsal.suggest import next_index_name, plan_uses_index, suggest, suggestion_config, trial_index
from indexrehearsal.suggest_render import suggest_html, suggest_text


@unittest.skipIf(sqlite3.sqlite_version_info < (3, 37, 0), "SQLite 3.37 required")
class SuggestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "events.sqlite"
        self.workload_file = self.root / "workload.json"
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE events(id INTEGER PRIMARY KEY, account INTEGER, kind TEXT, payload TEXT)")
            conn.executemany("INSERT INTO events VALUES (?, ?, ?, ?)",
                             ((i, i % 100, ("a", "b", "c")[i % 3], str(i)) for i in range(3000)))
            conn.commit()
        self.raw = {"runs": 1, "warmup": 0, "analyze": False,
                    "queries": [{"name": "lookup", "sql": "SELECT id FROM events WHERE account = ?", "params": [12]}]}

    def tearDown(self):
        self.temp.cleanup()

    def sql(self, script):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.executescript(script)
            conn.commit()

    def workload(self):
        self.workload_file.write_text(json.dumps(self.raw), encoding="utf-8")
        return load_config(self.workload_file, require_candidates=False)

    def report(self, **kwargs):
        return suggest(self.db, self.workload(), **kwargs)

    def cli(self, *args):
        self.workload()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["suggest", str(self.db), str(self.workload_file), *map(str, args)])
        return code, out.getvalue(), err.getvalue()

    @staticmethod
    def keys(report):
        return [tuple(key["column"] for key in item["index"]["keys"]) for item in report["suggestions"]]

    def test_single_column_and_read_only_source(self):
        before = self.db.read_bytes()
        r = self.report()
        self.assertEqual(self.keys(r), [("account",)])
        self.assertEqual(r["probed"], 1)
        self.assertEqual(r["status"]["selected"], 1)
        self.assertEqual(r["queries"][0]["tables"], [{"table": "events", "columns": ["account"]}])
        item = r["suggestions"][0]
        self.assertTrue(item["evidence"][0]["search"])
        self.assertIn(item["index"]["name"], item["evidence"][0]["candidate_plan"][0]["detail"])
        self.assertEqual(self.db.read_bytes(), before)

    def test_composite_candidates_and_isolation(self):
        self.raw["queries"][0]["sql"] = "SELECT id FROM events WHERE account=? AND kind=?"
        self.raw["queries"][0]["params"] = [12, "a"]
        self.raw["analyze"] = True
        r = self.report()
        self.assertIn(("account", "kind"), self.keys(r))
        self.assertIn(("kind", "account"), self.keys(r))
        all_names = {item["index"]["name"] for item in r["suggestions"]}
        for item in r["suggestions"]:
            details = " ".join(row["detail"] for query in item["evidence"] for row in query["candidate_plan"])
            self.assertIn(item["index"]["name"], details)
            self.assertTrue(all(name not in details for name in all_names - {item["index"]["name"]}))
        self.assertEqual(self.report()["suggestions"], r["suggestions"])

    def test_sort_evidence(self):
        self.raw["queries"] = [{"name": "sort", "sql": "SELECT account FROM events ORDER BY account LIMIT 10", "ordered": True}]
        r = self.report()
        self.assertTrue(r["suggestions"])
        self.assertGreater(r["suggestions"][0]["sort_delta"], 0)

    def test_existing_prefix_excluded(self):
        self.sql("CREATE INDEX existing ON events(account, kind)")
        r = self.report()
        self.assertEqual(r["status"]["covered"], 1)
        self.assertEqual(r["suggestions"], [])

    def test_existing_unique_index_excluded(self):
        self.sql("CREATE UNIQUE INDEX existing ON events(payload)")
        self.raw["queries"][0] = {"name": "payload", "sql": "SELECT id FROM events WHERE payload=?", "params": ["1"]}
        r = self.report()
        self.assertEqual(r["status"]["covered"], 1)

    def test_existing_direction_is_not_assumed_equivalent(self):
        self.sql("CREATE INDEX existing ON events(account DESC)")
        r = self.report()
        self.assertEqual(r["status"]["covered"], 0)
        self.assertEqual(r["probed"], 1)

    def test_collation_matches_declared_column(self):
        self.sql("""
            CREATE TABLE words(value TEXT COLLATE NOCASE);
            INSERT INTO words VALUES('Test');
            CREATE INDEX existing ON words(value COLLATE BINARY);
        """)
        self.raw["queries"] = [{"name": "words", "sql": "SELECT value FROM words WHERE value=?", "params": ["test"]}]
        r = self.report()
        self.assertEqual(r["status"]["covered"], 0)
        self.assertEqual(self.keys(r), [("value",)])

    def test_partial_and_expression_not_full_prefix(self):
        self.sql("CREATE INDEX partial_idx ON events(account) WHERE kind='a'; CREATE INDEX expr_idx ON events(account+0)")
        r = self.report()
        self.assertEqual(r["status"]["covered"], 0)
        self.assertEqual(self.keys(r), [("account",)])

    def test_join_cte_view_authorizer(self):
        self.sql("""
            CREATE TABLE accounts(id INTEGER PRIMARY KEY, name TEXT);
            INSERT INTO accounts VALUES(12, 'test');
            CREATE VIEW active_events AS SELECT account, kind FROM events;
        """)
        self.raw["queries"] = [{
            "name": "joined",
            "sql": "WITH e AS (SELECT account, kind FROM active_events WHERE kind=?) SELECT a.name FROM e JOIN accounts a ON a.id=e.account WHERE a.name=?",
            "params": ["a", "test"],
        }]
        r = self.report()
        referenced = {item["table"]: item["columns"] for item in r["queries"][0]["tables"]}
        self.assertEqual(referenced, {"accounts": ["name"], "events": ["account", "kind"]})
        self.assertTrue(r["suggestions"])

    def test_select_literal_does_not_match_column(self):
        self.raw["queries"] = [{"name": "literal", "sql": "SELECT 'account', count(*) FROM events"}]
        r = self.report()
        self.assertEqual(r["available"], 0)
        self.assertEqual(r["suggestions"], [])

    def test_no_runtime_execution(self):
        self.raw["queries"] = [{"name": "not executed", "sql": "SELECT abs(-9223372036854775808) FROM events WHERE account=12"}]
        self.assertEqual(self.keys(self.report()), [("account",)])

    def test_no_redundant_rowid_alias(self):
        self.raw["queries"] = [{"name": "pk", "sql": "SELECT id FROM events WHERE id=12"}]
        self.assertEqual(self.report()["available"], 0)

    def test_without_rowid_primary_key(self):
        self.sql("CREATE TABLE wr(a TEXT,b INTEGER,c TEXT,PRIMARY KEY(a,b)) WITHOUT ROWID")
        self.raw["queries"] = [{"name": "wr", "sql": "SELECT a FROM wr WHERE a='x'"}]
        r = self.report()
        self.assertEqual(r["status"]["covered"], 1)
        self.assertFalse(r["suggestions"])

    def test_generated_column_suggested(self):
        self.sql("CREATE TABLE derived(a INTEGER, b INTEGER GENERATED ALWAYS AS (a+1) STORED); INSERT INTO derived(a) VALUES (1),(2)")
        self.raw["queries"] = [{"name": "generated", "sql": "SELECT b FROM derived WHERE b=2"}]
        r = self.report()
        self.assertEqual(r["available"], 1)
        self.assertEqual(self.keys(r), [("b",)])
        self.assertTrue(rehearse(self.db, suggestion_config(r, self.workload()))["result_match"])

    def test_virtual_and_shadow_tables_excluded(self):
        try:
            self.sql("CREATE VIRTUAL TABLE search USING fts5(content)")
        except sqlite3.OperationalError:
            self.skipTest("FTS5 unavailable")
        self.raw["queries"] = [{"name": "shadow", "sql": "SELECT id,block FROM search_data"}]
        self.assertEqual(self.report()["available"], 0)

    def test_limits_and_truncation(self):
        self.sql("CREATE TABLE wide(" + ", ".join(f"c{i} INTEGER" for i in range(10)) + ")")
        self.raw["queries"] = [{"name": "wide", "sql": "SELECT * FROM wide WHERE c0=1"}]
        r = self.report(probe_limit=2, limit=1)
        self.assertEqual(r["available"], 64)
        self.assertEqual(r["probed"], 2)
        self.assertEqual(r["truncated_groups"], 1)
        self.assertLessEqual(len(r["suggestions"]), 1)
        self.assertIn("непроверенной", suggest_text(r))
        single = self.report(probe_limit=1, max_key_columns=1)
        self.assertEqual(single["available"], 8)
        for flags in (("--limit", "0"), ("--probe-limit", "65"), ("--max-key-columns", "5")):
            if flags[0] == "--max-key-columns":
                with self.assertRaises(SystemExit):
                    self.cli(*flags)
            else:
                self.assertEqual(self.cli(*flags)[0], 2)

    def test_export_roundtrip_and_write_workload(self):
        self.raw["writes"] = [{
            "name": "write", "statements": [{"sql": "INSERT INTO events VALUES(3000,12,'a','new')"}],
            "verify": [{"name": "check", "sql": "SELECT id FROM events WHERE account=12"}],
        }]
        export = self.root / "generated.json"
        html = self.root / "report.html"
        code, output, err = self.cli("--rehearsal-config", export, "--html", html, "--format", "json")
        self.assertEqual(code, 0, err)
        r = json.loads(output)
        self.assertEqual(r["report_type"], "suggest")
        self.assertFalse(r["performance_measured"])
        self.assertEqual(len(r["workload_sha256"]), 64)
        self.assertEqual(len(r["source_sha256"]), 64)
        self.assertIn("SELECT", self.workload_file.read_text(encoding="utf-8"))
        cfg = load_config(export)
        self.assertEqual(len(cfg["candidates"]), 1)
        self.assertEqual(cfg["writes"], self.workload()["writes"])
        self.assertTrue(rehearse(self.db, cfg)["result_match"])
        self.assertIn("Index Rehearsal", html.read_text(encoding="utf-8"))

    def test_empty_export_no_file(self):
        self.raw["queries"] = [{"name": "scalar", "sql": "SELECT 1"}]
        report = self.report()
        with self.assertRaises(RehearsalError):
            suggestion_config(report, self.workload())
        destination = self.root / "generated.json"
        self.assertEqual(self.cli("--rehearsal-config", destination)[0], 2)
        self.assertFalse(destination.exists())

    def test_write_only_workload_rejected(self):
        self.raw = {"writes": [{"name": "write", "statements": [{"sql": "DELETE FROM events"}],
                                "verify": [{"name": "check", "sql": "SELECT count(*) FROM events"}]}]}
        self.assertEqual(self.cli()[0], 2)

    def test_unsafe_statements_rejected(self):
        before = self.db.read_bytes()
        for sql in ("DELETE FROM events", "ATTACH DATABASE 'no.sqlite' AS test", "SELECT load_extension('x')",
                    "SELECT 1; DROP TABLE events", "SELECT x FROM missing"):
            with self.subTest(sql=sql):
                self.raw["queries"] = [{"name": "denied", "sql": sql}]
                code, _, err = self.cli()
                self.assertEqual(code, 2, err)
                self.assertEqual(self.db.read_bytes(), before)

    def test_reserved_output_paths(self):
        for flags in (
            ("--html", self.db),
            ("--html", str(self.db) + "-wal"),
            ("--rehearsal-config", self.workload_file),
            ("--html", self.root / "same", "--rehearsal-config", self.root / "same"),
        ):
            with self.subTest(flags=flags):
                self.assertEqual(self.cli(*flags)[0], 2)
        self.assertFalse((self.root / "same").exists())

    def test_quoted_table_column_and_html(self):
        self.sql('CREATE TABLE "a "" weird <script>" ("x y" INTEGER); INSERT INTO "a "" weird <script>" VALUES(1)')
        self.raw["queries"] = [{"name": "<script>", "sql": 'SELECT "x y" FROM "a "" weird <script>" WHERE "x y"=1'}]
        r = self.report()
        self.assertEqual(r["suggestions"][0]["index"]["table"], 'a " weird <script>')
        self.assertIn("&lt;script&gt;", suggest_html(r))
        self.assertNotIn("<script>", suggest_html(r))

    def test_not_selected_counted(self):
        self.sql("CREATE INDEX forced ON events(account)")
        self.raw["queries"] = [{"name": "forced", "sql": "SELECT kind FROM events INDEXED BY forced WHERE account=12"}]
        r = self.report()
        self.assertGreater(r["status"]["not_selected"], 0)
        self.assertEqual(r["suggestions"], [])

    def test_report_excludes_sql_and_bound_values(self):
        self.raw["queries"] = [{"name": "payload", "sql": "SELECT id FROM events WHERE payload=?", "params": ["secret-value-1234"]}]
        report = self.report()
        self.assertNotIn("secret-value-1234", json.dumps(report))
        self.assertNotIn("SELECT id FROM events", json.dumps(report))
        self.assertNotIn("secret-value-1234", suggest_html(report))

    def test_reserved_names_and_plan_match(self):
        reserved = set()
        name = next_index_name("events", ("account",), reserved)
        self.assertNotEqual(next_index_name("events", ("account",), reserved), name)
        self.assertFalse(plan_uses_index([{"detail": f"SEARCH events USING INDEX {name}_another (account=?)"}], name))
        self.assertTrue(plan_uses_index([{"detail": f"SEARCH events USING COVERING INDEX {name} (account=?)"}], name))

    def test_trial_rollback_on_exception(self):
        spec = {"name": "trial", "table": "events", "columns": ["account"]}
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            with self.assertRaises(RuntimeError):
                with trial_index(conn, spec, 5000, True):
                    raise RuntimeError("test")
            self.assertEqual(conn.execute("SELECT count(*) FROM sqlite_schema WHERE name='trial'").fetchone()[0], 0)

    def test_wal_snapshot(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE INDEX committed ON events(account)")
            conn.commit()
            r = self.report()
            self.assertEqual(r["status"]["covered"], 1)
            self.assertEqual(conn.execute("SELECT name FROM sqlite_schema WHERE type='index'").fetchall(), [("committed",)])


if __name__ == "__main__":
    unittest.main()
