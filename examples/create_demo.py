import random
import sqlite3
import sys
from pathlib import Path


def main():
    path = Path(sys.argv[1] if len(sys.argv) > 1 else "demo.sqlite")
    with path.open("xb"):
        pass
    rng = random.Random(42)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, kind TEXT NOT NULL, created_at INTEGER NOT NULL, payload TEXT NOT NULL)")
        conn.executemany(
            "INSERT INTO events VALUES (?, ?, ?, ?, ?)",
            ((i, rng.randrange(1, 501), rng.choice(("click", "purchase", "view")),
              1700000000 + i, "demo event " + str(i)) for i in range(1, 60001)),
        )
    print(path)


if __name__ == "__main__":
    main()
