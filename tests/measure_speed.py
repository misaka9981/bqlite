"""Measures the time of inserts, changes, and queries, next to sqlite3.

Run from the repository root:
    python3 -I tests/measure_speed.py                         this checkout, every workload 3 times
    python3 -I tests/measure_speed.py old=PATH new=PATH       these programs instead
    python3 -I tests/measure_speed.py --only A,R --runs 5     some workloads
    python3 -I tests/measure_speed.py --list                  the names of the workloads

The programs take turns, so that a slow moment of the machine hits all of them. A cell shows the best and the middle time in
milliseconds, and how many times the middle time of sqlite3 that is. Close other programs before you trust a number.

A time counts only if the work happened. So the first round of each workload is checked, outside the measured time: after a
change, `PRAGMA integrity_check` of sqlite3 finds no damage and the file has the same rows as the one of sqlite3, and a query
prints the same bytes. A program that fails or writes to its error output stops the script.
"""

import argparse
import hashlib
import os
import pathlib
import random
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs

SQLITE = programs.SQLITE
# bqlite syncs with F_FULLFSYNC. The sqlite3 of macOS uses something weaker that is 10 times faster, even with this PRAGMA. So
# the workload D needs another sqlite3.
FULL_SYNC = "PRAGMA fullfsync = 1;\n"
OTHER_SQLITE = "/opt/homebrew/opt/sqlite/bin/sqlite3"
ROWS = 100_000
BIG = 1_000_000
WIDE = 200_000

PLAIN = "CREATE TABLE t(id INTEGER PRIMARY KEY, a INTEGER, b TEXT);"
INDEXED = PLAIN + "CREATE INDEX t_a ON t(a); CREATE INDEX t_b ON t(b);"
UNIQUE = PLAIN + "CREATE INDEX t_a ON t(a); CREATE UNIQUE INDEX t_b ON t(b);"
FULL = INDEXED + """
INSERT INTO t SELECT value, value * 7919 % 1000003 * 991, printf('%016x', value * 7919 % 1000003 * 18014398509481) FROM generate_series(1, 300000);
"""
# The tables for the queries and changes.
LARGE = f"""
CREATE TABLE n(id INTEGER PRIMARY KEY, k INTEGER, g INTEGER, v INTEGER, s TEXT);
INSERT INTO n SELECT value, value * 7919 % {BIG + 3}, value % 10, value * 31337 % 100003, 'word ' || (value * 733 % 9973) FROM generate_series(1, {BIG});
CREATE INDEX n_k ON n(k);
CREATE TABLE w(id INTEGER PRIMARY KEY, c1 INTEGER, c2 TEXT, c3 REAL, c4 INTEGER, c5 TEXT, c6 INTEGER, c7 INTEGER, c8 TEXT, c9 REAL);
INSERT INTO w SELECT value, value * 7919 % {WIDE + 3}, 'name ' || value, value / 7.0, value % 100, 'city ' || (value % 500), value * 3, value % 1000, 'a longer text to fill the row ' || value, value * 1.5 FROM generate_series(1, {WIDE});
CREATE TABLE small(k INTEGER, name TEXT);
INSERT INTO small SELECT value * 97, 'small ' || value FROM generate_series(1, 1000);
CREATE TABLE ids(x INTEGER);
INSERT INTO ids SELECT value * 7919 % {BIG} + 1 FROM generate_series(1, 100000);
ANALYZE;
"""
CHECKED = f"""
CREATE TABLE n(id INTEGER PRIMARY KEY, k INTEGER, v INTEGER, s TEXT);
INSERT INTO n SELECT value, value * 7919 % {BIG + 3}, value * 31337 % 100003, 'word ' || (value * 733 % 9973) FROM generate_series(1, {BIG});
CREATE INDEX n_k ON n(k);
CREATE INDEX n_s ON n(s, v);
"""
# Everybody has 10 people below him, and the view shows their titles.
TREE = f"""
CREATE TABLE staff(id INTEGER PRIMARY KEY, boss INTEGER, name TEXT);
INSERT INTO staff SELECT value, value / 10, 'name ' || value FROM generate_series(1, {ROWS});
CREATE INDEX by_boss ON staff(boss);
CREATE VIEW titles AS SELECT id, boss, 'Dr. ' || name AS title FROM staff WHERE name <> 'nobody';
"""


def one(statements):
    """One transaction."""
    return "\n".join(["BEGIN;", *statements, "COMMIT;", ""])


def inserts(together, count=ROWS, in_order=True, first=1):
    """INSERTs of `count` rows, with `together` rows each."""
    r = random.Random(1)
    ids = range(first, first + count) if in_order else r.sample(range(1, 10 * count), count)
    rows = [f"({i},{r.randrange(10**9)},'{r.getrandbits(80):020x}')" for i in ids]
    return [f"INSERT INTO t VALUES{','.join(rows[i:i + together])};" for i in range(0, count, together)]


def finds(column):
    r = random.Random(2)
    return one([f"SELECT v FROM n WHERE {column} = {r.randrange(1, BIG)};" for _ in range(20_000)])


def finds_in_view():
    r = random.Random(5)
    return one([f"SELECT id, title FROM titles WHERE boss = {r.randrange(1, ROWS // 5)};" for _ in range(20_000)])


def changes(statement):
    """The statement for 20,000 different rows. `ID` is the rowid."""
    ids = random.Random(3).sample(range(1, BIG), 20_000)
    return one([statement.replace("ID", str(i)) for i in ids])


def inserts_and_finds():
    r = random.Random(4)
    return one([sql for row in inserts(1, count=20_000) for sql in (row, f"SELECT b FROM t WHERE a = {row.split(',')[1] if r.randrange(2) else r.randrange(10**9)};")])


# name: (what it is, the tables before it, a function that makes the script)
WORKLOADS = {
    "A": ("100,000 rows, 2 indexes, 1 row per INSERT", INDEXED, lambda: one(inserts(1))),
    "B": ("100,000 rows, 2 indexes, 500 rows per INSERT", INDEXED, lambda: one(inserts(500))),
    "C": ("100,000 rows, no index, 1 row per INSERT", PLAIN, lambda: one(inserts(1))),
    "C500": ("100,000 rows, no index, 500 rows per INSERT", PLAIN, lambda: one(inserts(500))),
    "U": ("like A, but one index is UNIQUE", UNIQUE, lambda: one(inserts(1))),
    "R": ("like A, but with random rowids", INDEXED, lambda: one(inserts(1, in_order=False))),
    "E": ("like A, but after 300,000 other rows", FULL, lambda: one(inserts(1, first=300_001))),
    "D": ("100 rows, 2 indexes, one commit each", INDEXED, lambda: "\n".join(inserts(1, count=100)) + "\n"),
    "both": ("20,000 times INSERT, then find by index", INDEXED, inserts_and_finds),
    "update1": ("UPDATE of 20,000 rows, one by one", LARGE, lambda: changes("UPDATE n SET v = ID WHERE id = ID;")),
    "delete1": ("DELETE of 20,000 rows, one by one", LARGE, lambda: changes("DELETE FROM n WHERE id = ID;")),
    "update": ("UPDATE of 50,000 rows by index", LARGE, lambda: "UPDATE n SET v = v + 1 WHERE k BETWEEN 100000 AND 150000;\n"),
    "updatekey": ("UPDATE of 50,000 indexed values", LARGE, lambda: "UPDATE n SET k = k + 1000000 WHERE k BETWEEN 100000 AND 150000;\n"),
    "delete": ("DELETE of 50,000 rows by index", LARGE, lambda: "DELETE FROM n WHERE k BETWEEN 100000 AND 150000;\n"),
    "rowid": ("find 20,000 rows by rowid", LARGE, lambda: finds("id")),
    "index": ("find 20,000 rows by index", LARGE, lambda: finds("k")),
    "loop": ("find 100,000 rowids of a join", LARGE, lambda: "SELECT count(*), sum(v) FROM ids JOIN n ON n.id = ids.x;\n"),
    "join": ("join 1,000 rows with 1,000,000, no index", LARGE, lambda: "SELECT count(*), max(name) FROM small JOIN n ON small.k = n.v;\n"),
    "filter": ("200,000 rows, filter on 1 of 10 columns", LARGE, lambda: "SELECT count(*) FROM w WHERE c7 = 5;\n"),
    "count": ("count(*) of 1,000,000 rows", LARGE, lambda: "SELECT count(*) FROM n;\n"),
    "sum": ("sum of 1,000,000 rows", LARGE, lambda: "SELECT sum(v) FROM n;\n"),
    "group10": ("1,000,000 rows in 10 groups", LARGE, lambda: "SELECT g, count(*), sum(v) FROM n GROUP BY g;\n"),
    "group100k": ("1,000,000 rows in 100,003 groups", LARGE, lambda: "SELECT count(*), max(c) FROM (SELECT v, count(*) AS c FROM n GROUP BY v);\n"),
    "order": ("ORDER BY of 200,000 rows, no index", LARGE, lambda: "SELECT id, c4 FROM w ORDER BY c4, c2;\n"),
    "like": ("LIKE on 1,000,000 rows", LARGE, lambda: "SELECT count(*) FROM n WHERE s LIKE '%99%';\n"),
    "recursion": ("a recursive query counts to 1,000,000", PLAIN, lambda: "WITH RECURSIVE r(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM r WHERE i < 1000000) SELECT count(*), sum(i) FROM r;\n"),
    "tree": ("a recursive query walks a tree of 100,000 rows", TREE, lambda: "WITH RECURSIVE below(id, depth) AS (SELECT 0, 0 UNION ALL SELECT staff.id, depth + 1 FROM below JOIN staff ON boss = below.id) SELECT count(*), sum(id), max(depth) FROM below;\n"),
    "view": ("find 20,000 values by index through a view", TREE, finds_in_view),
    "check": ("integrity_check of 1,000,000 rows with 2 indexes", CHECKED, lambda: "PRAGMA integrity_check;\n"),
    # bqlite also checks the copy, so sqlite3 must do that too. Its sync is weaker: see FULL_SYNC.
    "backup": ("back up 1,000,000 rows with 2 indexes, and check", CHECKED, lambda: ".backup copy.db\n"),
}


def run(command, script, output, folder=None):
    """Runs the script in the folder and returns its time in milliseconds."""
    with script.open() as given, output.open("wb") as answers:
        start = time.perf_counter()
        done = subprocess.run(command, stdin=given, stdout=answers, stderr=subprocess.PIPE, cwd=folder)
        wall = time.perf_counter() - start
    if done.returncode or done.stderr:
        sys.exit(f"{command} failed with status {done.returncode}: {done.stderr[:500]!r}")
    return wall * 1000


def rows_of(db):
    """A checksum of the rows of all tables. Stops if sqlite3 finds damage, or an index that does not fit its table."""
    found = subprocess.run([*SQLITE, db, "PRAGMA integrity_check;"], capture_output=True, text=True)
    if found.stdout != "ok\n":
        sys.exit(f"{db} is damaged: {found.stdout[:500]} {found.stderr[:500]}")
    total = hashlib.sha256()
    connection = sqlite3.connect(db)
    for (name,) in connection.execute("SELECT name FROM sqlite_schema WHERE type = 'table' ORDER BY name").fetchall():
        for row in connection.execute(f'SELECT rowid, * FROM "{name}" ORDER BY rowid'):
            total.update(repr(row).encode())
    connection.close()
    return total.hexdigest()


def measure(name, commands, runs, folder, start):
    """Runs one workload in turns, each time on a new copy of the file `start`. Returns the times of each program."""
    sql = WORKLOADS[name][2]()
    script, for_sqlite, output, db = (folder / file for file in ("script.sql", "sqlite.sql", "output", "work.db"))
    script.write_text(sql)
    for_sqlite.write_text(FULL_SYNC + sql if name == "D" else sql + ".open copy.db\nPRAGMA integrity_check;\n" if name == "backup" else sql)
    # A workload that also changes something starts with a new copy each time, and both its answers and its rows are checked.
    is_query = "SELECT" in sql or "PRAGMA" in sql
    changes_file = any(word in sql for word in ("INSERT", "UPDATE", "DELETE"))
    times = {program: [] for program in commands}
    right = None
    for turn in range(runs):
        # sqlite3 is the first one in the first round, because the others are compared with it.
        order = list(commands)[turn % len(commands):] + list(commands)[:turn % len(commands)]
        for program in order:
            if changes_file:
                for old in folder.glob("work.db*"):
                    old.unlink()
                shutil.copyfile(start, db)
            copy = folder / "copy.db"
            copy.unlink(missing_ok=True)
            command = [*commands[program], str(db if changes_file else start)]
            if name == "D" and program == "sqlite3" and os.path.exists(OTHER_SQLITE):
                command[0] = OTHER_SQLITE
            times[program].append(run(command, for_sqlite if program == "sqlite3" else script, output, folder))
            if turn == 0:
                found = (hashlib.sha256(output.read_bytes()).hexdigest() if is_query else "", rows_of(db) if changes_file else rows_of(copy) if name == "backup" else "")
                right = right or found
                if found != right:
                    sys.exit(f"{name}: {program} does not have the rows or the answers of sqlite3")
    return times


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("programs", nargs="*", metavar="[NAME=]PATH", help="bqlite programs to measure")
    parser.add_argument("--only", type=lambda text: text.split(","), default=list(WORKLOADS), metavar="A,B", help="the workloads to run")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--list", action="store_true", help="show the workloads and stop")
    options = parser.parse_args()
    if options.list:
        for name, (what, _, _) in WORKLOADS.items():
            print(f"{name:10} {what}")
        return
    if unknown := set(options.only) - set(WORKLOADS):
        parser.error(f"no such workload: {', '.join(sorted(unknown))}")

    with tempfile.TemporaryDirectory(prefix="bqlite-speed-") as path:
        folder = pathlib.Path(path)
        commands = {"sqlite3": SQLITE}
        for text in options.programs:
            name, _, program = text.rpartition("=")
            commands[name or pathlib.Path(program).name] = [str(pathlib.Path(program).resolve()), "shell"]
        if not options.programs:
            programs.build(folder)
            commands["bqlite"] = [programs.bqlite, "shell"]
        if len(commands) != max(len(options.programs), 1) + 1:
            parser.error("give each program another name: NAME=PATH")
        starts = {}
        print(f"{'best / middle ms':56}" + "".join(f"{name:>24}" for name in commands))
        for name in options.only:
            what, tables, _ = WORKLOADS[name]
            if tables not in starts:
                starts[tables] = folder / f"start{len(starts)}.db"
                subprocess.run([*SQLITE, starts[tables]], input=tables, text=True, check=True)
            times = measure(name, commands, options.runs, folder, starts[tables])
            middle = {program: statistics.median(runs) for program, runs in times.items()}
            cells = [f"{min(runs):.0f} / {middle[program]:.0f}" + ("" if program == "sqlite3" else f" {middle[program] / middle['sqlite3']:5.1f}x") for program, runs in times.items()]
            print(f"{name + ': ' + what:56}" + "".join(f"{cell:>24}" for cell in cells), flush=True)


if __name__ == "__main__":
    main()
