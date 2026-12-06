"""Build twice from the committed tree and compare byte-for-byte."""
import ast
import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from email.parser import BytesParser
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]


def command(*args, **kwargs):
    return subprocess.check_output(args, cwd=kwargs.pop("cwd", ROOT), **kwargs)


def version():
    value = ast.parse((ROOT / "src/indexrehearsal/__init__.py").read_text(encoding="utf-8"))
    return next(ast.literal_eval(node.value) for node in value.body if isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets))


def normalize_sdist(path, epoch):
    with tarfile.open(path, "r:gz") as source:
        members = [(member, source.extractfile(member).read() if member.isfile() else None)
                   for member in source.getmembers()]
    with path.open("wb") as stream, gzip.GzipFile(filename="", fileobj=stream, mode="wb", mtime=epoch) as zipped:
        with tarfile.open(fileobj=zipped, mode="w", format=tarfile.PAX_FORMAT) as target:
            for member, data in sorted(members, key=lambda pair: pair[0].name):
                member.mtime = epoch
                member.uid = member.gid = 0
                member.uname = member.gname = ""
                member.pax_headers = {}
                member.mode = 0o755 if member.isdir() or member.mode & 0o111 else 0o644
                target.addfile(member, io.BytesIO(data) if data is not None else None)


def build(source, archive, epoch, env):
    source.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(source, filter="data")
    dist = source / "dist"
    dist.mkdir()
    for function in ("build_sdist", "build_wheel"):
        subprocess.run([sys.executable, "-c", f"from setuptools.build_meta import {function}; {function}('dist')"],
                       cwd=source, env=env, check=True)
    subprocess.run([sys.executable, "scripts/build_zipapp.py"], cwd=source, env=env, check=True)
    normalize_sdist(next(dist.glob("*.tar.gz")), epoch)
    return dist


def hashes(dist):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in dist.iterdir() if p.is_file()}


def verify(dist, expected):
    wheel = next(dist.glob("*.whl"))
    with ZipFile(wheel) as zipped:
        metadata = zipped.read(next(n for n in zipped.namelist() if n.endswith(".dist-info/METADATA")))
        assert BytesParser().parsebytes(metadata)["Version"] == expected
    with tarfile.open(next(dist.glob("*.tar.gz"))) as tar:
        member = next(m for m in tar.getmembers() if m.name.count("/") == 1 and m.name.endswith("/PKG-INFO"))
        assert BytesParser().parsebytes(tar.extractfile(member).read())["Version"] == expected
    assert command(sys.executable, str(dist / "indexrehearsal.pyz"), "--version").decode().strip() == f"indexrehearsal {expected}"


def main():
    expected = version()
    assert (ROOT / "docs" / "releases" / f"v{expected}.md").is_file()
    epoch = int(command("git", "log", "-1", "--format=%ct").strip())
    archive = command("git", "archive", "HEAD")
    env = {**os.environ, "SOURCE_DATE_EPOCH": str(epoch), "PYTHONHASHSEED": "0", "TZ": "UTC"}
    output = ROOT / "dist"
    output.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="sir-build-") as root:
        first = build(Path(root) / "first", archive, epoch, env)
        second = build(Path(root) / "second", archive, epoch, env)
        assert hashes(first) == hashes(second), "Non-reproducible distribution"
        verify(first, expected)
        for file in first.iterdir():
            if file.is_file():
                shutil.copyfile(file, output / file.name)
        digest = hashes(first)
    bom = {"bomFormat": "CycloneDX", "specVersion": "1.5", "version": 1,
           "metadata": {"component": {"type": "application", "name": "sqlite-index-rehearsal",
                                      "version": expected, "bom-ref": "indexrehearsal",
                                      "licenses": [{"license": {"id": "MIT"}}]}},
           "components": [{"type": "file", "name": name, "hashes": [{"alg": "SHA-256", "content": sha}]}
                          for name, sha in sorted(digest.items())],
           "dependencies": [{"ref": "indexrehearsal", "dependsOn": []}]}
    (output / "sbom.cdx.json").write_text(json.dumps(bom, indent=2) + "\n", encoding="utf-8")
    print("Reproducible artifacts:", digest)


if __name__ == "__main__":
    main()
