"""Compares how bqlite and the real SQLite read SQL. Exits with 1 at the first difference.

`bqlite parse` prints each statement with every parenthesis written out. SQLite must then do the same for the original
text and for the printed one. It runs inside Python here, because hundreds of thousands of statements run one by one.

Run from the repository root: python3 -I tests/compare_parser.py [--full]
Every query of the public test files always runs. --full makes 25 times as many random texts.
"""

import collections
import concurrent.futures
import pathlib
import random
import re
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from programs import check

FULL = "--full" in sys.argv
PUBLIC_QUERIES = 154_705

# What bqlite refuses, although SQLite reads it. The message must name the part.
UNSUPPORTED = "bqlite does not support "
# Only these may be refused in the public files.
UNSUPPORTED_IN_PUBLIC = {"triggers", "temporary tables and views", "REINDEX"}

# --- The two readers ---


def parse(bqlite, texts):
    """What bqlite prints for each text."""
    with tempfile.NamedTemporaryFile(suffix=".sql") as file:
        file.write("\0".join(texts).encode())
        file.flush()
        done = subprocess.run([bqlite, "parse", file.name], capture_output=True, timeout=600)
    check(done.returncode == 0, "bqlite parse stopped", done.stderr.decode()[:500])
    answers = done.stdout.decode().split("\0")
    check(len(answers) == len(texts), f"{len(texts)} texts gave {len(answers)} answers")
    return answers


def printed(answer):
    """(the SQL that bqlite printed, the text it would store for a table, an index, or a view)"""
    sql, _, stored = answer.partition("\n-- stored as: ")
    return sql.removesuffix("\n").removesuffix(";"), stored.removesuffix("\n")


def run(db, sql):
    """The rows, with their types, or the error."""
    try:
        return repr(db.execute(sql).fetchall())
    except sqlite3.Error as error:
        return error


def is_syntax_error(result):
    return isinstance(result, sqlite3.Error) and any(words in str(result) for words in ("syntax error", "incomplete input", "unrecognized token"))


def same(one, other):
    """Two errors are the same, because their texts quote the SQL."""
    return isinstance(one, sqlite3.Error) and isinstance(other, sqlite3.Error) or one == other


def new_database(setup=()):
    db = sqlite3.connect(":memory:", isolation_level=None)
    for sql in setup:
        db.execute(sql)
    return db


# --- The public test files ---


def read_public(path):
    """The statements and queries that SQLite would run, as (kind, sql)."""
    for lines in programs.public_records(path):
        if lines[0].startswith(("statement ", "query ")):
            yield lines[0].split()[0], "\n".join(lines[1:]).split("\n----")[0]


def compare_public(bqlite, path):
    """Runs one file in two databases: the original texts in one, and what bqlite printed in the other."""
    counts = collections.Counter(files=1)
    records = list(read_public(path))
    original, copy = new_database(), new_database()
    for (kind, sql), answer in zip(records, parse(bqlite, [sql for _, sql in records])):
        where = f"{path}: {sql[:2000]}"
        counts[kind] += 1
        if answer.startswith("error: "):
            _, unsupported, what = answer.strip().partition(UNSUPPORTED)
            result = run(original, sql)
            check(unsupported and what in UNSUPPORTED_IN_PUBLIC or is_syntax_error(result), "bqlite refuses a public statement", where, answer)
            counts[f"refused: {what or 'syntax error'}"] += 1
            run(copy, sql)
            continue
        text, stored = printed(answer)
        one, other = run(original, sql), run(copy, text)
        check(same(one, other), "SQLite gives other results for the printed text", where, text[:2000], str(one)[:500], str(other)[:500])
        counts[f"{kind} compared"] += 1
        counts[f"{kind} compared, an error in both"] += isinstance(one, sqlite3.Error)
        counts["query compared, with rows"] += kind == "query" and one != "[]" and not isinstance(one, sqlite3.Error)
        if stored and not isinstance(one, sqlite3.Error):
            compare_stored(original, stored)
            counts["stored texts compared"] += 1
    for (table,) in original.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'").fetchall():
        rows = f'SELECT * FROM "{table}"'
        check(run(original, rows) == run(copy, rows), f"{path}: {table} has other rows at the end")
    return counts


def compare_stored(db, stored):
    """The list of tables must have this text."""
    texts = [text for (text,) in db.execute("SELECT sql FROM sqlite_master")]
    check(stored in texts, "SQLite stores another text", repr(stored), texts[-2:])


# --- Special cases by hand ---

SETUP = [
    "CREATE TABLE t(a INTEGER, b TEXT, c REAL, d)",
    "INSERT INTO t VALUES (1, 'one', 1.5, NULL), (2, 'Two', -2.0, X'00FF'), (NULL, '3', 3e10, 'x'), (-7, '', 0.0, 9)",
    "CREATE TABLE u(a INTEGER PRIMARY KEY, e UNIQUE, [f g])",
    "INSERT INTO u VALUES (1, 'x', 5), (2, 'y', 6), (3, NULL, 7)",
    "CREATE TABLE w(x)",
    "INSERT INTO w VALUES (1), ('3')",
]

# SQLite must accept all of these, and give the same result for the printed text.
GOOD = r"""
SELECT 'it''s', '', 'a "b"', "a", "b" FROM t
SELECT "no such column", "say ""hi"" x", "true", true, false, "a" FROM t
SELECT [a], `a`, "a", t.[a], [t].a, 't'.a, main FROM (SELECT *, 1 AS main FROM t) AS t
SELECT [f g] AS [x y], `f g` AS `x``y`, "f g" AS "x""y" FROM u ORDER BY "x""y"
SELECT X'00ff', x'', typeof(X'41'), hex(X'0aF9'), X'31'"name", X'''a'
SELECT 1, 007, 9223372036854775807, 9223372036854775808, 99999999999999999999999, typeof(9223372036854775808)
SELECT -9223372036854775808, typeof(-9223372036854775808), - 9223372036854775808, -(9223372036854775808), -(-9223372036854775808)
SELECT typeof(-((9223372036854775808))), -9_223_372_036_854_775_808, -9223372036854775808.0, -009223372036854775808, -9223372036854775809
SELECT 0xFF, 0X10, 0x7fffffffffffffff, 0x8000000000000000, 0xFFFFFFFFFFFFFFFF, 0x00000000000000000001, -0x10, 0x1_f
SELECT 1.5, .5, 5., 1e3, 1E+3, 1.5e-3, 1.e2, 1e400, -1e400, 1_000.5, 12_3e1_0, 0.1, 123456789012345678.9, 1e-320
SELECT 1 -- a comment
SELECT 1 -- a comment
, 2 /* and
-- one */ , 3 /**/ /* 'x' */
SELECT 1 /* without an end
SELECT 1 = 1, 1 == 1, 1 <> 2, 1 != 2, 'a' || 'b' || 1, 1 << 3, 256 >> 2, 6 & 3, 6 | 3, ~5, 7 % 4, -7 / 2, -7 % 4
SELECT + a, +b, - - a, -+-a, ~~a, ~-a, -~a, NOT a, NOT NOT a, NOT -a, - NOT a FROM t
SELECT 10 - 4 - 3, 100 / 10 / 5, 2 + 3 * 4, (2 + 3) * 4, 1 - 2 * 3 - 4, 1 << 2 + 1, 1 | 2 << 1, 2 * 3 || 4, -2 || 3, 1 || 2 * 3
SELECT 1 < 2 = 1, 3 > 2 > 1, 1 = 2 < 3, 5 & 3 = 1, NOT 1 = 2, NOT 1 + 1, 1 = NOT 0 = 1, 1 + NOT 0 = 1, 0 OR 1 AND 0, NOT 0 AND 0, NOT 0 OR 1
SELECT a IS NULL, a IS NOT NULL, a ISNULL, a NOTNULL, a NOT NULL, a IS 1, a IS NOT 1, NULL IS NULL, a IS NOT DISTINCT FROM 1, a IS DISTINCT FROM NULL FROM t
SELECT 1 = NULL IS NULL, 1 IS 2 IS 0, a = 1 IS NULL, a < 1 NOTNULL, NOT a IS NULL, a IS TRUE, a IS NOT FALSE, a IS NOT NULL IS 1, - a ISNULL FROM t
SELECT a IN (1, 2), a NOT IN (1, 2), a IN (), a NOT IN (), NULL IN (), a IN (NULL), a IN (1) = 1, a IN ('1'), b IN (3) FROM t
SELECT t.a IN w, t.a NOT IN w, 1 + 1 IN w, NOT t.a IN w, t.a IN "w", (t.a) IN (w.x) FROM t, w
SELECT a IN (SELECT a FROM u), a IN (SELECT a FROM u WHERE a > 1), a IN ((SELECT a FROM u)), a IN ((SELECT a FROM u), 7), a IN (VALUES (1), (2)) FROM t
SELECT a BETWEEN 1 AND 2, a NOT BETWEEN 1 AND 2, a BETWEEN 1 AND 2 AND 1, a BETWEEN 1 AND 2 OR 1, 1 BETWEEN 0 AND 2 = 1 FROM t
SELECT 5 BETWEEN 1 = 1 AND 9, 2 BETWEEN 1 AND 3 BETWEEN 0 AND 1, 2 BETWEEN NOT 1 AND 3, 1 BETWEEN 0 AND 1 < 2, NOT 1 BETWEEN 2 AND 3
SELECT b LIKE 'T%', b NOT LIKE 't%', b LIKE 'T!%' ESCAPE '!', b NOT LIKE '%' ESCAPE 'x' OR 1, b GLOB 'T*', b NOT GLOB '[o]*', b LIKE 'o' || '%' = 1 FROM t
SELECT 'a%' LIKE 'a!%' ESCAPE '!' || '', 'a' LIKE 'a' ESCAPE '!' = 0, 'a' LIKE 'a' ESCAPE '!' < 1 || '!'
SELECT 'a' LIKE 'A' LIKE 1, 1 LIKE 1 < 2, 'a' = 'A' COLLATE nocase, 'a' COLLATE nocase = 'A', 'a' || 'b' COLLATE nocase = 'AB', - 1 COLLATE nocase
SELECT b COLLATE NOCASE, b COLLATE "nocase", b COLLATE 'nocase' FROM t ORDER BY b COLLATE nocase DESC
SELECT CAST(c AS INTEGER), CAST(a AS TEXT), CAST('12ab' AS INT), CAST(b AS VARCHAR(10)), CAST(b AS DOUBLE PRECISION), CAST(1.5 AS ), CAST(3 AS DECIMAL(10, -2)), CAST(1 AS "my type") FROM t
SELECT CASE WHEN a > 1 THEN 'big' WHEN a = 1 THEN 'one' ELSE 'other' END, CASE a WHEN 1 THEN 'x' END, CASE a + 1 WHEN 2 THEN 3 ELSE 4 END + 1, CASE WHEN a THEN b END FROM t
SELECT count(*), count(a), count(DISTINCT a), count(ALL a), count(), max(a, 1), abs(-1), min(DISTINCT a), "abs"(-2), total(c) FROM t
SELECT replace('abc', 'b', 'x'), like('a%', 'abc'), glob('a*', 'abc'), date(0), current_date IS NOT NULL, typeof(CURRENT_TIMESTAMP), if(1, 2, 3)
SELECT a x, a AS y, a "z z", a 'w', a AS 'v', a AS desc, a asc, a AS offset, a offset, a AS left FROM t ORDER BY x, 2 DESC
SELECT *, t.*, "t".*, t.a FROM t
SELECT t.*, u.e FROM t, u WHERE t.a = u.a
SELECT * FROM t AS x, u y WHERE x.a = y.a
SELECT * FROM t JOIN u ON t.a = u.a WHERE u.a > 0
SELECT * FROM t LEFT JOIN u ON t.a = u.a LEFT OUTER JOIN t AS w ON w.a = u.a ORDER BY 1
SELECT * FROM t RIGHT JOIN u ON t.a = u.a ORDER BY u.a
SELECT * FROM t FULL OUTER JOIN u USING (a) ORDER BY a
SELECT * FROM t INNER JOIN u USING (a) CROSS JOIN u AS v
SELECT * FROM t NATURAL JOIN u
SELECT * FROM t NATURAL LEFT OUTER JOIN u
SELECT * FROM t LEFT NATURAL JOIN u
SELECT * FROM t JOIN (u CROSS JOIN t AS w) ON t.a = u.a
SELECT * FROM (t), (SELECT 1), ((SELECT 2)), (SELECT a AS z FROM u) AS s, (VALUES (1, 2)) v
SELECT * FROM (t JOIN u ON 1) JOIN t AS q USING (b)
SELECT a FROM t NOT INDEXED
SELECT x.a FROM t AS x NOT INDEXED JOIN u NOT INDEXED ON 1
SELECT DISTINCT a % 2 FROM t
SELECT ALL a FROM t
SELECT b, count(*) AS n FROM t GROUP BY b, 1 + 1 HAVING count(*) > 0 ORDER BY n, 1
SELECT max(a) FROM t HAVING max(a) > 0
SELECT 1 WHERE 0
SELECT a FROM t ORDER BY a NULLS LAST
SELECT a FROM t ORDER BY a DESC NULLS FIRST, b ASC NULLS FIRST, c DESC NULLS LAST
SELECT a FROM t ORDER BY (1) DESC
SELECT a FROM t ORDER BY -a LIMIT 2
SELECT a FROM t ORDER BY rowid LIMIT 1, 2
SELECT a FROM t ORDER BY rowid LIMIT 1 + 1 OFFSET 2 - 1
SELECT a FROM t UNION SELECT a FROM u ORDER BY 1 DESC LIMIT 3
SELECT a FROM t UNION ALL SELECT a FROM u EXCEPT SELECT 1 INTERSECT SELECT 2 UNION ALL VALUES (5), (6)
VALUES (1, 'a'), (2, 'b')
SELECT (SELECT max(a) FROM u), EXISTS (SELECT 1 FROM u WHERE u.a = t.a), NOT EXISTS (SELECT 1 WHERE 0), (VALUES (3)) FROM t
SELECT ((SELECT 1) + 1) * 2, (((1)))
WITH x AS (SELECT 1) SELECT * FROM x
WITH x(k, "l l") AS (VALUES (1, 2), (3, 4)), y AS MATERIALIZED (SELECT k + 1 AS m FROM x), 'z' AS NOT MATERIALIZED (SELECT * FROM y) SELECT * FROM z, x AS q ORDER BY 1, 2 LIMIT 3
WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 9 ORDER BY 1 DESC LIMIT 5 OFFSET 1) SELECT i, (WITH n AS (SELECT 7 AS j) SELECT j FROM n) FROM n
SELECT * FROM (WITH x AS (SELECT a FROM t) SELECT * FROM x UNION SELECT 9 ORDER BY 1), (WITH y AS (SELECT 2) VALUES (3))
SELECT a IN (WITH x AS (SELECT 1) SELECT * FROM x), EXISTS (WITH x AS (SELECT 1) SELECT * FROM x WHERE 0) FROM t
EXPLAIN QUERY PLAN WITH x AS (SELECT 1) SELECT 1
WITH x AS (SELECT 3 AS materialized) INSERT INTO t(a) SELECT * FROM x RETURNING a
WITH x AS (SELECT 1) INSERT INTO t(a) WITH y AS (SELECT * FROM x) SELECT * FROM y
WITH x AS (SELECT 1) REPLACE INTO w SELECT * FROM x
WITH x AS (SELECT 1 AS i) UPDATE t SET d = (SELECT i FROM x) WHERE a IN x
WITH x(i) AS (SELECT 9) DELETE FROM t WHERE a IN (SELECT i FROM x)
EXPLAIN QUERY PLAN SELECT 1
INSERT INTO t VALUES (10, 'x', 1, 2)
INSERT INTO t(a, "b") SELECT a, e FROM u WHERE a > 1 ORDER BY a LIMIT 1
INSERT INTO t DEFAULT VALUES
INSERT INTO 't' (d, 'c') VALUES (1, 2), (3, -4)
INSERT OR REPLACE INTO u VALUES (1, 'x', 50)
INSERT OR IGNORE INTO u VALUES (1, 'z', 51)
INSERT OR ABORT INTO u VALUES (8, 'h', 1)
INSERT OR FAIL INTO u VALUES (9, 'i', 1)
INSERT OR ROLLBACK INTO u VALUES (10, 'j', 1)
REPLACE INTO u VALUES (2, 'yy', 60)
INSERT INTO u VALUES (1, 'k', 70), (12, 'l', 71) ON CONFLICT DO NOTHING RETURNING a, e AS name, [f g] "more", *, a + 1
INSERT OR FAIL INTO u VALUES (1, 'z', 72) ON CONFLICT (a) DO UPDATE SET [f g] = u.[f g] + excluded.[f g], e = 'up' WHERE excluded.a > 0 RETURNING rowid, *
INSERT INTO u SELECT 1, 'up', 73 ON CONFLICT (e COLLATE BINARY ASC) DO NOTHING ON CONFLICT ("a" DESC) WHERE 1 DO UPDATE SET e = 1, e = 2 ON CONFLICT DO UPDATE SET e = 3 RETURNING *
INSERT INTO u SELECT x.a, 'j', 74 FROM u AS x JOIN u AS y ON x.a = y.a ON CONFLICT DO NOTHING
INSERT INTO u SELECT x.a, 'j', 75 FROM u AS x JOIN u AS y USING (a) ON CONFLICT DO NOTHING
INSERT INTO u SELECT a, 'j', 76 FROM u WHERE true ON CONFLICT ((a)) DO UPDATE SET [f g] = 1 + (SELECT max(a) FROM t)
INSERT INTO t DEFAULT VALUES RETURNING *
UPDATE u SET [f g] = 5 WHERE a = 1 RETURNING a returned, (SELECT count(*) FROM u)
DELETE FROM u AS x WHERE x.a = 12 RETURNING a IN (1, 12), EXISTS (SELECT 1 FROM t WHERE t.a = u.a)
UPDATE t SET a = a + 1, b = 'u' WHERE a = 1 OR b LIKE '%o'
UPDATE t AS x SET c == x.a * 2
UPDATE OR IGNORE u SET a = 1 WHERE a = 2
UPDATE t SET d = (SELECT max(a) FROM u) WHERE NOT a IN (1, 2)
DELETE FROM t WHERE a IS NULL
DELETE FROM u AS x WHERE x.a = 3
DELETE FROM u NOT INDEXED
BEGIN
COMMIT
BEGIN DEFERRED TRANSACTION
END TRANSACTION
BEGIN TRANSACTION IMMEDIATE
COMMIT TRANSACTION name
BEGIN IMMEDIATE
ROLLBACK TRANSACTION
BEGIN EXCLUSIVE
ROLLBACK
PRAGMA journal_mode
PRAGMA Journal_Mode = 'wal'
PRAGMA journal_mode(delete)
PRAGMA wal_checkpoint
PRAGMA wal_checkpoint = "full"
PRAGMA wal_checkpoint([Truncate])
CREATE TABLE a1(a)
CREATE TABLE IF NOT EXISTS a2(a, b INTEGER, c VARCHAR(10), d DECIMAL ( 10 , 2 ), e UNSIGNED BIG INT, f "odd type", g double precision NOT NULL DEFAULT 1)
create  table   "a 3" ( a  ) -- the end
CREATE TABLE /* one */ a4 /* two */ (a /* three */) /* four */
CREATE TABLE a5(a INTEGER PRIMARY KEY AUTOINCREMENT, b UNIQUE ON CONFLICT IGNORE, c NOT NULL ON CONFLICT REPLACE DEFAULT 'x')
CREATE TABLE a6(a INTEGER PRIMARY KEY DESC ON CONFLICT REPLACE, b NULL, c CHECK (c > 0 AND c < 10) COLLATE nocase, d CONSTRAINT dd CHECK(d))
CREATE TABLE a7(a DEFAULT 5, b DEFAULT -5, c DEFAULT +1.5, d DEFAULT 'x''y', e DEFAULT NULL, f DEFAULT (1 + 2), g DEFAULT abc, h DEFAULT true, i DEFAULT "true", j DEFAULT X'41', k DEFAULT CURRENT_DATE, l DEFAULT -9223372036854775808)
INSERT INTO a7(a) VALUES (1)
SELECT a, b, c, d, e, f, g, h, i, j, length(k), l FROM a7
CREATE TABLE a8(a, b, PRIMARY KEY (a, b DESC), UNIQUE (b COLLATE nocase) ON CONFLICT ROLLBACK, CHECK (a <> b), CONSTRAINT cc CHECK (a) CONSTRAINT dd UNIQUE (a, b))
CREATE TABLE a9(a REFERENCES u, b REFERENCES u(a) ON DELETE CASCADE ON UPDATE SET NULL DEFERRABLE INITIALLY DEFERRED, c REFERENCES u MATCH FULL NOT DEFERRABLE, FOREIGN KEY (a, b) REFERENCES x(y, z) ON DELETE SET DEFAULT ON UPDATE NO ACTION, FOREIGN KEY (c) REFERENCES u ON DELETE RESTRICT ON INSERT CASCADE)
CREATE TABLE b1(a INT, b INT GENERATED ALWAYS AS (a * 2) STORED, c AS (a + 1), d INT AS (a) VIRTUAL)
INSERT INTO b1 VALUES (4)
SELECT * FROM b1
CREATE TABLE b2(a INTEGER PRIMARY KEY, b TEXT) WITHOUT ROWID
CREATE TABLE b3(a INTEGER PRIMARY KEY, b TEXT) STRICT , WITHOUT ROWID   
CREATE TABLE b7(a INTEGER PRIMARY KEY) , WITHOUT ROWID
CREATE TABLE b4(a INT) STRICT -- a comment that sqlite3 stores
CREATE TABLE b5(key, action, "select", [from], 'where', replace TEXT, "a""b")
CREATE TABLE b6(a INTEGER, PRIMARY KEY (a AUTOINCREMENT))
CREATE INDEX i1 ON t(a, b DESC, c COLLATE nocase ASC)
SELECT x.a FROM t AS x INDEXED BY i1 JOIN u NOT INDEXED ON 1 WHERE x.a = 1
UPDATE t INDEXED BY i1 SET b = b || '!' WHERE a = 1
DELETE FROM t INDEXED BY 'i1' WHERE a = 2
ANALYZE
ANALYZE t
ANALYZE "i1"
create unique  index IF NOT EXISTS i2 on u ( e ) where e is not null  
create  view  v1 as select a, b FROM t  -- the end
CREATE VIEW /* one */ IF NOT EXISTS "v 2" /* two */ ( "x y" , z ) AS WITH q AS (SELECT * FROM v1) SELECT * FROM q /* three */
CREATE VIEW IF NOT EXISTS v1 AS SELECT 'another'
CREATE VIEW v3 AS VALUES (1), (2)
SELECT * FROM "v 2", v3 WHERE z > '' ORDER BY 1, 2, 3
DROP VIEW v3
DROP VIEW IF EXISTS v3
DROP INDEX i1
DROP INDEX IF EXISTS i1
DROP TABLE a1
DROP TABLE IF EXISTS a1
CREATE TABLE changing(a, "b b" INT CONSTRAINT k CHECK (a > 1) NOT NULL, c)
ALTER TABLE changing ADD COLUMN d TEXT COLLATE nocase DEFAULT 'x''y' CHECK (d <> "e")
ALTER TABLE "changing" ADD [select] b c (5) NOT NULL DEFAULT -5
ALTER TABLE changing RENAME COLUMN d TO "e e"
ALTER TABLE changing RENAME [e e] TO column
ALTER TABLE changing ALTER COLUMN a SET NOT NULL ON CONFLICT IGNORE
ALTER TABLE changing ALTER a DROP NOT NULL
ALTER TABLE changing ALTER c SET NOT NULL
ALTER TABLE changing ADD CONSTRAINT "x y" CHECK (c <> 'it''s')
ALTER TABLE changing ADD CHECK (c > 0) ON CONFLICT ABORT
ALTER TABLE changing DROP CONSTRAINT k
ALTER TABLE changing DROP COLUMN 'b b'
ALTER TABLE changing RENAME TO [an other]
"""

# Both must refuse these for their syntax.
BAD = r"""
SELECT
SELECT 1 +
SELECT 1 2
SELECT * FROM
SELECT a FROM t WHERE
SELECT a b c FROM t
SELECT a, FROM t
SELECT (1
SELECT 1)
SELECT 'abc
SELECT "abc
SELECT [abc
SELECT 12ab
SELECT 0x
SELECT 0xG
SELECT 1__0
SELECT 1_
SELECT 1e
SELECT X'0'
SELECT X'0g'
SELECT 1 ! 2
SELECT 1 === 2
SELECT a BETWEEN 1 FROM t
SELECT 1 BETWEEN 0 OR 1 AND 2 AND 3
SELECT cast FROM t
SELECT CAST(1)
SELECT CASE END
SELECT CASE 1 ELSE 2 END
SELECT CASE WHEN 1 END
SELECT select FROM t
SELECT EXISTS (1)
SELECT EXISTS ((SELECT 1))
SELECT 1 NOT 2
SELECT 1 NOT IS 2
SELECT 1 IN 2
SELECT count(DISTINCT *) FROM t
SELECT DISTINCT ALL a FROM t
SELECT a.* b FROM t AS a
SELECT 1 COLLATE
SELECT 1 LIMIT
SELECT 1 OFFSET 1 LIMIT 1
SELECT 1 ORDER 1
SELECT 1 GROUP 1
SELECT * FROM t LEFT u
SELECT * FROM t left WHERE 1
SELECT * FROM t JOIN u USING ()
VALUES 1
VALUES ()
VALUES (1) ORDER BY 1
VALUES (1) LIMIT 1
SELEC 1
INSERT t VALUES (1)
INSERT INTO t
INSERT INTO t() VALUES (1)
INSERT OR INTO t VALUES (1)
INSERT INTO t(t.a) VALUES (1)
INSERT INTO t DEFAULT VALUES ON CONFLICT DO NOTHING
INSERT INTO t VALUES (1, 2, 3, 4) ON CONFLICT DO NOTHING ON CONFLICT DO NOTHING
INSERT INTO t VALUES (1, 2, 3, 4) ON CONFLICT () DO NOTHING
INSERT INTO t VALUES (1, 2, 3, 4) ON CONFLICT WHERE a DO NOTHING
INSERT INTO t VALUES (1, 2, 3, 4) ON CONFLICT (a) DO UPDATE a = 1
INSERT INTO t VALUES (1, 2, 3, 4) ON CONFLICT (a) DO REPLACE
INSERT INTO t VALUES (1, 2, 3, 4) RETURNING a ON CONFLICT DO NOTHING
INSERT INTO t SELECT * FROM t ON CONFLICT DO NOTHING
INSERT INTO t SELECT t.* FROM t, w ON CONFLICT DO NOTHING
INSERT INTO t VALUES (1, 2, 3, 4) RETURNING
DELETE FROM t RETURNING a WHERE a
SELECT a FROM t RETURNING a
UPDATE t a = 1
UPDATE t x SET a = 1
UPDATE t SET a
UPDATE t SET t.a = 1
DELETE t
DELETE FROM t x
CREATE TABLE
CREATE TABLE z
CREATE TABLE z()
CREATE TABLE z(a,)
CREATE TABLE z(a, PRIMARY KEY (a), b)
CREATE TABLE z(a NOT)
CREATE TABLE z(a DEFAULT)
CREATE TABLE z(a DEFAULT 1 + 1)
CREATE TABLE z(a DEFAULT -abc)
CREATE TABLE z(a DEFAULT - -1)
CREATE TABLE z(a INT(1, 2, 3))
CREATE TABLE z(a INT(x))
CREATE TABLE z(select)
CREATE TABLE IF EXISTS z(a)
CREATE UNIQUE TABLE z(a)
CREATE INDEX z
DROP z
DROP TABLE
DROP TABLE IF NOT EXISTS z
BEGIN COMMIT
EXPLAIN
EXPLAIN EXPLAIN SELECT 1
EXPLAIN QUERY SELECT 1
SELECT * FROM t INDEXED i1
SELECT * FROM t INDEXED BY
ANALYZE 5
ANALYZE t, u
WITH SELECT 1
WITH x SELECT 1
WITH x AS SELECT 1
WITH recursive AS (SELECT 5) SELECT * FROM recursive
WITH x AS () SELECT 1
WITH x() AS (SELECT 1) SELECT 1
WITH x(a b) AS (SELECT 1) SELECT 1
WITH x AS (SELECT 1),
WITH x AS (SELECT 1)
WITH x AS (SELECT 1), SELECT 1
WITH x AS MATERIALIZED SELECT 1
WITH x AS NOT (SELECT 1) SELECT 1
WITH x AS (DELETE FROM t) SELECT 1
WITH x AS (SELECT 1) CREATE TABLE z(a)
WITH x AS (SELECT 1) WITH y AS (SELECT 1) SELECT 1
SELECT 1 UNION WITH x AS (SELECT 1) SELECT 1
CREATE VIEW z
CREATE VIEW z AS
CREATE VIEW z(a) SELECT 1
CREATE VIEW z() AS SELECT 1
CREATE VIEW z AS DELETE FROM t
CREATE VIEW z AS (SELECT 1)
CREATE UNIQUE VIEW z AS SELECT 1
DROP VIEW
DROP VIEW IF NOT EXISTS z
ALTER TABLE t
ALTER t RENAME TO z
ALTER TABLE t RENAME
ALTER TABLE t RENAME a
ALTER TABLE t RENAME a b
ALTER TABLE t RENAME COLUMN TO b
ALTER TABLE t ADD
ALTER TABLE t ADD COLUMN
ALTER TABLE t ADD UNIQUE (a)
ALTER TABLE t ADD CONSTRAINT x UNIQUE (a)
ALTER TABLE t ADD CONSTRAINT CHECK (a)
ALTER TABLE t ADD CHECK a
ALTER TABLE t ADD z, y
ALTER TABLE t DROP
ALTER TABLE t DROP COLUMN
ALTER TABLE t DROP a, b
ALTER TABLE t ALTER a
ALTER TABLE t ALTER a SET DEFAULT 5
ALTER TABLE t ALTER a TYPE TEXT
ALTER TABLE t ALTER a DROP DEFAULT
ALTER TABLE t ALTER a SET NULL
ALTER VIEW t RENAME TO z
"""

# bqlite refuses each of these and names the part. SQLite can read all of them.
KNOWN_UNSUPPORTED = r"""
SELECT (1, 2) = (1, 2)
SELECT ?
SELECT :name
SELECT main.t.a FROM t
SELECT * FROM main.t
SELECT * FROM (t JOIN u) AS x
SELECT * FROM generate_series(1, 2)
SELECT count(*) OVER () FROM t
SELECT count(*) FILTER (WHERE a) FROM t
SELECT group_concat(b ORDER BY b) FROM t
SELECT '[1]' -> 0
SELECT 'a' REGEXP 'b'
INSERT INTO t AS x VALUES (1)
INSERT INTO u VALUES (1, 2, 3) ON CONFLICT (a NULLS LAST) DO NOTHING
UPDATE t SET (a, b) = (1, 2)
UPDATE t SET a = 1 FROM u
CREATE TABLE z AS SELECT 1
CREATE TEMP TABLE z(a)
CREATE TEMP VIEW v AS SELECT 1
CREATE TRIGGER r AFTER INSERT ON t BEGIN SELECT 1; END
CREATE VIRTUAL TABLE v USING fts5(a)
CREATE INDEX i ON t(a + 1)
CREATE TABLE z(x DEFERRABLE)
PRAGMA page_size
PRAGMA journal_mode = PERSIST
PRAGMA journal_mode = 1
PRAGMA wal_checkpoint(anything)
EXPLAIN PRAGMA journal_mode
SAVEPOINT x
VACUUM
"""


def cases(block):
    """One case per line. A line that does not start with a letter belongs to the case before."""
    return re.split(r"\n(?=[A-Za-z])", block.strip("\n"))


def compare_cases(bqlite):
    good, bad, unsupported = cases(GOOD), cases(BAD), cases(KNOWN_UNSUPPORTED)
    original, copy = new_database(SETUP), new_database(SETUP)
    for sql, answer in zip(good, parse(bqlite, good)):
        check(not answer.startswith("error: "), "bqlite refuses good SQL", sql, answer)
        text, stored = printed(answer)
        before = original.execute("SELECT count(*) FROM sqlite_master").fetchone()
        one, other = run(original, sql), run(copy, text)
        check(not isinstance(one, sqlite3.Error), "SQLite refuses this", sql, one)
        check(one == other, "SQLite gives other results for the printed text", sql, text, one, other)
        if stored and before != original.execute("SELECT count(*) FROM sqlite_master").fetchone():
            compare_stored(original, stored)
    check(sum("CREATE" in sql.upper() for sql in good) > 15, "too few tables were created")
    everything = "SELECT 't', * FROM t UNION ALL SELECT 'u', *, 0 FROM u"
    check(run(original, everything) == run(copy, everything), "the changes gave other rows")
    # These two pragmas show what SQLite understood of the constraints.
    for (table,) in original.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        for pragma in ("table_xinfo", "foreign_key_list"):
            one, other = (db.execute(f'PRAGMA {pragma}("{table}")').fetchall() for db in (original, copy))
            if pragma == "table_xinfo":
                # The fifth value is the text of DEFAULT. The rows of a7 above compare its value.
                one, other = ([row[:4] + row[5:] for row in rows] for rows in (one, other))
            check(one == other, f"SQLite understands the printed table {table} differently", one, other)
        indexes = [
            [(row[2:], db.execute(f'PRAGMA index_xinfo("{row[1]}")').fetchall()) for row in db.execute(f'PRAGMA index_list("{table}")')] for db in (original, copy)
        ]
        check(indexes[0] == indexes[1], f"SQLite makes other indexes for the printed table {table}", *indexes)
    for sql, answer in zip(bad, parse(bqlite, bad)):
        check(answer.startswith("error: ") and UNSUPPORTED not in answer, "bqlite must refuse this for its syntax", sql, answer)
        check(is_syntax_error(run(original, sql)), "SQLite does not call this a syntax error", sql)
    for sql, answer in zip(unsupported, parse(bqlite, unsupported)):
        check(answer.startswith("error: ") and UNSUPPORTED in answer, "bqlite must say that it does not support this", sql, answer)
        check(not is_syntax_error(run(original, sql)), "SQLite does not read this either", sql)
    return {"special cases": len(good) + len(bad) + len(unsupported)}


KEYWORDS = """ABORT ACTION ADD AFTER ALL ALTER ALWAYS ANALYZE AND AS ASC ATTACH AUTOINCREMENT BEFORE BEGIN BETWEEN BY CASCADE CASE CAST CHECK
COLLATE COLUMN COMMIT CONFLICT CONSTRAINT CREATE CROSS CURRENT CURRENT_DATE CURRENT_TIME CURRENT_TIMESTAMP DATABASE DEFAULT DEFERRABLE DEFERRED
DELETE DESC DETACH DISTINCT DO DROP EACH ELSE END ESCAPE EXCEPT EXCLUDE EXCLUSIVE EXISTS EXPLAIN FAIL FILTER FIRST FOLLOWING FOR FOREIGN FROM FULL
GENERATED GLOB GROUP GROUPS HAVING IF IGNORE IMMEDIATE IN INDEX INDEXED INITIALLY INNER INSERT INSTEAD INTERSECT INTO IS ISNULL JOIN KEY LAST LEFT
LIKE LIMIT MATCH MATERIALIZED NATURAL NO NOT NOTHING NOTNULL NULL NULLS OF OFFSET ON OR ORDER OTHERS OUTER OVER PARTITION PLAN PRAGMA PRECEDING
PRIMARY QUERY RAISE RANGE RECURSIVE REFERENCES REGEXP REINDEX RELEASE RENAME REPLACE RESTRICT RETURNING RIGHT ROLLBACK ROW ROWS SAVEPOINT SELECT SET
TABLE TEMP TEMPORARY THEN TIES TO TRANSACTION TRIGGER UNBOUNDED UNION UNIQUE UPDATE USING VACUUM VALUES VIEW VIRTUAL WHEN WHERE WINDOW WITH WITHOUT""".split()

# Places where a name can stand.
NAME_PLACES = """CREATE TABLE {0}(x)
CREATE TABLE z({0})
CREATE TABLE z(x {0})
CREATE TABLE z(x, {0} TEXT, y)
SELECT 1 AS {0}
SELECT 1 {0}
SELECT 1 {0}, 2
SELECT k.{0} FROM k
SELECT {0} FROM k
SELECT {0}.x FROM k
SELECT 1 + {0} FROM k
SELECT {0}(1)
SELECT 1 FROM k AS {0}
SELECT 1 FROM k {0}
SELECT 1 FROM k {0} WHERE 1
SELECT 1 FROM {0}
SELECT 1 FROM k JOIN k AS j USING ({0})
SELECT 1 FROM k ORDER BY {0}
SELECT 1 FROM k ORDER BY x {0}
INSERT INTO k({0}) VALUES (1)
UPDATE k SET {0} = 1
DELETE FROM {0}
DROP TABLE {0}
WITH {0} AS (SELECT 1) SELECT 1
WITH z({0}) AS (SELECT 1) SELECT 1
CREATE VIEW {0} AS SELECT 1
CREATE VIEW z({0}) AS SELECT 1
DROP VIEW {0}
SELECT CAST(1 AS {0})
SELECT 1 COLLATE {0}""".split("\n")


def compare_keywords(bqlite):
    """Puts each keyword without quotes into each place for a name. Both must read it or both must refuse it."""
    texts = [place.format(word) for place in NAME_PLACES for word in KEYWORDS]
    db = new_database(["CREATE TABLE k(x)"])
    count, unsupported = compare_acceptance(bqlite, db, texts)
    return {"keywords as names": count, "keywords as names, refused as unsupported": unsupported}


# SQLite reads these texts, and refuses them for what they say. bqlite may call them wrong SQL.
OTHER_REFUSALS = [
    "a JOIN clause is required before",
    "a NATURAL join may not have an ON or USING clause",
    "unknown join type",
    "unknown table option",
    "all VALUES must have the same number of terms",
    "duplicate WITH table name",
    "hex literal too big",
    # ESCAPE after GLOB.
    "wrong number of arguments to function",
]


def compare_acceptance(bqlite, db, texts):
    """Both must agree on which texts are SQL. Returns how many texts were compared, and how many of them bqlite refused by name."""
    unsupported = 0
    for sql, answer in zip(texts, parse(bqlite, texts)):
        # EXPLAIN reads the statement, but it changes nothing.
        result = run(db, sql if sql.upper().lstrip().startswith("EXPLAIN") else "EXPLAIN " + sql)
        refused = answer.startswith("error: ")
        if refused and UNSUPPORTED in answer:
            unsupported += 1
            continue
        # SQLite checks the constraints of a table, and whether a table of ALTER TABLE is there, while it reads them. It may stop before it gets to the wrong syntax.
        checked_early = sql.upper().lstrip().startswith(("CREATE", "ALTER")) or any(words in str(result) for words in OTHER_REFUSALS)
        # bqlite checks these two things while it reads. SQLite does it later, and may find another problem first.
        checked_early = checked_early or "as many values as" in answer or "does not fit in 64 bits" in answer
        if refused and isinstance(result, sqlite3.Error) and checked_early:
            continue
        check(is_syntax_error(result) == refused, "only one of the two reads this SQL", sql, f"SQLite: {str(result)[:300]}", f"bqlite: {answer[:300]}")
    return len(texts), unsupported


# --- Random expressions ---

BINARY = "OR,AND,=,==,<>,!=,<,<=,>,>=,&,|,<<,>>,+,-,*,/,%,||,IS,IS NOT,IS DISTINCT FROM,IS NOT DISTINCT FROM,LIKE,NOT LIKE,GLOB,NOT GLOB".split(",")
VALUES = ["0", "1", "2", "3", "-1", "7", "10", "2.5", "'a'", "'A'", "'1'", "''", "NULL", "a", "b", "c", "d", "X'31'", "true"]


def expression(rng, size):
    """A random expression with about `size` operators, and parentheses only by chance."""
    if size <= 0:
        return rng.choice(VALUES)
    kind = rng.random()
    if kind < 0.62:
        left = rng.randrange(size)
        return f"{expression(rng, left)} {rng.choice(BINARY)} {expression(rng, size - 1 - left)}"
    if kind < 0.76:
        return f"{rng.choice(['NOT', 'NOT', '-', '+', '~'])} {expression(rng, size - 1)}"
    if kind < 0.84:
        parts = sorted(rng.randrange(size) for _ in range(2))
        low, high = parts[0], parts[1] - parts[0]
        return f"{expression(rng, low)} {rng.choice(['', 'NOT '])}BETWEEN {expression(rng, high)} AND {expression(rng, size - 1 - low - high)}"
    if kind < 0.88:
        return f"{expression(rng, size - 1)} {rng.choice(['ISNULL', 'NOTNULL', 'NOT NULL', 'COLLATE nocase', 'COLLATE nocase'])}"
    if kind < 0.92:
        items = ", ".join(expression(rng, rng.randrange(2)) for _ in range(rng.randrange(4)))
        return f"{expression(rng, size - 1)} {rng.choice(['', 'NOT '])}IN ({items})"
    if kind < 0.94:
        return f"{expression(rng, size - 1)} LIKE {expression(rng, 0)} ESCAPE '!'"
    if kind < 0.96:
        return f"CASE {rng.choice(['', expression(rng, 1)])} WHEN {expression(rng, size - 1)} THEN {expression(rng, 1)} ELSE {expression(rng, 0)} END"
    return f"({expression(rng, size - 1)})"


EXPRESSION_ROWS = ["CREATE TABLE t(a INTEGER, b TEXT, c REAL, d)", "INSERT INTO t VALUES (1, 'a', 0.5, NULL), (3, '1', -2.0, 'A'), (NULL, 'b', 3.0, 2), (0, '', 1e3, X'31')"]


def compare_expressions(bqlite, seed, count):
    """The original and the printed text of random expressions must have the same values."""
    rng = random.Random(seed)
    texts = [f"SELECT {expression(rng, rng.randint(1, 9))} FROM t" for _ in range(count)]
    db = new_database(EXPRESSION_ROWS)
    counts = collections.Counter({"random expressions": count})
    for sql, answer in zip(texts, parse(bqlite, texts)):
        result = run(db, sql)
        if answer.startswith("error: "):
            check(is_syntax_error(result), "bqlite refuses a good expression", sql, answer)
            counts["random expressions that both refuse"] += 1
            continue
        text, _ = printed(answer)
        other = run(db, text)
        # SQLite leaves out a part that cannot change the result, and with it the error of that part.
        # It does this for `x NOT IN ()`, but not for `NOT (x IN ())`.
        if "ESCAPE expression must be" in f"{result}{other}":
            counts["random expressions with a wrong ESCAPE, not compared"] += 1
            continue
        check(same(result, other) and not is_syntax_error(result), "the printed expression has another value", sql, text, result, other)
        counts["random expressions with a value that is not NULL"] += not isinstance(result, sqlite3.Error) and result != "[(None,), (None,), (None,), (None,)]"
    return counts


# --- Broken input ---

TOKENS = re.compile(r"'(?:[^']|'')*'|\"[^\"]*\"|\[[^]]*\]|`[^`]*`|[\w.]+|--|/\*|\*/|<<|>>|<=|>=|<>|!=|==|\|\||\s+|.", re.DOTALL)
PIECES = [*KEYWORDS, *"( ) , . * + - / % & | ~ < > = == <> != << >> || ' \" [ ] ` 1 1.5 0x1F X'00' 'text' \"name\" name t a ! ^ { } \\ é".split(), "/*", "*/", "--", " ", "\n"]

def broken(rng, sql):
    """The text with one to three random changes to its tokens or its characters."""
    for _ in range(rng.randint(1, 3)):
        tokens = TOKENS.findall(sql)
        if not tokens:
            break
        at = rng.randrange(len(tokens))
        change = rng.randrange(6)
        if change == 0:
            sql = sql[: rng.randrange(len(sql))]
            continue
        if change == 1:
            place = rng.randrange(len(sql))
            sql = sql[:place] + sql[place + 1 :]
            continue
        if change == 2:
            del tokens[at]
        elif change == 3:
            tokens.insert(at, f" {rng.choice(PIECES)} ")
        elif change == 4:
            tokens[at] = rng.choice(PIECES)
        else:
            other = rng.randrange(len(tokens))
            tokens[at], tokens[other] = tokens[other], tokens[at]
        sql = "".join(tokens)
    return sql


def compare_broken(bqlite, seed, count, originals):
    rng = random.Random(f"broken {seed}")
    texts = []
    while len(texts) < count:
        sql = broken(rng, rng.choice(originals) if rng.random() < 0.8 else f"SELECT {expression(rng, 4)} FROM t")
        # A `;` would make two statements, and a text without any token is none. EXPLAIN goes before the text, so QUERY must not come first.
        # sqlite3 does not have EXPLAIN ANALYZE for a query.
        if ";" not in sql and re.search(r"\w", sql) and not re.match(r"\s*(--|/\*|QUERY|EXPLAIN\s+ANALYZE)", sql):
            texts.append(sql)
    count, unsupported = compare_acceptance(bqlite, new_database(SETUP), texts)
    return {"broken texts": count, "broken texts, refused as unsupported": unsupported}


def compare_deep(bqlite):
    """Texts that are nested too deeply must be refused, and must not fill the stack."""
    n = 100_000
    texts = ["SELECT " + part * n for part in ("(", "- ", "NOT ", "1 + ", "f(", "CASE ", "CASE WHEN ", "(SELECT ", "1 IN (", "1 BETWEEN ", "EXISTS (SELECT ", "CAST(")]
    texts += ["SELECT " + "(" * n + "1" + ")" * n, "SELECT * FROM " + "(" * n + "t" + ")" * n, "SELECT * FROM " + "(SELECT * FROM " * n, "SELECT 1" + " IS NOT NULL" * n]
    for sql, answer in zip(texts, parse(bqlite, texts)):
        check(answer.startswith("error: ") and "nested inside each other" in answer, "a deep text must be refused", sql[:50], answer[:300])
    # SQLite takes an expression with 1000 levels, and not one more.
    longest, too_long = parse(bqlite, ["SELECT " + " + ".join(["1"] * terms) for terms in (1000, 1001)])
    check(longest.endswith(";\n") and too_long.startswith("error: "), "1000 terms must work, and 1001 must not", longest[-100:], too_long[-100:])
    return {"deep texts": len(texts) + 2}


# --- All together ---


def main():
    started = time.monotonic()
    files = programs.public_files()
    with tempfile.TemporaryDirectory() as folder, concurrent.futures.ProcessPoolExecutor(programs.JOBS) as pool:
        programs.build(pathlib.Path(folder), syncs=False)
        bqlite = programs.bqlite
        public = [sql for path in files if path.stat().st_size < 20_000 for _, sql in read_public(path)]
        originals = cases(GOOD) * 3 + public
        rounds = 200 if FULL else 8
        jobs = [(compare_public, bqlite, path) for path in files]
        jobs += [(compare_cases, bqlite), (compare_keywords, bqlite), (compare_deep, bqlite)]
        jobs += [(compare_expressions, bqlite, seed, 5000) for seed in range(rounds)]
        jobs += [(compare_broken, bqlite, seed, 5000, originals) for seed in range(rounds)]
        counts = collections.Counter()
        for job in concurrent.futures.as_completed([pool.submit(*job) for job in jobs]):
            counts.update(job.result())
    check(counts["query"] == PUBLIC_QUERIES, f"the public files have {counts['query']} queries, not {PUBLIC_QUERIES}")
    check(counts["query compared"] == PUBLIC_QUERIES, "bqlite refused a public query", counts)
    for what, count in counts.items():
        print(f"  {what}: {count:,}")
    print(f"compare_parser: SQLite {sqlite3.sqlite_version} and bqlite read the same SQL ({time.monotonic() - started:.0f} s)")


if __name__ == "__main__":
    main()
