import argparse
import random
import sqlite3
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description="Создать тестовую базу событий.")
    parser.add_argument("database", nargs="?", type=Path, default=Path("demo.sqlite"))
    parser.add_argument("--existing-index", action="store_true")
    parser.add_argument("--audit-indexes", action="store_true", help="создать пересекающиеся индексы для аудита")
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
        if args.existing_index or args.audit_indexes:
            conn.execute("CREATE INDEX idx_events_account ON events(account_id)")
        if args.audit_indexes:
            conn.execute("CREATE INDEX idx_events_account_copy ON events(account_id)")
            conn.execute("CREATE INDEX idx_events_account_time ON events(account_id, created_at)")
            conn.execute("CREATE INDEX idx_events_purchases ON events(account_id) WHERE kind = 'purchase'")
            conn.execute("CREATE INDEX idx_events_kind ON events(kind)")
    print(path)


if __name__ == "__main__":
    main()
