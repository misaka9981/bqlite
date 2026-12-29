"""A session keeps the list of tables, how to insert into them, and plans, from one statement to the next. Here, something changes
between its statements, and SQLite in memory runs the same: the statements must use the new state at once.
Exits with 1 at the first difference.

Run from the repository root: python3 -I tests/compare_known.py
"""

import pathlib
import random
import re
import sqlite3
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from programs import bqlite_session, check, run_bqlite, run_together, sqlite, use_wal

START = [
    "CREATE TABLE t(a, b DEFAULT 'old', c)", "CREATE INDEX i1 ON t(a)", "CREATE UNIQUE INDEX i2 ON t(c, b)", "CREATE TABLE u(x UNIQUE, y)", "CREATE VIEW look AS SELECT a, b || '' AS b, c FROM t WHERE c <> 'c2'",
    "INSERT INTO t VALUES (1, 'b1', 'c1'), (2, 'b2', 'c2'), (3, 'b3', 'c3')", "INSERT INTO u VALUES (1, 1)",
]
# Statements that the session runs before the change and after it. The first ones run without a plan, and the last one needs one.
# `N` is another number each time.
INSERTS = ["INSERT INTO t VALUES (N, 'N', 'N')", "INSERT INTO t(c, a) VALUES ('d', N), ('N', 5)", "INSERT INTO t(b, a) VALUES (N, 'N')", "INSERT INTO t(b) VALUES ('same')",
           # A row with a parent, right after one without a parent that was refused: see "a table that refers to another one".
           "INSERT INTO t VALUES (N, 'wrong', N)", "INSERT INTO t VALUES (N, 1, N)",
           "INSERT INTO t VALUES (N, 'N', 'same', N)", "INSERT INTO u VALUES (N, N)", "INSERT INTO u VALUES (1, N)", "INSERT INTO t(c, b, a) SELECT 'N', x, y FROM u WHERE y > 1"]
# Statements of the same shape share a plan. Each one runs with several literals, before the change and after it: `X` is another one each time.
SHAPES = ["SELECT rowid, a, b, c FROM t WHERE a = X", "SELECT a, b FROM t WHERE rowid = X", "SELECT rowid FROM t WHERE a = X AND b = X", "SELECT * FROM u WHERE x = X", "SELECT count(*), min(a) FROM t WHERE b = X",
          "UPDATE t SET a = X WHERE rowid = X", "UPDATE t SET b = X, a = b WHERE a = X", "UPDATE OR FAIL u SET x = X WHERE y = X", "UPDATE t SET c = c || X WHERE b = X AND a = X", "DELETE FROM t WHERE a = X", "DELETE FROM t WHERE rowid = X",
          "SELECT a, b FROM look WHERE a = X", "SELECT count(*), min(b) FROM look WHERE c = X"]
# Most are a value that is there. The type of a literal can change what a comparison means, and whether it finds something.
LITERALS = ["1", "2", "5", "3", "'b1'", "'b2'", "'5'", "'1'", "5.0", "2.5", "-5", "NULL", "'c1'", "71"]
LOOKS = ["SELECT * FROM t ORDER BY rowid", "SELECT rowid, a FROM t WHERE a = 5", "SELECT * FROM u ORDER BY rowid", "SELECT * FROM look ORDER BY a, b, c", "SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE tbl_name NOT LIKE 'sqlite_stat%' ORDER BY name"]

CHANGES = {
    "nothing": [],
    "a new index": ["CREATE INDEX i3 ON t(b DESC, a)"],
    "a new rule": ["CREATE UNIQUE INDEX i3 ON t(b) WHERE b LIKE 'b%'"],
    "an index less": ["DROP INDEX i1"],
    "a rule less": ["DROP INDEX i2"],
    "another index with the same name": ["DROP INDEX i1", "CREATE INDEX i1 ON t(c)"],
    "other columns": ["DROP TABLE t", "CREATE TABLE t(c, a INTEGER PRIMARY KEY, z CHECK (z IS NULL OR z <> 'same'), b UNIQUE DEFAULT 'new')"],
    "the same columns in another order": ["DROP TABLE t", "CREATE TABLE t(c, b, a)"],
    "the same table on other pages": ["DROP TABLE t", "CREATE TABLE v(x)", "CREATE TABLE t(a, b DEFAULT 'old', c)", "INSERT INTO v VALUES (1)"],
    "no table": ["DROP TABLE t"],
    "a table that refers to another one": ["DROP TABLE t", "CREATE TABLE t(a, b REFERENCES u(x), c)"],
    "statistics": ["ANALYZE"],
    "wrong statistics": ["ANALYZE", "UPDATE sqlite_stat1 SET stat = '1000000 1000000 1000000' WHERE idx = 'i1'"],
    "no statistics": ["ANALYZE", "DELETE FROM sqlite_stat1"],
    "an index for one value": ["CREATE INDEX i3 ON t(b) WHERE a = 5", "DROP INDEX i1"],
    "an index for all but NULL": ["CREATE INDEX i3 ON t(b) WHERE a IS NOT NULL", "CREATE INDEX i4 ON t(a) WHERE a = 1", "DROP INDEX i1"],
    "another view with the same name": ["DROP VIEW look", "CREATE VIEW look AS SELECT x AS a, y AS b, x AS c FROM u"],
    "a view of two tables": ["DROP VIEW look", "CREATE VIEW look(a, b, c) AS SELECT t.a, u.y, t.c FROM u LEFT JOIN t ON t.a >= u.x"],
    "a view with a query inside": ["DROP VIEW look", "CREATE VIEW look AS SELECT a, (SELECT max(y) FROM u WHERE x >= t.a) AS b, c FROM t"],
    "a view that counts": ["DROP VIEW look", "CREATE VIEW look AS WITH RECURSIVE n(a) AS (SELECT 1 UNION ALL SELECT a + 1 FROM n WHERE a < 5) SELECT a, a AS b, a || '' AS c FROM n"],
    "a table instead of the view": ["DROP VIEW look", "CREATE TABLE look(a, b, c)", "INSERT INTO look VALUES (5, 5, 5)"],
    "a view instead of the table": ["DROP TABLE u", "CREATE VIEW u(x, y) AS SELECT a, b FROM t"],
    "no view": ["DROP VIEW look"],
    "a view that is not used": ["CREATE VIEW w AS SELECT * FROM look"],
    "fewer rows": ["DELETE FROM t WHERE rowid > 2"],
    # They split and merge the pages where the session put its last rows.
    "many rows": ["CREATE TABLE digits(d)", "INSERT INTO digits VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)",
                  "INSERT INTO t SELECT x.d, y.d || 'filler to make this row longer', x.d * 100 + y.d * 10 + z.d FROM digits x, digits y, digits z"],
    "many rows that went away": ["INSERT INTO t SELECT t.a, t.b || u.c, t.c || u.rowid || s.rowid FROM t, t u, t s", "DELETE FROM t WHERE rowid > 3"],
    "one more column": ["ALTER TABLE t ADD COLUMN d DEFAULT 7"],
    "one more column with a rule": ["ALTER TABLE u ADD COLUMN d DEFAULT 7 CHECK (y <> 5)"],
    "one column less": ["DROP VIEW look", "DROP INDEX i2", "ALTER TABLE t DROP COLUMN b"],
    "the last column less": ["ALTER TABLE u DROP COLUMN y"],
    "another column with this name": ["DROP VIEW look", "ALTER TABLE t RENAME COLUMN b TO d", "ALTER TABLE t RENAME COLUMN c TO b", "ALTER TABLE t RENAME COLUMN d TO c"],
    "a column that cannot be NULL": ["DELETE FROM t WHERE c IS NULL", "ALTER TABLE t ALTER COLUMN c SET NOT NULL"],
    "a column that can be NULL again": ["DELETE FROM t WHERE b IS NULL", "ALTER TABLE t ALTER b SET NOT NULL", "ALTER TABLE t ALTER b DROP NOT NULL"],
    "a new CHECK": ["DELETE FROM t WHERE b = 'same'", "ALTER TABLE t ADD CONSTRAINT new CHECK (b IS NOT 'same')"],
    "a CHECK less": ["DELETE FROM t WHERE b = 'same'", "ALTER TABLE t ADD CONSTRAINT new CHECK (b IS NOT 'same')", "ALTER TABLE t DROP CONSTRAINT new"],
    "a new name for a column": ["ALTER TABLE t RENAME COLUMN b TO d"],
    "another table with this name": ["DROP VIEW look", "ALTER TABLE t RENAME TO w", "ALTER TABLE u RENAME TO t"],
}
# They fail, some of them after they changed many pages.
FAILURES = ["CREATE UNIQUE INDEX i4 ON t(b)", "INSERT INTO t(a, c, b) SELECT 9, x, y FROM u UNION ALL SELECT 9, 1, 1 UNION ALL SELECT 9, 1, 1", "CREATE TABLE u(z)", "DROP TABLE missing", "INSERT INTO t(b) VALUES ('b1')"]


def another_session(session, db, change):
    session.run(".session 2")
    answer = session.run("BEGIN; " + "".join(f"{sql}; " for sql in change) + "COMMIT;")
    session.run(".session 1")
    return answer


def itself(session, db, change):
    return session.run("".join(f"{sql}; " for sql in change))


def itself_and_back(session, db, change):
    """Also uses the change before it goes away."""
    answer = session.run("BEGIN; " + "".join(f"{sql}; " for sql in change))
    for sql in ("INSERT INTO t VALUES (70, 71, 72);", "INSERT INTO u VALUES (70, 71);", "ROLLBACK;"):
        session.run(sql)
    return answer


def programs_change(run):
    def change_file(session, db, change):
        run(db, "BEGIN; " + "".join(f"{sql}; " for sql in change) + "COMMIT;")
        return ""
    return change_file


WHO = {"another session": another_session, "itself": itself, "itself, with ROLLBACK": itself_and_back, "sqlite3": programs_change(sqlite), "another bqlite": programs_change(run_bqlite)}


def outcome(answer):
    """The rows, and each error as SQLite says it. If the SQL does not fit to the tables, only that counts."""
    errors = re.findall(r"^error near line \d+: (.*)$", answer, re.M)
    return [line for line in answer.splitlines() if not line.startswith("error near line ")], [failure(e) for e in errors]


def failure(text):
    # bqlite can say more behind the words of SQLite.
    found = re.search(r"FOREIGN KEY constraint failed|\w+ constraint failed: .*?(?=\. |$)", text)
    return found[0] if found else "error"


def in_memory(memory, sql):
    try:
        return ["|".join("" if value is None else str(value) for value in row) for row in memory.execute(sql)], []
    except sqlite3.Error as e:
        return [], [failure(str(e))]


def compare_case(folder, who, name, change, mode):
    where = f"{name}, by {who}, {mode}"
    db = folder / (re.sub(r"\W+", "-", where) + ".db")
    programs.create(db)
    memory = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
    memory.execute("PRAGMA foreign_keys = ON")
    if mode == "with a log":
        use_wal(db, always=True)
    session, number, r = bqlite_session(db), 10, random.Random(where)

    def same(sql):
        ours, theirs = outcome(session.run(f"{sql};")), in_memory(memory, sql)
        check(ours == theirs, f"another result with this change: {where}", sql, f"bqlite:  {ours}", f"sqlite3: {theirs}")

    def use_tables(*also):
        nonlocal number
        for sql in (*INSERTS, *also, INSERTS[0], *LOOKS):
            number += 1
            same(re.sub(r"\bN\b", str(number), sql))
        for sql in SHAPES:
            for _ in range(3):
                same(re.sub(r"\bX\b", lambda _: r.choice(LITERALS), sql))
        same(LOOKS[0])

    for sql in START:
        same(sql)
    use_tables()
    if who == "itself" and mode == "a new log":
        session.run("PRAGMA journal_mode = WAL;")
    answer = WHO[who](session, db, change)
    check("error" not in answer, f"the change failed: {where}", answer)
    if who != "itself, with ROLLBACK":
        for sql in change:
            memory.execute(sql)
    use_tables(*FAILURES)
    # The same once more in a transaction. A statement that fails there takes back only itself.
    same("BEGIN")
    use_tables(*FAILURES)
    same("COMMIT")
    rest, code = session.leave()
    check(rest == "" and code == 1, f"the shell did not end well: {where}", rest, code)
    check(sqlite(db, "PRAGMA integrity_check;") == ["ok"], f"sqlite3 finds damage in the file: {where}", sqlite(db, "PRAGMA integrity_check;"))
    memory.close()


def compare_types(folder, who, mode):
    """SQLite has no enums, but it can add a label: a row in the table of the types."""
    db = folder / f"types-{who}-{mode}.db"
    programs.create(db)
    if mode == "with a log":
        use_wal(db, always=True)
    session = bqlite_session(db)
    session.run("CREATE TYPE size AS ENUM ('small', 'large'); CREATE TABLE t(s size, x); INSERT INTO t VALUES ('small', 1); CREATE TABLE plain(x); INSERT INTO plain VALUES (1);"
                " CREATE DOMAIN few AS INTEGER CHECK (VALUE < 5); CREATE TABLE d(n few, x); INSERT INTO d VALUES (1, 1), (2, 2);")
    # Statements of one shape: a wrong value is refused, although the one before it was right.
    values = ["UPDATE d SET n = 3 WHERE x = 1;", "UPDATE d SET n = 7 WHERE x = 2;", "UPDATE d SET n = 4 WHERE x = 2;", "SELECT n FROM d WHERE x = 1;", "SELECT n FROM d WHERE x = 2;"]
    answer = "".join(map(session.run, values))
    check("few" in answer and answer.count("error") == 1 and answer.endswith("3\n4\n"), f"another result with a domain, {mode}", answer)
    # The text is a label, so it is not only a value.
    answer = "".join(map(session.run, ["UPDATE t SET s = 'large' WHERE x = 1;", "SELECT x FROM t WHERE s = 'small';", "SELECT x FROM t WHERE s = 'large';", "UPDATE t SET s = 'small' WHERE x = 1;", "SELECT s FROM t WHERE x = 1;"]))
    check(answer == "1\nsmall\n", f"another result with labels, {mode}", answer)
    check("is not a label" in session.run("SELECT x FROM t WHERE s = 'huge';"), "a label that nobody made can be found")
    check("is not a label" in session.run("INSERT INTO t VALUES ('huge', 2);"), "a label that nobody made works")
    add = ["INSERT INTO bqlite_types VALUES ('size', 3, 'huge')" if who == "sqlite3" else "ALTER TYPE size ADD VALUE 'huge'"]
    answer = WHO[who](session, db, add)
    check("error" not in answer, f"the label could not be added by {who}", answer)
    answer = "".join(map(session.run, ["INSERT INTO t VALUES ('huge', 3);", "INSERT INTO plain VALUES (2);", "UPDATE t SET s = 'huge' WHERE x = 3;", "SELECT s, x FROM t;", "SELECT x FROM plain;"]))
    wanted = "small|1\n1\n2\n" if who == "itself, with ROLLBACK" else "small|1\nhuge|3\n1\n2\n"
    check(answer.endswith(wanted) and ("is not a label" in answer) == ("ROLLBACK" in who), f"another result after a new label by {who}, {mode}", answer, wanted)
    session.leave()


def main():
    with tempfile.TemporaryDirectory() as folder:
        folder = pathlib.Path(folder)
        programs.build(folder, syncs=False)
        jobs = [(compare_types, folder, who, mode) for who in WHO for mode in ("with a journal", "with a log")]
        for mode in ("with a journal", "with a log", "a new log"):
            for who in WHO if mode != "a new log" else ["itself"]:
                jobs += [(compare_case, folder, who, name, change, mode) for name, change in CHANGES.items()]
        run_together(jobs)
        print(f"{len(jobs)} changes between two statements: the session used the new state at once ({programs.checks} checks)")


main()
