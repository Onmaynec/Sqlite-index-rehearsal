import stat
from pathlib import Path
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" / "indexrehearsal"
OUTPUT = ROOT / "dist" / "indexrehearsal.pyz"


def add(archive, name, data):
    item = ZipInfo(name, date_time=(2024, 1, 1, 0, 0, 0))
    item.create_system = 3
    item.external_attr = (stat.S_IFREG | 0o644) << 16
    item.compress_type = ZIP_DEFLATED
    archive.writestr(item, data)


def main():
    OUTPUT.parent.mkdir(exist_ok=True)
    with ZipFile(OUTPUT, "w") as archive:
        add(archive, "__main__.py", b"from indexrehearsal.cli import main\nraise SystemExit(main())\n")
        for file in sorted(SOURCE.iterdir()):
            if file.suffix in (".py", ".html"):
                add(archive, f"indexrehearsal/{file.name}", file.read_bytes())
        add(archive, "LICENSE", (ROOT / "LICENSE").read_bytes())
    print(OUTPUT)


if __name__ == "__main__":
    main()
