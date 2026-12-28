"""Compares the indexes of bqlite with those of the real sqlite3. Exits with 1 at the first difference.

bqlite and sqlite3 take turns to change one file, and sqlite3 alone makes the same changes in a twin of it. After each
kind of change, both files must have the same rows, and integrity_check must be ok. It looks for each row in each index,
and checks the order of the entries. So a missing, a wrong, or an extra entry is found at once.

Run from the repository root: python3 -I tests/compare_indexes.py [--full]
"""

import pathlib
import random
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from compare_sqlite import literal, new_file
from compare_tree import ORDERS, SHAPES, levels, peak_memory
from programs import PROGRAMS, check, refused, run_bqlite, sqlite

FULL = "--full" in sys.argv
INDEXES = {
    "plain": "CREATE INDEX plain ON t(a);",
    "mixed": "CREATE INDEX mixed ON t(b COLLATE RTRIM DESC, a);",
    "part": "CREATE INDEX part ON t(b, a DESC) WHERE a > 5 AND b IS NOT NULL;",
    "one": "CREATE UNIQUE INDEX one ON t(c DESC) WHERE c <> '';",
    "late": "CREATE INDEX late ON t(c, b DESC);",
}
most_levels = {}
report = []


# --- Both programs change one table with indexes ---


class Twins:
    """A file that both programs change, and one that only sqlite3 changes."""

    def __init__(self, folder, shape, order):
        self.rng = random.Random(f"indexes {shape} {order}")
        self.shape, self.order = shape, order
        self.db, self.twin = (folder / f"{kind}-{shape[0]}-{shape[1]}-{order}.db" for kind in ("both", "twin"))
        for db in (self.db, self.twin):
            new_file(db, shape)
        self.next = iter(range(10**9))
        self.run("bqlite", "CREATE TABLE t(id INTEGER PRIMARY KEY, a, b COLLATE NOCASE, c TEXT);" + "".join(sql for name, sql in INDEXES.items() if name != "late"))

    def run(self, program, *statements):
        sql = "BEGIN;\n" + "\n".join(statements) + "\nCOMMIT;"
        PROGRAMS[program](self.db, sql)
        sqlite(self.twin, sql)
        query = "pragma integrity_check; select id, quote(a), quote(b), quote(c) from t not indexed order by id;"
        ours, wanted = sqlite(self.db, query), sqlite(self.twin, query)
        wrong = next((pair for pair in zip(ours, wanted) if pair[0] != pair[1]), (len(ours), len(wanted)))
        check(ours == wanted and ours[0] == "ok", f"{self.db.name}: wrong after {program} ran {statements[0][:200]}", *(str(part)[:300] for part in wrong))

    def value(self):
        """Often equal to others, sometimes empty, and sometimes several pages long."""
        size = self.rng.choice([0, 1, 5, 30, 30, self.shape[0] // 5, self.rng.randint(0, 3 * self.shape[0]) if self.rng.random() < 0.15 else 8])
        return self.rng.choice([None, self.rng.randint(0, 12), self.rng.randint(0, 12) / 2, self.rng.choice("aAbB") * min(size, 200000 // 30), self.rng.randbytes(size), "Some name", "some name ", self.rng.randint(-(2**60), 2**60)])

    def insert(self, program, count):
        rows = [", ".join(map(literal, (self.value(), self.value(), f"{self.rng.choice('xyzX')}{next(self.next)}{self.rng.choice(['', ' ' * 9, 'long' * 40])}"))) for _ in range(count)]
        # Some rows go between the others.
        self.run(program, *(f"INSERT INTO t VALUES ({'NULL' if self.rng.random() < 0.7 else self.rng.randint(-(2**50), 2**40)}, {row});" for row in rows))

    def in_order(self, count):
        """The first rows in the order of an index, so that each delete is at the same end of it."""
        direction = {"ascending": "a, id", "descending": "a DESC, id DESC", "random": "random()"}[self.order]
        return sqlite(self.twin, f"SELECT id FROM t ORDER BY {direction} LIMIT {count};")

    def delete(self, program, count):
        self.run(program, *(f"DELETE FROM t WHERE id = {rowid};" for rowid in self.in_order(count)))


def take_turns(folder, shape, order):
    twins = Twins(folder, shape, order)
    rng = twins.rng
    for turn in range(4):
        program, other = ("bqlite", "sqlite3") if turn % 2 == 0 else ("sqlite3", "bqlite")
        twins.insert(program, 350)
        most_levels[shape] = max(most_levels.get(shape, 0), levels(twins.db, "mixed"))
        twins.run(other, INDEXES["late"])
        value, few = literal(twins.value()), f"id IN ({', '.join(rng.sample(twins.in_order(-1), 40))})"
        twins.run(program, f"UPDATE t SET a = {value} WHERE {few};")
        twins.run(other, "UPDATE t SET b = a, a = b WHERE id % 3 = 0;")
        twins.run(program, f"UPDATE OR REPLACE t SET id = id + {rng.randint(1, 10**12)} WHERE {few};")
        twins.run(program, "UPDATE t SET c = upper(c) || 'z' WHERE id % 5 = 0;")
        twins.run(other, f"UPDATE OR REPLACE t SET c = (SELECT max(c) FROM t) WHERE {few};")
        twins.run(other, "DROP INDEX late;")
        twins.delete(rng.choice([program, other]), rng.randint(100, 300))
    # bqlite empties the table in a few steps, so that sqlite3 sees each index get lower.
    while count := int(sqlite(twins.db, "SELECT count(*) FROM t;")[0]):
        twins.delete("bqlite", count // 2 + 1)
    pages = sqlite(twins.db, "select count(*) from dbstat where name <> 'sqlite_schema' group by name;")
    check(pages == ["1"] * len(INDEXES), "an empty table and its empty indexes must have one page each", pages)
    twins.insert("bqlite", 60)
    run_bqlite(twins.db, "DROP TABLE t;")
    free = sqlite(twins.db, "pragma integrity_check; pragma page_count; pragma freelist_count;")
    check(free[0] == "ok" and int(free[1]) == int(free[2]) + 1, "DROP TABLE did not give back all pages of its indexes", free)


# --- What the list of tables says ---


TABLES = [
    "a UNIQUE, b UNIQUE, c", "a, b, PRIMARY KEY (b, a), UNIQUE (a)", "a INT PRIMARY KEY, b UNIQUE", "a INTEGER PRIMARY KEY, b, UNIQUE (b, a)", "a INTEGER PRIMARY KEY UNIQUE, b",
    "a UNIQUE, b, UNIQUE (a), UNIQUE (a, b), UNIQUE (b, a)", "a UNIQUE PRIMARY KEY, b", "a UNIQUE, b, UNIQUE (a COLLATE NOCASE), UNIQUE (a DESC)", "a INTEGER, b, PRIMARY KEY (a DESC)", "a INTEGER PRIMARY KEY DESC, b",
    "a UNIQUE ON CONFLICT REPLACE, b UNIQUE", "a UNIQUE ON CONFLICT IGNORE, b, UNIQUE (a) ON CONFLICT FAIL", "a, b, PRIMARY KEY (a, a)", "a, b, PRIMARY KEY (a), UNIQUE (c)", "a PRIMARY KEY, b, PRIMARY KEY (b)",
    "a, b, UNIQUE (rowid)", "a TEXT COLLATE NOCASE PRIMARY KEY, b, UNIQUE (a COLLATE NOCASE), UNIQUE (a COLLATE BINARY)", "a UNIQUE NOT NULL UNIQUE, b", "a INT, b, PRIMARY KEY (a COLLATE NOCASE DESC, b) ON CONFLICT IGNORE",
]


def same_list(folder, shape):
    """The names of the automatic indexes, their pages, and what each one keeps unique."""
    for number, columns in enumerate(TABLES):
        ours, theirs = folder / f"list-{number}.db", folder / f"list-{number}-sqlite3.db"
        script = f"CREATE TABLE \"it's t\"({columns});"
        found = []
        for program, db in ((programs.bqlite, ours), (None, theirs)):
            new_file(db, shape)
            command = [program, "shell", str(db)] if program else [*programs.SQLITE, str(db)]
            done = subprocess.run(command, input=script.encode(), capture_output=True)
            rows = "INSERT OR IGNORE INTO \"it's t\"(a, b) VALUES " + ", ".join(f"({a}, {b})" for a in ("1", "2", "'x'", "'X'", "'x '", "NULL") for b in ("1", "'y'", "NULL")) + ";"
            if done.returncode == 0:
                subprocess.run(command, input=rows.encode(), capture_output=True)
            found.append((done.returncode, sqlite(db, "pragma integrity_check; select type, name, tbl_name, rootpage, quote(sql) from sqlite_schema; pragma page_count;" + ("select rowid, quote(a), quote(b) from \"it's t\" not indexed;" if done.returncode == 0 else ""))))
        check(found[0] == found[1], f"the two programs made other tables with ({columns})", *found)


def first_format(folder):
    """In files with the first schema format, SQLite ignores the word DESC."""
    db = folder / "format.db"
    sqlite(db, ".dbconfig legacy_file_format on\ncreate table t(a, b, unique (b desc, a)); create index i on t(a desc); insert into t select value % 40, value from generate_series(1, 2000);")
    check(db.read_bytes()[44:48] == bytes([0, 0, 0, 1]), "sqlite3 made no file with the first schema format")
    run_bqlite(db, "INSERT INTO t SELECT a + 0.5, b + 5000 FROM t; DELETE FROM t WHERE a < 10; UPDATE t SET a = a - 3 WHERE b % 2; CREATE INDEX j ON t(b DESC);")
    check(sqlite(db, "pragma integrity_check;") == ["ok"], "bqlite wrote a wrong index into a file with the first schema format")


# --- Damage ---


def damaged(folder, seed):
    """Random bytes in the pages of indexes. bqlite may refuse the file or use it, but must never crash or hang.
    A commit only writes the pages and waits for the disk, so most of these transactions end without one."""
    rng = random.Random(f"damaged indexes {seed}")
    db = folder / f"damaged-{seed}.db"
    new_file(db, (512, 0))
    sqlite(db, """create table t(a, b unique); create index i on t(a desc, b); create table c(x references t(b) on delete cascade); create index j on c(x);
        insert into t select case value % 50 when 0 then zeroblob(value * 2) else value % 20 end, value from generate_series(1, 700); insert into c select value * 7 from generate_series(1, 100);""")
    good = db.read_bytes()
    pages = [int(page) for page in sqlite(db, "select pageno from dbstat where name <> 't' and name <> 'sqlite_schema';")]
    sql = "BEGIN;\n" + "\n".join([
        "INSERT INTO t VALUES (3, 1000);", "INSERT INTO t VALUES (3, 5);", "INSERT OR REPLACE INTO t VALUES (3, 6);", "UPDATE t SET a = a || 'x' WHERE b % 40 = 0;", "DELETE FROM t WHERE b % 7 = 0;",
        "UPDATE OR IGNORE t SET b = b - 1;", f"INSERT INTO t VALUES ('{'x' * 3000}', 'new');", "CREATE UNIQUE INDEX k ON t(b, a);", "DELETE FROM t WHERE rowid < 300;", "DROP INDEX i;", "DROP TABLE t;",
    ])
    used = 0
    for number in range(25):
        data = bytearray(good)
        for _ in range(rng.randint(1, 4)):
            page = (rng.choice(pages) - 1) * 512
            data[rng.choice([page + rng.randrange(16), page + rng.randrange(512)])] = rng.choice([0, 1, 2, 5, 10, 13, 127, 255, rng.randrange(256)])
        db.write_bytes(data)
        try:
            done = subprocess.run([programs.bqlite, "shell", str(db)], input=f"{sql}\n{'ROLLBACK' if number % 5 else 'COMMIT'};".encode(), capture_output=True, timeout=20)
        except subprocess.TimeoutExpired:
            check(False, f"bqlite hangs on a damaged index, seed {seed}")
        check(done.returncode in (0, 1) and b"trap" not in done.stderr, f"bqlite crashed on a damaged index, seed {seed}", done.stderr[-500:])
        used += b"damaged" in done.stderr
    check(used > 3, "bqlite hardly ever noticed the damage", used)


# --- Numbers to learn from ---


def times(folder):
    """Other jobs run at the same time, so both programs are slower than alone."""
    ours, theirs = folder / "time-bqlite.db", folder / "time-sqlite3.db"
    count = 1_000_000
    for db in (ours, theirs):
        sqlite(db, f"create table t(id integer primary key, a, b); insert into t select value, 'name ' || (value * 7919 % 1000003), value % 1000 from generate_series(1, {count});")
    seconds = []
    for program, db in (("bqlite", ours), ("sqlite3", theirs)):
        began = time.monotonic()
        if program == "bqlite":
            _, _, memory = peak_memory(db, "CREATE INDEX i ON t(a);")
        else:
            sqlite(db, "CREATE INDEX i ON t(a);")
        seconds.append(time.monotonic() - began)
    check(sqlite(ours, "pragma integrity_check;") == ["ok"], "a large index is wrong")
    sizes = [int(sqlite(db, "select count(*) from dbstat where name = 'i';")[0]) for db in (ours, theirs)]
    check(sizes[0] <= sizes[1] * 1.01, "a new index of bqlite takes more pages than one of sqlite3", sizes)
    report.append(f"an index on {count:,} rows: {seconds[0]:.2f} s with {memory / 2**20:.0f} MiB of memory, and {seconds[1]:.2f} s in sqlite3. It has {sizes[0]:,} and {sizes[1]:,} pages")
    count, seconds = 100_000, []
    sql = "CREATE TABLE u(id INTEGER PRIMARY KEY, a, b); CREATE INDEX u1 ON u(a); CREATE INDEX u2 ON u(b, a);\nBEGIN;\n" + "".join(f"INSERT INTO u VALUES({i}, 'name {i * 7919 % 100003}', {i * 31 % 1000});\n" for i in range(count)) + "COMMIT;"
    for program, db in (("bqlite", ours), ("sqlite3", theirs)):
        began = time.monotonic()
        PROGRAMS[program](db, sql)
        seconds.append(time.monotonic() - began)
    check(sqlite(ours, "pragma integrity_check;") == ["ok"], "an index that grew is wrong")
    report.append(f"{count:,} inserts into a table with two indexes: {seconds[0]:.2f} s, and {seconds[1]:.2f} s in sqlite3")


def main():
    began = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="bqlite-indexes-") as path:
        folder = pathlib.Path(path)
        programs.build(folder, syncs=False)
        jobs = [(times, folder)] + [(take_turns, folder, shape, order) for shape in reversed(SHAPES) for order in ORDERS]
        jobs += [(same_list, folder, (4096, 0)), (first_format, folder)]
        jobs += [(damaged, folder, seed) for seed in range(100 if FULL else 6)]
        programs.run_together(jobs)
    for shape in SHAPES[:3]:
        check(most_levels[shape] >= 3, f"with pages of {shape[0]} bytes, no index had 3 levels", most_levels)
    print(f"bqlite and sqlite3 agree on indexes: {programs.checks:,} checks, {time.monotonic() - began:.0f} seconds. Most levels: {most_levels}")
    for line in report:
        print(" ", line)


if __name__ == "__main__":
    main()
