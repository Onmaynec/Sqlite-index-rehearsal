import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from indexrehearsal.advisor import hints, tokens
from indexrehearsal.cli import main
from indexrehearsal.config import RehearsalError, load_config
from indexrehearsal.engine import rehearse
from indexrehearsal.profile import import_profile, MAX_BYTES
from indexrehearsal.suggest import suggest, suggestion_config
from indexrehearsal.suggest_render import suggest_html, suggest_text


@unittest.skipIf(sqlite3.sqlite_version_info < (3, 37, 0), "SQLite 3.37 required")
class AdvisorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "данные.sqlite"
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE events(id INTEGER PRIMARY KEY, account INTEGER, kind TEXT, ts INTEGER, payload TEXT)")
            conn.executemany("INSERT INTO events VALUES(?,?,?,?,?)",
                             [(i, i%97, "active" if i%10 == 0 else "other", (i*37)%1201, "X"+str(i))
                              for i in range(5000)])
            conn.execute("CREATE TABLE accounts(id INTEGER PRIMARY KEY, account INTEGER, region TEXT)")
            conn.executemany("INSERT INTO accounts VALUES(?,?,?)", [(i,i,"eu") for i in range(97)])
            conn.commit()

    def config(self, queries):
        path = self.root / "workload.json"
        path.write_text(json.dumps({"queries": queries, "runs": 1, "warmup": 0}, ensure_ascii=True), encoding="utf-8")
        return load_config(path, require_candidates=False)

    def report(self, sql, params=(), **kwargs):
        cfg = self.config([{"name":"lookup", "sql":sql, "params":list(params)}])
        return suggest(self.db, cfg, limit=16, probe_limit=64, **kwargs), cfg

    def test_where_join_group_order_roles(self):
        cfg = self.config([{"name":"join", "sql": """
            SELECT e.kind, count(*) FROM events AS e
            JOIN accounts AS a ON a.account=e.account
            WHERE e.ts>=? AND a.region=?
            GROUP BY e.kind ORDER BY e.kind DESC""", "params":[300,"eu"]}])
        report = suggest(self.db, cfg, max_key_columns=3)
        hs = {(x["table"], x["key"].get("column"), x["key"].get("order")):x["roles"]
              for x in report["queries"][0]["hints"]}
        self.assertIn("join",hs[("accounts","account",None)])
        self.assertIn("join",hs[("events","account",None)])
        self.assertIn("range",hs[("events","ts",None)])
        self.assertIn("equality",hs[("accounts","region",None)])
        self.assertIn("group",hs[("events","kind",None)])
        self.assertIn("order",hs[("events","kind","DESC")])

    def test_three_columns_sort_and_rehearsal(self):
        before = self.db.read_bytes()
        report,cfg = self.report("SELECT id FROM events WHERE account=? AND kind=? ORDER BY ts DESC", [7,"active"], max_key_columns=3)
        candidates = [i for i in report["suggestions"] if len(i["index"]["keys"])==3 and i["sort_delta"]>0]
        self.assertTrue(candidates)
        self.assertTrue(any(key.get("order")=="DESC" for i in candidates for key in i["index"]["keys"]))
        out = suggestion_config({**report, "suggestions":candidates[:1]}, cfg)
        self.assertTrue(rehearse(self.db,out)["result_match"])
        self.assertEqual(self.db.read_bytes(),before)

    def test_expression_export_and_rehearsal(self):
        report,cfg = self.report("SELECT id FROM events WHERE lower(payload)=?", ["x22"])
        expressions = [x for x in report["suggestions"] if any("expression" in k for k in x["index"]["keys"])]
        self.assertTrue(expressions)
        self.assertIn("lower",suggest_text(report))
        self.assertIn("lower",suggest_html(report))
        self.assertTrue(rehearse(self.db,suggestion_config({**report,"suggestions":expressions[:1]},cfg))["result_match"])

    def test_collation_hint(self):
        report,_ = self.report("SELECT id FROM events WHERE payload COLLATE NOCASE = ?", ["x22"])
        self.assertTrue(any(k.get("collation")=="NOCASE" for x in report["suggestions"] for k in x["index"]["keys"]))

    def test_partial_opt_in_and_bound_value_not_exported(self):
        sql = "SELECT id FROM events WHERE kind='active' AND account=?"
        before = self.db.read_bytes()
        report,cfg = self.report(sql,[7],partial_indexes=True)
        choices = [x for x in report["suggestions"] if "where" in x["index"]]
        self.assertTrue(choices)
        self.assertTrue(all("active" in x["index"]["where"] and "= 7" not in x["index"]["where"] for x in choices))
        self.assertTrue(rehearse(self.db,suggestion_config({**report,"suggestions":choices[:1]},cfg))["result_match"])
        default,_ = self.report(sql,[7])
        self.assertFalse(any("where" in x["index"] for x in default["suggestions"]))
        self.assertNotIn("active",json.dumps(default))
        self.assertEqual(self.db.read_bytes(),before)

    def test_partial_disjunction_and_comments(self):
        groups = [{"table":"events","columns":["account","kind"]}]
        _, ps = hints("SELECT account FROM events WHERE kind='active' OR account=3",groups,partial=True)
        self.assertFalse(ps)
        _, ps = hints("SELECT account FROM events WHERE kind='x'';DROP TABLE events;--' AND account=?",groups,partial=True)
        self.assertEqual(len(ps),1)
        self.assertIn("x'';DROP",ps[0]["where"])
        roles,ps = hints("WITH x AS (SELECT account FROM events) SELECT account FROM x",groups,partial=True)
        self.assertEqual((roles,ps),([],[]))
        roles,ps = hints("SELECT 'WHERE account=1' FROM events -- WHERE kind=4",groups,partial=True)
        self.assertEqual((roles,ps),([],[]))

    def test_weighted_ranking(self):
        cfg = self.config([{"name":"hot","sql":"SELECT id FROM events WHERE payload=?","params":["X22"],"weight":100},
                           {"name":"cold","sql":"SELECT id FROM events WHERE ts=?","params":[17],"weight":1}])
        report = suggest(self.db,cfg,max_key_columns=1)
        self.assertEqual(report["suggestions"][0]["index"]["keys"],[{"column":"payload"}])
        self.assertEqual(report["suggestions"][0]["weighted_coverage"],100)
        self.assertGreater(report["selectivity"]["events"]["payload"]["distinct_fraction"],0.9)

    def test_generation_and_probe_budget(self):
        cfg = self.config([{"name":"wide","sql":"SELECT * FROM events WHERE account=? ORDER BY ts DESC","params":[7]}])
        report = suggest(self.db,cfg,max_key_columns=4,generation_limit=4,probe_limit=2,sample_rows=0)
        self.assertLessEqual(report["available"],4)
        self.assertEqual(report["probed"],2)
        self.assertTrue(report["generation_truncated"])
        self.assertEqual(report["selectivity"],{})
        self.assertEqual(report,suggest(self.db,cfg,max_key_columns=4,generation_limit=4,probe_limit=2,sample_rows=0))

    def test_probe_failure_preserved(self):
        cfg = self.config([{"name":"q","sql":"SELECT id FROM events WHERE account=? AND kind=?", "params":[7,"active"]}])
        with patch("indexrehearsal.suggest.probe",side_effect=[sqlite3.OperationalError("bad candidate"), *[ (None,"not_selected") for _ in range(3) ]]):
            report = suggest(self.db,cfg,probe_limit=4,sample_rows=0)
        self.assertEqual(report["status"]["failed"],1)
        self.assertEqual(report["probed"],4)
        self.assertEqual(len(report["failed_probes"]),1)

    def test_generated_virtual_column(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE derived(a INTEGER, b INTEGER GENERATED ALWAYS AS (a*2) VIRTUAL)")
            conn.executemany("INSERT INTO derived(a) VALUES(?)", ((i,) for i in range(1,201)))
            conn.commit()
        report,cfg = self.report("SELECT a FROM derived WHERE b=4")
        selected = [x for x in report["suggestions"] if x["index"]["keys"]==[{"column":"b"}]]
        self.assertTrue(selected)
        self.assertTrue(rehearse(self.db,suggestion_config({**report,"suggestions":selected[:1]},cfg))["result_match"])

    def profile_file(self, items, *, jsonl=False):
        path = self.root / ("profile.jsonl" if jsonl else "profile.json")
        data = "\n".join(json.dumps(item,ensure_ascii=False) for item in items) if jsonl else json.dumps({"schema_version":1,"queries":items},ensure_ascii=False)
        path.write_text(data,encoding="utf-8")
        return path

    def test_profile_exact_aggregation_and_limit(self):
        q = {"sql":"SELECT id FROM events WHERE account=?", "params":[7], "count":50}
        profile = self.profile_file([q,{**q,"count":20},{**q,"params":[8],"count":40},{**q,"params":[7.0],"count":2}])
        before = self.db.read_bytes()
        cfg,summary = import_profile(self.db,profile,limit=2)
        self.assertEqual(summary["distinct_queries"],3)
        self.assertEqual(summary["omitted_queries"],1)
        self.assertEqual(summary["total_calls"],112)
        self.assertEqual(summary["imported_calls"],110)
        self.assertEqual([x["weight"] for x in cfg["queries"]],[70,40])
        self.assertEqual(self.db.read_bytes(),before)

    def test_profile_jsonl_cli_and_roundtrip(self):
        profile = self.profile_file([{"sql":"SELECT id FROM events WHERE payload=?", "params":["X22"], "count":10},
                                     {"sql":"SELECT abs(-9223372036854775808)", "count":1}],jsonl=True)
        workload = self.root / "private-workload.json"
        out,err = io.StringIO(),io.StringIO()
        with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            code = main(["import-profile",str(self.db),str(profile),"--input-format","jsonl","--workload",str(workload)])
        self.assertEqual(code,0,err.getvalue())
        data = json.loads(out.getvalue())
        self.assertEqual(data["imported_queries"],2)
        self.assertNotIn("X22",out.getvalue()+err.getvalue())
        cfg = load_config(workload,require_candidates=False)
        self.assertTrue(suggest(self.db,cfg)["suggestions"])
        with contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["import-profile",str(self.db),str(profile),"--input-format","jsonl","--workload",str(workload)]),2)

    def test_profile_reject_unsafe_and_invalid_params(self):
        before = self.db.read_bytes()
        for item in ({"sql":"DELETE FROM events"}, {"sql":"WITH x AS (SELECT 1) DELETE FROM events"},
                     {"sql":"SELECT load_extension('secret')"}, {"sql":"SELECT 1; DROP TABLE events"},
                     {"sql":"SELECT id FROM events WHERE account=?", "params":[]}, {"sql":"SELECT ?", "params":[2**63]},
                     {"sql":"SELECT 1", "count":0}, {"sql":"SELECT 1","count":True}):
            with self.subTest(item=item):
                with self.assertRaises(RehearsalError):
                    import_profile(self.db,self.profile_file([item]))
        self.assertEqual(self.db.read_bytes(),before)

    def test_profile_duplicate_and_oversize(self):
        path = self.root / "raw.json"
        for raw in ('{"schema_version":1,"queries":[{"sql":"SELECT 1","sql":"SELECT 2"}]}', '{"schema_version":1,"queries":[{"sql":"SELECT ?","params":[NaN]}]}'):
            path.write_text(raw,encoding="utf-8")
            with self.assertRaises(RehearsalError):
                import_profile(self.db,path)
        path.write_bytes(b" "* (MAX_BYTES+1))
        with self.assertRaisesRegex(RehearsalError,"8 МиБ"):
            import_profile(self.db,path)

    def test_profile_large_frequency_scaling(self):
        q = {"sql":"SELECT 1", "count":100_000_000}
        path = self.profile_file([q,q,{"sql":"SELECT 2"}])
        cfg,summary = import_profile(self.db,path)
        self.assertEqual(cfg["queries"][0]["weight"],1_000_000)
        self.assertEqual(summary["weight_scale"],200)
        self.assertGreater(cfg["queries"][1]["weight"],0)

    def test_profile_no_overwrite_db_or_sidecar(self):
        path = self.profile_file([{"sql":"SELECT 1"}])
        before = self.db.read_bytes()
        for output in (self.db, Path(str(self.db)+"-wal"),path):
            with contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
                code = main(["import-profile",str(self.db),str(path),"--workload",str(output)])
            self.assertEqual(code,2)
        self.assertEqual(self.db.read_bytes(),before)
