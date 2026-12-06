"""Generate offline documentation from trusted repository Markdown."""
import html
import re
import shutil
import sys
from pathlib import Path

import markdown

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
REPO = "https://github.com/Onmaynec/Sqlite-index-rehearsal/blob/main/"
STYLE = """body{font:16px/1.65 system-ui,sans-serif;background:#0d1117;color:#e6edf3;margin:0}main{max-width:950px;margin:auto;padding:28px 20px}header{border-bottom:1px solid #30363d;padding:20px;display:flex;gap:20px;flex-wrap:wrap}a{color:#8ac7ff}h1{font-size:clamp(28px,5vw,45px)}h2{border-bottom:1px solid #30363d;padding-bottom:8px}pre{overflow:auto;padding:16px;background:#161b22;border-radius:8px}code{font:14px ui-monospace,monospace}table{display:block;overflow:auto;border-collapse:collapse}td,th{border:1px solid #30363d;padding:8px}img{max-width:100%}blockquote{border-left:3px solid #8ac7ff;padding-left:16px;color:#aab2bd}"""


def build(output):
    output.mkdir(parents=True, exist_ok=False)
    for path in DOCS.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(DOCS)
        target = output / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix != ".md":
            shutil.copyfile(path, target)
            continue
        content = path.read_text(encoding="utf-8")
        def link(match):
            url = match.group(1)
            base, sep, anchor = url.partition("#")
            if not base or "://" in base or base.startswith("mailto:"):
                return match.group(0)
            resolved = (path.parent / base).resolve()
            if resolved.is_relative_to(DOCS) and resolved.suffix == ".md":
                base = base[:-3] + ".html"
            elif not resolved.is_relative_to(DOCS) and resolved.is_relative_to(ROOT):
                base = REPO + resolved.relative_to(ROOT).as_posix()
            return "](" + base + sep + anchor + ")"
        content = re.sub(r"\]\(([^)\s]+)\)", link, content)
        body = markdown.markdown(content, extensions=["fenced_code", "tables", "toc"])
        home = "../" * (len(rel.parts)-1) + "index.html"
        title = next((line[2:] for line in content.splitlines() if line.startswith("# ")), rel.stem)
        target.with_suffix(".html").write_text(
            f'<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title><style>{STYLE}</style></head>'
            f'<body><header><strong>Index Rehearsal</strong><a href="{home}">Документация</a><a href="https://github.com/Onmaynec/Sqlite-index-rehearsal">GitHub</a></header><main>{body}</main></body></html>', encoding="utf-8")
    (output / ".nojekyll").touch()


if __name__ == "__main__":
    build(Path(sys.argv[1]))
