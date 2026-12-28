"""Compares bqlite with the real sqlite3 on tables of many pages. Exits with 1 at the first difference.

Run from the repository root: python3 -I tests/compare_tree.py
"""

import itertools
import os
import pathlib
import random
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from compare_recovery import bqlite_session
import compare_sqlite
from compare_sqlite import agree, delete, name, new_file
from programs import PROGRAMS, both, check, run_bqlite, sqlite

SHAPES = [(512, 0), (512, 32), (1024, 0), (4096, 12), (65536, 0)]
ORDERS = ["ascending", "descending", "random"]

# What the runs reached, so that main can check that the interesting cases happened.
most_levels = {}
report = []


def levels(db, table):
    """How many levels of pages a table has. The path of a page in dbstat has one / per level."""
    return int(sqlite(db, f"select max(length(path) - length(replace(path, '/', ''))) from dbstat where name = '{table}' and pagetype <> 'overflow';")[0])


def reached(shape, program, count):
    most_levels[shape, program] = max(most_levels.get((shape, program), 0), count)


# --- Trees that the unit tests of bqlite made, with rows inserted in the middle ---


def unit_test_tree(db):
    health, *rows = sqlite(db, "pragma integrity_check; select rowid || '|' || quote(x) from t order by rowid;")
    check(health == "ok", f"integrity_check fails for {db}", health)
    check(rows == db.with_suffix(".txt").read_text().splitlines(), f"sqlite3 reads other rows in {db}")


def unit_test_trees(folder):
    programs.run_together([(unit_test_tree, db) for db in programs.unit_test_files(folder, "BQLITE_TREES", "random inserts, changes, and deletes keep a tree") if db.suffix == ".db"])


# --- Both programs change one table ---


def random_row(rng, shape):
    """Mostly short rows. Some are longer than a page."""
    longest = 3 * shape[0] if rng.random() < 0.05 else min(shape[0] // 6, 300)
    size = rng.randint(0, longest)
    return [rng.choice([rng.randbytes(size), "x" * size, rng.randint(-(2**40), 2**40)]), rng.choice([None, 1, "é"])]


def insert(db, program, expected, rows, rng):
    """Half of the time, the rows go to the end. Otherwise they get random rowids, also between the others."""
    if rng.random() < 0.5:
        return compare_sqlite.insert(db, program, "t", expected, rows)
    new = {rng.randint(-1000, 20000): row for row in rows}
    rowids = [rowid for rowid in new if rowid not in expected]
    compare_sqlite.insert(db, program, "t", expected, [new[rowid] for rowid in rowids], rowids)


def in_order(rng, rowids, order):
    rowids = sorted(rowids, reverse=order == "descending")
    if order == "random":
        rng.shuffle(rowids)
    return rowids


def take_turns(folder, shape, order):
    """The table grows and shrinks, and each program changes pages that the other one left."""
    rng = random.Random(f"{shape} {order}")
    db = folder / f"turns-{shape[0]}-{shape[1]}-{order}.db"
    new_file(db, shape)
    run_bqlite(db, "CREATE TABLE t(a, b);")
    expected = {}
    for turn in range(8):
        program = ("bqlite", "sqlite3")[turn % 2]
        insert(db, program, expected, [random_row(rng, shape) for _ in range(300)], rng)
        agree(db, "t", ["a", "b"], expected, f"after {program} inserted rows")
        reached(shape, program, levels(db, "t"))
        # Delete a whole range, so that pages next to each other become empty.
        rowids = sorted(expected)
        begin = rng.randrange(len(rowids))
        program = rng.choice(["bqlite", "sqlite3"])
        delete(db, program, "t", expected, in_order(rng, rowids[begin : begin + rng.randint(1, 400)], order))
        agree(db, "t", ["a", "b"], expected, f"after {program} deleted rows")
    # bqlite deletes everything in three steps, so that sqlite3 sees the tree get lower.
    while expected:
        delete(db, "bqlite", "t", expected, in_order(rng, expected, order)[: len(expected) // 2 + 1])
        agree(db, "t", ["a", "b"], expected, f"after bqlite deleted rows in {order} order")
    check(levels(db, "t") == 1, "an empty table must have one page")
    used = sqlite(db, "select count(*) from dbstat; pragma freelist_count; pragma page_count;")
    check(int(used[0]) == 2 and int(used[1]) + 2 == int(used[2]), "the pages of an emptied table must be free", used)
    insert(db, "bqlite", expected, [random_row(rng, shape) for _ in range(50)], rng)
    agree(db, "t", ["a", "b"], expected, "in an emptied table")


def many_tables(folder, shape):
    """The list of tables on page 1 grows to several levels, with short definitions and then with long ones."""
    db = folder / f"many-{shape[0]}-{shape[1]}.db"
    new_file(db, shape)
    tables = {}
    numbers = itertools.count()

    def add(count, columns):
        for program in ("bqlite", "sqlite3"):
            names = [f"{program} {next(numbers)}" for _ in range(count)]
            fields = [f"column {i}" for i in range(columns)]
            PROGRAMS[program](db, "BEGIN;\n" + "".join(f"CREATE TABLE {name(table)}({', '.join(map(name, fields))});\n" for table in names) + "COMMIT;")
            tables.update({table: fields for table in names})
            found = sqlite(db, "pragma integrity_check; select name from sqlite_schema order by rowid;")
            check(found == ["ok", *tables], f"the list of tables is wrong after {program} added {count} tables to {db}", found[0])

    add(150, 1)
    add(20, shape[0] // 8)
    reached(shape, "page 1", levels(db, "sqlite_schema"))
    run_bqlite(db, "BEGIN;\n" + "".join(f"INSERT INTO {name(table)} VALUES({', '.join('7' * len(fields))});\n" for table, fields in tables.items()) + "COMMIT;")
    check(both(db, "".join(f"SELECT rowid FROM {name(table)};\n" for table in tables)) == ["1"] * len(tables), "a table lost its row")
    # Each program drops many tables, and then both add some to the smaller list.
    gone = [table for i, table in enumerate(tables) if i % 10]
    for program in PROGRAMS:
        dropped = [table for i, table in enumerate(gone) if (i % 2 == 0) == (program == "bqlite")]
        PROGRAMS[program](db, "BEGIN;\n" + "".join(f"DROP TABLE {name(table)};\n" for table in dropped) + "COMMIT;")
        check(sqlite(db, "pragma integrity_check;") == ["ok"], f"integrity_check fails after {program} dropped tables of {db}")
    for table in gone:
        del tables[table]
    add(30, 1)
    for table in list(tables)[:5]:
        agree(db, table, tables[table], {1: [7] * len(tables[table])}, "after other tables were dropped")


# --- Numbers to learn from ---


def append_many(folder):
    """How full the pages are when rows come in ascending order."""
    count = 100_000
    ours, theirs = folder / "append-bqlite.db", folder / "append-sqlite3.db"
    for db in (ours, theirs):
        new_file(db, (4096, 0))
        run_bqlite(db, "CREATE TABLE t(a, b);")
    sql = "BEGIN;\n" + "".join(f"INSERT INTO t VALUES('name {i}', {i * 7});\n" for i in range(1, count + 1)) + "COMMIT;"
    began = time.monotonic()
    run_bqlite(ours, sql)
    seconds = time.monotonic() - began
    sqlite(theirs, f"insert into t select 'name ' || value, value * 7 from generate_series(1, {count});")
    rows = [sqlite(db, "pragma integrity_check; select count(*), sum(length(a)), sum(b) from t;") for db in (ours, theirs)]
    check(rows[0] == rows[1] and rows[0][0] == "ok", "the programs made other tables", rows)
    fill = [float(sqlite(db, "select 100.0 * sum(pgsize - unused) / sum(pgsize) from dbstat where name = 't' and pagetype = 'leaf';")[0]) for db in (ours, theirs)]
    sizes = [db.stat().st_size for db in (ours, theirs)]
    check(fill[0] > 98 and sizes[0] <= sizes[1] * 1.01, "bqlite does not fill pages at the end of a table", fill, sizes)
    report.append(f"{count} rows added at the end by bqlite: {sizes[0]} bytes, leaf pages {fill[0]:.1f}% full, {seconds:.1f} seconds")
    report.append(f"  the same rows from sqlite3: {sizes[1]} bytes, leaf pages {fill[1]:.1f}% full")


def peak_memory(db, sql):
    """Runs SQL and then `.stats` in the shell, and throws the rows away.
    Returns the number of rows, (pages used, pages read), and the most memory in bytes."""
    process = subprocess.Popen([programs.bqlite, "shell", str(db)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    process.stdin.write(f"{sql}\n.stats\n".encode())
    process.stdin.close()
    lines, tail = 0, b""
    while piece := process.stdout.read(1 << 20):
        lines += piece.count(b"\n")
        tail = (tail + piece)[-200:]
    process.stdout.close()
    _, status, usage = os.wait4(process.pid, 0)
    process.returncode = status
    check(status == 0, f"the bqlite shell failed on {db}")
    used, read = map(int, re.findall(r"\d+", tail.decode().splitlines()[-1]))
    return lines - 1, (used, read), usage.ru_maxrss


def million_rows(folder):
    """How many pages different queries read. Each one reads only the part of the table that it needs."""
    count = 1_000_000
    db = folder / "million.db"
    sqlite(db, f"create table t(id integer primary key, a, b); insert into t select value, 'name ' || value, printf('%0100d', value) from generate_series(1, {count});")
    pages, depth = int(sqlite(db, "pragma page_count;")[0]), levels(db, "t")
    check(both(db, "SELECT * FROM t WHERE id = 777777;") == [f"777777|name 777777|{777777:0100d}"], "both programs found another row")
    # Page 1 is used twice: for the text encoding, and for the list of tables. Then one page per level.
    rows, (used, read), small_memory = peak_memory(db, "SELECT * FROM t WHERE id = 777777;")
    check((rows, used, read) == (1, 2 + depth, 1 + depth), "bqlite read other pages to find one row", used, read, f"{depth} levels")
    for sql, wanted in [("SELECT * FROM t LIMIT 1;", 1), ("SELECT * FROM t WHERE id > 999990 AND b <> '' LIMIT 5;", 5), ("SELECT * FROM t WHERE 500 >= id AND id >= 498.5;", 2)]:
        rows, (_, few), _ = peak_memory(db, sql)
        check(rows == wanted and few <= read + 1, "bqlite read too many pages", sql, few)
    rows, (_, scanned), scan_memory = peak_memory(db, "SELECT * FROM t;")
    check((rows, scanned) == (count, pages), "a scan must read each page once", rows, scanned, pages)
    check(scan_memory < small_memory + 8_000_000, "a scan must not keep the table in memory", scan_memory, small_memory)
    report.append(f"{count} rows in {pages} pages ({db.stat().st_size // 2**20} MiB) and {depth} levels: finding one row reads {read} pages (page 1 and one per level), a scan reads {scanned}")
    report.append(f"  most memory: {scan_memory / 2**20:.1f} MiB for the scan, {small_memory / 2**20:.1f} MiB to find one row")
    query = "SELECT id FROM t WHERE a LIKE '%99999' AND id % 3 = 1;"
    seconds = []
    for program in PROGRAMS.values():
        began = time.monotonic()
        program(db, query)
        seconds.append(time.monotonic() - began)
    both(db, query)
    report.append(f"  a full scan with a WHERE: {seconds[0]:.2f} seconds, and {seconds[1]:.2f} in sqlite3")
    db.unlink()


# --- The cache ---


def open_during_changes(folder):
    """A shell of bqlite stays open while sqlite3 changes the file."""
    db = folder / "open.db"
    new_file(db, (512, 0))
    run_bqlite(db, "CREATE TABLE t(a, b);")
    rng, expected = random.Random(7), {}
    session = bqlite_session(db)
    for _ in range(30):
        insert(db, "sqlite3", expected, [random_row(rng, (512, 0)) for _ in range(60)], rng)
        delete(db, "sqlite3", "t", expected, rng.sample(sorted(expected), len(expected) // 3))
        rowids = list(map(int, session.run("SELECT rowid FROM t;").splitlines()))
        check(rowids == sorted(expected), "an open bqlite does not see the changes of sqlite3")
        new = max(expected) + 1
        check(session.run("INSERT INTO t VALUES(1, NULL);") == "", "an open bqlite cannot insert a row")
        expected[new] = [1, None]
        agree(db, "t", ["a", "b"], expected, "after an open bqlite inserted a row")
    session.leave()


# --- Damage ---


def damaged(folder, seed):
    """Random bytes in a file from sqlite3. bqlite may refuse it or read it, but must never crash or hang.
    A commit only writes the pages and waits for the disk, so most of these transactions end without one."""
    rng = random.Random(seed)
    db = folder / f"damaged-{seed}.db"
    new_file(db, (512, 0))
    run_bqlite(db, "CREATE TABLE t(a, b); CREATE TABLE u(a);")
    sqlite(db, "insert into t(rowid, a, b) select value * 3, zeroblob(value % 90), case value % 100 when 0 then zeroblob(2000) end from generate_series(1, 1500); delete from t where rowid between 900 and 1300;")
    good = db.read_bytes()
    sql = f"""BEGIN;
SELECT * FROM t;
SELECT * FROM t WHERE rowid = 600;
INSERT INTO t VALUES(1, 2);
UPDATE t SET a = b WHERE rowid % 100 = 0;
DELETE FROM t WHERE rowid IN (600, 1500);
INSERT INTO t VALUES(1, '{'x' * 3000}');
CREATE TABLE v(a);
DELETE FROM t WHERE rowid < 900;
DROP TABLE t;"""
    for number in range(25):
        data = bytearray(good)
        for _ in range(rng.randint(1, 5)):
            page = rng.randrange(len(good) // 512) * 512
            at = rng.choice([page + rng.randrange(16), page + rng.randrange(512)])
            data[at] = rng.choice([0, 1, 2, 5, 13, 127, 255, rng.randrange(256)])
        db.write_bytes(data)
        try:
            done = subprocess.run([programs.bqlite, "shell", str(db)], input=f"{sql}\n{'ROLLBACK' if number % 5 else 'COMMIT'};".encode(), capture_output=True, timeout=20)
        except subprocess.TimeoutExpired:
            check(False, f"bqlite hangs on a damaged file, seed {seed}")
        check(done.returncode in (0, 1) and b"trap" not in done.stderr, f"bqlite crashed on a damaged file, seed {seed}", done.stderr[-500:])


def main():
    began = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="bqlite-tree-") as path:
        folder = pathlib.Path(path)
        programs.build(folder, syncs=False)
        # The slowest come first, so that none of them is left alone at the end.
        jobs = [(unit_test_trees, folder / "trees"), (append_many, folder), (million_rows, folder), (open_during_changes, folder)]
        jobs += [(take_turns, folder, shape, order) for shape in SHAPES for order in ORDERS]
        jobs += [(many_tables, folder, shape) for shape in SHAPES[:4]]
        jobs += [(damaged, folder, seed) for seed in range(8)]
        programs.run_together(jobs)
    for shape in SHAPES[:2]:
        for who in ("bqlite", "sqlite3", "page 1"):
            check(most_levels[shape, who] >= 3, f"with pages of {shape[0]} bytes, no table of {who} had 3 levels", most_levels)
    print(f"bqlite and sqlite3 agree on tables of many pages: {programs.checks} checks, {time.monotonic() - began:.0f} seconds")
    for line in report:
        print(" ", line)


if __name__ == "__main__":
    main()
