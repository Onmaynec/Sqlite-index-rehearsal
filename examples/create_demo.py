import argparse
import random
import sqlite3
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description="Создать тестовую базу событий.")
    parser.add_argument("database", nargs="?", type=Path, default=Path("demo.sqlite"))
    parser.add_argument("--existing-index", action="store_true")
    args = parser.parse_args()
    path = args.database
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
        if args.existing_index:
            conn.execute("CREATE INDEX idx_events_account ON events(account_id)")
    print(path)


if __name__ == "__main__":
    main()
