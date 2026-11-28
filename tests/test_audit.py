import contextlib
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from indexrehearsal.audit import audit, rehearsal_config
from indexrehearsal.audit_render import audit_html, audit_text
from indexrehearsal.cli import main
from indexrehearsal.config import RehearsalError, load_config
from indexrehearsal.engine import rehearse


@unittest.skipIf(sqlite3.sqlite_version_info < (3, 37, 0), "SQLite 3.37 required")
class AuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "data.sqlite"
        self.workload_path = self.root / "workload.json"
        self.workload_path.write_text(json.dumps({
            "queries": [{"name": "lookup", "sql": "SELECT a FROM items WHERE a = ?", "params": [3]}],
            "runs": 1, "warmup": 0, "analyze": False,
        }), encoding="utf-8")
        self.sql("CREATE TABLE items(a INTEGER, b TEXT, c INTEGER); INSERT INTO items VALUES(3,'x',4)")
        self.workload = load_config(self.workload_path, require_candidates=False)

    def tearDown(self):
        self.temp.cleanup()

    def sql(self, script):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.executescript(script)
            conn.commit()

    def report(self, **kwargs):
        return audit(self.db, **kwargs)

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["audit", str(self.db), *map(str, args)])
        return code, out.getvalue(), err.getvalue()

    def recommendations(self):
        return {r["index"]: (r["kind"], r["covered_by"])
                for r in self.report()["recommendations"]}

    def test_empty_catalog(self):
        r = self.report()
        self.assertEqual(r["tables"], ["items"])
        self.assertEqual(r["indexes"], [])
        self.assertEqual(r["recommendations"], [])
        self.assertEqual(r["size_status"], "not_requested")

    def test_duplicate_and_prefix(self):
        self.sql("""
            CREATE INDEX ix_a ON items(a);
            CREATE INDEX ix_a_dup ON items(a);
            CREATE INDEX ix_ab ON items(a,b);
            CREATE INDEX ix_abc ON items(a,b,c);
            CREATE INDEX ix_b ON items(b);
        """)
        self.assertEqual(self.recommendations(), {
            "ix_a_dup": ("duplicate", "ix_a"),
            "ix_a": ("prefix", "ix_abc"),
            "ix_ab": ("prefix", "ix_abc"),
        })

    def test_unique_and_constraint_protection(self):
        self.sql("""
            CREATE TABLE parent(a TEXT PRIMARY KEY, b TEXT UNIQUE, c TEXT);
            CREATE INDEX a_copy ON parent(a);
            CREATE INDEX b_copy ON parent(b);
            CREATE UNIQUE INDEX unique_c ON parent(c);
            CREATE INDEX c_copy ON parent(c);
            CREATE INDEX ac ON parent(a,c);
            CREATE INDEX cc ON parent(c,a);
        """)
        r = self.report()
        self.assertEqual({x["index"] for x in r["recommendations"]}, {"a_copy", "b_copy", "c_copy"})
        self.assertTrue(all(x["protected"] for x in r["indexes"] if x["unique"]))
        self.assertEqual(next(x for x in r["recommendations"] if x["index"] == "c_copy")["covered_by"], "unique_c")

    def test_left_prefix_not_arbitrary_subset(self):
        self.sql("CREATE INDEX ix_b ON items(b); CREATE INDEX ix_ab ON items(a,b)")
        self.assertEqual(self.recommendations(), {})

    def test_order_and_collation(self):
        self.sql("""
            CREATE INDEX ix_b ON items(b);
            CREATE INDEX ix_b_desc ON items(b DESC);
            CREATE INDEX ix_b_nocase ON items(b COLLATE NOCASE);
            CREATE INDEX ix_b_nocase_ab ON items(b COLLATE nocase,a);
            CREATE INDEX ix_b_rtrim ON items(b COLLATE RTRIM);
        """)
        self.assertEqual(self.recommendations(), {"ix_b_nocase": ("prefix", "ix_b_nocase_ab")})

    def test_partial_and_expression_excluded(self):
        self.sql("""
            CREATE INDEX ix_a ON items(a);
            CREATE INDEX ix_partial ON items(a,b) WHERE a > 0;
            CREATE INDEX ix_expr ON items(a,lower(b));
            CREATE INDEX ix_partial2 ON items(a,b) WHERE a > 0;
            CREATE INDEX ix_expr2 ON items(a,lower(b));
        """)
        r = self.report()
        self.assertEqual(r["recommendations"], [])
        self.assertFalse(any(x["comparable"] for x in r["indexes"] if x["name"] != "ix_a"))
        self.assertEqual(next(x for x in r["indexes"] if x["name"] == "ix_expr")["keys"][1]["cid"], -2)

    def test_without_rowid(self):
        self.sql("""
            CREATE TABLE wr(a TEXT, b TEXT, c TEXT, PRIMARY KEY(a,b)) WITHOUT ROWID;
            CREATE INDEX wr_a ON wr(a);
            CREATE INDEX wr_c ON wr(c);
        """)
        r = self.report(sizes=True)
        pk = next(x for x in r["indexes"] if x["table"] == "wr" and x["origin"] == "pk")
        self.assertTrue(pk["protected"])
        self.assertEqual([x["column"] for x in pk["keys"]], ["a", "b"])
        self.assertIsNone(pk["size_bytes"])
        self.assertEqual(self.recommendations(), {"wr_a": ("prefix", pk["name"])})

    def test_separate_tables_and_quoted_names(self):
        self.sql("""
            CREATE TABLE "odd "" table"(a INTEGER);
            CREATE INDEX "ix "" special" ON "odd "" table"(a);
            CREATE INDEX "ix <script>" ON "odd "" table"(a);
            CREATE INDEX items_index ON items(a);
        """)
        report = self.report()
        self.assertEqual(len(report["recommendations"]), 1)
        self.assertEqual(report["recommendations"][0]["table"], 'odd " table')
        html = audit_html(report)
        self.assertIn("ix &lt;script&gt;", html)
        self.assertNotIn("ix <script>", html)
        self.assertIn("Content-Security-Policy", html)

    def test_virtual_and_shadow_tables_excluded(self):
        try:
            self.sql("CREATE VIRTUAL TABLE search USING fts5(content)")
        except sqlite3.OperationalError:
            self.skipTest("FTS5 unavailable")
        self.assertEqual(self.report()["tables"], ["items"])

    def test_sizes_and_dbstat_name_collision(self):
        self.sql("CREATE TABLE dbstat(x INTEGER); CREATE INDEX ix_a ON items(a)")
        r = self.report(sizes=True)
        ix = r["indexes"][0]
        if r["size_status"] == "unavailable":
            self.assertIsNone(ix["size_bytes"])
            self.assertIsNone(ix["pages"])
        else:
            self.assertEqual(r["size_status"], "collected")
            with contextlib.closing(sqlite3.connect(self.db)) as conn:
                page_size = conn.execute("PRAGMA page_size").fetchone()[0]
            self.assertGreater(ix["pages"], 0)
            self.assertEqual(ix["size_bytes"], ix["pages"] * page_size)

    def test_workload_plans_and_rehearsal_roundtrip(self):
        self.sql("CREATE INDEX ix_a ON items(a); CREATE INDEX ix_ab ON items(a,b)")
        before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        output = self.root / "trial.json"
        html = self.root / "audit.html"
        code, stdout, err = self.cli("--workload", self.workload_path, "--rehearsal-config", output,
                                     "--html", html, "--format", "json")
        self.assertEqual(code, 0, err)
        report = json.loads(stdout)
        self.assertEqual(report["report_type"], "audit")
        self.assertEqual(report["workload_supplied"], True)
        self.assertEqual(len(report["source_sha256"]), 64)
        self.assertIn("INDEX", report["query_plans"][0]["plan"][0]["detail"])
        self.assertIn("Планы чтения", html.read_text(encoding="utf-8"))
        cfg = load_config(output)
        self.assertEqual(cfg["runs"], 1)
        self.assertEqual(cfg["candidates"][0]["drop_indexes"], ["ix_a"])
        self.assertTrue(rehearse(self.db, cfg)["result_match"])
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), before)

    def test_wal_snapshot(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE INDEX ix_a ON items(a)")
            conn.execute("CREATE INDEX ix_ab ON items(a,b)")
            conn.commit()
            self.assertEqual(self.recommendations(), {"ix_a": ("prefix", "ix_ab")})
            self.assertEqual(conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='index'").fetchone()[0], 2)

    def test_write_only_workload_export_preserved(self):
        self.sql("CREATE INDEX ix_a ON items(a); CREATE INDEX ix_ab ON items(a,b)")
        workload = dict(self.workload, queries=[], writes=[{
            "name": "write", "statements": [{"sql": "INSERT INTO items VALUES (4,'y',5)", "params": []}],
            "verify": [{"name": "check", "sql": "SELECT count(*) FROM items", "params": [], "ordered": False}],
        }])
        report = audit(self.db, workload)
        self.assertEqual(report["query_plans"], [])
        self.assertEqual(rehearsal_config(report, workload)["writes"], workload["writes"])
        self.assertIn("нет запросов чтения", audit_text(report))

    def test_rejects_dml_in_read_plans(self):
        self.workload["queries"][0]["sql"] = "DELETE FROM items"
        self.workload["queries"][0]["params"] = []
        with self.assertRaises(RehearsalError):
            audit(self.db, self.workload)

    def test_candidate_export_limits(self):
        with self.assertRaises(RehearsalError):
            rehearsal_config(self.report(), self.workload)
        self.sql(";".join(f"CREATE INDEX ix_{i:02d} ON items(a)" for i in range(18)))
        r = self.report()
        self.assertEqual(len(r["recommendations"]), 17)
        with self.assertRaises(RehearsalError):
            rehearsal_config(r, self.workload)

    def test_unexportable_index_name(self):
        self.sql('CREATE INDEX " " ON items(a); CREATE INDEX ix_ab ON items(a,b)')
        report = self.report()
        self.assertFalse(report["recommendations"][0]["exportable"])
        with self.assertRaises(RehearsalError):
            rehearsal_config(report, self.workload)

    def test_output_paths_and_timeout_rejected(self):
        for flags in [
            ("--html", self.db),
            ("--html", str(self.db) + "-wal"),
            ("--html", self.workload_path),
            ("--rehearsal-config", self.root / "trial.json"),
            ("--workload", self.workload_path, "--html", self.root / "same", "--rehearsal-config", self.root / "same"),
            ("--timeout-ms", "0"),
        ]:
            with self.subTest(flags=flags):
                code, _, err = self.cli(*flags)
                self.assertEqual(code, 2, err)
        self.assertFalse((self.root / "same").exists())

    def test_normal_config_still_requires_candidates(self):
        with self.assertRaises(RehearsalError):
            load_config(self.workload_path)


if __name__ == "__main__":
    unittest.main()
