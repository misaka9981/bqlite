"""Measures joins, next to sqlite3. It prints a table and checks nothing except that the rows are right.

"pages" counts each page that bqlite looks at, even if it is in memory already. The times are the median of three runs,
without the start of the program. The operating system has the whole file in its own memory.

With the variable BQLITE_BEFORE, another bqlite runs the same queries, for example one that was built from an older commit.

Run from the repository root: python3 -I tests/measure_joins.py
"""

import os
import pathlib
import re
import statistics
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from programs import SQLITE, check

BEFORE = os.environ.get("BQLITE_BEFORE")
# Nobody waits longer for one query.
LIMIT = 20
ROWS = 100_000

# `big` and `indexed` have the same rows, but only one of them has an index. `sale` belongs to four small tables, and each table
# of the chain c1 to c6 belongs to the next one.
SETUP = f"""
CREATE TABLE left_side(id INTEGER PRIMARY KEY, k INT, word TEXT);
INSERT INTO left_side SELECT value, value * 7919 % {ROWS}, 'left ' || value FROM generate_series(1, {ROWS});
CREATE TABLE big(id INTEGER PRIMARY KEY, k INT, word TEXT);
INSERT INTO big SELECT value, value * 3571 % {ROWS}, 'right ' || value FROM generate_series(1, {ROWS});
CREATE TABLE indexed(id INTEGER PRIMARY KEY, k INT, word TEXT);
INSERT INTO indexed SELECT * FROM big;
CREATE INDEX by_k ON indexed(k);
CREATE TABLE small(k INT);
INSERT INTO small SELECT value * 997 FROM generate_series(1, 20);
CREATE TABLE sale(id INTEGER PRIMARY KEY, a INT, b INT, c INT, d INT, price INT);
INSERT INTO sale SELECT value, value % 10 + 1, value % 50 + 1, value % 100 + 1, value % 7 + 1, value % 1000 FROM generate_series(1, {ROWS});
{"".join(f"CREATE TABLE side_{name}(id INTEGER PRIMARY KEY, kind INT); INSERT INTO side_{name} SELECT value, value % 5 FROM generate_series(1, {rows});" for name, rows in (("a", 10), ("b", 50), ("c", 100), ("d", 7)))}
{"".join(f"CREATE TABLE c{i}(id INTEGER PRIMARY KEY, up INT, word TEXT); INSERT INTO c{i} SELECT value, value * 7 % {1000 * i} + 1, 'word ' || value FROM generate_series(1, 2000);" for i in range(1, 7))}
ANALYZE;
"""
CHAIN = " AND ".join(f"c{i}.up = c{i + 1}.id" for i in range(1, 6))
QUERIES = [
    ("100,000 with 100,000 rows, no index", "SELECT count(*), max(l.word), max(r.word) FROM left_side l JOIN big r ON l.k = r.k;"),
    ("100,000 with 100,000 rows, index", "SELECT count(*), max(l.word), max(r.word) FROM left_side l JOIN indexed r ON l.k = r.k;"),
    ("20 with 100,000 rows, index", "SELECT count(*), max(r.word) FROM indexed r JOIN small s ON s.k = r.k;"),
    ("20 with 100,000 rows, no index", "SELECT count(*), max(r.word) FROM big r JOIN small s ON s.k = r.k;"),
    ("LEFT JOIN of 100,000 with 20 rows", "SELECT count(*), count(s.k) FROM big r LEFT JOIN small s ON s.k = r.k;"),
    ("a star: 100,000 rows and 4 small tables", "SELECT sum(price) FROM sale, side_a, side_b, side_c, side_d WHERE a = side_a.id AND b = side_b.id AND c = side_c.id AND d = side_d.id AND side_a.kind = 1 AND side_c.kind = 2;"),
    ("a chain of 6 tables in a bad order", f"SELECT count(*), max(c1.word) FROM c1, c4, c2, c6, c3, c5 WHERE {CHAIN} AND c6.word = 'word 5';"),
]


def public_query(tables):
    """The SQL that makes the tables of select5.test, and its first query on this many of them."""
    path = next(path for path in programs.public_files() if path.name == "select5.test")
    setup = ["BEGIN"]
    for lines in programs.public_records(path):
        sql = "\n".join(lines[1:]).split("\n----")[0]
        if lines[0].startswith("statement"):
            setup.append(sql)
        elif re.search(r"FROM (.*)\n", sql)[1].count(",") == tables - 1:
            return ";\n".join([*setup, "COMMIT"]) + ";", f"{sql};"
    sys.exit(f"select5.test has no query on {tables} tables")


def median_of(command, sql):
    """The median of three runs in seconds, and what the program printed. None if it takes too long."""
    times = []
    for _ in range(3):
        began = time.monotonic()
        try:
            done = subprocess.run(command, input=sql.encode(), capture_output=True, check=True, timeout=LIMIT)
        except subprocess.TimeoutExpired:
            return None, []
        times.append(time.monotonic() - began)
    return statistics.median(times), done.stdout.decode().splitlines()


def measure(db, title, sql):
    """One line of the table."""
    theirs = [*SQLITE, str(db)]
    took, wanted = median_of(theirs, sql)
    cells = []
    for program in [BEFORE, programs.bqlite] if BEFORE else [programs.bqlite]:
        ours = [program, "shell", str(db)]
        seconds, lines = median_of(ours, f".stats\n{sql}\n.stats\n")
        if seconds is None:
            cells += ["", f"over {LIMIT:,}000"]
            continue
        check(sorted(lines[1:-1]) == sorted(wanted), "bqlite and sqlite3 print other rows", sql, lines[1:5], wanted[:3])
        cells += [f"{int(re.search(r'[0-9]+', lines[-1])[0]):,}", shown(seconds - median_of(ours, "SELECT 1;")[0])]
    print(f"| {title} | {' | '.join(cells)} | {shown(took - median_of(theirs, 'SELECT 1;')[0])} |", flush=True)


def shown(seconds):
    """The start of a program does not always take equally long, so a shorter time means nothing."""
    return f"{seconds * 1000:,.0f}" if seconds >= 0.001 else "under 1"


def main():
    with tempfile.TemporaryDirectory(prefix="bqlite-measure-") as name:
        folder = pathlib.Path(name)
        programs.build(folder)
        db, public = folder / "joins.db", folder / "public.db"
        for file in (db, public):
            programs.create(file)
        programs.sqlite(db, SETUP)
        titles = (["pages before", "ms before"] if BEFORE else []) + ["pages", "ms", "sqlite3 ms"]
        print(f"| Join | {' | '.join(titles)} |\n|---|{'---:|' * len(titles)}")
        for title, sql in QUERIES:
            measure(db, title, sql)
        setup, sql = public_query(32)
        programs.sqlite(public, setup)
        measure(public, "32 tables of 10 rows, from select5.test", sql)
        # The memory of a hash join: the kept input has a million rows.
        programs.sqlite(db, "CREATE TABLE many(k INT, word TEXT); INSERT INTO many SELECT value, 'word ' || value FROM generate_series(1, 1000000);")
        done = subprocess.run(["/usr/bin/time", "-l", programs.bqlite, "shell", str(db)], input=b"SELECT count(*) FROM many a CROSS JOIN many b ON a.k = b.k;", capture_output=True, check=True)
        check(done.stdout == b"1000000\n", "a wrong count", done.stdout)
        print(f"\nA hash join that keeps 1,000,000 rows with two values needs {int(re.search(rb'([0-9]+)  maximum resident', done.stderr)[1]) / 2**20:,.0f} MiB of memory.")


if __name__ == "__main__":
    main()
