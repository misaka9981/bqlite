"""Checks PRAGMA integrity_check and PRAGMA quick_check of bqlite against sqlite3. For the same file, both must say `ok`, or both must not.

Healthy databases with all kinds of tables and indexes come from both programs. Then they are damaged: at random places of the bytes,
and in ways that only the rows show, such as a value that changes in a table but not in its index. The judge is the sqlite3 inside of
Python, and for some of the files also the program of macOS, which is older.

The names in the answers must be right too. For that, there is one file with a known damage for each rule.

  python3 -I tests/compare_check.py [NUMBER OF DAMAGED FILES [FIRST SEED]]
"""

import collections
import contextlib
import pathlib
import random
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import compare_search
import programs
from programs import check

DAMAGED = 3000
DATABASES = 60

# --- The two answers ---


def by_bqlite(db, sql="PRAGMA integrity_check"):
    """What bqlite says: the rows, and its error if there is one."""
    try:
        done = subprocess.run([programs.bqlite, str(db), sql], capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        check(False, f"the check of {db} does not end", sql)
    lines, error = done.stdout.decode(errors="replace").splitlines(), done.stderr.decode(errors="replace").strip()
    check(done.returncode == (1 if error else 0) and (not error or error.startswith("error") or "is not a SQLite database: " in error), f"bqlite stopped on {db}", sql, done.returncode, error[:2000])
    check(lines or error, f"bqlite says nothing about {db}", sql)
    return lines + ([error] if error else [])


def by_python(db, sql="PRAGMA integrity_check"):
    """What the sqlite3 of Python says."""
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as file:
        file.text_factory = lambda text: text.decode(errors="replace")
        try:
            return [row[0] for row in file.execute(sql)]
        except (sqlite3.Error, UnicodeDecodeError) as error:
            return [f"error: {error}"]  # The message itself can have a name that is not UTF-8.


def by_macos(db, sql="PRAGMA integrity_check"):
    """What the program sqlite3 of macOS says."""
    done = subprocess.run([*programs.SQLITE, str(db), sql], capture_output=True)
    return (done.stdout + done.stderr).decode(errors="replace").splitlines()


# --- Healthy databases ---


def literal(rng, kind):
    """A value that fits a column of this type, and often one that others have too."""
    n = rng.choice([rng.randint(-3, 9), rng.randint(0, 300), rng.randint(-(2**40), 2**40), 2**63 - 1])
    word = rng.choice(["rain", "Rain", "RAIN ", "sun", "", "it's", "Zoë", "5x", "word " * rng.choice([1, 9, 80, 700])]) + rng.choice(["", str(rng.randint(0, 99))])
    text = "'" + word.replace("'", "''") + "'"
    real = rng.choice(["0.5", "-2.25", "3.0", "1e300", "7.0", f"{rng.random()}", "-0.0", "1e15"])
    blob = f"x'{rng.randbytes(rng.choice([0, 3, 40, 900])).hex()}'"
    choices = {"INT": [str(n)] * 5, "INTEGER": [str(n)] * 5, "REAL": [real, real, str(n)], "TEXT": [text] * 5, "BLOB": [blob] * 5, "": [str(n), text, real, blob], "NUMERIC": [str(n), real, "'x'", blob], "VARCHAR(9)": [text, blob], "ANY": [str(n), text, real, blob]}[kind]
    return rng.choice(choices)


class Database:
    """The statements for a random database. Each program can run them."""

    def __init__(self, rng, who):
        self.rng, self.who, self.tables = rng, who, {}

    def name(self, start, number):
        return self.rng.choice([f"{start}{number}", f"{start}{number}", f'"{start} {number}"', f'"{start}.""{number}"'])

    def create(self, number):
        rng = self.rng
        name, strict = self.name("t", number), rng.random() < 0.25
        types = ["INT", "INTEGER", "REAL", "TEXT", "BLOB", "ANY"] if strict else ["INT", "", "REAL", "TEXT", "BLOB", "NUMERIC", "VARCHAR(9)", "INTEGER"]
        columns, lines = [], []
        if rng.random() < 0.6:
            columns.append(("id", "INTEGER", True))
            lines.append(f"id INTEGER PRIMARY KEY{rng.choice(['', '', ' AUTOINCREMENT']) if self.who == 'sqlite3' else ''}")
        for i in range(rng.randint(1, 5)):
            kind, not_null = rng.choice(types), rng.random() < 0.25
            column = rng.choice([f"c{i}", f"c{i}", f'"c {i}"'])
            columns.append((column, kind, not_null))
            rule = rng.choice(["", "", "", " UNIQUE", f" CHECK ({column} <> 13)", f" CHECK (typeof({column}) <> 'real' OR {column} < 1e299)", " DEFAULT 7" if kind in ("INT", "", "NUMERIC", "ANY") else ""])
            lines.append(f"{column} {kind}{' NOT NULL' if not_null else ''}{rng.choice(['', '', ' COLLATE NOCASE', ' COLLATE RTRIM'])}{rule}")
        if len(columns) > 2 and rng.random() < 0.3:
            lines.append(f"{rng.choice(['UNIQUE', 'UNIQUE', 'PRIMARY KEY' if columns[0][0] != 'id' else 'UNIQUE'])}({columns[-1][0]}, {columns[1][0]})")
        self.tables[name] = columns
        yield f"CREATE TABLE {name}({', '.join(lines)}){' STRICT' if strict else ''}"
        for i in range(rng.choice([0, 1, 1, 2, 3])):
            parts = [f"{column}{rng.choice(['', '', ' COLLATE NOCASE', ' COLLATE RTRIM', ' COLLATE BINARY'])}{rng.choice(['', '', ' DESC'])}" for column, _, _ in rng.sample(columns, rng.randint(1, min(3, len(columns))))]
            first = columns[-1][0]
            where = rng.choice(["", "", f" WHERE {first} IS NOT NULL", f" WHERE {first} > 5", f" WHERE {columns[0][0]} < 40 OR {first} = 'sun'"])
            yield f"CREATE {rng.choice(['', '', 'UNIQUE '])}INDEX {self.name('i', f'{number}_{i}')} ON {name}({', '.join(parts)}){where}"

    def rows(self, table, count):
        columns = self.tables[table]
        for _ in range(count):
            values = ["NULL" if column == "id" or self.rng.random() < 0.15 and not not_null else literal(self.rng, kind) for column, kind, not_null in columns]
            yield f"INSERT OR IGNORE INTO {table}({', '.join(name for name, _, _ in columns)}) VALUES ({', '.join(values)})"

    def changes(self, table, count):
        rng, columns = self.rng, self.tables[table]
        for _ in range(count):
            column, kind, not_null = rng.choice(columns)
            # Not the largest rowid. After it, sqlite3 looks for a free one at random, and bqlite refuses the next row.
            value = str(rng.randint(-3, 2000)) if column == "id" else literal(rng, kind)
            yield rng.choice([f"DELETE FROM {table} WHERE rowid % {rng.randint(2, 9)} = 1", f"UPDATE OR IGNORE {table} SET {column} = {value} WHERE rowid % {rng.randint(2, 9)} = 0", f"UPDATE OR REPLACE {table} SET rowid = rowid + 1000 WHERE rowid < {rng.randint(1, 30)}"])

    def statements(self, size):
        rng = self.rng
        for number in range(rng.randint(1, 3)):
            yield from self.create(number)
        for table in list(self.tables):
            yield from self.rows(table, rng.choice([0, 1, size, size, size]))
            yield from self.changes(table, rng.randint(0, 3))
            if rng.random() < 0.3:
                yield f"ALTER TABLE {table} ADD COLUMN added TEXT{rng.choice(['', ' DEFAULT 5', chr(32) + 'NOT NULL DEFAULT ' + repr('some rain')])}"
                self.tables[table].append(("added", "TEXT", True))
                yield from self.rows(table, rng.choice([0, 5, size]))
        table = rng.choice(list(self.tables))
        if rng.random() < 0.5:
            yield f"CREATE VIEW v AS SELECT * FROM {table} WHERE '{'long ' * 15}' <> ''"  # See `view_hides`.
        if rng.random() < 0.3:
            yield from ["CREATE TABLE gone(a, b)", *(f"INSERT INTO gone VALUES({i}, '{'x' * rng.choice([9, 900])}')" for i in range(size)), "DROP TABLE gone"]
        if self.who == "sqlite3":
            if rng.random() < 0.5:
                yield f"CREATE TRIGGER r AFTER INSERT ON {table} BEGIN SELECT 1; END"
            if rng.random() < 0.3:
                yield "ANALYZE"
        elif rng.random() < 0.5:
            yield from ["CREATE TABLE posts(id INTEGER PRIMARY KEY, title TEXT, n REAL)", 'CREATE FULLTEXT INDEX "the words" ON posts(title, n)']
            yield from (f"INSERT INTO posts VALUES({i}, {literal(rng, 'TEXT')}, {literal(rng, 'REAL')})" for i in range(min(size, 30)))


def new_file(rng, db):
    """An empty database with a random page size, reserved bytes, and auto_vacuum. Returns whether it has pointer maps."""
    page_size, vacuum = rng.choice([512, 512, 512, 1024, 1024, 4096, 65536]), rng.choice([0, 0, 0, 1, 2])
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as file:
        file.execute(f"PRAGMA page_size = {page_size}")
        file.execute(f"PRAGMA auto_vacuum = {vacuum}")
        file.execute("VACUUM")
    data = bytearray(db.read_bytes())
    data[20] = rng.choice([0, 0, 0, 8, 32])
    data[105:107] = struct.pack(">H", (page_size - data[20]) % 65536)
    db.write_bytes(data)
    return vacuum


def make(folder, seed):
    """Makes a healthy database and checks that both programs say so. Returns its bytes."""
    rng = random.Random(f"check {seed}")
    db, who = folder / f"healthy{seed}.db", rng.choice(["bqlite", "sqlite3"])
    while new_file(rng, db) and who == "bqlite":
        pass  # bqlite only reads files with pointer maps.
    statements = list(Database(rng, who).statements(rng.choice([5, 40, 200])))
    if who == "bqlite":
        programs.run_bqlite(db, "BEGIN;\n" + ";\n".join(statements) + ";\nCOMMIT;")
    else:
        with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as file:
            for sql in ["BEGIN", *statements, "COMMIT"]:
                file.execute(sql)
    if rng.random() < 0.2:
        programs.use_wal(db, always=True)
    for sql in ("PRAGMA integrity_check", "PRAGMA quick_check"):
        for answer in (by_bqlite, by_python, by_macos):
            check(answer(db, sql) == ["ok"], f"seed {seed}: {answer.__name__} finds a healthy file of {who} damaged", sql, answer(db, sql)[:5], *statements)
    return who, db.read_bytes()


# --- Damages ---


def page_size_of(data):
    """The file has the number 1 for 65,536, which does not fit in 2 bytes."""
    size = struct.unpack_from(">H", data, 16)[0]
    return size if size > 1 else 65536


def cells_of(data, size, page):
    """The places of the cells of a page, or an empty list if it is no page of a tree."""
    start = (page - 1) * size + (100 if page == 1 else 0)
    kind = data[start]
    if kind not in (2, 5, 10, 13):
        return start, []
    first = start + (8 if kind > 8 else 12)
    count = struct.unpack_from(">H", data, start + 3)[0]
    return start, [first + 2 * i for i in range(count) if first + 2 * i + 2 <= len(data)]


def some_byte(rng, data, size):
    at = rng.randrange(len(data))
    return f"byte {at}", at


def in_page_header(rng, data, size):
    start, _ = cells_of(data, size, rng.randint(1, len(data) // size))
    at = start + rng.randrange(12)
    return f"byte {at}, in a page header", at


def in_file_header(rng, data, size):
    at = rng.randrange(16, 100)
    return f"byte {at}, in the file header", at


def in_cell(rng, data, size):
    """One of the first bytes of a cell: its size, its rowid, its child, and the header of its record."""
    page = rng.randint(1, len(data) // size)
    _, cells = cells_of(data, size, page)
    if not cells:
        return some_byte(rng, data, size)
    at = (page - 1) * size + struct.unpack_from(">H", data, rng.choice(cells))[0] + rng.randrange(12)
    return f"byte {at}, in a cell of page {page}", min(at, len(data) - 1)


def change_byte(rng, data, size):
    what, at = rng.choice([some_byte, some_byte, in_page_header, in_file_header, in_cell, in_cell])(rng, data, size)
    old = data[at]
    data[at] = rng.choice([old ^ 1 << rng.randrange(8), (old + 1) % 256, (old - 1) % 256, 0, 255, rng.randrange(256)])
    return f"{what}, from {old} to {data[at]}"


def swap_pages(rng, data, size):
    a, b = (rng.randint(2, max(2, len(data) // size)) for _ in range(2))
    one, other = slice((a - 1) * size, a * size), slice((b - 1) * size, b * size)
    data[one], data[other] = data[other], data[one]
    return f"pages {a} and {b} change places"


def copy_page(rng, data, size):
    a, b = (rng.randint(2, max(2, len(data) // size)) for _ in range(2))
    data[(a - 1) * size : a * size] = data[(b - 1) * size : b * size]
    return f"page {a} becomes a copy of page {b}"


def swap_cells(rng, data, size):
    page = rng.randint(1, len(data) // size)
    _, cells = cells_of(data, size, page)
    if len(cells) < 2:
        return "nothing"
    a, b = rng.sample(cells, 2) if rng.random() < 0.5 else (cells[i := rng.randrange(len(cells) - 1)], cells[i + 1])
    data[a : a + 2], data[b : b + 2] = data[b : b + 2], data[a : a + 2]
    return f"two cells of page {page} change places"


def drop_cell(rng, data, size):
    """The page has one cell less, but the rest stays right: the bytes of the cell are a free block now."""
    page = rng.randint(1, len(data) // size)
    start, cells = cells_of(data, size, page)
    if not cells:
        return "nothing"
    data[start + 3 : start + 5] = struct.pack(">H", len(cells) - 1)
    return f"page {page} forgets its last cell"


def change_number(rng, data, size):
    """Another page number at a place where one can be: in the free list, in a cell, at the end of a cell, or in a header."""
    pages = len(data) // size
    page = rng.randint(1, pages)
    start, cells = cells_of(data, size, page)
    at = rng.choice([32, 36, 28, 52, (page - 1) * size, (page - 1) * size + 4, (page - 1) * size + 8, start + 8, *((page - 1) * size + struct.unpack_from(">H", data, cell)[0] for cell in cells[-1:])])
    at = min(at, len(data) - 4)
    old, new = struct.unpack_from(">I", data, at)[0], rng.choice([0, 1, 2, page, page + 1, pages, pages + 1, rng.randint(1, pages), 2**31])
    data[at : at + 4] = struct.pack(">I", new)
    return f"the number at byte {at}, from {old} to {new}"


def cut_file(rng, data, size):
    before = len(data)
    if rng.random() < 0.5:
        del data[rng.randint(1, len(data) // size) * size :]
    else:
        data += bytes(size * rng.randint(1, 3))
    return f"the file has {len(data)} bytes and not {before}"


def in_schema(change):
    """A damage that sqlite3 makes: it changes the list of tables, works on the table, and then changes the list again."""

    def damage(rng, db):
        with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as file:
            file.execute("PRAGMA writable_schema = ON")
            return change(rng, file, db)

    return damage


def quoted(name):
    return '"' + name.replace('"', '""') + '"'


def forget_index(rng, file, db):
    """Changes a table while its index is not in the list. So the index does not follow."""
    indexes = file.execute("SELECT rowid, * FROM sqlite_schema WHERE type = 'index' AND sql IS NOT NULL").fetchall()
    if not indexes:
        return "nothing"
    index = rng.choice(indexes)
    file.execute("DELETE FROM sqlite_schema WHERE rowid = ?", index[:1])
    table = quoted(index[3])
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as other:
        columns = [row[1] for row in other.execute(f"PRAGMA table_info({table})")]
        rowids = [row[0] for row in other.execute(f"SELECT rowid FROM {table}")]
        rowid = rng.choice(rowids) if rowids else 1
        column, donor = quoted(rng.choice(columns)), rng.choice(rowids) if rowids else 1
        sql = rng.choice([f"DELETE FROM {table} WHERE rowid = {rowid}", f"UPDATE OR IGNORE {table} SET rowid = rowid + 5000 WHERE rowid = {rowid}", *[f"UPDATE OR IGNORE {table} SET {column} = {value} WHERE rowid = {rowid}" for value in (f"(SELECT {column} FROM {table} WHERE rowid = {donor})", "NULL", f"upper({column})", f"{column} || ' '", "1", f"CAST({column} AS REAL)")]])
        other.execute(sql)
    file.execute("INSERT INTO sqlite_schema(rowid, type, name, tbl_name, rootpage, sql) VALUES (?, ?, ?, ?, ?, ?)", index)
    return f"without the index {index[2]}: {sql}"


def other_rules(rng, file, db):
    """Changes the SQL of a table or an index, but not its rows."""
    row = file.execute("SELECT rowid, sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY random() LIMIT 1").fetchone()
    changes = [("NOT NULL", ""), (" INT", " INT NOT NULL"), (" TEXT", " TEXT NOT NULL"), (" DESC", ""), (" COLLATE NOCASE", ""), (" COLLATE NOCASE", " COLLATE RTRIM"), ("COLLATE RTRIM", ""), ("CREATE INDEX", "CREATE UNIQUE INDEX"), ("CREATE UNIQUE INDEX", "CREATE INDEX"),
               (" UNIQUE", ""), (" TEXT", " INT"), (" INT", " TEXT"), (" REAL", " TEXT"), (" STRICT", ""), (" BLOB", " INT"), ("> 5", "> 6"), ("< 40", "< 39"), ("IS NOT NULL", "IS NULL"), ("13", "7"), ("'real'", "'text'"), (", c", " DESC, c"), ("c0", "c1"), ("PRIMARY KEY", ""), ("DEFAULT", "DEFAULT 9 --")]
    rng.shuffle(changes)
    for old, new in changes:
        if old in row[1]:
            file.execute("UPDATE sqlite_schema SET sql = ? WHERE rowid = ?", (row[1].replace(old, new, 1), row[0]))
            return f"{old!r} becomes {new!r} in {row[1]}"
    return "nothing"


def other_list(rng, file, db):
    """Changes the list of tables itself."""
    a, b = (file.execute("SELECT rowid, rootpage, name FROM sqlite_schema ORDER BY random() LIMIT 1").fetchone() for _ in range(2))
    how = rng.randrange(7)
    if how < 2:
        for one, other in ((a, b), (b, a)):
            file.execute("UPDATE sqlite_schema SET rootpage = ? WHERE rowid = ?", (other[1], one[0]))
        return f"{a[2]} and {b[2]} change their first pages"
    sql, *values = [("UPDATE sqlite_schema SET rootpage = ? WHERE rowid = ?", rng.choice([0, 1, 2, 3, -1, 99999, None, "x"]), a[0]), ("DELETE FROM sqlite_schema WHERE rowid = ?", a[0]), ("UPDATE sqlite_schema SET name = ? WHERE rowid = ?", rng.choice(["other", b[2]]), a[0]),
                    ("UPDATE sqlite_schema SET tbl_name = ? WHERE rowid = ?", rng.choice(["other", b[2]]), a[0]), ("UPDATE sqlite_schema SET sql = NULL WHERE rowid = ?", a[0])][how - 2]
    file.execute(sql, values)
    return f"{sql} {values}"


def break_rules(rng, file, db):
    """Rows that a CHECK does not allow."""
    file.execute("PRAGMA ignore_check_constraints = ON")
    table = file.execute("SELECT name, sql FROM sqlite_schema WHERE type = 'table' AND sql LIKE '%CHECK%' ORDER BY random() LIMIT 1").fetchone()
    if not table:
        return "nothing"
    column = quoted(re.search(r'("c \d"|c\d) [^,]*CHECK', table[1])[1].strip('"'))
    sql = f"UPDATE OR IGNORE {quoted(table[0])} SET {column} = {rng.choice(['13', '2e300'])} WHERE rowid % 5 = 1"
    try:
        file.execute(sql)
    except sqlite3.IntegrityError:
        pass  # A STRICT table.
    return sql


IN_BYTES = [change_byte] * 8 + [swap_pages, copy_page, swap_cells, drop_cell, change_number, change_number, cut_file]
IN_ROWS = [in_schema(change) for change in (forget_index, forget_index, other_rules, other_rules, other_list, break_rules)]


def words_differ(db):
    """Whether a full-text index in the file has other words than its table, as the cutter of compare_search.py sees them."""
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as file:
        file.text_factory = bytes
        for (name,) in file.execute("SELECT name FROM sqlite_schema WHERE name LIKE '%\\_words' ESCAPE '\\'").fetchall():
            name = name.decode()[: -len("_words")]
            table = file.execute("SELECT tbl_name FROM sqlite_schema WHERE name = ?", (f"{name}_insert",)).fetchone()[0].decode()
            if file.execute(f'SELECT 1 FROM "{name}_words" WHERE typeof(places) <> \'blob\' UNION ALL SELECT 1 FROM "{name}_docs" WHERE typeof(sizes) <> \'blob\'').fetchall():
                return True
            try:
                if compare_search.index_in(file, name)[:2] != compare_search.index_of(file, table, "id", ["title", "n"])[:2]:
                    return True
            except (IndexError, ValueError, AttributeError, TypeError):
                return True  # The places are no numbers, or a word is no text.
    return False


def view_hides(db):
    """Whether sqlite3 finds something wrong with the pages if the view of the file is a trigger. This moves no other byte."""
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as file:
        file.execute("PRAGMA writable_schema = ON")
        table = file.execute("SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY length(name)").fetchone()
        try:
            if table:
                # The words `view` and `v` in the row become longer, so the text becomes shorter.
                trigger = f"CREATE TRIGGER v DELETE ON {quoted(table[0])} BEGIN SELECT 1; END --"
                file.execute("UPDATE sqlite_schema SET type = 'trigger', tbl_name = ?, sql = ? || substr(sql, ? + 1) WHERE type = 'view'", (table[0], trigger, len(trigger) + 3 + len(table[0]) - 1))
            else:
                file.execute("DELETE FROM sqlite_schema WHERE type = 'view'")
        except sqlite3.DatabaseError as error:
            return "malformed" in str(error)  # The damage is so bad that sqlite3 cannot change the row.
    return by_python(db)[0].startswith("*** in database main ***")


def is_only_cut(db):
    """Whether both programs find nothing wrong if the missing end of the last page is there again, as zeros."""
    data = db.read_bytes()
    whole = db.with_name(f"whole_{db.name}")
    whole.write_bytes(data + bytes(-len(data) % page_size_of(data)))
    answers = [by_bqlite(whole), by_python(whole)]
    whole.unlink()
    return len(data) % page_size_of(data) != 0 and answers == [["ok"], ["ok"]]


def has_other_sql(db, healthy):
    """Whether the list of tables has a text that was not in the healthy file."""
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as file:
        file.text_factory = bytes
        return any(sql and bytes(sql) not in healthy for (sql,) in file.execute("SELECT sql FROM sqlite_schema"))


VIEW_HIDES = "with a view in the file, sqlite3 can forget to look at the free pages and the unused ones"


def why_different(db, healthy, sql, ours, theirs):
    """The reason if the programs may disagree about this file, or None if that is an error."""
    if theirs != ["ok"]:
        # sqlite3 found something, and bqlite did not.
        name = re.match(r"error: malformed database schema \((.*?)\)", theirs[0], re.S)
        if name:
            with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as file:
                file.execute("PRAGMA writable_schema = ON")
                file.text_factory = lambda text: text.decode(errors="replace").split("\0")[0]
                if (name[1],) in file.execute("SELECT name FROM sqlite_schema WHERE type IN ('view', 'trigger')").fetchall():
                    return "the text of a view or a trigger is damaged, and bqlite does not look at it"
        return None
    if all(re.search(r"page \d+(: it is a page of (a table and not of an index|an index and not of a table)| is an interior page without a cell| has the child 0, which does not exist)$", line) for line in ours):
        return "an empty table or index has a page of another kind. sqlite3 says ok, but its next INSERT into it fails"
    if all(re.match(r"table .*: row \d+: a value is longer than its row$", line) for line in ours):
        return "a row has more values than its table has columns, and one of these is damaged. sqlite3 does not look at them"
    if re.match("index .*: an entry cannot be read: ", ours[0]) and all(re.match(r"index .*: an entry (cannot be read: (it has \d+ values and not \d+|its record is longer than its values)|for row \d+ of table .* is missing)$", line) for line in ours):
        return "an index entry has more values or bytes than it needs. sqlite3 does not look at them"
    if "but it ends after" in ours[-1] and is_only_cut(db):
        return "the end of an empty last page is missing, and sqlite3 takes it as zeros. bqlite does not open such a file"
    if all(re.match("full-text index |table .*_(words|docs): ", line) for line in ours) and words_differ(db):
        return "a full-text index is wrong, and only bqlite knows what must be in it"
    reasons = {"stores text as UTF-16": "the number of the text encoding is damaged, and sqlite3 looks only at two of its bits", "text that is not UTF-8": "bqlite cannot read a name in the list of tables, or a value for a CHECK, that is not UTF-8", "from a newer SQLite": "the file header has a version that does not exist", "the file needs read version": "the file header has a version that does not exist",
               "unknown type code 1": "a value has a type code that the file format keeps free", "does not support WITHOUT ROWID": "the table with the words of a full-text index has another SQL, so bqlite does not know it"}
    for words, reason in reasons.items():
        if words in ours[-1]:
            return reason
    if all("bqlite cannot check" in line or "its SQL has a zero byte" in line for line in ours) and has_other_sql(db, healthy):
        return "the SQL of a table or an index is damaged, and only sqlite3 can still read it"
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as file:
        if file.execute("SELECT 1 FROM sqlite_schema WHERE 'blob' IN (typeof(type), typeof(name), typeof(tbl_name), typeof(sql)) OR type NOT IN ('table', 'index', 'view', 'trigger') OR sql IS NULL AND type <> 'index'").fetchall():
            return "in the list of tables, a name is a blob, or the kind is wrong. sqlite3 reads the blob as a text and never looks at the kind"
    if sql != "PRAGMA integrity_check" and by_python(db) != ["ok"]:
        return "quick_check of bqlite finds something that only integrity_check of sqlite3 finds"
    if view_hides(db):
        return VIEW_HIDES
    return None


def damage(folder, seed, databases):
    """Damages a copy of one of the databases and asks both programs. Returns what happened."""
    rng = random.Random(f"damage {seed}")
    who, healthy = rng.choice(databases)
    db = folder / f"damaged{seed}.db"
    db.write_bytes(healthy)
    if rng.random() < 0.7:
        data = bytearray(healthy)
        what = "; ".join(rng.choice(IN_BYTES)(rng, data, page_size_of(healthy)) for _ in range(rng.choice([1, 1, 1, 2])))
        db.write_bytes(data)
    else:
        try:
            what = rng.choice(IN_ROWS)(rng, db)
        except sqlite3.DatabaseError as error:
            what = f"half of a change, because of this error: {error}"
    # Each program gets its own file, because one with a log leaves other files beside it.
    copy = folder / f"copy{seed}.db"
    shutil.copy(db, copy)
    sql = rng.choice(["PRAGMA integrity_check"] * 3 + ["PRAGMA quick_check"])
    ours, theirs = by_bqlite(db, sql), by_python(copy, sql)
    result = "both say ok" if ours == theirs == ["ok"] else "both find something"
    if (ours == ["ok"]) != (theirs == ["ok"]):
        result = why_different(copy, healthy, sql, ours, theirs)
        check(result, f"seed {seed}: only one program says ok", f"a file of {who}: {what}", sql, f"bqlite:  {ours[:3]}", f"sqlite3: {theirs[:3]}")
    results = [result]
    if seed % 20 == 0:
        older = by_macos(copy, sql)
        if theirs == ["ok"] != older:
            check(view_hides(copy), f"seed {seed}: the two sqlite3 disagree", what, older[:3], theirs[:3])
            results.append(VIEW_HIDES)
        elif older == ["ok"] != theirs:
            check(all(line.startswith("wrong # of entries in index") or "Bad cell header size" in line for line in theirs), f"seed {seed}: the two sqlite3 disagree", what, older[:3], theirs[:3])
            results.append("sqlite3 of macOS does not count the entries of a partial index, and does not look at the header size of a record")
    for path in (db, copy):
        for ending in ("", "-wal", "-shm", "-journal"):
            path.with_name(path.name + ending).unlink(missing_ok=True)
    return results


# --- One damage for each rule ---


class Pages:
    """The bytes of a database with pages of 512 bytes, and what is where. Pages count from 1, and cells from 0."""

    def __init__(self, data):
        self.data, self.count = bytearray(data), len(data) // 512
        with contextlib.closing(sqlite3.connect(":memory:")) as file:
            file.deserialize(bytes(data))
            self.roots = dict(file.execute("SELECT name, rootpage FROM sqlite_schema"))

    def start(self, page):
        return (page - 1) * 512

    def number(self, at, size=4):
        return int.from_bytes(self.data[at : at + size], "big")

    def put(self, at, number, size=4):
        self.data[at : at + size] = number.to_bytes(size, "big")

    def pointers(self, page):
        return cells_of(self.data, 512, page)[1]

    def cell(self, page, i):
        """Where a cell starts in the file."""
        return self.start(page) + self.number(self.pointers(page)[i], 2)

    def children(self, page):
        """Where the numbers of the children are."""
        return [self.cell(page, i) for i in range(len(self.pointers(page)))] + [self.start(page) + 8] if self.data[self.start(page)] < 8 else []

    def leaves(self, name):
        found, pages = [], [self.roots[name]]
        while pages:
            page = pages.pop(0)
            pages = [self.number(at) for at in self.children(page)] + pages
            if not self.children(page):
                found.append(page)
        return found

    def overflow_pages(self, name):
        """The overflow pages of the last row of a table, whose rowid has one byte."""
        page = self.leaves(name)[-1]
        at = self.cell(page, len(self.pointers(page)) - 1)
        size = (self.data[at] & 127) << 7 | self.data[at + 1]
        local = 39 + (size - 39) % 508  # As the file format says it for pages of 512 bytes.
        chain = [self.number(at + 3 + (local if local <= 477 else 39))]
        while following := self.number(self.start(chain[-1])):
            chain.append(following)
        return page, chain

    def swap(self, one, other, size=2):
        a, b = self.number(one, size), self.number(other, size)
        self.put(one, b, size)
        self.put(other, a, size)


RULES = """
CREATE TABLE a(id INTEGER PRIMARY KEY, x INT NOT NULL CHECK (x <> 13), y TEXT COLLATE NOCASE, z REAL);
CREATE INDEX a_x ON a(x);
CREATE INDEX a_yz ON a(y DESC, z);
CREATE UNIQUE INDEX a_u ON a(z, y);
CREATE INDEX a_part ON a(y) WHERE x > 50;
CREATE TABLE "a table"(id INTEGER PRIMARY KEY, long TEXT, "a column" INT UNIQUE) STRICT;
CREATE TABLE strict(i INT, r REAL, t TEXT, b BLOB, anything ANY) STRICT;
CREATE TABLE plain(t TEXT, n NUMERIC, free);
CREATE TABLE same(id INTEGER PRIMARY KEY NOT NULL, x);
CREATE TABLE gone(x);
"""


def rules_file(folder, vacuum=0):
    db = folder / f"rules{vacuum}.db"
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as file:
        for sql in ["PRAGMA page_size = 512", f"PRAGMA auto_vacuum = {vacuum}", "BEGIN", *RULES.split(";")]:
            file.execute(sql)
        file.executemany("INSERT INTO a VALUES (?, ?, ?, ?)", [(i, i % 100 + (i % 100 == 13), f"Name {i * 7 % 1000}" if i % 10 else None, i / 2 if i % 9 else None) for i in range(1, 1001)])
        file.executemany('INSERT INTO "a table" VALUES (?, ?, ?)', [(i, f"{i} " * 600, i) for i in range(1, 6)])
        file.executemany("INSERT INTO gone VALUES (?)", [("x" * 100,)] * 40)
        for sql in ["INSERT INTO strict VALUES (1, 1.5, 'x', x'00', 5)", "INSERT INTO plain VALUES ('x', 5, 5), ('x', 5, '5')", "DROP TABLE gone", "DELETE FROM a WHERE id = 500", "INSERT INTO same VALUES (1, 2)", "ALTER TABLE same ADD COLUMN r REAL DEFAULT 3", "ALTER TABLE same ADD COLUMN t TEXT DEFAULT 7",
                    "CREATE INDEX same_rt ON same(r, t)", "CREATE TRIGGER same AFTER INSERT ON same BEGIN SELECT 1; END", "COMMIT"]:
            file.execute(sql)
    return db.read_bytes()


def page_damages():
    """Pairs of a change of the bytes and what bqlite must say. The change returns the numbers for the answer."""

    def twice(f):
        one, other = f.children(f.roots["a_x"])[:2]
        f.put(other, f.number(one))
        return f.number(one)

    def child(number):
        def change(f):
            f.put(f.children(f.roots["a"])[-1], number)
            return f.roots["a"], number

        return change

    def header(at, number):
        def change(f):
            old = f.number(at)
            f.put(at, number(old) if callable(number) else number)
            return old

        return change

    def trunk(at, number):
        def change(f):
            first = f.number(32)
            f.put(f.start(first) + at, number or first)
            return first

        return change

    def in_leaf(name, which, change):
        """Changes something in a leaf page: the first one, the last one, or another one."""

        def on_page(f):
            page = f.leaves(name)[which]
            return page, *(change(f, page) or ())

        return on_page

    def free_block(at, number):
        """Changes the free block that the deleted row 500 left."""

        def change(f):
            page = next(page for page in f.leaves("a") if f.number(f.start(page) + 1, 2))
            block = f.number(f.start(page) + 1, 2)
            f.put(f.start(page) + block + at, number if number is not None else block, 2)
            return page, block

        return change

    def close_blocks(f):
        """Makes two free blocks with 3 bytes between them of the one that row 500 left. The rest of the page stays right."""
        page = next(page for page in f.leaves("a") if f.number(f.start(page) + 1, 2))
        start = f.start(page)
        block = f.number(start + 1, 2)
        after, size = f.number(start + block, 2), f.number(start + block + 2, 2)
        for at, number in [(0, block + 7), (2, 4), (7, after), (9, size - 7)]:
            f.put(start + block + at, number, 2)
        f.data[start + 7] += 3
        return page, block + 7

    def rowid_code(f):
        """Gives a rowid with 2 bytes in an index the type code of 1 byte."""
        page = f.leaves("a_x")[1]
        code = next(cell + 3 for cell in (f.cell(page, i) for i in range(len(f.pointers(page)))) if f.data[cell + 3] == 2)
        f.data[code] = 1

    def level(f):
        root = f.roots["a_yz"]
        middle = f.number(f.children(root)[0])
        f.put(f.children(root)[0], leaf := f.number(f.children(middle)[0]))
        return leaf

    def key(f):
        root = f.roots["a"]
        f.data[f.children(root)[0] + 4] = 1  # The largest rowid of the first child is 1 now, or a multiple of 128 more.

    def overflow(which, to):
        """Changes where a chain of overflow pages goes on."""

        def change(f):
            page, chain = f.overflow_pages("a table")
            f.put(f.start(chain[which]), to(f))
            return page

        return change

    return [
        ("a page with two uses", twice, "index a_x: page {0} has another use already"),
        ("a lost page", twice, "page \\d+: nothing uses it"),
        ("a child outside of the file", child(99999), "table a: page {0} has the child {1}, which does not exist"),
        ("a circle", lambda f: (f.put(f.children(f.roots["a"])[0], f.roots["a"]), f.roots["a"])[1], "table a: page {0} has another use already"),
        ("a circle in the free list", trunk(0, None), "the list of free pages: page {0} has another use already"),
        ("too many pages in a trunk page", trunk(4, 127), "the list of free pages: page {0} lists 127 pages, which is more than fit in it"),
        ("a header that counts one free page more", header(36, lambda old: old + 1), "the list of free pages: it has {0} pages, but the file header says \\d+"),
        ("a header that counts one free page less", header(36, lambda old: old - 1), "the list of free pages: it has {0} pages, but the file header says \\d+"),
        ("a header without a free list", header(32, 0), "the list of free pages: it has 0 pages, but"),
        ("a header with incremental vacuum", header(64, 1), "the file header turns on incremental vacuum"),
        ("an unknown schema format", header(44, 5), "the file header has the schema format 5"),
        ("an unknown kind of page", in_leaf("a", 3, lambda f, page: f.put(f.start(page), 12, 1)), "table a: page {0}: a page has the unknown kind 12"),
        ("a page of an index in a table", in_leaf("a", -1, lambda f, page: f.put(f.start(page), 10, 1)), "table a: page {0}: it is a page of an index and not of a table"),
        ("a cell outside of its page", in_leaf("a", 0, lambda f, page: f.put(f.pointers(page)[0], 511, 2)), "table a: page {0}: "),
        ("the same cell twice", in_leaf("a_x", 1, lambda f, page: f.put(f.pointers(page)[0], f.number(f.pointers(page)[1], 2), 2)), "index a_x: page {0}: two cells or free blocks share byte"),
        ("the lowest cell twice", in_leaf("a_x", 1, lambda f, page: f.put(f.pointers(page)[0], min(f.number(at, 2) for at in f.pointers(page)[1:]), 2)), "index a_x: page {0}: two cells or free blocks share byte"),
        ("lost bytes", in_leaf("a", 2, lambda f, page: f.put(f.start(page) + 7, 9, 1)), "table a: page {0}: 0 bytes between its cells are lost, but its header says 9"),
        ("a free block outside of its page", in_leaf("a", 2, lambda f, page: f.put(f.start(page) + 1, 510, 2)), "table a: page {0}: the list of free blocks goes to byte 510"),
        ("a free block before the cells", in_leaf("a", 2, lambda f, page: f.put(f.start(page) + 1, 9, 2)), "table a: page {0}: the list of free blocks goes to byte 9"),
        ("a circle of free blocks", free_block(0, None), "table a: page {0}: the list of free blocks goes to byte {1}"),
        ("a free block that is too small", free_block(2, 3), "table a: page {0}: the free block at byte {1} has the wrong size 3"),
        ("a free block that is too large", free_block(2, 600), "table a: page {0}: the free block at byte {1} has the wrong size 600"),
        ("two free blocks that are too close", close_blocks, "table a: page {0}: the list of free blocks goes to byte {1}"),
        ("an entry with a shorter rowid", rowid_code, "index a_x: an entry cannot be read: its record is longer than its values"),
        ("the list of tables with a shorter SQL", lambda f: f.put(f.data.rindex(99, 0, f.data.index(b"CREATE TABLE plain(")), 97, 1), "table sqlite_schema: row \\d+: its record is longer than its values"),
        ("a leaf page too high", level, "index a_yz: page \\d+ is a leaf page on level"),
        ("rowids in the wrong order", in_leaf("a", -1, lambda f, page: f.swap(*f.pointers(page)[:2])), "table a: page {0}: rowid \\d+ comes after \\d+"),
        ("rowids that the page above does not allow", key, "table a: page \\d+: page \\d+ has rowids that the page above it does not allow"),
        ("two entries that change places", in_leaf("a_x", 0, lambda f, page: f.swap(*f.pointers(page)[:2])), "index a_x: the entry for row \\d+ of table a is not in order"),
        ("the last two entries change places", in_leaf("a_yz", -1, lambda f, page: f.swap(*f.pointers(page)[-2:])), "index a_yz: the entry for row \\d+ of table a is not in order"),
        ("two pages of an index change places", lambda f: f.swap(*f.children(f.roots["a_x"])[:2], 4), "index a_x: the entry for row \\d+ of table a is not in order"),
        ("a record with a longer value", in_leaf("a", 0, lambda f, page: f.put(f.cell(page, 0) + 5, 0x7D, 1)), "table a: row 1: a value is longer than its row"),
        ("a record with a shorter value", in_leaf("a", 0, lambda f, page: f.put(f.cell(page, 1) + 5, 0x0D, 1)), "table a: row 2: its record is longer than its values"),
        ("overflow pages that end too early", overflow(0, lambda f: 0), "table a table: row 5 in page {0} ends too early, \\d+ overflow pages are missing"),
        ("the last overflow page is missing", overflow(-2, lambda f: 0), "table a table: row 5 in page {0} ends too early, 1 overflow pages are missing"),
        ("one overflow page more", overflow(-1, lambda f: f.number(32)), "table a table: row 5 in page {0} has more overflow pages than its size needs, the first one is page \\d+"),
    ]


def without(name, sql):
    """Runs SQL while an index or a trigger is not in the list. So it does not notice the change."""

    def change(file, db):
        rows = file.execute("SELECT rowid, * FROM sqlite_schema WHERE name = ?", (name,)).fetchall()
        file.execute("DELETE FROM sqlite_schema WHERE name = ?", (name,))
        with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as other:
            other.execute(sql)
        file.executemany("INSERT INTO sqlite_schema(rowid, type, name, tbl_name, rootpage, sql) VALUES (?, ?, ?, ?, ?, ?)", rows)

    return change


def rule(name, old, new):
    """Changes the SQL of a table or an index."""
    return lambda file, db: file.execute("UPDATE sqlite_schema SET sql = replace(sql, ?, ?) WHERE name = ?", (old, new, name))


def run(*statements):
    return lambda file, db: [file.execute(sql) for sql in statements]


def no_number(column):
    """Gives column r another rule, and the value 1.5 in it the bytes of a real that is not a number. sqlite3 reads it as NULL."""

    def change(file, db):
        rule("strict", "r REAL", column)(file, db)
        data, end = db.read_bytes(), b"x\0\5"
        check(data.count(struct.pack(">d", 1.5) + end) == 1, "the value 1.5 is not where it should be")
        db.write_bytes(data.replace(struct.pack(">d", 1.5) + end, b"\x7f" + b"\xff" * 7 + end))

    return change


NO_FIT = "which does not fit the type of the column"
ROW_DAMAGES = [
    ("a row without an entry", without("a_x", "INSERT INTO a VALUES (7000, 1, 'new', 1.25)"), "index a_x: an entry for row 7000 of table a is missing"),
    ("the last index lacks an entry", without("a_u", "INSERT INTO a VALUES (7000, 1, 'new', 1.25)"), "index a_u: an entry for row 7000 of table a is missing"),
    ("an entry that an index lacks whose table has a larger name", lambda file, db: (run("UPDATE sqlite_schema SET tbl_name = 'A' WHERE name = 'a_x'")(file, db), without("a_x", "INSERT INTO a VALUES (7000, 1, 'new', 1.25)")(file, db)), "index a_x: an entry for row 7000 of table a is missing"),
    ("an entry without a row", without("a_x", "DELETE FROM a WHERE id = 7"), "index a_x: it has a wrong entry for row 7 of table a"),
    ("a value that changed only in the table", without("a_yz", "UPDATE a SET z = 0.75 WHERE id = 8"), "index a_yz: an entry for row 8 of table a is missing"),
    ("the old value in the index", without("a_yz", "UPDATE a SET z = 0.75 WHERE id = 8"), "index a_yz: it has a wrong entry for row 8 of table a"),
    ("a NULL that changed only in the table", without("a_yz", "UPDATE a SET y = 'now' WHERE id = 10"), "index a_yz: it has a wrong entry for row 10 of table a"),
    ("a text that is equal only under NOCASE", without("a_yz", "UPDATE a SET y = upper(y) WHERE id = 11"), "index a_yz: it has a wrong entry for row 11 of table a"),
    ("a row that a partial index lacks", without("a_part", "UPDATE a SET x = 60 WHERE id = 1"), "index a_part: an entry for row 1 of table a is missing"),
    ("a row that a partial index should not have", without("a_part", "UPDATE a SET x = 1 WHERE id = 60"), "index a_part: it has a wrong entry for row 60 of table a"),
    ("a UNIQUE index with equal keys", rule("a_x", "CREATE INDEX", "CREATE UNIQUE INDEX"), "index a_x: it is UNIQUE, but row \\d+ of table a has the same values as another row"),
    ("another direction", rule("a_yz", " DESC", ""), "index a_yz: the entry for row \\d+ of table a is not in order"),
    ("another collation", rule("a_x", "a(x)", "a(y)"), "index a_x: "),
    ("NOT NULL", rule("a", "z REAL", "z REAL NOT NULL"), "table a: row 9: z is NULL, but it is NOT NULL"),
    ("CHECK", run("PRAGMA ignore_check_constraints = ON", "UPDATE a SET x = 13 WHERE id = 20"), "table a: row 20: the rule CHECK \\(x <> 13\\) is broken"),
    ("a number in a TEXT column of a STRICT table", rule("strict", "i INT", "i TEXT"), f"table strict: row 1: i has a number, {NO_FIT}"),
    ("a real in an INT column", rule("strict", "r REAL", "r INT"), f"table strict: row 1: r has a number, {NO_FIT}"),
    ("a real that is not a number, for the type", no_number("r INT"), f"table strict: row 1: r has a number, {NO_FIT}"),
    ("a real that is not a number, for NOT NULL", no_number("r REAL NOT NULL"), "table strict: row 1: r is NULL, but it is NOT NULL"),
    ("a text in a REAL column", rule("strict", "t TEXT", "t REAL"), f"table strict: row 1: t has a text, {NO_FIT}"),
    ("a blob in a TEXT column of a STRICT table", rule("strict", "b BLOB", "b TEXT"), f"table strict: row 1: b has a blob, {NO_FIT}"),
    ("a number in a BLOB column of a STRICT table", rule("strict", "i INT", "i BLOB"), f"table strict: row 1: i has a number, {NO_FIT}"),
    ("a number in a TEXT column", rule("plain", "free)", "free TEXT)"), f"table plain: row 1: free has a number, {NO_FIT}"),
    ("the text of a number in an INT column", rule("plain", "free)", "free INT)"), f"table plain: row 2: free has a text, {NO_FIT}"),
    ("a table and an index that change their first pages", run("UPDATE sqlite_schema SET rootpage = (SELECT sum(rootpage) FROM sqlite_schema WHERE name IN ('a', 'a_x')) - rootpage WHERE name IN ('a', 'a_x')"), "table a: page \\d+: it is a page of an index and not of a table"),
    ("a first page that does not exist", run("UPDATE sqlite_schema SET rootpage = 99999 WHERE name = 'a_x'"), "index a_x: its first page 99999 is not in the file"),
    ("two indexes with the same pages", run("UPDATE sqlite_schema SET rootpage = (SELECT rootpage FROM sqlite_schema WHERE name = 'a_x') WHERE name = 'a_yz'"), "index a_yz: page \\d+ has another use already"),
    ("a UNIQUE without its index", run("DELETE FROM sqlite_schema WHERE name LIKE 'sqlite_autoindex%'"), "table a table: it has a UNIQUE or PRIMARY KEY, but the index sqlite_autoindex_a table_1 is missing"),
    ("an index without its UNIQUE", rule("a table", " UNIQUE", ""), "index sqlite_autoindex_a table_1: no table has a UNIQUE or PRIMARY KEY that needs it"),
    ("an index without its table", rule("a_x", "ON a(", "ON b("), "table sqlite_schema: row \\d+, index a_x: its SQL makes something else"),
    ("a name that is there twice", run("INSERT INTO sqlite_schema SELECT * FROM sqlite_schema WHERE name = 'plain'"), "table sqlite_schema: row \\d+, table plain: this name is there twice"),
    ("a column that is there twice", rule("plain", "n NUMERIC", "t NUMERIC"), "table sqlite_schema: row \\d+, table plain: it has two columns t"),
    ("SQL with a zero byte", rule("plain", ", free)", ", 'free\0')"), "table sqlite_schema: row \\d+, table plain: its SQL has a zero byte"),
    ("a view with pages", run("CREATE VIEW v AS SELECT 1", "UPDATE sqlite_schema SET rootpage = 2 WHERE name = 'v'"), "table sqlite_schema: row \\d+, view v: it has the page 2, but it needs none"),
    ("a trigger with a page that does not exist", run("UPDATE sqlite_schema SET rootpage = 99999 WHERE type = 'trigger'"), "table sqlite_schema: row \\d+, trigger same: it has the page 99999, but it needs none"),
    ("a trigger with another name", run("CREATE TRIGGER r AFTER INSERT ON a BEGIN SELECT 1; END", "UPDATE sqlite_schema SET name = 'q' WHERE name = 'r'"), "table sqlite_schema: row \\d+, trigger q: its SQL makes something else"),
]


def one_rule(folder, number, data, what, change, wanted):
    """Damages one thing. sqlite3 must find something too, and the answer of bqlite must say where."""
    db = folder / f"rule{number}.db"
    db.write_bytes(data)
    if change in [change for _, change, _ in ROW_DAMAGES]:
        with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as file:
            file.execute("PRAGMA writable_schema = ON")
            change(file, db)
    else:
        pages = Pages(data)
        numbers = change(pages)
        wanted = wanted.format(*(numbers if isinstance(numbers, tuple) else (numbers,)))
        db.write_bytes(pages.data)
    ours, theirs = by_bqlite(db), by_python(db)
    check(any(re.match(wanted, line) for line in ours), f"bqlite does not find {what}", f"wanted: {wanted}", *ours[:9])
    # One row changed, so its old entry can be wrong and its new one can be missing, but nothing else.
    check(not re.search(r"entry for row \d", wanted) or len(ours) <= 2, f"bqlite finds more than {what}", *ours[:9])
    check(theirs != ["ok"], f"sqlite3 does not find {what}", *ours[:9])


def check_rules(folder):
    """Every rule has a damage that only it finds, or finds best."""
    data = rules_file(folder)
    db = folder / "right.db"
    db.write_bytes(data)
    check(by_bqlite(db) == by_python(db) == ["ok"], "the file is damaged before anything happened to it", *by_bqlite(db)[:9])
    damages = page_damages() + ROW_DAMAGES
    programs.run_together([(one_rule, folder, number, data, *damage) for number, damage in enumerate(damages)])
    # The pointer maps of auto_vacuum.
    # With 2 for incremental, the free pages stay in the file.
    maps, at = rules_file(folder, 2), lambda f, page: f.start(first := (page - 2) // 103 * 103 + 2) + 5 * (page - first - 1)

    def free(which):
        """The entry of a free page: the first trunk page, or a page in its list."""

        def change(f):
            page = first = f.number(32)
            if which:
                page = f.number(f.start(first) + 8)
            f.put(at(f, page), 5, 1)
            return page

        return change

    for number, (what, change, wanted) in enumerate([
        ("a wrong entry for a child", lambda f: (f.put(at(f, page := f.leaves("a_x")[0]) + 1, 9), page)[1], "the pointer map in page 2 has the wrong entry 5, 9 for page {0}. It should be 5, \\d+"),
        ("a wrong entry for the first page of a table", lambda f: (f.put(at(f, page := f.roots["a"]), 5, 1), page)[1], "the pointer map in page 2 has the wrong entry 5, 0 for page {0}. It should be 1, 0"),
        ("a wrong largest root", lambda f: f.put(52, 3), "the file header says that page 3 is the largest root"),
        ("a wrong entry for a trunk page", free(0), "the pointer map in page \\d+ has the wrong entry 5, 0 for page {0}. It should be 2, 0"),
        ("a wrong entry for a free page", free(1), "the pointer map in page \\d+ has the wrong entry 5, 0 for page {0}. It should be 2, 0"),
        ("a pointer map in the list of free pages", lambda f: f.put(f.start(f.number(32)) + 8, 2), "page 2 is a pointer map, but something else uses it too"),
    ], 1000):
        one_rule(folder, number, maps, what, change, wanted)
    check_arguments(folder, data)
    return len(damages) + 6


def check_arguments(folder, data):
    """The number of problems, or the table, in parentheses."""
    db = folder / "arguments.db"
    db.write_bytes(data)
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as file:
        file.execute("PRAGMA writable_schema = ON")
        rule("a", "z REAL", "z REAL NOT NULL")(file, db)
    # 111 rows of the table `a` have a NULL.
    for argument, count in [("", 100), ("(3)", 3), ("(0)", 100), ("(-5)", 5), ("(+4)", 4), ("= 7", 7), ("(1000)", 111), ("(a)", 100), ("('a')", 100), ("(\"A\")", 100), ("(plain)", 1), ("('a table')", 1), ("(sqlite_schema)", 1), ("(sqlite_master)", 1)]:
        for name in ("integrity_check", "quick_check"):
            sql = f"PRAGMA {name}{argument}"
            ours, theirs = by_bqlite(db, sql), by_python(db, sql)
            check(len(ours) == len(theirs) == count and (ours == ["ok"]) == (theirs == ["ok"]), f"{sql} gives another number of problems", len(ours), len(theirs), *ours[:3])
    for sql in ("PRAGMA integrity_check(gone)", "PRAGMA quick_check('a_x')"):
        check(by_bqlite(db, sql)[0].startswith("error: there is no table") and "no such table" in by_python(db, sql)[0], f"{sql} must be an error", by_bqlite(db, sql), by_python(db, sql))
    # What bqlite does not understand can be right or wrong, so it must not say `ok`.
    for number, (sql, thing) in enumerate([
        ("CREATE TABLE t(a PRIMARY KEY, b) WITHOUT ROWID; INSERT INTO t VALUES (1, 2)", "table t: "),
        ("CREATE TABLE t(a, b AS (a + 1)); INSERT INTO t VALUES (1)", "table t: "),
        ("CREATE TABLE t(a, CHECK (json_valid(a))); INSERT INTO t VALUES ('1')", "table t: "),
        ("CREATE TABLE t(a PRIMARY KEY, b, CHECK (a ->> '$' <> 5)) WITHOUT ROWID; INSERT INTO t VALUES (1, 2)", "table t: "),
        ("CREATE TABLE t(a); CREATE INDEX i ON t(a) WHERE json_valid(a); INSERT INTO t VALUES (1)", "table t: "),
        ("CREATE TABLE t(a CHECK (json_valid(a))); CREATE INDEX i ON t(a) WHERE a > 0; INSERT INTO t VALUES (1)", "table t: "),
        ("CREATE TABLE t(a); CREATE INDEX i ON t(a + 1); INSERT INTO t VALUES (1)", "index i: "),
        ("CREATE VIRTUAL TABLE t USING fts5(a)", "table t: "),
    ]):
        other = folder / f"unknown{number}.db"
        programs.sqlite(other, sql)
        answer = by_bqlite(other)
        check(answer[0].startswith(f"error: bqlite cannot check {thing}") and by_python(other) == ["ok"], "bqlite checks something that it does not understand", sql, *answer)
        # But the pages are the same for all of them.
        data = bytearray(other.read_bytes())
        data[36:40] = struct.pack(">I", 1)
        other.write_bytes(data)
        check(by_bqlite(other)[0].startswith("the list of free pages: it has 0 pages, but the file header says 1"), "bqlite does not check the pages of what it does not understand", sql, *by_bqlite(other))
    answer = programs.shell(db, ".mode json\nPRAGMA integrity_check(1);")
    check(answer[0].startswith(b'[{"integrity_check":"table a: row ') and answer[1] == "", "an answer in JSON", *answer)
    db.write_bytes(b"")
    check(by_bqlite(db) == by_python(db) == ["ok"], "an empty file is not ok")
    check(by_bqlite(folder / "missing.db") == ["ok"] and not (folder / "missing.db").exists(), "a file that does not exist")


# --- Full-text indexes ---


def damage_words(folder, seed, data):
    """Changes the words of an index, or its table without the trigger. compare_search.py says whether they still fit."""
    rng = random.Random(f"words {seed}")
    db = folder / f"words{seed}.db"
    db.write_bytes(data)
    row = rng.randint(1, 60)
    one = "rowid = (SELECT rowid FROM {} ORDER BY random() LIMIT 1)"
    word = f"(word, doc) = (SELECT word, doc FROM s_words WHERE doc = {row} ORDER BY word LIMIT 1 OFFSET {rng.randint(0, 3)})"
    change = rng.choice([
        run(f"DELETE FROM s_words WHERE {word}"),
        run(f"UPDATE s_words SET word = word || 'x' WHERE {word}"),
        run(f"UPDATE s_words SET doc = doc + 1000 WHERE {word}"),
        run(f"UPDATE s_words SET places = {rng.choice(['CAST(places || x' + repr('0001') + ' AS BLOB)', 'x' + repr('0100'), 'x' + repr('')])} WHERE {word}"),
        run(f"INSERT INTO s_words VALUES ('{rng.choice(['zebra', 'rain'])}', {rng.choice([row, 777])}, x'0100') ON CONFLICT DO NOTHING"),
        run(f"DELETE FROM s_docs WHERE doc = {row}"),
        run(f"UPDATE s_docs SET sizes = {rng.choice(['x' + repr('0101'), 'sizes'])} WHERE doc = {row}"),
        run(f"INSERT INTO s_docs VALUES ({rng.choice([row + 60, 999])}, x'0000')"),
        without("s_delete", f"DELETE FROM posts WHERE id = {row}"),
        without("s_insert", f"INSERT INTO posts VALUES (2000, {rng.choice(['NULL', repr('snow'), 7])}, 1)"),
        without("s_update", f"UPDATE posts SET title = {rng.choice(['title', 'upper(title)', repr('other words')])} WHERE id = {row}"),
        without("s_update", f"UPDATE posts SET n = n + {rng.choice([0, 1])} WHERE id = {row}"),
        # With the trigger, the index says that it is old. That is no problem.
        run(f"UPDATE posts SET title = 'other words' WHERE id = {row}"),
        run(f"DELETE FROM posts WHERE id = {row}"),
        # Another version of bqlite cut these words by its own rules, so nobody here knows what is right.
        run("UPDATE s_state SET cut = 'pairs0'", f"DELETE FROM s_words WHERE doc = {row}"),
    ])
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as file:
        file.execute("PRAGMA writable_schema = ON")
        change(file, db)
        is_old = file.execute("SELECT old OR cut <> 'pairs1' FROM s_state").fetchone()[0]
    ours, wrong = by_bqlite(db), not is_old and words_differ(db)
    check((ours != ["ok"]) == wrong, f"words {seed}: the full-text index is {'wrong' if wrong else 'right'}, but bqlite says something else", *ours[:5])
    check(not wrong or all(re.fullmatch(r"full-text index s: (it has a wrong entry|an entry) for row \d+ of table posts( is missing)?", line) for line in ours), f"words {seed}: the answer does not name the row", *ours[:5])
    check(by_bqlite(db, "PRAGMA integrity_check(posts)") == ours, f"words {seed}: a check of the table alone does not look at its full-text index", *ours[:5])
    check(by_python(db) == by_bqlite(db, "PRAGMA quick_check") == ["ok"], f"words {seed}: sqlite3 or quick_check finds something", by_python(db)[:3])
    db.unlink()
    return "wrong" if wrong else "old" if is_old else "right"


def words_file(folder):
    rng, db = random.Random(1), folder / "words.db"
    programs.create(db)
    rows = ", ".join(f"({i}, {literal(rng, 'TEXT') if i % 7 else 'NULL'}, {literal(rng, 'REAL')})" for i in range(1, 61))
    programs.run_bqlite(db, f"CREATE TABLE posts(id INTEGER PRIMARY KEY, title TEXT, n REAL); CREATE FULLTEXT INDEX s ON posts(title, n); INSERT INTO posts VALUES {rows};")
    return db.read_bytes()


# --- While others write ---


def check_while_writing(folder, transactions):
    """Four sessions change a table with indexes, and check the file inside of their transactions. In between, other programs check it."""
    db = folder / "writers.db"
    programs.create(db)
    programs.use_wal(db, always=True)
    programs.run_bqlite(db, "CREATE TABLE t(id INTEGER PRIMARY KEY, a TEXT, b INT UNIQUE, CHECK (b <> 13)); CREATE INDEX t_a ON t(a DESC, b); CREATE INDEX part ON t(a) WHERE b > 500; CREATE FULLTEXT INDEX words ON t(a);")
    files = []
    for session in range(4):
        rng, lines = random.Random(session), ["PRAGMA busy_timeout = 60000;"]
        for i in range(transactions):
            id = rng.randrange(400) * 4 + session
            change = rng.choice([f"INSERT OR REPLACE INTO t VALUES ({id}, '{'rain ' * rng.randint(0, 60)}{id}', {id + 1000 * i * 4})", f"UPDATE t SET a = a || ' snow' WHERE id = {id}", f"DELETE FROM t WHERE id = {id}"])
            ask = "PRAGMA integrity_check; " if i % 5 == 0 else ""
            lines.append(f"BEGIN {rng.choice(['CONCURRENT', 'IMMEDIATE'])}; {ask}{change}; {ask}{rng.choice(['COMMIT', 'COMMIT', 'COMMIT', 'ROLLBACK'])};")
        files.append(folder / f"writer{session}.sql")
        files[-1].write_text("\n".join(lines))
    process = subprocess.Popen([programs.bqlite, "parallel", str(db), *map(str, files)], stdout=subprocess.PIPE, text=True, env=programs.settings("writers", log="20"))
    answers = []
    reader = threading.Thread(target=lambda: answers.append(process.communicate()[0]))
    reader.start()
    turns = 0
    while reader.is_alive():
        for answer in (by_bqlite, by_python):
            check(answer(db) == ["ok"], f"{answer.__name__} finds a problem while others write", answer(db)[:3])
        turns += 1
    said = [line for line in answers[0].splitlines() if not line.startswith("---") and line != "60000"]
    # Two concurrent transactions can touch the same page. Then one of them fails, and that is no matter of this script.
    wrong = [line for line in said if line != "ok" and "somebody else changed" not in line]
    check(not wrong and said.count("ok") >= transactions * 4 // 5 and turns > 0, "a session finds a problem in its own transaction", turns, *wrong[:5])
    check(by_bqlite(db) == by_python(db) == ["ok"], "the file is damaged at the end")
    return turns


def main():
    count, first = (int(sys.argv[1]) if len(sys.argv) > 1 else DAMAGED), (int(sys.argv[2]) if len(sys.argv) > 2 else 0)
    with tempfile.TemporaryDirectory() as folder:
        folder = pathlib.Path(folder)
        programs.build(folder, syncs=False)
        rules = check_rules(folder)
        turns = check_while_writing(folder, 400)
        words, data = max(count // 20, 100), words_file(folder)
        indexes = collections.Counter(programs.run_together([(damage_words, folder, seed, data) for seed in range(first, first + words)]))
        check(all(indexes[kind] > words / 20 for kind in ("wrong", "old", "right")), "the damages of full-text indexes are too much alike", indexes)
        databases = programs.run_together([(make, folder, seed) for seed in range(first, first + DATABASES)])
        results = collections.Counter(sum(programs.run_together([(damage, folder, seed, databases) for seed in range(first, first + count)]), []))
    both_ok, both_not = results.pop("both say ok"), results.pop("both find something")
    check(min(both_ok, both_not) > count / 4 and results.total() < count / 20, "the damages are too much alike, or the programs disagree too often", both_ok, both_not, results)
    print(f"check: {programs.checks} checks passed: {rules} rules, {turns} times while others write, full-text indexes {dict(indexes)}, {DATABASES} healthy databases, and {count} damaged ones: {both_ok} are still right, both programs find something in {both_not}. They disagree about these:")
    for reason, times in results.most_common():
        print(f"  {times:4} {reason}")


if __name__ == "__main__":
    main()
