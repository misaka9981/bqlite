"""Compares bqlite with the real sqlite3, in both directions. Exits with 1 at the first difference.

Run from the repository root: python3 -I tests/compare_sqlite.py
"""

import pathlib
import random
import re
import struct
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from programs import PROGRAMS, both, check, refused, run_bqlite, sqlite

SEEDS = range(3)
# (page size, reserved bytes per page) of the files that sqlite3 makes.
SHAPES = [(512, 0), (512, 32), (1024, 0), (4096, 0), (4096, 12), (65536, 0), (65536, 12)]

# --- Values ---


def random_value(rng, longest):
    kind = rng.choice(["null", "small", "integer", "edge", "real", "text", "text", "empty", "blob"])
    if kind == "null":
        return None
    if kind == "small":
        return rng.randint(-1, 2)
    if kind == "integer":
        return rng.getrandbits(rng.randint(1, 64)) - 2**63 if rng.random() < 0.2 else rng.getrandbits(rng.randint(1, 63)) * rng.choice([1, -1])
    if kind == "edge":
        return rng.choice([1, -1]) * 2 ** rng.choice([7, 15, 23, 31, 47, 62]) - rng.randint(0, 1)
    if kind == "real":
        return rng.choice([0.0, -0.0, 1.0, -2.5, 0.1, 1e16, 5e-324, 1.7976931348623157e308, float("inf"), float("-inf"), rng.uniform(-1e6, 1e6), rng.random() * 10.0 ** rng.randint(-300, 300)])
    if kind == "text":
        return "".join(rng.choice(["a", "Z", " ", "'", "''", '"', "|", "中", "文字", "é", "🙂", "\\", "\t", "30", "NULL"]) for _ in range(rng.randint(1, longest)))[:longest]
    return "" if kind == "empty" else rng.randbytes(rng.randint(0, longest))


def random_row(rng, columns, longest):
    return [random_value(rng, longest) for _ in range(columns)]


def most_bytes(row):
    """The most bytes a row can take in a page: its values, 3 bytes per type code, and 20 for the rest."""
    return 20 + sum(3 + (len(v.encode()) if isinstance(v, str) else len(v) if isinstance(v, bytes) else 8) for v in row)


def literal(v):
    """The value as SQL."""
    if v is None:
        return "NULL"
    if isinstance(v, bytes):
        return f"X'{v.hex()}'"
    if isinstance(v, str):
        return "'" + v.replace("'", "''") + "'"
    return repr(v).replace("inf", "9e999")


def name(text):
    return '"' + text.replace('"', '""') + '"'


def exact(rows):
    """Rows in a form where 1, 1.0, and '1' differ, and so do 0.0 and -0.0."""
    return [(rowid, [(type(v).__name__, repr(v)) for v in values]) for rowid, values in rows]


# --- Reading a table with both programs ---


def rows_from_sqlite(db, table, columns):
    """Reads the rows, and checks the whole file with `integrity_check` first."""
    # Hexadecimal forms, so that no printed number stands between the test and the file.
    fields = [
        f"typeof({c}) || ':' || case typeof({c}) when 'integer' then {c} when 'real' then hex(ieee754_to_blob({c})) else hex(cast({c} as blob)) end"
        for c in map(name, columns)
    ]
    # `null || text` is null, so a null value prints nothing after its type.
    fields = [f"coalesce({f}, 'null:')" for f in fields]
    health, *lines = sqlite(db, f"pragma integrity_check; select rowid, {', '.join(fields)} from {name(table)} order by rowid;")
    check(health == "ok", f"integrity_check fails for {db}", health)
    rows = []
    for line in lines:
        rowid, *values = line.split("|")
        row = []
        for value in values:
            kind, _, data = value.partition(":")
            row.append({
                "null": lambda: None,
                "integer": lambda: int(data),
                "real": lambda: struct.unpack(">d", bytes.fromhex(data))[0],
                "text": lambda: bytes.fromhex(data).decode(),
                "blob": lambda: bytes.fromhex(data),
            }[kind]())
        rows.append((int(rowid), row))
    return rows


def agree(db, table, columns, expected, when):
    """sqlite3 must find the file healthy and read exactly the expected rows. bqlite must print the same as sqlite3."""
    wanted = exact(sorted(expected.items()))
    got = exact(rows_from_sqlite(db, table, columns))
    wrong = next((pair for pair in zip(got, wanted) if pair[0] != pair[1]), (len(got), len(wanted)))
    check(got == wanted, f"sqlite3 reads other rows of {table} {when} in {db}", f"got:    {wrong[0]}", f"wanted: {wrong[1]}")
    both(db, f"SELECT rowid, {', '.join(f'quote({name(column)})' for column in columns)} FROM {name(table)};")


# --- Changing a table with one program, and the expected rows with it ---


def insert(db, program, table, expected, rows, rowids=None):
    """Adds rows. Without rowids, the program must choose the next ones."""
    sql = "BEGIN;\n"
    for number, row in enumerate(rows):
        values = ", ".join(map(literal, row))
        sql += f"INSERT INTO {name(table)} VALUES({values});\n" if rowids is None else f"INSERT INTO {name(table)}(rowid, a, b) VALUES({rowids[number]}, {values});\n"
        expected[max(expected, default=0) + 1 if rowids is None else rowids[number]] = row
    PROGRAMS[program](db, sql + "COMMIT;")


def delete(db, program, table, expected, rowids):
    PROGRAMS[program](db, "BEGIN;\n" + "".join(f"DELETE FROM {name(table)} WHERE rowid = {rowid};\n" for rowid in rowids) + "COMMIT;")
    for rowid in rowids:
        del expected[rowid]


def some(rng, expected):
    return rng.sample(sorted(expected), rng.randint(1, max(1, len(expected) // 2))) if expected else []


# --- The scenarios ---


def new_file(db, shape):
    """Lets bqlite make an empty file, or sqlite3 one with this (page size, reserved bytes)."""
    if shape is None:
        programs.create(db)
    else:
        page_size, reserved = shape
        sqlite(db, f"pragma page_size={page_size}; pragma user_version=1;")
        # Apple's sqlite3 reserves 12 bytes or more in every new file, so set the number by hand:
        # in the file header, and in the empty page 1, whose rows start before the reserved bytes.
        data = bytearray(db.read_bytes())
        data[20] = reserved
        data[105:107] = struct.pack(">H", (page_size - reserved) % 65536)
        db.write_bytes(data)


def bqlite_writes(folder, seed):
    rng = random.Random(seed)
    db = folder / f"bqlite-{seed}.db"
    new_file(db, None)
    tables = {"select": ["order", "group by"], "表 'a' \"b\"": ["名", 'x", "y', "'", "é", "É"], "t": [f"c{i}" for i in range(rng.randint(130, 200))]}
    for table, columns in tables.items():
        run_bqlite(db, f"CREATE TABLE {name(table)}({', '.join(map(name, columns))});")
    for table, columns in tables.items():
        expected = {}
        agree(db, table, columns, expected, "after creating the table")
        longest = 3 if table == "t" else 40
        insert(db, "bqlite", table, expected, [random_row(rng, len(columns), longest) for _ in range(3 if table == "t" else 12)])
        agree(db, table, columns, expected, "after inserts")
        delete(db, "bqlite", table, expected, some(rng, expected))
        agree(db, table, columns, expected, "after deletes")
        insert(db, "bqlite", table, expected, [random_row(rng, len(columns), longest) for _ in range(40)])
        agree(db, table, columns, expected, "with several pages")
        delete(db, "bqlite", table, expected, list(expected))
        agree(db, table, columns, expected, "after deleting every row")


free_blocks_read = 0


def sqlite_writes(folder, seed, shape):
    global free_blocks_read
    page_size, reserved = shape
    rng = random.Random(f"{seed} {shape}")
    db = folder / f"sqlite-{seed}-{page_size}-{reserved}.db"
    new_file(db, shape)
    sqlite(db, "create table t(a, b); create view v as select 1; create index i on t(b) where a is 7;")
    expected, room = {}, page_size - reserved - 8
    longest = 10 if page_size < 4096 else 400
    rows = {}
    while room > 0 and len(rows) < 300:
        row = random_row(rng, 2, longest)
        room -= most_bytes(row)
        if room > 0:
            rows[rng.getrandbits(rng.randint(1, 63)) * rng.choice([1, -1])] = row
    insert(db, "sqlite3", "t", expected, list(rows.values()), list(rows))
    agree(db, "t", ["a", "b"], expected, "after sqlite3 wrote it")
    delete(db, "sqlite3", "t", expected, some(rng, expected))
    root = int(sqlite(db, "select rootpage from sqlite_schema where name = 't';")[0])
    has_free_block = db.read_bytes()[(root - 1) * page_size :][1:3] != b"\0\0"
    free_blocks_read += has_free_block
    agree(db, "t", ["a", "b"], expected, "after sqlite3 deleted rows")
    # Only the last of these rows belongs into the index.
    insert(db, "bqlite", "t", expected, [[1, 2], [None, 3], [7, 4]])
    agree(db, "t", ["a", "b"], expected, "after bqlite inserted rows")


def take_turns(folder, seed, shape):
    rng = random.Random(f"{seed} {shape}")
    db = folder / f"turns-{seed}-{shape}.db"
    new_file(db, shape)
    page_size, reserved = shape or (4096, 0)
    columns, expected = ["a", "b"], {}
    run_bqlite(db, "CREATE TABLE people(a, b); CREATE TABLE other(x);")
    agree(db, "people", columns, expected, "after bqlite created it")
    check(db.read_bytes()[44:60] == bytes([0, 0, 0, 4, *[0] * 11, 1]), "a file with a table must name schema format 4 and UTF-8")
    for turn in range(8):
        program = ("sqlite3", "bqlite")[turn % 2]
        delete(db, program, "people", expected, some(rng, expected))
        rows, room = [], page_size - reserved - 8 - sum(map(most_bytes, expected.values()))
        while len(rows) < 20:
            row = random_row(rng, len(columns), 10 if page_size < 4096 else 200)
            room -= most_bytes(row)
            if room < 0:
                break
            rows.append(row)
        insert(db, program, "people", expected, rows)
        agree(db, "people", columns, expected, f"after turn {turn}")
        if turn == 4:
            # sqlite3 keeps the short old rows, and gives the new column its default value.
            sqlite(db, "alter table people add column c default 'new';")
            columns.append("c")
            for row in expected.values():
                row.append("new")
            agree(db, "people", columns, expected, "after sqlite3 added a column")
    PROGRAMS[rng.choice(["bqlite", "sqlite3"])](db, "DROP TABLE other; CREATE TABLE later(x);")
    sqlite(db, "vacuum;")
    # VACUUM gives the rows new rowids, from 1 on.
    expected = dict(enumerate((row for _, row in sorted(expected.items())), start=1))
    agree(db, "people", columns, expected, "after sqlite3 rebuilt the file")
    run_bqlite(db, "CREATE TABLE last(x);")
    agree(db, "last", ["x"], {}, "after bqlite added a table again")


def drop_tables(folder, shape):
    """DROP TABLE must give back every page, and DROP and UPDATE must do the same in both programs."""
    db = folder / f"drop-{shape}.db"
    new_file(db, shape)
    fill = "INSERT INTO {0} VALUES(1, X'00'), (2, 'x');\n" + "INSERT INTO {0} SELECT NULL, a || b FROM {0};\n" * 9 + "UPDATE {0} SET b = zeroblob(id * 20) WHERE id % 50 = 0;\n"
    fill = fill.replace("a || b", "'some text ' || id")
    for program, other in (("bqlite", "sqlite3"), ("sqlite3", "bqlite")):
        PROGRAMS[program](db, "CREATE TABLE gone(id INTEGER PRIMARY KEY, b);\n" + fill.format("gone"))
        PROGRAMS[other](db, "CREATE TABLE stays(id INTEGER PRIMARY KEY, b);\n" + fill.format("stays"))
        both(db, "SELECT id, quote(b) FROM gone;")
        check(both(db, "SELECT * FROM gone;") == both(db, "SELECT * FROM stays;"), "the programs filled two tables in different ways")
        for table in ("stays", "gone"):
            PROGRAMS[program](db, f"DROP TABLE {table};")
            check(sqlite(db, "pragma integrity_check;") == ["ok"], f"integrity_check fails after {program} dropped {table}")
        pages, free = map(int, sqlite(db, "pragma page_count; pragma freelist_count;"))
        check(pages > 20 and free == pages - 1, f"{program} did not give back all pages of the dropped tables", pages, free)
    refused(db, "DROP TABLE gone;", "no table gone")
    run_bqlite(db, "DROP TABLE IF EXISTS gone;")


def refusals(folder):
    db = folder / "refusals.db"
    new_file(db, None)
    run_bqlite(db, "CREATE TABLE people(id INTEGER PRIMARY KEY, name); INSERT INTO people VALUES(1, 'Ann');")
    for sql, reason in [
        ("INSERT INTO people VALUES('Ann');", "has 2 columns but 1 values were supplied"),
        ("INSERT INTO people(name) VALUES('Ann', 30);", "2 values for 1 columns"),
        ("INSERT INTO people(age) VALUES(30);", "no column named age"),
        ("INSERT INTO people VALUES(1, 'Bob');", "UNIQUE constraint failed: people.id"),
        ("INSERT INTO people VALUES('x', 'Bob');", "datatype mismatch"),
        ("INSERT INTO people VALUES(2, 'Bob'), (3, 'Eve'), (1, 'Dan');", "UNIQUE constraint failed: people.id"),
        ("INSERT INTO nobody VALUES(1);", "no table nobody"),
        ("UPDATE people SET id = NULL;", "datatype mismatch"),
        ("UPDATE people SET age = 3;", "no column named age"),
        ("SELECT * FROM nobody;", "no table nobody"),
        ("SELECT age FROM people;", "no column age"),
        ("SELECT people.age FROM people;", "no column people.age"),
        ("SELECT name FROM people, people AS p;", "ambiguous column name: name"),
        ("SELECT id FROM people WHERE count(*) > 1;", "misuse of aggregate function count()"),
        ("SELECT (SELECT 1, 2);", "must have 1 column"),
        ("SELECT 1 UNION SELECT 2, 3;", "UNION"),
        ("SELECT random();", "know the function random"),
        ("SELECT abs(1, 2);", "does not take 2 arguments"),
        ("SELECT 1 LIMIT 'x';", "datatype mismatch"),
        ("SELECT 1 ORDER BY 2;", "does not name a result column"),
        ("CREATE TABLE PEOPLE(a);", "exists already"),
        ("CREATE TABLE sqlite_people(a);", "belong to SQLite"),
        ("CREATE TABLE pets(a, b, A);", "appears twice"),
        ("CREATE TABLE pets(a, UNIQUE (b));", "no column named b"),
        ("CREATE TABLE pets(a PRIMARY KEY, b PRIMARY KEY);", "more than one primary key"),
        ("CREATE TABLE pets(a INTEGER PRIMARY KEY AUTOINCREMENT);", "AUTOINCREMENT"),
        ("CREATE TABLE pets(a, b AS (a + 1));", "computed columns"),
        ("CREATE TABLE pets(a PRIMARY KEY) WITHOUT ROWID;", "WITHOUT ROWID"),
        ("CREATE TABLE pets(a, b, FOREIGN KEY (a, b) REFERENCES people(id));", "has 2 columns, but it refers to 1"),
        ("CREATE INDEX i ON people(lower(name));", "index on an expression"),
        ("CREATE INDEX i ON people(name COLLATE german);", "no collation german"),
        ("CREATE INDEX i ON people(name) WHERE random() > 0;", "random"),
        ("CREATE INDEX people ON people(name);", "exists already"),
        ("DROP INDEX i;", "no index i"),
        ("DELETE FROM sqlite_schema;", "belongs to SQLite"),
        ("COMMIT;", "no transaction is open"),
        ("SELEC 1;", "SELEC"),
        (".nothing", "no command .nothing"),
    ]:
        refused(db, sql, reason)

    wide = folder / "wide.db"
    new_file(wide, (65536, 0))
    names = [f"c{i}" for i in range(2001)]
    refused(wide, f"CREATE TABLE t({', '.join(names)});", "2000 columns")
    run_bqlite(wide, f"CREATE TABLE t({', '.join(names[:2000])}); INSERT INTO t VALUES({', '.join('7' * 2000)});")
    check(both(wide, "SELECT * FROM t; SELECT c0, c1999 FROM t WHERE c1998 = 7;") == ["|".join("7" * 2000), "7|7"], "the row with 2000 columns is wrong")
    check(sqlite(wide, "pragma integrity_check;") == ["ok"], "integrity_check fails with 2000 columns")

    # Tables and files that sqlite3 made and bqlite must not change, or cannot read.
    for number, (sql, read_reason, write_reason) in enumerate([
        ("create table t(a, b, unique(a));", None, None),
        ("create table t(a text primary key, b);", None, None),
        ("create table t(a integer primary key autoincrement, b);", None, "AUTOINCREMENT"),
        ("create table t(a not null, b check (b > 1));", None, None),
        ("create table t(a int, b any) strict;", None, None),
        ("create table t(a, b); create index i on t(a);", None, None),
        ("create table t(a, b); create index i on t(a + 1);", None, "index i"),
        ("create table t(a, b); create trigger g after insert on T begin select 1; end;", None, "trigger g"),
        ("create table t(a primary key, b) without rowid;", "WITHOUT ROWID", "WITHOUT ROWID"),
        ("create table t(a, b as (a + 1));", "computed columns", "computed columns"),
        ("create virtual table t using fts5(a, b);", "no page in the file", "no page in the file"),
        ("create table t(a, b); insert into t values(1, cast(x'ff' as text));", "not UTF-8", None),
        ("pragma encoding = 'UTF-16le'; create table t(a, b);", "UTF-16", "UTF-16"),
        ("pragma journal_mode = wal; create table t(a, b);", None, None),
        ("create view t as select 1; create table u(a);", "views", "views"),
        ("create table t(a, b); insert into t(rowid) values(9223372036854775807);", None, "largest possible rowid"),
    ]):
        made = folder / f"made-{number}.db"
        sqlite(made, sql)
        if read_reason:
            refused(made, "SELECT * FROM t;", read_reason)
        else:
            both(made, "SELECT * FROM t;")
        if write_reason:
            refused(made, "INSERT INTO t VALUES(1, 2);", write_reason)
            if "rowid" not in write_reason:
                refused(made, "DELETE FROM t;", write_reason)
                refused(made, "DROP TABLE t;", write_reason)
        else:
            run_bqlite(made, "INSERT INTO t VALUES(1, 2);")
            check(sqlite(made, "pragma integrity_check;") == ["ok"], "integrity_check fails after an insert")

    names = folder / "names.db"
    sqlite(names, "create table t(a); create index i on t(a); create view v as select 1; create trigger g after insert on t begin select 1; end;")
    for table in ("T", "I", "V"):
        refused(names, f"CREATE TABLE {table}(a);", "exists already")
    run_bqlite(names, "CREATE TABLE g(a); INSERT INTO g VALUES(1);")
    agree(names, "g", ["a"], {1: [1]}, "with the name of a trigger")

    vacuum = folder / "vacuum.db"
    sqlite(vacuum, "pragma auto_vacuum = full; create table t(a);")
    refused(vacuum, "CREATE TABLE u(a);", "auto-vacuum")
    run_bqlite(vacuum, "INSERT INTO t VALUES(1);")
    agree(vacuum, "t", ["a"], {1: [1]}, "in an auto-vacuum file")

    cut = folder / "cut.db"
    cut.write_bytes(db.read_bytes()[:4096])
    refused(cut, "SELECT * FROM people;", "ends after 1")


SCRIPT = """
-- Several statements on a line, one on several lines, and comments between them.
CREATE TABLE t(id INTEGER PRIMARY KEY, a TEXT DEFAULT 'none', r REAL); INSERT INTO t(r) VALUES(1), (2.5);
SELECT a,
       r /* a ; in a comment */ , 'a ; in a text
on two lines'
  FROM t
  ;
-- An error ends the rest of its line, and the next line runs.
SELECT 1; SELECT nothing; SELECT 2;
SELECT 3;
INSERT INTO t VALUES(5, 'five', 5), (1, 'one', 1);
UPDATE t SET id = id + 1;
BEGIN; INSERT INTO t VALUES(9, 'nine', 9);
INSERT INTO t VALUES(10, 'ten', 10), (9, 'nine', 9);
UPDATE t SET id = 9 WHERE id < 3; SELECT 'a statement that fails while it runs does not end the line';
COMMIT;
BEGIN; DELETE FROM t; SELECT 'none' FROM t; ROLLBACK;
SELECT * FROM t;
SELECT char(7, 27, 13, 65), 'tab\t', X'41FF0042', NULL, 1e100, -0.0;
SELECT * FROM t WHERE id = 'x' OR id = 2.0
"""


def same_script(folder):
    """One file with SQL must give the same output, the same rows, and the same exit status."""
    runs = []
    for command, db in (([programs.bqlite, "shell"], folder / "script-bqlite.db"), ([part for part in programs.SQLITE if part != "-bail"], folder / "script-sqlite3.db")):
        new_file(db, (4096, 0))
        script = programs.for_bqlite(SCRIPT) if command[0] == programs.bqlite else SCRIPT
        done = subprocess.run([*command, str(db)], input=script.encode(), capture_output=True)
        lines = re.findall(r"near line (\d+)", done.stderr.decode())
        runs.append((done.stdout, lines, done.returncode, sqlite(db, "select * from t; pragma integrity_check;")))
    check(runs[0] == runs[1], "a script gives another result", *runs)
    check(len(runs[0][1]) == 5 and runs[0][2] == 1, "the script must have five errors", runs[0])


def main():
    began = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="bqlite-judge-") as name:
        folder = pathlib.Path(name)
        programs.build(folder, syncs=False)
        jobs = [(refusals, folder), (same_script, folder)]
        jobs += [(drop_tables, folder, shape) for shape in SHAPES[:4]]
        for seed in SEEDS:
            jobs.append((bqlite_writes, folder, seed))
            jobs += [(sqlite_writes, folder, seed, shape) for shape in SHAPES]
            jobs += [(take_turns, folder, seed, shape) for shape in [None, *SHAPES]]
        programs.run_together(jobs)
    check(free_blocks_read > 0, "no page from sqlite3 had a free block, so that case was not tested")
    print(f"bqlite and sqlite3 agree: {programs.checks} checks, {free_blocks_read} pages with free blocks, {time.monotonic() - began:.0f} seconds")


if __name__ == "__main__":
    main()
