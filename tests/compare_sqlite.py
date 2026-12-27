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

ROOT = pathlib.Path(__file__).resolve().parent.parent
SEEDS = range(3)
# (page size, reserved bytes per page) of the files that sqlite3 makes.
SHAPES = [(512, 0), (512, 32), (1024, 0), (4096, 0), (4096, 12), (65536, 0), (65536, 12)]

checks = 0


def check(ok, what, *details):
    global checks
    checks += 1
    if not ok:
        print("DIFFERENCE:", what, *details, sep="\n  ")
        sys.exit(1)


# --- The two programs ---


def sqlite(db, sql):
    """Runs SQL in the real sqlite3 and returns its output lines."""
    command = ["/usr/bin/sqlite3", "-batch", "-bail", "-init", "/dev/null", str(db)]
    done = subprocess.run(command, input=sql.encode(), capture_output=True)
    check(done.returncode == 0 and not done.stderr, f"sqlite3 failed on {db}", sql[:300], done.stderr.decode())
    return done.stdout.decode().splitlines()


def shell(db, commands):
    """Runs commands in one bqlite shell and returns what it printed, without the greeting."""
    done = subprocess.run([BQLITE, "shell", str(db)], input="\n".join(commands).encode(), capture_output=True)
    check(done.returncode == 0, f"the bqlite shell stopped on {db}", commands[-1][:300], done.stderr.decode()[:500])
    return done.stdout.split(b"\n", 1)[1], done.stderr.decode()


def change(db, commands):
    """Runs commands that must all work."""
    out, errors = shell(db, commands)
    check(errors == "", f"bqlite refused a good command on {db}", errors)
    return out.decode().splitlines()


def refused(db, command, reason):
    """Runs a command that must be refused for `reason`, without changing the file."""
    before = db.read_bytes()
    out, errors = shell(db, [command])
    check(out == b"" and errors.startswith("error: ") and reason in errors, f"expected a refusal: {command[:100]}", f"wanted: {reason}", out[:200], errors)
    check(db.read_bytes() == before, f"a refused command changed the file: {command[:100]}")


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


def for_bqlite(v):
    if v is None:
        return "null"
    if isinstance(v, bytes):
        return f"X'{v.hex()}'"
    if isinstance(v, str):
        return "'" + v.replace("'", "''") + "'"
    return repr(v).replace("inf", "1e999")


def for_sqlite(v):
    # Hexadecimal forms, so that no text or number parser stands between the test and the file.
    if v is None:
        return "null"
    if isinstance(v, bytes):
        return f"x'{v.hex()}'"
    if isinstance(v, str):
        return f"cast(x'{v.encode().hex()}' as text)"
    if isinstance(v, float):
        return f"ieee754_from_blob(x'{struct.pack('>d', v).hex()}')"
    return str(v) if v > -(2**63) else "(-9223372036854775807 - 1)"


def exact(rows):
    """Rows in a form where 1, 1.0, and '1' differ, and so do 0.0 and -0.0."""
    return [(rowid, [(type(v).__name__, repr(v)) for v in values]) for rowid, values in rows]


# --- Reading a table with both programs ---


VALUE = re.compile(rb"\|(?:(NULL)|X'([0-9A-F]*)'|'((?:[^']|'')*)'|([^|\n]+))")


def rows_from_bqlite(db, table):
    out, errors = shell(db, [f"select {name_for_bqlite(table)}"])
    check(errors == "", f"bqlite cannot read {table} in {db}", errors)
    rows, at = [], 0
    while at < len(out):
        rowid = re.compile(rb"-?\d+").match(out, at)
        at, values = rowid.end(), []
        while out[at : at + 1] == b"|":
            found = VALUE.match(out, at)
            null, blob, text, number = found.groups()
            if null:
                values.append(None)
            elif blob is not None:
                values.append(bytes.fromhex(blob.decode()))
            elif text is not None:
                values.append(text.decode().replace("''", "'"))
            else:
                values.append(int(number) if re.fullmatch(rb"-?\d+", number) else float(number))
            at = found.end()
        check(out[at : at + 1] == b"\n", "bqlite printed a row that cannot be read back", out[at : at + 80])
        at += 1
        rows.append((int(rowid[0]), values))
    return rows


def rows_from_sqlite(db, table, columns):
    """Reads the rows, and checks the whole file with `integrity_check` first."""
    fields = [
        f"typeof({c}) || ':' || case typeof({c}) when 'integer' then {c} when 'real' then hex(ieee754_to_blob({c})) else hex(cast({c} as blob)) end"
        for c in map(name_for_sqlite, columns)
    ]
    # `null || text` is null, so a null value prints nothing after its type.
    fields = [f"coalesce({f}, 'null:')" for f in fields]
    health, *lines = sqlite(db, f"pragma integrity_check; select rowid, {', '.join(fields)} from {name_for_sqlite(table)} order by rowid;")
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


def name_for_sqlite(name):
    return '"' + name.replace('"', '""') + '"'


def name_for_bqlite(name):
    return "'" + name.replace("'", "''") + "'"


def agree(db, table, columns, expected, when):
    """Both programs must read exactly the expected rows, and sqlite3 must find the file healthy."""
    wanted = exact(sorted(expected.items()))
    for program, rows in (("sqlite3", rows_from_sqlite(db, table, columns)), ("bqlite", rows_from_bqlite(db, table))):
        got = exact(rows)
        wrong = next((pair for pair in zip(got, wanted) if pair[0] != pair[1]), (len(got), len(wanted)))
        check(got == wanted, f"{program} reads other rows of {table} {when} in {db}", f"got:    {wrong[0]}", f"wanted: {wrong[1]}")


# --- Changing a table with one program, and the expected rows with it ---


def bqlite_insert(db, table, expected, rows):
    out = change(db, [" ".join(["insert", name_for_bqlite(table), *map(for_bqlite, row)]) for row in rows])
    for row, line in zip(rows, out, strict=True):
        rowid = max(expected, default=0) + 1
        check(line == f"inserted row {rowid}", "bqlite chose another rowid", line, f"wanted {rowid}")
        expected[rowid] = row


def sqlite_insert(db, table, expected, rows):
    sql = "begin;"
    for row in rows:
        sql += f"insert into {name_for_sqlite(table)} values({', '.join(map(for_sqlite, row))});\n"
        expected[max(expected, default=0) + 1] = row
    sqlite(db, sql + "commit;")


def bqlite_delete(db, table, expected, rowids):
    change(db, [f"delete {name_for_bqlite(table)} {rowid}" for rowid in rowids])
    for rowid in rowids:
        del expected[rowid]


def sqlite_delete(db, table, expected, rowids):
    sqlite(db, "begin;" + "".join(f"delete from {name_for_sqlite(table)} where rowid = {rowid};" for rowid in rowids) + "commit;")
    for rowid in rowids:
        del expected[rowid]


def some(rng, expected):
    return rng.sample(sorted(expected), rng.randint(1, max(1, len(expected) // 2))) if expected else []


# --- The scenarios ---


def new_file(db, shape):
    """Lets bqlite make an empty file, or sqlite3 one with this (page size, reserved bytes)."""
    if shape is None:
        subprocess.run([BQLITE, "create", str(db.parent), db.name], check=True, capture_output=True)
    else:
        sqlite(db, f"pragma page_size={shape[0]};\n.filectrl reserve_bytes {shape[1]}\npragma user_version=1;")


def bqlite_writes(folder, seed):
    rng = random.Random(seed)
    db = folder / f"bqlite-{seed}.db"
    new_file(db, None)
    tables = {"select": ["order", "group by"], "表 'a' \"b\"": ["名", 'x", "y', "'", "é", "É"], "t": [f"c{i}" for i in range(rng.randint(130, 200))]}
    for table, columns in tables.items():
        change(db, [" ".join(["table", name_for_bqlite(table), *map(name_for_bqlite, columns)])])
    for table, columns in tables.items():
        expected = {}
        agree(db, table, columns, expected, "after creating the table")
        longest = 3 if table == "t" else 40
        bqlite_insert(db, table, expected, [random_row(rng, len(columns), longest) for _ in range(3 if table == "t" else 12)])
        agree(db, table, columns, expected, "after inserts")
        bqlite_delete(db, table, expected, some(rng, expected))
        agree(db, table, columns, expected, "after deletes")
        # Fill the page. The first refused row ends it.
        while True:
            row = random_row(rng, len(columns), longest)
            command = " ".join(["insert", name_for_bqlite(table), *map(for_bqlite, row)])
            before = db.read_bytes()
            if shell(db, [command])[0]:
                expected[max(expected) + 1] = row
                continue
            check(db.read_bytes() == before, "a refused insert changed the file")
            refused(db, command, "the table is full")
            break
        agree(db, table, columns, expected, "with a full page")
        bqlite_delete(db, table, expected, list(expected))
        agree(db, table, columns, expected, "after deleting every row")


free_blocks_read = 0


def sqlite_writes(folder, seed, shape):
    global free_blocks_read
    page_size, reserved = shape
    rng = random.Random(f"{seed} {shape}")
    db = folder / f"sqlite-{seed}-{page_size}-{reserved}.db"
    new_file(db, shape)
    columns = ["a", "b", "c"]
    sqlite(db, "create table t(a, b, c); create view v as select 1; create index i on t(b) where a is 7;")
    expected, room = {}, page_size - reserved - 8
    longest = 10 if page_size < 4096 else 400
    while room > 0 and len(expected) < 300:
        row = random_row(rng, 3, longest)
        room -= most_bytes(row)
        if room > 0:
            expected[rng.getrandbits(rng.randint(1, 63)) * rng.choice([1, -1])] = row
    values = ", ".join(f"({rowid}, {', '.join(map(for_sqlite, row))})" for rowid, row in expected.items())
    sqlite(db, f"insert into t(rowid, a, b, c) values {values};")
    agree(db, "t", columns, expected, "after sqlite3 wrote it")
    sqlite_delete(db, "t", expected, some(rng, expected))
    root = int(sqlite(db, "select rootpage from sqlite_schema where name = 't';")[0])
    free_blocks_read += db.read_bytes()[(root - 1) * page_size :][1:3] != b"\0\0"
    agree(db, "t", columns, expected, "after sqlite3 deleted rows")
    refused(db, "insert t 1 2 3", "index i")


def take_turns(folder, seed, shape):
    rng = random.Random(f"{seed} {shape}")
    db = folder / f"turns-{seed}-{shape}.db"
    new_file(db, shape)
    page_size, reserved = shape or (4096, 0)
    columns, expected = ["a", "b"], {}
    change(db, ["table people a b", "table other x"])
    agree(db, "people", columns, expected, "after bqlite created it")
    check(db.read_bytes()[44:60] == bytes([0, 0, 0, 4, *[0] * 11, 1]), "a file with a table must name schema format 4 and UTF-8")
    for turn in range(8):
        insert, delete = (bqlite_insert, bqlite_delete) if turn % 2 else (sqlite_insert, sqlite_delete)
        delete(db, "people", expected, some(rng, expected))
        rows, room = [], page_size - reserved - 8 - sum(map(most_bytes, expected.values()))
        while len(rows) < 20:
            row = random_row(rng, len(columns), 10 if page_size < 4096 else 200)
            room -= most_bytes(row)
            if room < 0:
                break
            rows.append(row)
        if rows:
            insert(db, "people", expected, rows)
        agree(db, "people", columns, expected, f"after turn {turn}")
        if turn == 4:
            # sqlite3 keeps the short old rows, and gives the new column the value null.
            sqlite(db, 'alter table people add column "c";')
            columns.append("c")
            for row in expected.values():
                row.append(None)
            agree(db, "people", columns, expected, "after sqlite3 added a column")
    sqlite(db, "drop table other; create table later(x); vacuum;")
    # VACUUM gives the rows new rowids, from 1 on.
    expected = dict(enumerate((row for _, row in sorted(expected.items())), start=1))
    agree(db, "people", columns, expected, "after sqlite3 rebuilt the file")
    change(db, ["table last x"])
    agree(db, "last", ["x"], {}, "after bqlite added a table again")


def refusals(folder):
    db = folder / "refusals.db"
    new_file(db, None)
    change(db, ["table people name age", "insert people 'Ann' 30"])
    long = "'" + "x" * 5000 + "'"
    for command, reason in [
        (f"insert people {long} 1", "one page holds rows up to 4061 bytes"),
        ("insert people 'Ann'", "has 2 columns"),
        ("insert people 'Ann' 30 1", "has 2 columns"),
        ("insert people Ann 30", "not a value"),
        ("insert people 'Ann 30", "a quote is not closed"),
        ("insert nobody 1", "no table nobody"),
        ("select nobody", "no table nobody"),
        ("delete people 2", "no row 2"),
        ("delete people x", "not a rowid"),
        ("delete people", "needs one rowid"),
        ("table PEOPLE a", "exists already"),
        ("table sqlite_people a", "belong to SQLite"),
        ("table pets a b A", "appears twice"),
        ("table pets", "1 to 2000 columns"),
        (f"table pets {long}", "no room for the table"),
        ("drop people", "no command drop"),
    ]:
        refused(db, command, reason)
    # The largest record that stays in one page: 4061 bytes, 4 of them the record header.
    change(db, ["delete people 1", f"insert people '{'x' * 4057}' null"])
    agree(db, "people", ["name", "age"], {1: ["x" * 4057, None]}, "with the longest row")
    change(db, ["delete people 1"])
    refused(db, f"insert people '{'x' * 4058}' null", "one page holds rows up to")

    wide = folder / "wide.db"
    new_file(wide, (65536, 0))
    names = [f"c{i}" for i in range(2001)]
    refused(wide, f"table t {' '.join(names)}", "1 to 2000 columns")
    change(wide, [f"table t {' '.join(names[:2000])}", f"insert t {' '.join(['7'] * 2000)}"])
    check(rows_from_bqlite(wide, "t") == [(1, [7] * 2000)], "bqlite reads another row with 2000 columns")
    check(sqlite(wide, "select c0, c1999 from t; pragma integrity_check;") == ["7|7", "ok"], "sqlite3 reads another row with 2000 columns")

    # Tables and files that sqlite3 made and bqlite must not change, or cannot read.
    only_reads = "Change this table with sqlite3"
    for sql, read_reason, write_reason in [
        ("create table t(a, b);", None, only_reads),
        ('create table "t"("a" text, "b");', None, only_reads),
        ('create table "t"("a",  "b");', None, only_reads),
        ('create table "t"("a", "b", unique("a"));', None, "index sqlite_autoindex"),
        ('create table "t"("a", "b"); create index i on t(a);', None, "index i"),
        ('create table "t"("a", "b"); create trigger g after insert on T begin select 1; end;', None, "trigger g"),
        ('create table "t"("a" primary key, "b") without rowid;', "WITHOUT ROWID", only_reads),
        ("create virtual table t using fts5(a, b);", "no page in the file", only_reads),
        ('create table "t"("a", "b"); insert into t values(1, zeroblob(4090));', "too long for one page", "too long for one page"),
        ('create table "t"("a", "b"); insert into t select value, zeroblob(100) from generate_series(1, 99);', "more than one page", "more than one page"),
        ("""create table "t"("a", "b"); insert into t values(1, cast(x'ff' as text));""", "not UTF-8", None),
        ('pragma encoding = "UTF-16le"; create table "t"("a", "b");', "UTF-16", "UTF-16"),
        ('pragma journal_mode = wal; create table "t"("a", "b");', "WAL", "WAL"),
        ('create view t as select 1; create table "u"("a");', "no table t", "no table t"),
        ('create table "t"("a", "b"); insert into t(rowid) values(9223372036854775807);', None, "largest possible rowid"),
    ]:
        made = folder / f"made-{checks}.db"
        sqlite(made, sql)
        if read_reason:
            refused(made, "select t", read_reason)
        else:
            shell(made, ["select t"])
        if write_reason:
            refused(made, "insert t 1 2", write_reason)
            if "rowid" not in write_reason:
                refused(made, "delete t 1", write_reason)
        else:
            change(made, ["insert t 1 2"])
            check(sqlite(made, "pragma integrity_check;") == ["ok"], "integrity_check fails after an insert")

    names = folder / "names.db"
    sqlite(names, "create table t(a); create index i on t(a); create view v as select 1; create trigger g after insert on t begin select 1; end;")
    for name in ("T", "I", "V"):
        refused(names, f"table {name} a", "exists already")
    change(names, ["table g a", "insert g 1"])
    agree(names, "g", ["a"], {1: [1]}, "with the name of a trigger")

    vacuum = folder / "vacuum.db"
    sqlite(vacuum, 'pragma auto_vacuum = full; create table "t"("a");')
    refused(vacuum, "table u a", "auto-vacuum")
    change(vacuum, ["insert t 1"])
    agree(vacuum, "t", ["a"], {1: [1]}, "in an auto-vacuum file")

    many = folder / "many.db"
    sqlite(many, "".join(f"create table t{i}(a);" for i in range(200)))
    refused(many, "table u a", "more than one page")
    full = folder / "full.db"
    new_file(full, (512, 0))
    while shell(full, [f"table t{full.stat().st_size} a"])[0]:
        pass
    refused(full, f"table t{full.stat().st_size} a", "no room for the table")
    check(sqlite(full, "pragma integrity_check;") == ["ok"], "integrity_check fails with a full page 1")

    cut = folder / "cut.db"
    cut.write_bytes(db.read_bytes()[:4096])
    refused(cut, "select people", "ends after 1")


def main():
    global BQLITE
    began = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="bqlite-judge-") as name:
        folder = pathlib.Path(name)
        BQLITE = str(folder / "bqlite")
        subprocess.run(["tools/blood", "build", "-o", BQLITE], cwd=ROOT, check=True, capture_output=True)
        refusals(folder)
        for seed in SEEDS:
            bqlite_writes(folder, seed)
            for shape in SHAPES:
                sqlite_writes(folder, seed, shape)
            for shape in [None, *SHAPES]:
                take_turns(folder, seed, shape)
    check(free_blocks_read > 0, "no page from sqlite3 had a free block, so that case was not tested")
    print(f"bqlite and sqlite3 agree: {checks} checks, {free_blocks_read} pages with free blocks, {time.monotonic() - began:.0f} seconds")


main()
