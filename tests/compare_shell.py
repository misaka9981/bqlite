"""Compares the shell with that of sqlite3: how rows look, `.dump`, `.read`, `.import`, and the other dot commands.

Run from the repository root:
    python3 -I tests/compare_shell.py          120 random sessions of each kind
    python3 -I tests/compare_shell.py 2000     more of them

Every corner that somebody could meet has a fixed case, because random cases reach a corner only sometimes. The terminal is a real
one: Python's `pty` makes it. The examples of README.md run here as they stand.
"""

import contextlib
import itertools
import json
import os
import pathlib
import pty
import random
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import compare_search
import programs
from programs import check, run_together

COUNT = int(sys.argv[1]) if len(sys.argv) > 1 else 120
JUDGE = ["/usr/bin/sqlite3", "-batch", "-init", "/dev/null"]


def ours(db, text="", arguments=(), command=(), folder=None):
    """Runs bqlite as a program does, and returns what it printed, its errors, and its status."""
    return finished([programs.bqlite, *command, str(db), *arguments], text, folder)


def theirs(db, text="", arguments=(), folder=None):
    return finished([*JUDGE, str(db), *arguments], text, folder)


def finished(command, text, folder):
    done = subprocess.run(command, input=text.encode(), capture_output=True, cwd=folder, timeout=100)
    return done.stdout, done.stderr.decode(), done.returncode


def same(db, text, what):
    """Both must print the same bytes, and have the same number of errors."""
    mine, judge = ours(db, text), theirs(db, text)
    check(mine[0] == judge[0], f"{what}: other output on {db.name}", text[:1500], *first_difference(mine[0], judge[0]), mine[1][:300], judge[1][:300])
    return mine


def first_difference(mine, judge):
    at = next((i for i, (a, b) in enumerate(zip(mine, judge)) if a != b), min(len(mine), len(judge)))
    return f"after {mine[max(at - 80, 0) : at]}", f"bqlite:  {mine[at : at + 120]}", f"sqlite3: {judge[at : at + 120]}"


def judge_file(db, sql):
    """A new file with these tables, made by sqlite3."""
    out, errors, _ = theirs(db, sql)
    check(errors == "", f"sqlite3 refused the tables of {db.name}", errors[:500])
    programs.use_wal(db)


# --- How rows look ---

MODES = ["list", "csv", "tabs", "column", "table", "box", "markdown", "line", "json", "quote", "insert", "insert x", "insert select", "insert 'a b'"]
SETTINGS = ["", ".headers on", ".headers off", ".nullvalue NIL", ".nullvalue ''", ".separator ;", ".separator ';' '|\\n'", '.separator ", " "\\n"', ".width 5", ".width 3 -4 0", ".width -12 1", ".width 2 2"]

# Each value of the brief, as SQL. Every mode shows each of them alone, next to a number, and as the name of a column.
VALUES = [
    "NULL", "''", "' '", "'12'", "12", "'-1.5'", "-1.5", "'1e5'", "'007'", "0", "-0.0", "0.1+0.2", "1e100", "1e15", "1e16", "-1e-7", "9e999", "-9e999", "9223372036854775807", "-9223372036854775807-1", "1.7976931348623157e308", "4.9e-324",
    "'NULL'", "'it''s'", "'\"'", "'say \"hi\"'", "'a,b'", "'a;b'", "'a|b'", "'a' || char(10) || 'b'", "char(10)", "'end' || char(10)", "'a' || char(13) || 'b'", "'a' || char(13, 10) || 'b' || char(13, 10)", "char(9)", "'a' || char(9) || 'bcd' || char(9)",
    "char(1)", "char(27) || '[31mred'", "char(8, 11, 12)", "char(31, 127)", "char(127)", "char(128, 159, 173)", "'back\\slash'", "'\\n'", "'<b>&amp;</b>'", "'  two  spaces  '", "'中文'", "'日本語のテキスト'", "'한국어'", "'e' || char(769)", "'👨‍👩‍👧'", "'🇯🇵'", "'é中a👍🏽'",
    "x''", "x'00ff41'", "x'4142'", "x'22270a'", "x'd390e833c083'", "x'c08ac089ff80'", "'" + "word " * 60 + "'", "'" + "x" * 400 + "'", "'" + "中文" * 90 + "'", "'under_score and-dash'",
]  # fmt: skip

# Names that need quotes in the mode `insert` and in a dump, and some that do not. sqlite3 decides which.
WORDS = """
ABORT ACTION ADD AFTER ALL ALTER ALWAYS ANALYZE AND AS ASC ATTACH AUTOINCREMENT BEFORE BEGIN BETWEEN BY CASCADE CASE CAST CHECK COLLATE COLUMN COMMIT
CONFLICT CONSTRAINT CREATE CROSS CURRENT CURRENT_DATE CURRENT_TIME CURRENT_TIMESTAMP DATABASE DEFAULT DEFERRABLE DEFERRED DELETE DESC DETACH DISTINCT
DO DROP EACH ELSE END ESCAPE EXCEPT EXCLUDE EXCLUSIVE EXISTS EXPLAIN FAIL FILTER FIRST FOLLOWING FOR FOREIGN FROM FULL GENERATED GLOB GROUP GROUPS
HAVING IF IGNORE IMMEDIATE IN INDEX INDEXED INITIALLY INNER INSERT INSTEAD INTERSECT INTO IS ISNULL JOIN KEY LAST LEFT LIKE LIMIT MATCH MATERIALIZED
NATURAL NO NOT NOTHING NOTNULL NULL NULLS OF OFFSET ON OR ORDER OTHERS OUTER OVER PARTITION PLAN PRAGMA PRECEDING PRIMARY QUERY RAISE RANGE RECURSIVE
REFERENCES REGEXP REINDEX RELEASE RENAME REPLACE RESTRICT RETURNING RIGHT ROLLBACK ROW ROWS SAVEPOINT SELECT SET TABLE TEMP TEMPORARY THEN TIES TO
TRANSACTION TRIGGER UNBOUNDED UNION UNIQUE UPDATE USING VACUUM VALUES VIEW VIRTUAL WHEN WHERE WINDOW WITH WITHIN WITHOUT STRICT STORED TRUE FALSE
ROWID ENUM TYPE DOMAIN name _x x_1 A1
""".split()

QUERIES = [
    "SELECT * FROM odd;", "SELECT a, b, a AS a FROM odd WHERE id < 9;", "SELECT 1 WHERE 0;", "SELECT * FROM odd WHERE 0;", "SELECT count(*), 1+1, 'x' AS \"q r\" FROM odd;", "SELECT * FROM \"od d\";", "SELECT * FROM v;", "SELECT A, odd.B, (b), rowid, +a, max(id) FROM odd;",
    "VALUES (1, 2), (3, 4);", "SELECT NULL;", "SELECT '';", "SELECT a FROM odd WHERE id < 5; SELECT b FROM odd WHERE id < 3;", "SELECT 1 AS \"li\nne\", 2 AS \"ta\tb\", 3 AS \"\", 4 AS \"中文\", 5 AS \"it's\", 6 AS \"a,b\", 7 AS \"\"\"\";", "SELECT 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12;",
    "SELECT abs(-1), length('a') || 'b', CASE WHEN 1 THEN 2 END, (SELECT 5), CAST('1' AS INT), x.a FROM (SELECT 1 AS a) AS x;",
]  # fmt: skip


def check_rows(folder):
    """All modes, each with every setting before and after it, print all values and names as sqlite3 does."""
    db = folder / "odd.db"
    rows = ", ".join(f"({i}, {value}, {VALUES[-i]})" for i, value in enumerate(VALUES, 1))
    judge_file(db, f'CREATE TABLE odd(id INTEGER PRIMARY KEY, a, b); INSERT INTO odd VALUES {rows}; CREATE TABLE "od d"("a b", "sel""ect", [select]); INSERT INTO "od d" VALUES (1, 2, 3); CREATE VIEW v AS SELECT A, b AS B, count(*) FROM odd;')
    texts = [[f".mode {mode}", setting] for mode in MODES for setting in SETTINGS] + [[setting, f".mode {mode}"] for mode in MODES for setting in SETTINGS]
    # In the mode `line`, sqlite3 cuts off the end of a name with a line break.
    known = lambda text: [query for query in QUERIES if ".mode line" not in text or "li\nne" not in query]
    run_together([(same, db, "\n".join([*text, *known(text), ""]), f"the mode {text}") for text in texts])
    single = "".join(f"SELECT {value};\nSELECT {value} AS x, 1 AS y;\n" for value in VALUES)
    run_together([(same, db, f".mode {mode}\n.headers {headers}\n{single}", f"single values in the mode {mode}") for mode in MODES for headers in ("on", "off")])
    names = [*WORDS, "1a", "", "é", "a-b", "a b", 'a"b', "a'b"]
    same(db, ".headers on\n" + "".join(f".mode insert {quoted(name, chr(34)) if chr(34) not in name else quoted(name)}\nSELECT 1 AS {quoted(name, chr(34))};\n" for name in names), "names in the mode insert")
    return len(names) + len(texts) * len(QUERIES) + 4 * len(MODES) * len(VALUES)


LETTERS = ["a", "b", "Z", "0", "7", " ", " ", ",", ";", "|", "'", '"', "\\", "\n", "\t", "\r", "\r\n", "\x01", "\x1b", "\x7f", "_", "-", "é", "e\u0301", "中", "本", "カ", "👍", "👨\u200d👩\u200d👧", "\u00ad", "\u200b", "%", "<", ".", "*"]


def random_text(rng, most=12):
    if rng.random() < 0.08:
        return "".join(rng.choice(["word", "中文", " ", "long_name", "-"]) for _ in range(rng.randint(30, 90)))
    return "".join(rng.choice(LETTERS) for _ in range(rng.randint(0, most)))


def random_value(rng):
    kind = rng.random()
    if kind < 0.15:
        return "NULL"
    if kind < 0.35:
        return str(rng.choice([0, 1, -1, rng.randint(-1000, 1000), rng.randint(-(2**63) + 1, 2**63 - 1)]))
    if kind < 0.5:
        return repr(rng.choice([0.5, -2.0, 1e100, 1e15, 1e-9, rng.uniform(-100, 100), rng.uniform(-1, 1) * 10 ** rng.randint(-300, 300)]))
    if kind < 0.57:
        return f"x'{rng.randbytes(rng.randint(0, 9)).hex()}'"
    if kind < 0.65:
        return f"'{rng.choice([str(rng.randint(-99, 99)), '1e5', '0x10', ' 5', '1.50', '+3', 'NULL', 'null'])}'"
    return quoted(random_text(rng))


def quoted(text, mark="'"):
    return mark + text.replace(mark, mark * 2) + mark


def random_name(rng, used):
    """A name that no other thing of the table has. For the letters A to Z, small and large ones are the same."""
    while True:
        name = rng.choice(["a", "b", "id", "Name", "order", "select", "x y", "it's", 'q"q', "中文", "a,b", "1st", "né", "t[1]", "back`tick", "semi;colon", random_text(rng, 5)])
        # In the mode `line`, sqlite3 cuts the end off a name with a control character. Fixed cases have such names in the other modes.
        if name and not re.search("[\0-\x1f\x7f]", name) and name.lower() not in used:
            used.add(name.lower())
            return name


def random_tables(rng, plain=False):
    """CREATE and INSERT statements for tables, indexes, and views. Without `plain`, some rows are deleted again, so the rowids have gaps."""
    names, sql = set(), ["BEGIN;"]
    for _ in range(rng.randint(1, 3)):
        table, used = random_name(rng, names), {"rowid", "oid", "_rowid_"}
        columns = [random_name(rng, used) for _ in range(rng.randint(1, 5))]
        kinds = [rng.choice(["", "", " TEXT", " INT", " REAL", " NUMERIC", " BLOB", " TEXT COLLATE NOCASE", " VARCHAR(10)", " DEFAULT 'a -- b'", " /* no type */"]) for _ in columns]
        if rng.random() < 0.4:
            kinds[0] = " INTEGER PRIMARY KEY"
        space = rng.choice([", ", ",", ",\n  ", ", -- a comment\n "])
        end = rng.choice(["", "", "\n", " -- the end\n"])
        name = quoted(table, '"')
        sql.append(f"CREATE TABLE {name}({space.join(quoted(column, chr(34)) + kind for column, kind in zip(columns, kinds))}{end});")
        for row in range(rng.choice([0, 1, 3, 10, 40])):
            values = [random_value(rng) for _ in columns]
            if "PRIMARY" in kinds[0]:
                values[0] = rng.choice(["NULL", str(row * 7 - 20)])
            sql.append(f"INSERT OR IGNORE INTO {name} VALUES ({', '.join(values)});")
        if not plain and rng.random() < 0.5:
            sql.append(f"DELETE FROM {name} WHERE rowid % 3 = 0;")
        for _ in range(rng.choice([0, 0, 1, 2])):
            column = quoted(rng.choice(columns), '"')
            sql.append(f"CREATE INDEX {quoted(random_name(rng, names), chr(34))} ON {name}({column}{rng.choice(['', ' DESC', ' COLLATE NOCASE'])}){rng.choice(['', f' WHERE {column} IS NOT NULL', ' -- all'])}\n;")
        if rng.random() < 0.3:
            sql.append(f"CREATE VIEW {quoted(random_name(rng, names), chr(34))} AS SELECT *, 'a;b' FROM {name}{rng.choice(['', ' -- a comment'])}\n;")
    return "\n".join([*sql, "COMMIT;", *(["ANALYZE;"] if rng.random() < 0.3 else [])])


def table_names(db):
    out, errors, _ = theirs(db, ".mode json\nSELECT name FROM sqlite_schema WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%';\n")
    check(errors == "", "sqlite3 cannot list the tables", errors)
    return re.findall(r'"name":("(?:[^"\\]|\\.)*")', out.decode())


def compare_random_rows(folder, seed):
    """One session with random settings. Each setting stays until another one changes it. No column is narrower than 3, because in two
    columns, sqlite3 prints a text such as `a-中` without end."""
    rng = random.Random(f"rows {seed}")
    db = folder / f"rows{seed}.db"
    judge_file(db, random_tables(rng))
    tables = [quoted(json.loads(name), '"') for name in table_names(db)]
    lines = []
    for _ in range(30):
        text = rng.choice(["NIL", "''", "'a b'", "-", "\"x\\ty\"", "中"])
        lines.append(rng.choice([
            f".mode {rng.choice(MODES)}", f".mode {rng.choice(MODES)}", f".mode {rng.choice(MODES)}", f".headers {rng.choice(['on', 'off'])}", f".nullvalue {text}", f".separator {rng.choice([',', text, ';'])}", f".separator {text} \"\\n\"",
            f".width {' '.join(str(rng.choice([0, 0, 3, 5, 8, 13, 30, -4, -20])) for _ in range(rng.randint(0, 5)))}",
        ]))  # fmt: skip
        table = rng.choice(tables)
        lines.append(rng.choice([f"SELECT * FROM {table};", f"SELECT *, rowid FROM {table} LIMIT 3;" if rng.random() < 0.1 else f"SELECT * FROM {table} LIMIT {rng.randint(0, 5)};", f"SELECT count(*), {random_value(rng)} AS x FROM {table};", f"SELECT {random_value(rng)} AS {quoted(random_name(rng, set()), chr(34))}, {random_value(rng)} AS y;"]))
    same(db, "\n".join([*lines, ""]), f"random rows {seed}")


# --- .dump ---

CORNERS = """
CREATE TABLE numbers(a, r REAL, n NUMERIC);
INSERT INTO numbers VALUES (-0.0, 0.1+0.2, '12'), (9007199254740993, -9223372036854775807-1, 1.0), (1e15, 1e16, 1e100), (123456789012345678.0, 4.9e-324, 5), (1.7976931348623157e308, 2.2250738585072014e-308, '1e5'), (3.0, 3, '0x10');
CREATE TABLE texts(id INTEGER PRIMARY KEY, x TEXT);
INSERT INTO texts VALUES (-3, 'it''s'), (5, 'a' || char(10) || 'b'), (6, char(13)), (7, char(13, 10) || '\\n'), (8, ''), (9, NULL), (10, '中文 👍'), (11, char(9, 1, 27, 127)), (12, x'00ff27'), (13, x''), (14, '; -- no comment'), (99, '/* open');
CREATE TABLE "od d"("a b" int, "sel""ect", [select]); INSERT INTO "od d" VALUES (1, 2, 3);
CREATE TABLE 'q'''(x); INSERT INTO "q'" VALUES (1);
CREATE TABLE "order"(x PRIMARY KEY); INSERT INTO "order" VALUES ('1');
CREATE TABLE gaps(x); INSERT INTO gaps VALUES (1), (2), (3), (4); DELETE FROM gaps WHERE x IN (1, 3);
CREATE TABLE child(id INTEGER PRIMARY KEY, up INT REFERENCES parent(id)); CREATE TABLE parent(id INTEGER PRIMARY KEY); INSERT INTO parent VALUES (1); INSERT INTO child VALUES (1, 1);
CREATE TABLE strict_one(id INTEGER PRIMARY KEY, r REAL, s TEXT) STRICT; INSERT INTO strict_one VALUES (1, 5, 'a');
CREATE TABLE open_comment(a -- comment
);
CREATE TABLE rows_of_none(x, y DEFAULT 'a;b', CHECK (y <> ';'));
CREATE TABLE comment_behind(a INT) STRICT -- comment
;
CREATE TABLE closed_behind(a INT) STRICT /* -- comment */;
CREATE VIEW v AS SELECT A, r AS B, count(*) FROM numbers -- comment
;
create  view "V 2" as select 1 /* one */;
CREATE INDEX big ON numbers(a) WHERE a > 5 /* c */;
CREATE UNIQUE INDEX both ON numbers(a, r DESC);
CREATE INDEX hello ON texts(-- hello
x COLLATE NOCASE);
"""
# bqlite cannot run these two, but it must not lose them either.
ONLY_SQLITE = """
CREATE TABLE auto(id INTEGER PRIMARY KEY AUTOINCREMENT, x); INSERT INTO auto(x) VALUES (1), (2); DELETE FROM auto WHERE id = 2;
CREATE TRIGGER tr AFTER INSERT ON gaps BEGIN INSERT INTO "od d" VALUES (new.x, ';', 1); SELECT 1; END;
"""
FORMS = [
    "", "texts", "'od d'", "big", "v%", "t% g%", "\"q'\"", "--preserve-rowids", "--data-only", "--nosys", "--data-only --preserve-rowids gaps", "nothing", "sqlite_stat1", "gaps --nosys", "ORDER", "od_d", "od\\_d", "auto",
]  # fmt: skip


def contents(db):
    """Everything in a file, as sqlite3 writes it down. `ANALYZE` of both programs is a part of it."""
    out, errors, status = theirs(db, ".dump --preserve-rowids\nPRAGMA integrity_check;\n")
    check(errors == "" and status == 0 and out.endswith(b"\nok\n"), f"sqlite3 finds damage in {db.name}", out[-300:], errors[:300])
    return out


def dump_both_ways(folder, name, sql):
    """The two texts are equal, and each program makes the same database from the text of the other one."""
    db = folder / f"{name}.db"
    judge_file(db, sql)
    kept = "SELECT * FROM sqlite_schema;"
    for option in (" --preserve-rowids", ""):
        text = same(db, f".dump{option}\n", f"the dump {name}")[0].decode()
        in_judge, in_ours = folder / f"{name}{option.strip()}-judge.db", folder / f"{name}{option.strip()}-ours.db"
        for run, copy in ((theirs, in_judge), (ours, in_ours)):
            _, errors, status = run(copy, text)
            check(errors == "" and status == 0, f"the dump {name} does not load into {copy.name}", errors[:500])
        made, right = contents(in_ours), contents(in_judge)
        check(made == right, f"the dump {name} makes two different databases", *first_difference(made, right))
        if option:
            # After a comment, both programs write the `;` on a line of its own, and that line break becomes a part of the statement.
            copy, original = (re.sub(rb"\n+;\n", b";\n", text) for text in (made, contents(db)))
            check(copy == original, f"the dump {name} loses something", *first_difference(copy, original))
    check(programs.run_bqlite(db, kept) == programs.sqlite(db, kept), f"the lists of tables of {name} differ")


def check_dump(folder):
    run_together([(dump_both_ways, folder, "corners", CORNERS + "ANALYZE;\n"), (dump_both_ways, folder, "nothing", "CREATE TABLE a(b); DROP TABLE a;"), (dump_both_ways, folder, "no-rows", "CREATE TABLE a(b);")])
    db = folder / "sqlite.db"
    judge_file(db, CORNERS + ONLY_SQLITE + "ANALYZE;\n")
    run_together([(same, db, f".dump {form}\n", f"the dump of '{form}'") for form in FORMS])
    copy = folder / "sqlite-copy.db"
    text = ours(db, ".dump --preserve-rowids\n")[0].decode()
    check(theirs(copy, text)[1] == "" and re.sub(rb"\n+;\n", b";\n", contents(copy)) == re.sub(rb"\n+;\n", b";\n", contents(db)), "sqlite3 gets another database from a dump with a trigger and AUTOINCREMENT")

    # Only a program can store a comment without a line break behind it, because the shell sends the whole text up to the `;`.
    db = folder / "behind.db"
    with contextlib.closing(sqlite3.connect(db)) as connection:
        connection.execute("CREATE TABLE a(x INT) STRICT -- comment ;")
        connection.execute("CREATE TABLE b(x INT) STRICT /* open")
    same(db, ".dump\n", "comments at the end of a table")
    # Here sqlite3 writes the `;` into the comment, and loses everything after it.
    with contextlib.closing(sqlite3.connect(db)) as connection:
        connection.execute("CREATE VIEW v AS SELECT 1 /* open")
        connection.execute("CREATE INDEX i ON a(x) /* open")
    copy = folder / "behind-copy.db"
    check(ours(copy, ours(db, ".dump\n")[0].decode())[1] == "" and programs.sqlite(copy, "SELECT count(*) FROM sqlite_schema;") == ["4"], "a dump loses what comes after an open comment")

    # Here the text of sqlite3 loses something: it writes `Inf`, which no program can read, and it ends a text at a zero byte.
    db = folder / "lost.db"
    judge_file(db, "CREATE TABLE t(a, b); INSERT INTO t VALUES (9e999, -9e999), (CAST(x'610062' AS TEXT), CAST(x'00' AS TEXT)); CREATE TABLE r(rowid, x); INSERT INTO r VALUES (5, 6);")
    text = ours(db, ".dump --preserve-rowids\n")[0].decode()
    wanted = "SELECT typeof(a), hex(a), typeof(b), hex(b), a > 1e308, b < -1e308 FROM t; SELECT _rowid_, rowid, x FROM r;"
    for run in (theirs, ours):
        copy = folder / f"lost-{run.__name__}.db"
        check(run(copy, text)[1] == "", "the dump with infinity does not load")
        check(programs.sqlite(copy, wanted) == programs.sqlite(db, wanted) == ["real|496E66|real|2D496E66|1|1", "text|610062|text|00|1|0", "1|5|6"], "a dump loses infinity or a zero byte", text)
    return len(FORMS)


TYPES = """CREATE TYPE size AS ENUM ('small', 'it''s "big"', '中', '');
CREATE TYPE unused AS ENUM ('x');
CREATE DOMAIN price AS REAL NOT NULL DEFAULT 1.5 CHECK (VALUE > 0);
CREATE TABLE shirts(id INTEGER PRIMARY KEY, s size DEFAULT '中', p price, CHECK (s <> 'it''s "big"' OR p > 1));
INSERT INTO shirts VALUES (1, 'small', 2), (2, 'it''s "big"', 3), (3, NULL, 1e100), (9, '', 0.1);
CREATE TABLE plain(x); INSERT INTO plain VALUES ('small');
CREATE INDEX large ON shirts(p) WHERE s > 'small';
CREATE VIEW some AS SELECT id, s FROM shirts WHERE s IN ('small', '中');
INSERT INTO shirts(id) VALUES (10);
CREATE TYPE odd AS ENUM ('two
lines', 'tab	and -- ; ', 'back\\slash');
CREATE TABLE odds(o odd CHECK (o <> 'back\\slash'));
INSERT INTO odds VALUES ('two
lines'), ('tab	and -- ; ');
CREATE INDEX lines ON odds(o) WHERE o = 'two
lines';
"""


def check_types(folder):
    """A dump with enums and domains says that only bqlite can run it, and makes the same database there. Every mode shows the labels."""
    db, copy = folder / "types.db", folder / "types-copy.db"
    check(ours(db, TYPES)[1:] == ("", 0), "the types were refused")
    text = ours(db, ".dump\n")[0].decode()
    check(text.startswith("-- Only bqlite can run this"), "the dump does not say that it has types of bqlite", text)
    for part in ("CREATE TYPE size AS ENUM ('small', 'it''s \"big\"', '中', '');", "CREATE TYPE unused", "CREATE DOMAIN price", "VALUES(2,'it''s \"big\"',3.0);", "WHERE s > 'small';", "DEFAULT '中'"):
        check(part in text, f"the dump misses {part}", text)
    errors = ours(copy, text)[1]
    check(errors == "", "bqlite cannot load its dump with types", errors)
    check(ours(copy, ".dump\n")[0].decode() == text, "the dump of the copy differs", ours(copy, ".dump\n")[0].decode(), text)
    check(contents(copy) == contents(db), "the copy is another database", *first_difference(contents(copy), contents(db)))
    queries = "SELECT * FROM some; SELECT s > 'small', s FROM shirts ORDER BY s; EXPLAIN SELECT p FROM shirts WHERE s > 'small' AND p > 2;"
    check(ours(copy, queries) == ours(db, queries) and "large" in ours(db, queries)[0].decode(), "the copy gives other answers", ours(copy, queries))
    errors = ours(copy, "INSERT INTO shirts(s) VALUES ('tiny');")[1]
    check("'small'" in errors, "the type of the copy takes a wrong label", errors)
    one = ours(db, ".dump shirts\n")[0].decode()
    check("CREATE TYPE size" in one and "CREATE DOMAIN price" in one and "unused" not in one and "plain" not in one, "the dump of one table has the wrong types", one)
    check(not ours(db, ".dump plain\n")[0].decode().startswith("--"), "the dump of a table without types talks about types")
    # sqlite3 shows the same if it has the labels as texts.
    judge = folder / "labels.db"
    judge_file(judge, "CREATE TABLE shirts(id INTEGER PRIMARY KEY, s TEXT); INSERT INTO shirts VALUES (1, 'small'), (2, 'it''s \"big\"'), (3, NULL), (9, ''), (10, '中');")
    for mode in MODES:
        text = f".mode {mode}\n.headers on\nSELECT id, s FROM shirts;\n"
        check(ours(db, text)[0] == theirs(judge, text)[0], f"the mode {mode} shows other labels", *first_difference(ours(db, text)[0], theirs(judge, text)[0]))


def check_fulltext(folder):
    """The shell shows the statement that made a full-text index, and not its tables and triggers. A dump makes the same index again."""
    db, copy = folder / "fulltext.db", folder / "fulltext-copy.db"
    sql = "CREATE TABLE posts(id INTEGER PRIMARY KEY, title, body);\nCREATE INDEX first ON posts(body);\nCREATE FULLTEXT INDEX s ON posts(title, body);\nCREATE TABLE other(x);\nCREATE FULLTEXT INDEX \"odd one\" ON posts(body);\nCREATE INDEX last ON posts(title);\n"
    check(ours(db, sql + "INSERT INTO posts VALUES (1, 'Rain', 'rain, and 明天'), (5, NULL, 'it''s');")[1:] == ("", 0), "the full-text indexes were refused")
    for command, wanted in {
        ".tables": "posts\nother\n", ".tables s%": "", ".indexes": "first\ns\nodd one\nlast\n", ".indexes posts": "first\ns\nodd one\nlast\n", ".indexes other": "", ".schema": sql,
        ".schema posts": sql.replace("CREATE TABLE other(x);\n", ""), ".schema other": "CREATE TABLE other(x);\n",
    }.items():  # fmt: skip
        out, errors, _ = ours(db, command + "\n")
        check((out.decode(), errors) == (wanted, ""), f"{command} is wrong with a full-text index", out.decode(), errors)
    text = ours(db, ".dump\n")[0].decode()
    start, end = "PRAGMA foreign_keys=OFF;\nBEGIN TRANSACTION;\n", "COMMIT;\n"
    tables, *indexes = sql.splitlines(True)
    rows = "INSERT INTO posts VALUES(1,'Rain','rain, and 明天');\nINSERT INTO posts VALUES(5,NULL,'it''s');\n"
    note = "-- Only bqlite can run this, because sqlite3 has no CREATE FULLTEXT INDEX.\n"
    check(text == note + start + tables + rows + indexes.pop(2) + "".join(indexes) + end, "the dump with a full-text index is wrong", text)
    check(ours(copy, text)[1] == "" and ours(copy, ".dump\n")[0].decode() == text, "the dump with a full-text index does not load")
    # An import adds rows as every INSERT does.
    (folder / "posts.csv").write_text("7,new rain,明天天气\n8,,more\nx,no,number\n")
    errors = ours(copy, ".import --csv posts.csv posts\n", folder=folder)[1]
    check("posts.csv:3" in errors, "the wrong row of an import has no error", errors)
    with compare_search.connect(copy) as file:
        check(file.execute("SELECT count(*) FROM posts").fetchall() == [(4,)], "the import into a table with a full-text index")
        compare_search.check_index(file, "s", "posts", "id", ["title", "body"])
        compare_search.check_index(file, "odd one", "posts", "id", ["body"])
        compare_search.check_file(file)
        # Only for what is in it, the dump says that it needs bqlite.
        check(ours(copy, ".dump other\n")[0].decode() == start + "CREATE TABLE other(x);\n" + end, "the dump of another table talks about full-text indexes")
        check(ours(copy, ".dump s\n")[0].decode() == note + start + "CREATE FULLTEXT INDEX s ON posts(title, body);\n" + end, "the dump of only the index", ours(copy, ".dump s\n")[0].decode())
        # Without one of its parts, the others are tables and triggers like all others, and of no use in a dump.
        file.execute("DROP TABLE s_docs")
    out = ours(copy, ".dump\n")[0].decode()
    check(out.startswith("-- The full-text index s is not here, because s_docs is missing or changed.\n" + note) and "s_" not in out.split(start)[1] and 'CREATE FULLTEXT INDEX "odd one"' in out, "the dump of a full-text index that is not whole", out)
    check("s_words\ns_state\n" in ours(copy, ".tables\n")[0].decode(), "what is left of a full-text index is not shown")


def check_dump_while_writing(folder):
    """The two numbers are far from each other in the text, and always have the same sum. Many commits happen while the text is written."""
    db = folder / "busy.db"
    judge_file(db, "CREATE TABLE front(n); CREATE TABLE lines(x); CREATE TABLE tail(n); INSERT INTO front VALUES (1000); INSERT INTO tail VALUES (0); WITH RECURSIVE c(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM c WHERE i < 60000) INSERT INTO lines SELECT 'row ' || i FROM c;")
    programs.use_wal(db, always=True)
    move = "PRAGMA busy_timeout = 60000; BEGIN IMMEDIATE; UPDATE front SET n = n - 1; UPDATE tail SET n = n + 1; COMMIT;\n"
    during, refusals, over = 0, [], threading.Event()

    def write():
        nonlocal during
        while not over.is_set() and not refusals:
            _, errors, _ = ours(db, move)
            during += 1
            if errors:
                refusals.append(errors)

    writer = threading.Thread(target=write)
    writer.start()
    seen, overlapped = set(), 0
    try:
        while overlapped < 6 and not refusals:
            before = during
            # When the writer ends, it copies the log into the file, and for that moment everybody must wait.
            out, errors, status = ours(db, "PRAGMA busy_timeout = 60000;\n.dump\n")
            overlapped += during > before
            check(errors == "" and status == 0, "a dump was refused while another program wrote", errors)
            numbers = [int(re.search(rf"INSERT INTO {table} VALUES\((-?\d+)\);".encode(), out)[1]) for table in ("front", "tail")]
            check(sum(numbers) == 1000 and out.count(b"INSERT INTO lines") == 60000, "a dump has parts of two states", numbers)
            seen.add(numbers[1])
    finally:
        over.set()
        writer.join()
    check(not refusals, "the writer was refused", *refusals)
    check(len(seen) > 1, "all dumps saw the same state", seen)
    return overlapped


def check_dump_of_damage(folder):
    """With any page destroyed, the dump is either the whole text, or it says what is wrong and undoes itself."""
    db = folder / "whole.db"
    judge_file(db, "CREATE TABLE a(x); CREATE TABLE b(x); CREATE TABLE c(x); INSERT INTO a VALUES (1), (2); INSERT INTO c VALUES (3); WITH RECURSIVE c(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM c WHERE i < 3000) INSERT INTO b SELECT 'row ' || i FROM c; CREATE INDEX i ON b(x); CREATE TABLE gone(x); INSERT INTO gone VALUES (zeroblob(9000)); DROP TABLE gone;")
    whole = ours(db, ".dump\n")[0]
    good = db.read_bytes()
    broken = partial = 0
    for page in range(1, len(good) // 4096):
        bad = folder / "damaged.db"
        bad.write_bytes(good[: page * 4096] + b"\xff" * 4096 + good[(page + 1) * 4096 :])
        out, errors, status = ours(bad, ".dump\n")
        if out == whole:
            check(errors == "" and status == 0, "a whole dump comes with an error", errors)
            continue
        broken += 1
        check(status == 1 and "the dump is not complete" in errors and b"/****** ERROR: " in out and out.endswith(b"ROLLBACK; -- due to errors\n") and b"COMMIT;" not in out, f"the dump of a file with a damaged page {page + 1} looks complete", out[-300:], errors)
        rows, errors, status = ours(bad, "SELECT x FROM b;\n")
        partial += errors != "" and rows.startswith(b"row 1\nrow 2\n")
        check(b"INSERT INTO c VALUES(3);\n" in out or b"INSERT INTO a VALUES(1);\n" in out, "damage in one table hides the others", out[-300:])
        copy = folder / "damaged-copy.db"
        theirs(copy, out.decode())
        check(not copy.exists() or theirs(copy, "SELECT count(*) FROM sqlite_schema;")[0] == b"0\n", "a dump that is not complete left tables behind")
    check(partial > 0, "a query does not show the rows before the damage")
    check(5 < broken < len(good) // 4096, f"{broken} of {len(good) // 4096} damaged pages change the dump: this tests little")
    return broken


# --- .read ---


def check_read(folder):
    place = folder / "read"
    place.mkdir()
    db = place / "read.db"
    files = {
        "a.sql": "CREATE TABLE t(a);\n.read b.sql\nINSERT INTO t VALUES (3);\nSELECT * FROM t;\n",
        "b.sql": "-- two rows\n\nINSERT INTO t\nVALUES (1),\n (2);\n.mode quote\n",
        "bad.sql": "SELECT 1;\n\nSELECT\n  zz FROM t;\nSELECT 2;\n.tabels\nSELECT 3 +;\n",
        "outer.sql": "SELECT 'before';\n.read bad.sql\nSELECT nothing;\n",
        "self.sql": "SELECT 'again';\n.read self.sql\n",
        "open.sql": "SELECT 'no end'",
        "leave.sql": "SELECT 'one';\n.exit\nSELECT 'two';\n",
        "words.sql": "SELECT 'a\n.tables\n-- b';\n",
    }
    for name, text in files.items():
        (place / name).write_text(text)
    out, errors, status = ours(db, ".read a.sql\nSELECT 'x';\n", folder=place)
    check((out, errors, status) == (b"1\n2\n3\n'x'\n", "", 0), "a file that reads another one", out, errors)
    out, errors, status = ours(db, ".read outer.sql\nSELECT 'after';\n", folder=place)
    check(out == b"before\n1\n2\nafter\n" and status == 1, ".read goes on after an error", out, errors)
    places = ["error in bad.sql near line 3: ", "error in bad.sql near line 6: ", "error in bad.sql near line 7: ", "error in outer.sql near line 3: "]
    check([line[: len(start)] for line, start in zip(errors.splitlines(), places)] == places and len(errors.splitlines()) == 4, "an error names the wrong place", errors)
    # Also as an argument, where an error outside of a file ends everything.
    out, errors, status = ours(db, "", [".read outer.sql", "SELECT 'after'"], folder=place)
    check(out == b"before\n1\n2\n" and errors.count("\n") == 4 and status == 1, ".read as an argument", out, errors)
    out, errors, status = ours(db, ".read self.sql\nSELECT 'after';\n", folder=place)
    check(out == b"again\n" * 25 + b"after\n" and errors.count("\n") == 1 and "reads itself" in errors, "a file that reads itself", out, errors)
    check(theirs(db, "", [".read self.sql"], folder=place)[0] == b"again\n" * 25, "sqlite3 has another limit for .read")
    for name in ("open.sql", "leave.sql", "words.sql"):
        same_here = [run(db, f".read {name}\nSELECT 'after';\n", folder=place)[0] for run in (ours, theirs)]
        check(same_here[0] == same_here[1], f".read {name} differs", *same_here)
    out, errors, _ = ours(db, "SELECT 1;\n.read nothing.sql\n", folder=place)
    check(out == b"1\n" and errors == "error near line 2: cannot read nothing.sql: No such file or directory\n", "a missing file", errors)
    out, errors, _ = ours(db, ".bail on\n.read outer.sql\nSELECT 'after';\n", folder=place)
    check(out == b"before\n1\n" and errors.count("\n") == 1, ".bail in a file", out, errors)
    # Some programs begin a file with the three bytes that say UTF-8.
    (place / "mark.sql").write_text("\ufeffSELECT 1;\n.print x\n\ufeff-- words\nSELECT 2;\n")
    same(db, (place / "mark.sql").read_text() + ".read mark.sql\n".replace("mark.sql", str(place / "mark.sql")), "a text that begins with the mark of UTF-8")
    # A dump turns the foreign keys off. The statements after it must be checked again.
    out, errors, _ = ours(place / "keys.db", "CREATE TABLE p(id INTEGER PRIMARY KEY); CREATE TABLE c(p REFERENCES p);\n.read keys.sql\nINSERT INTO c VALUES (7);\nPRAGMA foreign_keys;\n", folder=place)
    check("keys.sql" in errors, "a missing file is no error", errors)
    (place / "keys.sql").write_text("PRAGMA foreign_keys=OFF;\nPRAGMA foreign_keys;\nBEGIN;\nINSERT INTO c VALUES (5);\nINSERT INTO p VALUES (5);\nINSERT INTO c VALUES (6);\nCOMMIT;\n")
    out, errors, _ = ours(place / "keys.db", ".read keys.sql\nINSERT INTO c VALUES (7);\nPRAGMA foreign_keys;\n", folder=place)
    check(out == b"0\n1\n" and "FOREIGN KEY" in errors and errors.count("\n") == 1, "foreign keys after .read", out, errors)


# --- .import ---

CSV = {
    "plain": "a,b\n1,2\n3,4\n", "crlf": "a,b\r\n1,2\r\n3,4\r\n", "no end": "a,b\n1,2", "quoted": 'a,"b c"\n"x,y","li\nne"\n"q""q",\n', "few": "a,b,c\n1\n1,2\n1,2,3\n", "many": "a,b\n1,2,3\n1,2,3,4\n5,6\n", "twice": "a,b,a,A,a_1\n1,2,3,4,5\n", "no name": "a,,b,\n1,2,3,4\n",
    "empty": "", "only names": "a,b\n", "blank": "a,b\n\n1,2\n\n", "mark": "\ufeffa,b\n1,2\n", "never closed": 'a,b\n"never closed,2\n3,4\n', "after a quote": 'a,b\n"x"y,2\n3,4\n', "letters": "名,b\n中文,é👍\n", "odd names": "a\"b,c'd\n1,2\n", "one": "a\n1\n\n2\n", "tabs": "a\tb\n1\t2\n", "bars": "a|b\n1|2\n",
    "numbers": "a,b\n1e5,0x10\n 12,1.50\n007,-0\n9223372036854775808,.5\n", "nine": "a,b,c,d,e,f,g,h,i\n1,2,3,4,5,6,7,8,9\n", "only quotes": '"a""x",b\n"1""",""\n', "cr": "a,b\n1\r2,3\n", "crlf inside": 'a,b\r\n"x\r\ny","z"\r\n1,"w"\r\n', "last empty": "a,b\n1,", "commas": "a,b\n,\n,,\n",
}  # fmt: skip
TABLES = {"new": "", "text": "CREATE TABLE z(a TEXT, b TEXT);", "typed": "CREATE TABLE z(a INTEGER PRIMARY KEY, b REAL UNIQUE);", "rule": "CREATE TABLE z(a, b NOT NULL CHECK (b <> '2'));", "one column": "CREATE TABLE z(a);"}
IMPORTS = [".import --csv FILE z\nSELECT changes(), total_changes();", ".import --csv --skip 1 FILE z", ".mode csv\n.import FILE z", ".import FILE z", ".mode tabs\n.import FILE z", ".separator ,\n.import FILE z", ".import --skip 2 --csv FILE z\n.print next", ".bail on\n.import --csv FILE z\nSELECT 1;", ".import --csv FILE 'od d'\nSELECT changes(), total_changes();", "BEGIN;\n.import --csv FILE z\nROLLBACK;"]


def compare_import(folder, name, text, tables, command):
    """The same rows, the same table, and the same notes about lines that are too short or too long."""
    mine, judge = folder / f"{name}-ours.db", folder / f"{name}-judge.db"
    (folder / f"{name}.csv").write_bytes(text.encode())
    for db in (mine, judge):
        db.write_bytes((folder / f"{list(TABLES.values()).index(tables)}.db").read_bytes())
    lines = command.replace("FILE", f"'{name}.csv'") + "\n"
    (out, errors, _), (wanted, reasons, _) = ours(mine, lines, folder=folder), theirs(judge, lines, folder=folder)
    made, right = contents(mine), contents(judge)
    check(out == wanted and made == right, f"another result of .import {name}", command, tables, text[:500], *first_difference(made, right), errors[:500], reasons[:500])
    # What a statement says about a broken rule is longer in bqlite, and at the end there is one line more.
    notes, judges = (re.findall(rf"^{re.escape(name)}\.csv:\d+: (?:INSERT failed|.*)|^Columns .*|^\".*\" to \".*", text, re.M) for text in (errors, reasons))
    check(notes == judges, f"other notes of .import {name}", command, errors[:900], reasons[:900])
    for db in (mine, judge):
        db.unlink()


def random_csv(rng):
    """Lines of values, most of them right, some with odd quotes."""
    width = rng.randint(1, 5)
    end = rng.choice(["\n", "\n", "\r\n"])
    lines = []
    for number in range(rng.randint(1, 25)):
        values = []
        for _ in range(width if rng.random() < 0.85 else rng.randint(1, 6)):
            value = rng.choice([str(rng.randint(-99, 999)), rng.choice(["a", "b", "name", "x y"]), random_text(rng), ""])
            if value.isalnum() and value.isascii() and rng.random() < 0.8:
                values.append(value)
            else:
                values.append(quoted(value, '"') if rng.random() < 0.95 else value.replace("\r", ""))
        lines.append(",".join(values))
    return end.join(lines) + rng.choice([end, ""])


def compare_random_import(folder, seed):
    rng = random.Random(f"import {seed}")
    compare_import(folder, f"csv{seed}", random_csv(rng), rng.choice(list(TABLES.values())), rng.choice(IMPORTS))


def check_import(folder):
    place = folder / "import"
    place.mkdir()
    for i, tables in enumerate(TABLES.values()):
        judge_file(place / f"{i}.db", "CREATE TABLE other(x);" + tables)
    # Each text goes into each table, and through each command.
    jobs = [(name, text, tables, command) for (name, text), tables, command in itertools.product(CSV.items(), TABLES.values(), IMPORTS) if command == IMPORTS[0] or tables in (TABLES["new"], TABLES["text"])]
    run_together([(compare_import, place, f"{name} {i}", *rest) for i, (name, *rest) in enumerate(jobs)])
    run_together([(compare_random_import, place, seed) for seed in range(COUNT * 2)])

    # One transaction: the counter in the header grows by one, although there is a new table and a line that is left out.
    db = place / "one.db"
    judge_file(db, "CREATE TABLE z(a UNIQUE, b);")
    if programs.IN_WAL_MODE:
        return len(jobs)
    (place / "one.csv").write_text("1,2\n1,3\n4,5\n")
    for table, errors_wanted in (("z", "1 line of one.csv could not be added to z"), ("fresh", "")):
        before = db.read_bytes()[24:28]
        _, errors, status = ours(db, f".import --csv one.csv {table}\n", folder=place)
        check(errors_wanted in errors and status == (1 if errors_wanted else 0), "a line that breaks a rule", errors)
        check(int.from_bytes(db.read_bytes()[24:28]) == int.from_bytes(before) + 1, ".import is not one transaction")
    # Labels of an enum, also a wrong one, and mistakes in the command.
    ours(place / "labels.db", "CREATE TYPE size AS ENUM ('small', 'large'); CREATE TABLE s(id INTEGER PRIMARY KEY, s size);")
    (place / "labels.csv").write_text("1,large\n2,tiny\n3,small\n")
    out, errors, _ = ours(place / "labels.db", ".import --csv labels.csv s\nSELECT * FROM s WHERE s > 'small';\nSELECT count(*) FROM s;\n", folder=place)
    check(out == b"1|large\n2\n" and errors.startswith("labels.csv:2: INSERT failed: "), ".import of labels", out, errors)
    (place / "bytes.csv").write_bytes(b"1,\xff\n")
    for command, reason in {".import nothing.csv z": "cannot read nothing.csv: No such file", ".import one.csv": "usage: .import", ".import --skip x one.csv z": "usage: .import", ".import --cvs one.csv z": "usage: .import", ".import --csv bytes.csv z": "it is not UTF-8 text"}.items():
        before = db.read_bytes()
        out, errors, status = ours(db, command + "\n", folder=place)
        check(reason in errors and status == 1 and out == b"" and db.read_bytes() == before, f"{command} is not refused well", errors)
    # A refused .import ends its transaction. So does ON CONFLICT ROLLBACK, and then the lines before it are gone too.
    judge_file(place / "views.db", "CREATE TABLE z(a UNIQUE ON CONFLICT ROLLBACK, b); CREATE VIEW v AS SELECT 1 AS x;")
    out, errors, _ = ours(place / "views.db", ".import --csv one.csv v\n.sessions\n.import --csv one.csv z\n.sessions\nSELECT count(*) FROM z;\n", folder=place)
    check(out.count(b"* 1: no transaction") == 2 and out.endswith(b"\n0\n"), "a refused .import leaves a transaction open", out, errors)
    check(re.sub(r": .*", "", errors) == "error near line 1\none.csv:2\nerror near line 3\n", "other errors of a refused .import", errors)
    # A line that breaks a foreign key must not count against the next ones.
    keys = "PRAGMA foreign_keys = ON;\nCREATE TABLE p(id INTEGER PRIMARY KEY);\nINSERT INTO p VALUES (4);\nCREATE TABLE c(a REFERENCES p, b);\n.import --csv one.csv c\nSELECT * FROM c;\n"
    answers = [run(place / f"keys-{run.__name__}.db", keys, folder=place)[0] for run in (ours, theirs)]
    check(answers == [b"4|5\n"] * 2, ".import with a foreign key", *answers)
    # In a mode that prints no separator, somebody who looks at tables means a comma. sqlite3 takes the last separator there.
    for mode in ("box", "table", "column", "markdown", "json", "insert"):
        out, errors, _ = ours(place / f"{mode}.db", f".mode {mode}\nCREATE TABLE z(a, b);\n.import one.csv z\n.mode list\nSELECT a + b FROM z;\n", folder=place)
        check(out == b"3\n4\n9\n" and errors == "", f".import after .mode {mode}", out, errors)
    return len(jobs)


# --- Start, commands, and files ---


def check_start(folder):
    place = folder / "start"
    place.mkdir()
    run = lambda *arguments, text="": finished([programs.bqlite, *arguments], text, place)
    version = re.search(r'version: "(.*)"', (programs.ROOT / "package.blood").read_text())[1]
    check(run("--version") == (f"bqlite {version}\n".encode(), "", 0), "--version", run("--version"))
    help_text = run("--help")[0].decode()
    check("bqlite FILE" in help_text and ".help" in help_text and run("--help") == (help_text.encode(), "", 0), "bqlite --help does not say what to do", help_text)
    check(run() == (b"", help_text, 2), "bqlite alone does not say what to do", run())
    check(run("--nothing")[2] == 2 and "--help" in run("--nothing")[1] and list(place.iterdir()) == [], "an unknown option", run("--nothing"))

    # Nothing that only reads, and nothing that is wrong, makes a file.
    for sql in ("SELECT 1+1", ".tables", ".schema", "SELECT * FROM t", "INSERT INTO t VALUES (1)", "CREATE TABLE t(", "CREATE TABLE t(a, a)", "BEGIN; COMMIT", "PRAGMA journal_mode", ".dump", "EXPLAIN SELECT 1", ".import no.csv t", ".mode box", "DROP TABLE t"):
        run("typo.db", sql)
        run("typo.db", text=sql + ";\n")
        check(list(place.iterdir()) == [], f"{sql} made a file")
    check(run("typo.db", "SELECT 1+1", ".mode quote", "SELECT 'a'") == (b"2\n'a'\n", "", 0), "statements as arguments", run("typo.db", "SELECT 1+1"))
    for name, sql in {"a.db": "CREATE TABLE t(a)", "b.db": "PRAGMA journal_mode = WAL", "c.db": "BEGIN IMMEDIATE; COMMIT"}.items():
        out, errors, status = run(name, sql)
        check(status == 0 and errors == "" and (place / name).exists() and programs.sqlite(place / name, "PRAGMA integrity_check;") == ["ok"], f"{sql} makes no file", out, errors)
    out, errors, _ = run("d.db", text="BEGIN;\nSELECT count(*) FROM sqlite_schema;\nCREATE TABLE t(a);\nINSERT INTO t VALUES (1);\nCOMMIT;\nSELECT * FROM t;\n")
    check((out, errors) == (b"0\n1\n", ""), "a file that is made inside a transaction", out, errors)
    (place / "nothing.db").write_bytes(b"")
    check(run("nothing.db", "CREATE TABLE t(a)", "INSERT INTO t VALUES (1)", "SELECT * FROM t") == (b"1\n", "", 0), "an empty file", run("nothing.db", "SELECT * FROM t"))

    # What the session knew before there was a file still counts.
    check(run("e1.db", text="PRAGMA busy_timeout = 77;\nCREATE TABLE t(a);\nPRAGMA busy_timeout;\n") == (b"77\n77\n", "", 0), "a new file forgets the settings of the session")
    check(run("e2.db", "CREATE TABLE t(a); SELECT random()")[0] != run("e3.db", "CREATE TABLE t(a); SELECT random()")[0], "two new files give the same random number")
    # Somebody else makes the file while the shell waits for the next line.
    shell = subprocess.Popen([programs.bqlite, "late.db"], cwd=place, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    shell.stdin.write(b".tables\nSELECT 1;\n")
    shell.stdin.flush()
    first = shell.stdout.readline()
    programs.sqlite(place / "late.db", "CREATE TABLE t(a); INSERT INTO t VALUES (5);")
    rest = shell.communicate(b".tables\nSELECT * FROM t;\n", timeout=60)[0]
    check((first, rest) == (b"1\n", b"t\n5\n"), "a file that somebody else made is not seen", first, rest)

    # Without the permission to write, a statement that wants to is refused, and leaves no transaction behind.
    (place / "read.db").write_bytes((place / "a.db").read_bytes())
    (place / "read.db").chmod(0o444)
    (place / "x.csv").write_text("1\n")
    out, errors, _ = run("read.db", text="INSERT INTO t VALUES (1);\nSELECT count(*) FROM t;\n.sessions\n.import x.csv t\n.sessions\n")
    check(errors.startswith("error near line 1: you may only read this file") and errors.count("\n") == 2 and out.startswith(b"0\n* 1: no transaction") and out.count(b"no transaction") == 2, "a file that may only be read", out, errors)

    # An error ends the arguments, but not a program that sends lines.
    check(run("a.db", "SELECT 1; SELECT x; SELECT 2", "SELECT 3") == (b"1\n", "error: there is no column x\n", 1), "an error in an argument", run("a.db", "SELECT 1; SELECT x", "SELECT 3"))
    out, errors, status = run("a.db", text="SELECT 1;\nSELECT x;\n\nSELECT 2 +;\nSELECT 3")
    check(out == b"1\n3\n" and status == 1 and [line[:20] for line in errors.splitlines()] == ["error near line 2: t", "error near line 4: l"], "errors of lines", out, errors)
    lines = "CREATE TABLE u(a);\nINSERT INTO u VALUES (NULL), ('');\nSELECT * FROM u;\nSELECT 1 +;\n.tabels\n"
    (place / "e.db").write_bytes((place / "a.db").read_bytes())
    check(run("a.db", text=lines) == run("shell", "e.db", text=lines), "FILE and shell FILE differ for a program", run("a.db", text=lines))
    check(run("shell", "typo.db")[2] == 1 and not (place / "typo.db").exists(), "shell makes a file")

    (place / "text.txt").write_text("This is a letter, and no database at all. " * 200)
    (place / "short.txt").write_text("Hi")
    for name, reason in {"text.txt": "is not a SQLite database", "short.txt": "is not a SQLite database", "no/such/a.db": "no folder no/such", ".": "directory"}.items():
        before = (place / name).read_bytes() if name.endswith("txt") else None
        for arguments, text in ((("CREATE TABLE t(a)",), ""), ((), "CREATE TABLE t(a);\n")):
            out, errors, status = run(name, *arguments, text=text)
            check(status == 1 and out == b"" and reason in errors and run(name)[2] == 1, f"{name} is not refused well", out, errors)
        check(before is None or (place / name).read_bytes() == before, f"{name} was changed")


def check_commands(folder):
    place = folder / "commands"
    place.mkdir()
    db = place / "c.db"
    judge_file(db, "CREATE TABLE people(id INTEGER PRIMARY KEY, name); CREATE TABLE pets(id); CREATE TABLE other(x); CREATE INDEX by_name ON people(name); CREATE INDEX by_x ON other(x); CREATE VIEW young AS SELECT 1; INSERT INTO people VALUES (1, 'Ann'), (2, NULL);")
    run = lambda text: ours(db, text, folder=place)
    good = {
        ".tables": "people\npets\nother\nyoung\n", ".tables pe%": "people\npets\n", ".tables PETS": "pets\n", ".tables nothing": "", ".indexes": "by_name\nby_x\n", ".indexes people": "by_name\n", ".indices": None,
        ".schema people": "CREATE TABLE people(id INTEGER PRIMARY KEY, name);\nCREATE INDEX by_name ON people(name);\n", ".schema pet_": "CREATE TABLE pets(id);\n", ".schema young": "CREATE VIEW young AS SELECT 1;\n",
        ".print a 'b  c' \"d\\te\"": "a b  c d\te\n", ".print": "\n", ".mode": ".mode list\n", ".mode insert x y": None, ".mode nothing": None, ".headers": None, ".headers maybe": None, ".width x": None, ".session 0": None, ".tables a b": None,
    }  # fmt: skip
    for command, wanted in good.items():
        out, errors, status = run(command + "\n")
        check((out.decode(), errors, status) == (wanted, "", 0) if wanted is not None else (out == b"" and status == 1 and errors.count("\n") == 1), f"{command} is wrong", out, errors)
    # A command that nobody knows.
    for name, near in {".tabels": ".tables", ".mod": ".mode", ".imprt": ".import", ".sch": ".schema", ".quite": ".quit", ".heders": ".headers", ".xyzzy": None}.items():
        errors = run(name + "\n")[1]
        check(f"there is no command {name}." in errors and ".help" in errors and (f"Did you mean {near}?" in errors if near else "Did you mean" not in errors), f"the nearest command to {name}", errors)
    # Every command has its line in .help, and .help NAME begins with the same words.
    commands = re.findall(r'Command \{ name: "(\.\w+)"', (programs.ROOT / "src/shell/commands.blood").read_text())
    listed = re.findall(r"^  (\.\w+)(.*)$", run(".help\n")[0].decode(), re.M)
    check([name for name, _ in listed] == sorted(commands) and len(commands) > 20, ".help forgets a command", listed)
    for name, rest in listed:
        for form in (name, name[1:]):
            out, errors, _ = run(f".help {form}\n.print end\n")
            words = lambda text: text.split()
            check(errors == "" and words(out.decode())[: len(words(rest)) + 1] == [name, *words(rest)] and out.endswith(b"\nend\n"), f".help {form}", out, errors)
    check("keep all rows in memory" in run(".help .mode\n")[0].decode(), ".help .mode does not say which modes need memory")

    # Answers that go into a file.
    text = ".once one.txt\nSELECT 1; SELECT 2;\nSELECT 3;\n.output two.txt\nSELECT 4;\n.print five\n.output\nSELECT 6;\n.once one.txt\n.tables pets\nSELECT 7;\n"
    results = []
    for program in (ours, theirs):
        out = program(db, text.replace("\n.tables pets", "\n.print pets"), folder=place)[0]
        results.append((out, (place / "one.txt").read_bytes(), (place / "two.txt").read_bytes()))
    check(results[0] == results[1] == (b"3\n6\n7\n", b"pets\n", b"4\nfive\n"), ".once and .output", *results)
    check("cannot write into no/file: " in run(".output no/file\n")[1], ".output into a missing folder")
    # .timer, .changes, .echo, and .bail.
    timed = run(".timer on\nSELECT 1; SELECT 2;\nSELECT\n3;\n.timer off\nSELECT 4;\n")[0].decode()
    check(re.fullmatch(r"1\n2\nRun Time: real \d+\.\d{6}\n3\nRun Time: real \d+\.\d{6}\n4\n", timed), ".timer", timed)
    for text in (
        ".changes on\nINSERT INTO pets VALUES (1), (2);\nSELECT 5;\nUPDATE pets SET id = 3; DELETE FROM pets WHERE id = 7;\nDELETE FROM pets;\nCREATE TABLE more(a);\nDROP TABLE more;\n.changes off\nINSERT INTO pets VALUES (1);\nDELETE FROM pets;\n",
        ".changes on\nINSERT INTO people VALUES (1, 'twice');\nSELECT x;\nSELECT 1; SELECT y;\n",
        ".echo on\nSELECT 1;\n-- words\nSELECT\n 2;\n.print x\n\n.echo off\nSELECT 3;\n", ".bail on\nSELECT 1;\nSELECT x;\nSELECT 2;\n", ".bail on\n.nothing\nSELECT 2;\n", "SELECT 1; SELECT x; SELECT 2;\nSELECT 3;\n",
    ):  # fmt: skip
        same(db, text, "a command")
    # The settings of the output belong to the shell. A transaction belongs to its session.
    out, errors, _ = run(".mode quote\n.nullvalue x\nBEGIN;\nINSERT INTO pets VALUES (8);\n.session 2\nSELECT count(*), 'a' FROM pets;\n.mode csv\n.session 1\nSELECT count(*), 'a b' FROM pets;\nROLLBACK;\n.sessions\n")
    check(out.startswith(b"0,'a'\n1,\"a b\"\r\n* 1: ") and b"\n  2: " in out and errors == "", "the settings of two sessions", out, errors)


# --- A person ---


class Terminal:
    """bqlite with a real terminal. `read` waits for the next prompt."""

    def __init__(self, arguments, folder):
        self.process, self.file = pty.fork()
        if self.process == 0:
            os.chdir(folder)
            os.execv(programs.bqlite, [programs.bqlite, *arguments])
        self.limit = threading.Timer(60, os.kill, (self.process, 9))
        self.limit.start()

    def read(self):
        """Everything up to the next prompt, or up to the end of the program."""
        out = b""
        while not out.endswith((b"bqlite> ", b"   ...> ")):
            try:
                more = os.read(self.file, 65536)
            except OSError:
                break
            if not more:
                break
            out += more
        return out.decode().replace("\r\n", "\n")

    def talk(self, lines):
        """Types the lines, each after a prompt, and returns all that a person would see. The last line must end the program."""
        seen = self.read()
        for line in lines:
            os.write(self.file, line.encode())
            seen += self.read()
        self.limit.cancel()
        status = os.waitstatus_to_exitcode(os.waitpid(self.process, 0)[1])
        os.close(self.file)
        return seen, status


SESSION = """bqlite VERSION. my.db does not exist yet. The first statement that writes makes it.
For help, type .help
bqlite> CREATE TABLE people(id INTEGER PRIMARY KEY,
   ...>   name TEXT);
bqlite> INSERT INTO people(name) VALUES ('Ann'), (NULL), (''), ('中文');
bqlite> SELECT * FROM people;
╭────┬──────╮
│ id │ name │
╞════╪══════╡
│  1 │ Ann  │
│  2 │ NULL │
│  3 │      │
│  4 │ 中文 │
╰────┴──────╯
bqlite> SELECT * FORM people;
error: line 1, column 10: expected the end of the statement, but found FORM
  SELECT * FORM people;
           ^--- error here
bqlite> SELECT name,
   ...>     'it''s a long one' AS words,, id
   ...>   FROM people;
error: line 2, column 33: expected a value, but found ,
      'it''s a long one' AS words,, id
                    error here ---^
bqlite> SELECT nam FROM people;
error: there is no column nam
bqlite> .tabels
error: there is no command .tabels. Did you mean .tables? To see all commands, run: .help
bqlite> .mode list
bqlite> SELECT * FROM people WHERE id < 4;
1|Ann
2|
3|
bqlite> .exit
"""


def typed_lines(session):
    """What the person types in a session: everything behind a prompt."""
    return [line[8:] + "\n" for line in session.splitlines() if line.startswith(("bqlite> ", "   ...> "))]


def check_terminal(folder):
    place = folder / "terminal"
    place.mkdir()
    version = finished([programs.bqlite, "--version"], "", None)[0].decode().split()[1]
    wanted = SESSION.replace("VERSION", version)
    seen, status = Terminal(["my.db"], place).talk(typed_lines(wanted))
    check(seen == wanted and status == 0, "a person sees something else", seen, "wanted:", wanted)
    seen, status = Terminal(["my.db"], place).talk(["BEGIN;\n", "DELETE FROM people;\n", "\x04"])
    check(seen.startswith(f"bqlite {version}. The file is my.db.\nFor help, type .help\nbqlite> ") and "the open transaction was rolled back" in seen and status == 0, "the end of the input", seen)
    check(re.search(r"bqlite> (\^D\x08\x08)?\n", seen), "the next prompt of the terminal stands behind the last one of bqlite", seen)
    long = "SELECT " + ", ".join(str(i) for i in range(100, 160)) + ",, 1;"
    mark = Terminal(["my.db"], place).talk([long + "\n", ".exit\n"])[0].split("\n")
    line = next(i for i, text in enumerate(mark) if text.startswith("error: line 1"))
    column = mark[line + 2].index("^")
    check(mark[line + 1][column - 3 : column + 2] == "59,, " or mark[line + 1][column - 1 : column + 1] == ",,", "the mark in a long line is wrong", *mark[line : line + 3])
    check(max(map(len, mark[line + 1 : line + 3])) < 80, "the shown part of a long line is too wide", *mark[line : line + 3])
    # A tab counts as one space there, and a Chinese character is two columns wide.
    seen = Terminal(["my.db"], place).talk(["SELECT\x16\t'中文',, 1;\n", ".exit\n"])[0]
    check("column 13: " in seen and "\n  SELECT '中文',, 1;\n                ^--- error here\n" in seen, "the mark behind a tab and Chinese letters", seen)
    # Neither a statement as an argument nor `shell` with a pipe is a person.
    seen, _ = Terminal(["my.db", "SELECT id, name FROM people", "SELECT 1 +"], place).talk([])
    check(seen.startswith("1|Ann\n2|\n3|\n4|中文\nerror: line 1") and "^" not in seen, "arguments in a terminal", seen)
    (place / "text.txt").write_text("no database " * 100)
    seen, status = Terminal(["text.txt"], place).talk([])
    check("is not a SQLite database" in seen and status == 1, "a file that is no database, in a terminal", seen)


# --- README.md ---


def check_readme(folder):
    """The sessions print what README.md shows, byte for byte. The SQL works, and gives the rows of the comment behind it."""
    text = (programs.ROOT / "README.md").read_text()
    sessions = re.findall(r"```text\n(\$ .*?)```", text, re.S)
    blocks = re.findall(r"```sql\n(.*?)```", text, re.S)
    check(len(sessions) >= 1 and len(blocks) >= 5, "README.md has no examples", len(sessions), len(blocks))
    place = folder / "readme"
    place.mkdir()
    (place / "bqlite").symlink_to(programs.bqlite)
    for session in sessions:
        for part in re.split(r"^\$ ", session, flags=re.M)[1:]:
            command, wanted = part.split("\n", 1)
            wanted = wanted.rstrip("\n")
            lines = typed_lines(wanted)
            if lines:
                seen, _ = Terminal(command.split()[1:], place).talk(lines)
            else:
                done = subprocess.run(["/bin/sh", "-c", command], cwd=place, capture_output=True, text=True)
                seen = done.stdout + done.stderr
            check(seen.rstrip("\n") == wanted, f"README.md shows something else for: {command}", seen, "wanted:", wanted)
    rows = refused = 0
    for number, block in enumerate(blocks):
        db = place / f"block{number}.db"
        for statement in re.findall(r"((?:[^;'-]|-(?!-)|'[^']*'|--[^\n]*\n)*;|\.\w+[^\n]*)[ ]*(?:-- ([^\n]*))?\n", block) if ".session" not in block else [(block, "")]:
            sql, comment = statement
            out, errors, _ = ours(place / "block0.db" if ".session" in sql else db, sql + "\n")
            if ".session" in sql:
                # The example of two sessions: the last COMMIT fails.
                check(errors.count("error") == 1 and "COMMIT;  -- fails: " in sql and "Please try again" in errors, "the example with two sessions", out, errors)
            elif comment.startswith("error"):
                refused += 1
                check(errors != "", f"README.md says that this fails: {sql}")
            else:
                check(errors == "", f"an example of README.md fails: {sql}", errors)
                if comment and sql.lstrip().startswith(("SELECT", "WITH")):
                    rows += 1
                    check(out and comment.startswith(", ".join(out.decode().splitlines())), f"README.md shows other rows for: {sql}", out, comment)
    check(rows >= 5 and refused >= 3, "README.md has fewer examples with an answer than before", rows, refused)
    return len(blocks), rows, refused


# --- Time and memory ---

STREAMS = ["list", "csv", "tabs", "json", "line", "quote", "insert"]


def measured(command, text=""):
    """The seconds and the most memory of a program, in MB. Its output is thrown away."""
    start = time.monotonic()
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
    process.stdin.write(text.encode())
    process.stdin.close()
    _, status, usage = os.wait4(process.pid, 0)
    process.returncode = os.waitstatus_to_exitcode(status)
    check(process.returncode == 0, f"{command} failed")
    return usage.ru_utime + usage.ru_stime, usage.ru_maxrss / 1e6, time.monotonic() - start


def check_costs(folder):
    """Printing a long table needs no memory in the modes that promise it. The limits of the time are far, because the other scripts run
    at the same time. The time is that of the processor."""
    db = folder / "long.db"
    judge_file(db, "CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT, x REAL, n INT); WITH RECURSIVE c(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM c WHERE i < 200000) INSERT INTO t SELECT i, 'name ' || i, i * 0.37, i % 97 FROM c;")
    show = lambda mode, limit: f".mode {mode}\nSELECT * FROM t LIMIT {limit};\n"
    for mode in STREAMS:
        few, many = (measured([programs.bqlite, str(db)], show(mode, limit))[1] for limit in (1000, 200000))
        check(many < few + 12, f"the mode {mode} keeps the rows in memory", f"{few:.0f} MB for 1,000 rows, {many:.0f} MB for 200,000")
    best = lambda command, text="": min(measured(command, text)[0] for _ in range(3))
    ratios = {mode: best([programs.bqlite, str(db)], show(mode, 200000)) / best([*JUDGE, str(db)], show(mode, 200000)) for mode in ("list", "csv")}
    (folder / "long.sql").write_bytes(theirs(db, ".dump\n")[0])

    def load(program):
        copy = folder / "loaded.db"
        copy.unlink(missing_ok=True)
        return measured([*program, str(copy), f".read {folder / 'long.sql'}"])[0]

    ratios["loading a dump"] = min(load([programs.bqlite]) for _ in range(3)) / min(load(JUDGE) for _ in range(3))
    check(max(ratios.values()) < 3, "much slower than sqlite3", ratios)
    return ", ".join(f"{name} {ratio:.1f}" for name, ratio in ratios.items())


def main():
    start = time.monotonic()
    with tempfile.TemporaryDirectory() as name:
        folder = pathlib.Path(name)
        programs.build(folder, syncs=False)
        shown, forms, overlapped, damaged, files, costs, examples = run_together([
            (check_rows, folder), (check_dump, folder), (check_dump_while_writing, folder), (check_dump_of_damage, folder), (check_import, folder), (check_costs, folder), (check_readme, folder),
            (check_types, folder), (check_fulltext, folder), (check_read, folder), (check_start, folder), (check_commands, folder), (check_terminal, folder),
        ])[:7]  # fmt: skip
        print(f"shell: {shown} answers in {len(MODES)} modes with fixed values, {forms} forms of .dump, {files} fixed imports, {damaged} dumps of a damaged file, {overlapped} dumps while another program wrote")
        run_together([(compare_random_rows, folder, seed) for seed in range(COUNT)])
        run_together([(dump_both_ways, folder, f"dump{seed}", random_tables(random.Random(f"dump {seed}"))) for seed in range(COUNT)])
        print(f"  {COUNT} random sessions and dumps, {COUNT * 2} random imports, README.md: {examples[0]} blocks of SQL, {examples[1]} with rows, {examples[2]} errors")
        print(f"  times of the processor next to sqlite3: {costs}, {time.monotonic() - start:.1f} s")


if __name__ == "__main__":
    main()
