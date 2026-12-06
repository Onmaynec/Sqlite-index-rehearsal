import hashlib
from pathlib import Path


dist = Path(__file__).resolve().parents[1] / "dist"
files = sorted((*dist.glob("*.whl"), *dist.glob("*.pyz"), *dist.glob("*.tar.gz"), *dist.glob("sbom.cdx.json")))
with (dist / "SHA256SUMS").open("w", encoding="utf-8", newline="\n") as output:
    for file in files:
        digest = hashlib.sha256()
        with file.open("rb") as stream:
            while block := stream.read(1024 * 1024):
                digest.update(block)
        output.write(f"{digest.hexdigest()}  {file.name}\n")
