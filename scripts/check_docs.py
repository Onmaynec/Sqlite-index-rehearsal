"""Check repository Markdown links and JSON Schema examples."""
import json
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]


def main():
    failures = []
    docs = [*ROOT.glob("*.md"), *ROOT.glob("docs/**/*.md")]
    for doc in docs:
        for raw in re.findall(r"(?<!!)\[[^\]\n]+\]\(([^)\s]+)\)", doc.read_text(encoding="utf-8")):
            url = urlsplit(raw)
            if not url.scheme and not url.netloc and url.path and not (doc.parent / unquote(url.path)).exists():
                failures.append(f"{doc.relative_to(ROOT)}: {raw}")
    for path in (ROOT / "docs/reference").glob("*.schema.json"):
        Draft202012Validator.check_schema(json.loads(path.read_text(encoding="utf-8")))
    workload = Draft202012Validator(json.loads((ROOT / "docs/reference/workload.schema.json").read_text(encoding="utf-8")))
    profile = Draft202012Validator(json.loads((ROOT / "docs/reference/profile.schema.json").read_text(encoding="utf-8")))
    for path in (ROOT / "examples").glob("*.json"):
        (profile if path.name == "profile.json" else workload).validate(json.loads(path.read_text(encoding="utf-8")))
    if failures:
        raise SystemExit("\n".join(failures))
    print(f"Checked {len(docs)} Markdown documents and JSON examples")


if __name__ == "__main__":
    main()
