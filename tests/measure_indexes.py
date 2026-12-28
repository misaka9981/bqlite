"""Measures when an index helps and when it does not. It prints a table and checks nothing except that the rows are right.

The table has 1,000,000 rows. The values of column `a` are 0 to 999,999 in a random order, so rows that are neighbors in
the index lie on different pages of the table. That is the normal case for an index, and the bad one.

"visited" counts each page that bqlite looks at, even if it is in memory already. "from file" counts only the others.
Both programs keep at most 2 MB of pages in memory. The times are the best of three runs, without the start of the program.
The operating system has the whole file in its own memory, so with a slow disk the pages would cost much more.

Run from the repository root: python3 -I tests/measure_indexes.py [ROWS]
"""

import pathlib
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from programs import SQLITE, check

ROWS = int(sys.argv[1]) if len(sys.argv) > 1 else 1_000_000
JOINED = 10_000

SETUP = f"""
CREATE TABLE people(id INTEGER PRIMARY KEY, a INT, b INT, name TEXT);
INSERT INTO people SELECT value, value * 7919 % {ROWS}, value % 1000, 'a name with number ' || value FROM generate_series(1, {ROWS});
CREATE INDEX people_a ON people(a);
CREATE INDEX people_b_a ON people(b, a);
CREATE TABLE l(x INT);
CREATE TABLE r(y INT, word TEXT);
INSERT INTO l SELECT value * 7919 % {JOINED} FROM generate_series(1, {JOINED});
INSERT INTO r SELECT value * 3571 % {JOINED}, 'word ' || value FROM generate_series(1, {JOINED});
CREATE INDEX r_y ON r(y);
"""


def seconds_of(command, sql):
    """The best time of three runs, and what the program printed."""
    best = None
    for _ in range(3):
        began = time.monotonic()
        done = subprocess.run(command, input=sql.encode(), capture_output=True, check=True)
        took = time.monotonic() - began
        best = took if best is None else min(best, took)
        if best > 5:
            break
    return best, done.stdout.decode().splitlines()


def measure(db, title, sql):
    """One line of the table. The page counts of bqlite are those of the query without the start of the shell."""
    ours, theirs = [programs.bqlite, "shell", str(db)], [*SQLITE, str(db)]
    (start, _), (sqlite_start, _) = seconds_of(ours, "SELECT 1;"), seconds_of(theirs, "SELECT 1;")
    took, lines = seconds_of(ours, f"SELECT 1;\n.stats\n{sql}\n.stats\n")
    sqlite_took, wanted = seconds_of(theirs, sql)
    check(lines[2:-1] == wanted, "bqlite and sqlite3 print other rows", sql, lines[2:5], wanted[:3])
    visited, read = map(int, re.findall(r"\d+", lines[-1]))
    print(f"| {title} | {visited:,} | {read:,} | {shown(took - start)} | {shown(sqlite_took - sqlite_start)} |", flush=True)
    return took - start


def shown(seconds):
    """The start of a program does not always take equally long, so a shorter time means nothing."""
    return f"{seconds * 1000:,.1f}" if seconds >= 0.001 else "under 1"


def main():
    with tempfile.TemporaryDirectory(prefix="bqlite-measure-") as name:
        folder = pathlib.Path(name)
        programs.build(folder)
        db = folder / "people.db"
        programs.create(db)
        programs.sqlite(db, SETUP)
        pages = dict(line.split("|") for line in programs.sqlite(db, "SELECT name, count(*) FROM dbstat GROUP BY name;"))
        print(f"{ROWS:,} rows in {int(pages['people']):,} pages. The index on a has {int(pages['people_a']):,} pages, the one on (b, a) has {int(pages['people_b_a']):,}.\n")
        print("| Query | pages visited | from file | bqlite ms | sqlite3 ms |\n|---|---:|---:|---:|---:|")
        # bqlite chooses the cheaper way by itself, so each way is forced here.
        both = lambda title, sql, index="people_a": [measure(db, f"{title}, {how}", sql.replace("@", hint)) for how, hint in (("index", f"INDEXED BY {index}"), ("no index", "NOT INDEXED"))]
        both("one row by a", f"SELECT name FROM people @ WHERE a = {ROWS // 3};")
        slower = None
        for percent in (0.1, 1, 2, 5, 10, 20, 50):
            index, scan = both(f"{percent}% of the rows", f"SELECT sum(length(name)) FROM people @ WHERE a < {int(ROWS * percent / 100)};")
            if index > scan and slower is None:
                slower = percent
        both("10%, only column a", f"SELECT sum(a) FROM people @ WHERE a < {ROWS // 10};")
        both("the largest a", "SELECT max(a) FROM people @;")
        both("ORDER BY a LIMIT 10", "SELECT name FROM people @ ORDER BY a LIMIT 10;")
        both("b = 7 ORDER BY a DESC LIMIT 10", "SELECT name FROM people @ WHERE b = 7 ORDER BY a DESC LIMIT 10;", "people_b_a")
        both("ORDER BY a, all rows", "SELECT count(*), sum(n) FROM (SELECT length(name) AS n FROM people @ ORDER BY a LIMIT -1);")
        both(f"join of {JOINED:,} and {JOINED:,} rows", "SELECT count(*), max(word) FROM l JOIN r @ ON y = x;", "r_y")
        print(f"\nIn bqlite, the index is slower than reading the whole table from {slower}% of the rows on." if slower else "\nThe index was never slower.")
        print("Without the index, sqlite3 makes one of its own for the join, and forgets it after the query. bqlite does the same with a hash table.")


if __name__ == "__main__":
    main()
