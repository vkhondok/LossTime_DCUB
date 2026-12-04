#!/usr/bin/env python3
"""One-time copy of your old downtime.db (SQLite) into the online Postgres database.

Run it on your own computer:

    pip install "psycopg[binary]"
    set DATABASE_URL=postgresql://...        (Windows)   or   export DATABASE_URL=postgresql://...
    python migrate_to_postgres.py downtime.db

It keeps the users and their passwords, the line and machine lists, all history records and all technical cases.
It refuses to run if the online database already has history records.
"""
import os
import sqlite3
import sys

if not os.environ.get("DATABASE_URL"):
    sys.exit("Set DATABASE_URL to your Postgres connection string first.")
if len(sys.argv) != 2 or not os.path.exists(sys.argv[1]):
    sys.exit("Usage: python migrate_to_postgres.py path/to/downtime.db")

import app  # noqa: E402  (uses DATABASE_URL, creates the tables)

app.init_db()
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
src.row_factory = sqlite3.Row
db = app.connect()

if db.execute("SELECT 1 FROM events LIMIT 1").fetchone() or db.execute("SELECT 1 FROM cases LIMIT 1").fetchone():
    sys.exit("The online database already has records. Nothing was copied.")


def copy(table, keep_ids):
    rows = src.execute(f"SELECT * FROM {table}").fetchall()
    for r in rows:
        cols = [f'"{c}"' for c in r.keys()]
        db.execute(f"INSERT INTO {table}({','.join(cols)}) VALUES({','.join('?' * len(cols))})", tuple(r))
    if keep_ids:  # next new record continues after the copied ones
        db.execute(f"SELECT setval(pg_get_serial_sequence('{table}','id'), (SELECT COALESCE(MAX(id),0)+1 FROM {table}), false)")
    return len(rows)


# Replace the default users made by init_db with your real users (keeps your passwords).
db.execute("DELETE FROM users")
n_users = copy("users", False)
# Same for the machine list, so machines added or edited locally come along.
db.execute("DELETE FROM machines")
n_machines = copy("machines", False)
# Line list (older downtime.db files have none: it is then rebuilt from the machines).
db.execute("DELETE FROM lines")
if src.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lines'").fetchone():
    copy("lines", False)
app.sync_lines(db)
n_events = copy("events", True)
n_cases = copy("cases", True)
db.commit()
db.close()
print(f"Copied {n_users} users, {n_machines} machines, {n_events} history records, {n_cases} cases.")
