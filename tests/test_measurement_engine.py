import copy
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from indexrehearsal.config import RehearsalError, load_config, validate_weight
from indexrehearsal.engine import rehearse, stats, median_interval, row_digest
from indexrehearsal.rank import rank_report
from indexrehearsal.compare import compare_reports
from indexrehearsal.report_validation import validate_report
from indexrehearsal.resources import check_disk
from indexrehearsal.worker import supervised, read_checkpoint


class MeasurementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "данные #?.sqlite".replace("?", "x")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute('CREATE TABLE "таблица" (i INTEGER, v TEXT, b BLOB)')
            conn.executemany('INSERT INTO "таблица" VALUES (?, ?, ?)', [(i, "ёж", b"\x00\xff") for i in range(50)])
            conn.commit()
        self.raw = {"runs": 7, "warmup": 1, "queries": [{"name": "секрет", "sql": 'SELECT v,b FROM "таблица" WHERE i=3', "weight": 4}],
                    "candidates": [{"name": "индекс", "indexes": [{"name": "ix", "table": "таблица", "columns": ["i"]}]}]}
    def config(self):
        path = self.root / "config.json"
        path.write_text(json.dumps(self.raw), encoding="utf-8")
        return load_config(path)

    def test_intervals_and_tail(self):
        self.assertIsNone(median_interval([1]*5))
        self.assertEqual(median_interval(list(range(6))), [0,5])
        self.assertEqual(stats(list(range(100)))["p99_ms"], 98)
        self.assertNotEqual(row_digest(["x"]), row_digest([b"x"]))

    def test_cold_unicode_copy_and_weight(self):
        self.raw["read_mode"] = "cold"
        before = self.db.read_bytes()
        report = rehearse(self.db, self.config())
        self.assertTrue(report["result_match"])
        validate_report(report)
        q = report["candidates"][0]["queries"][0]
        self.assertTrue(q["baseline_stable"])
        self.assertEqual(q["weight"], 4)
        self.assertGreater(q["connection_prep_ms"], 0)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(report["measurement_version"], 2)

    def test_nondeterministic_stability(self):
        self.raw["queries"][0]["sql"] = "SELECT random()"
        # Deterministic reference/verification mismatch, independent of random luck.
        with patch("indexrehearsal.engine.verify_result", side_effect=[([],1,bytes([i])*32) for i in range(18)]):
            report = rehearse(self.db, self.config())
        q = report["candidates"][0]["queries"][0]
        self.assertFalse(q["baseline_stable"])
        self.assertFalse(q["candidate_stable"])
        self.assertFalse(report["result_match"])
        self.assertFalse(rehearse(self.db, self.config())["result_match"])

    def test_checkpoint_sharing_violation(self):
        path = self.root / "point.json"
        with patch.object(Path, "read_bytes", side_effect=[PermissionError("sharing violation"), b"valid"]):
            self.assertEqual(read_checkpoint(path), b"valid")
        with patch.object(Path, "read_bytes", side_effect=PermissionError("sharing violation")):
            self.assertIsNone(read_checkpoint(path, attempts=2))

    def test_partial_checkpoint_and_fail_closed(self):
        self.raw["candidates"].insert(0, {"name":"bad", "indexes":[{"name":"bad","table":"missing","columns":["i"]}]})
        cfg = self.config()
        checkpoint = self.root / "checkpoint.json"
        report = supervised(self.db, cfg, continue_on_error=True, checkpoint=checkpoint, temp_dir=self.root)
        self.assertEqual(json.loads(checkpoint.read_text()), report)
        self.assertEqual([s["status"] for s in report["candidate_statuses"]], ["failed","completed"])
        self.assertFalse(report["complete"])
        validate_report(report)
        with self.assertRaisesRegex(RehearsalError, "incomplete"):
            rank_report(report)
        self.assertEqual(compare_reports(report,report,allow_incomparable=True)["gate_status"], "incomparable")
        with self.assertRaises(FileExistsError):
            supervised(self.db, cfg, checkpoint=checkpoint)
        self.assertFalse(list(self.root.glob("sir-worker-*")))

    def test_timeout_and_disk_and_corruption(self):
        cfg = self.config()
        with self.assertRaisesRegex(RehearsalError, "timed out"):
            supervised(self.db, cfg, overall_timeout_ms=1, temp_dir=self.root)
        self.assertFalse(list(self.root.glob("sir-worker-*")))
        with patch("indexrehearsal.resources.shutil.disk_usage") as usage:
            usage.return_value.free = 2
            with self.assertRaisesRegex(RehearsalError,"disk"):
                check_disk(self.root, additional=3)
        corrupt = self.root / "corrupt.sqlite"
        corrupt.write_bytes(b"not sqlite"*200)
        with self.assertRaises(RehearsalError):
            supervised(corrupt, cfg)

    def test_wal_and_blob_snapshot(self):
        self.raw["runs"] = 2
        self.raw["queries"][0]["sql"] = 'SELECT count(*) FROM "таблица"'
        self.raw["writes"] = [{"name":"insert","weight":2,"statements":[{"sql":'INSERT INTO "таблица" VALUES (999,\'a\',zeroblob(4))'}],
                              "verify":[{"name":"count","sql":'SELECT count(*) FROM "таблица"'}]}]
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA wal_autocheckpoint=0")
            conn.executemany('INSERT INTO "таблица" VALUES (?, ?, zeroblob(262144))', [(i,"x") for i in range(32)])
            conn.commit()
            before = self.db.read_bytes()
            wal = Path(str(self.db)+"-wal")
            wal_before = wal.read_bytes()
            report = rehearse(self.db,self.config())
            self.assertTrue(report["result_match"])
            self.assertGreater(report["preparation"]["logical_copy_bytes"], 8*1024*1024)
            self.assertEqual(report["preparation"]["methods"]["sqlite_backup"],1)
            self.assertEqual(self.db.read_bytes(),before)
            self.assertEqual(wal.read_bytes(),wal_before)

    def test_redact_and_unique(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute('CREATE UNIQUE INDEX unique_i ON "таблица"(i)')
            conn.commit()
        self.raw["candidates"] = [{"name":"секретный", "drop_indexes":["unique_i"]}]
        cfg = self.config()
        report = rehearse(self.db,cfg)
        self.assertTrue(any("UNIQUE" in w for w in report["warnings"]))
        report = supervised(self.db,cfg,redact_metadata=True)
        validate_report(report)
        self.assertNotIn("unique_i",json.dumps(report))
        self.assertNotIn("source_sha256",report)
        self.assertEqual(report["database"],"redacted")

    def test_weights_and_baseline(self):
        r = rehearse(self.db,self.config())
        c = r["candidates"][0]
        for q in c["queries"]:
            q["baseline"] = stats([10]*7)
            q["candidate"] = stats([11]*7)
            q["paired_ratio_ci95"] = [1.1,1.1]
        self.assertTrue(rank_report(r)["baseline_comparison"]["preferred"])
        q = copy.deepcopy(c["queries"][0])
        q["name"] = "second"
        q["weight"] = 1
        q["candidate"] = stats([5]*7)
        q["paired_ratio_ci95"] = [.5,.5]
        c["queries"].append(q)
        self.assertAlmostEqual(rank_report(r)["variants"][0]["queries"]["median"]["mean_ratio"], .98)
        for value in (0,-1,None,True,float("nan"),float("inf"),"1"):
            with self.assertRaises(RehearsalError):
                validate_weight({"weight":value})

    def test_compare_tail_and_missing_and_fuzz(self):
        r = rehearse(self.db,self.config())
        a,b = copy.deepcopy(r),copy.deepcopy(r)
        a["candidates"][0]["queries"][0]["candidate"] = stats([10]*7)
        b["candidates"][0]["queries"][0]["candidate"] = stats([10]*6+[100])
        result = compare_reports(a,b,p99_threshold_pct=20)
        self.assertEqual(result["gate_status"],"failed")
        self.assertIn("p99",result["items"][0]["regression_metrics"])
        del b["candidates"][0]["queries"][0]["candidate"]["p99_ms"]
        self.assertEqual(compare_reports(a,b,p99_threshold_pct=20,allow_incomparable=True)["gate_status"],"incomparable")
        import random
        rng = random.Random(42)
        for _ in range(50):
            damaged = copy.deepcopy(r)
            damaged["candidates"][0]["queries"][0]["baseline"]["samples_ms"] = [rng.choice([None, True, "bad", -1])] * 7
            with self.assertRaises(RehearsalError):
                validate_report(damaged)
