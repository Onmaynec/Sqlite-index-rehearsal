"""Reproduce the benchmark in a new directory using Python 3.10+."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import urllib.request

ROOT = Path(__file__).resolve().parent
URL = "https://github.com/Onmaynec/Sqlite-index-rehearsal/releases/download/v0.9.0/indexrehearsal.pyz"
DIGEST = "b9392412f5687548e1823fb47c6fdfb6c0d1cd062c1633f3f60186d8206b09d7"

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("sqlite-index-pair-run"))
    parser.add_argument("--asset", type=Path, help="Local copy of the v0.9.0 .pyz")
    args = parser.parse_args()
    asset = args.asset.resolve() if args.asset else None
    work = args.out.resolve()
    work.mkdir(parents=True, exist_ok=False)
    pyz = work / "indexrehearsal.pyz"
    if asset:
        shutil.copyfile(asset, pyz)
    else:
        with urllib.request.urlopen(URL, timeout=60) as response, pyz.open("wb") as target:
            shutil.copyfileobj(response, target)
    if hashlib.sha256(pyz.read_bytes()).hexdigest() != DIGEST:
        raise SystemExit("Incorrect SHA-256 for Index Rehearsal 0.9.0")

    def run(*cmd, output=None):
        argv = [sys.executable, *map(str, cmd)]
        if output:
            with (work / output).open("wb") as target:
                subprocess.run(argv, cwd=work, stdout=target, check=True)
        else:
            subprocess.run(argv, cwd=work, check=True)

    def read(name):
        return json.loads((work / name).read_text(encoding="utf-8"))

    run(ROOT / "prepare.py")
    if read("workload.json") != json.loads((ROOT / "workload.json").read_text(encoding="utf-8")):
        raise SystemExit("Generated workload differs from bundled configuration")
    run(pyz, "combine", "workload.json", "--candidate", "A", "--candidate", "B",
        "--max-indexes", "2", "--limit", "1", "--rehearsal-config", "combined.json",
        "--format", "json", output="combinations.json")
    workload = read("workload.json")
    combined = read("combined.json")["candidates"]
    if len(combined) != 1 or len(combined[0]["indexes"]) != 2:
        raise SystemExit("Expected one candidate with two indexes")
    workload["candidates"] += combined
    (work / "full.json").write_text(json.dumps(workload, indent=2), encoding="utf-8")
    for run_no in (1, 2):
        report = f"measured-{run_no}.json"
        run(pyz, "events.sqlite", "full.json", "--format", "json", output=report)
        data = read(report)
        if not data["result_match"] or len(data["candidates"]) != 4:
            raise SystemExit("Unexpected comparison result")
        run(pyz, "rank", report, "--format", "json", output=f"rank-{run_no}.json")
    print(f"Two verified runs: {work}")

if __name__ == "__main__":
    main()
