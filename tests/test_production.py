import contextlib
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

from indexrehearsal import __version__
from indexrehearsal.audit import audit
from indexrehearsal.audit_render import audit_html
from indexrehearsal.cli import main
from indexrehearsal.compare import compare_reports
from indexrehearsal.compare_render import compare_html
from indexrehearsal.config import load_config
from indexrehearsal.engine import rehearse
from indexrehearsal.html_report import CSP, SCRIPT, document, attrs
from indexrehearsal.rank import rank_report
from indexrehearsal.rank_render import rank_html
from indexrehearsal.render import render_html
from indexrehearsal.suggest import suggest
from indexrehearsal.suggest_render import suggest_html


class Parser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_script = False
        self.scripts = []
        self.csp = []
        self.items = 0

    def handle_starttag(self, tag, attributes):
        attributes = dict(attributes)
        if tag == "script":
            self.in_script = True
            self.scripts.append("")
        if tag == "meta" and attributes.get("http-equiv") == "Content-Security-Policy":
            self.csp.append(attributes["content"])
        if "data-report-item" in attributes:
            self.items += 1
        for key in attributes:
            if key.startswith("on"):
                raise AssertionError(f"Unexpected event attribute {key}")

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if self.in_script:
            self.scripts[-1] += data


class Production(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "example.sqlite"
        self.cfg = self.root / "load.json"
        with sqlite3.connect(self.db) as conn:
            conn.executescript('CREATE TABLE "test" (x INTEGER, y TEXT); INSERT INTO test VALUES(1,\'a\'),(2,\'b\'); CREATE INDEX ix ON test(y); CREATE INDEX ix2 ON test(y);')
        conn.close()
        self.raw = {"queries": [{"name": "x <script>bad</script>", "sql": "SELECT y FROM test WHERE x=1"}],
                    "candidates": [{"name": 'evil" onmouseover="bad', "indexes": [{"name": "ix_x", "table": "test", "columns": ["x"]}]}],
                    "runs": 1, "warmup": 0}
        self.cfg.write_text(json.dumps(self.raw), encoding="utf-8")
        self.before = hashlib.sha256(self.db.read_bytes()).digest()

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(map(str, args)))
        return code, out.getvalue(), err.getvalue()

    def test_doctor_init_validate_and_report(self):
        code, out, err = self.cli("doctor", "--format", "json")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["version"], __version__)
        generated = self.root / "generated.json"
        self.assertEqual(self.cli("init", self.db, "--workload", generated)[0], 0)
        code, out, _ = self.cli("validate", generated, "--database", self.db, "--format", "json")
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["database_checked"])
        code, out, err = self.cli("--progress", self.db, generated, "--format", "json")
        self.assertEqual(code, 0, err)
        self.assertIn("Вариант", err)
        self.assertTrue(json.loads(out)["result_match"])
        report = self.root / "report.json"
        report.write_text(out, encoding="utf-8")
        self.assertEqual(self.cli("validate", report, "--kind", "report")[0], 0)
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).digest(), self.before)

    def test_error_codes_and_reserved_outputs(self):
        code, _, err = self.cli("--error-format", "json", "init", self.db, "--workload", str(self.db) + "-wal")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err)["error"]["code"], "output_exists")
        self.cfg.write_text("{", encoding="utf-8")
        code, _, err = self.cli("validate", self.cfg, "--error-format=json")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err)["error"]["code"], "invalid_json")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            main(["doctor", "--unknown", "--error-format", "json"])
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "usage")
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).digest(), self.before)

    def test_worker_error_json_redacted(self):
        self.raw["queries"][0]["sql"] = "SELECT private_column FROM test"
        self.cfg.write_text(json.dumps(self.raw), encoding="utf-8")
        code, _, err = self.cli(self.db, self.cfg, "--error-format=json", "--redact-metadata")
        self.assertEqual(code, 2)
        self.assertNotIn("private_column", err)
        self.assertEqual(json.loads(err)["error"]["code"], "sqlite_error")

    def test_all_html_reports_share_safe_shell(self):
        cfg = load_config(self.cfg)
        report = rehearse(self.db, cfg)
        a = audit(self.db)
        s = suggest(self.db, cfg)
        for markup in (render_html(report), audit_html(a), rank_html(rank_report(report)),
                       compare_html(compare_reports(report, report)), suggest_html(s),
                       document("x", f'<div data-report-list><div {attrs(chr(34)+" onload=bad")}>x</div></div>')):
            parser = Parser()
            parser.feed(markup)
            self.assertEqual(parser.scripts, [SCRIPT])
            self.assertEqual(parser.csp, [CSP])
            self.assertIn("data-report-tools", markup)
            self.assertIn("data-report-list", markup)


if __name__ == "__main__":
    unittest.main()
