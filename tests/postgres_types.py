"""Compares the types of the user in bqlite with PostgreSQL 18, which knows ENUM and DOMAIN.

Both programs run the same random statements on the same tables, and must give the same rows and refuse the same statements.
The texts of the errors differ. This script needs Docker and the image below, so tools/test-all does not run it. It starts a
container without a network, and removes it at the end.

Run from the repository root: python3 -I tests/postgres_types.py [SEED]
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
from programs import check, run_together

IMAGE = "postgres:18.3-alpine"
CONTAINER = f"bqlite-types-{random.randrange(10**9)}"
SEED = int(sys.argv[1]) if len(sys.argv) > 1 else 11
GROUPS, STATEMENTS = 24, 500

SETUP = """
CREATE TYPE size AS ENUM ('small', 'medium', 'large', 'it''s');
CREATE TYPE color AS ENUM ('red', 'small', 'blue');
CREATE DOMAIN email AS TEXT DEFAULT 'a@b' NOT NULL CHECK (VALUE LIKE '%_@_%');
CREATE DOMAIN pos AS INTEGER CHECK (VALUE > 0) CHECK (VALUE < 100);
CREATE TABLE t(id INTEGER PRIMARY KEY, s size, c color, n INTEGER, x TEXT, e email, p pos DEFAULT 5);
CREATE TABLE u(id INTEGER PRIMARY KEY, s size DEFAULT 'medium' CHECK (s <> 'it''s'), n INTEGER, x TEXT, UNIQUE (s, n));
INSERT INTO t VALUES (1, 'small', 'red', 1, 'small', 'a@b', 5), (2, 'large', 'small', 3, 'zebra', 'c@d', NULL), (3, NULL, NULL, NULL, NULL, 'x@y', 99);
INSERT INTO t VALUES (4, 'medium', 'blue', 2, 'medium', 'q@q', 1), (5, 'it''s', 'red', 4, 'large', 'a@b', 5), (6, 'large', 'red', 3, 'small', 'c@d', 7);
INSERT INTO u VALUES (1, 'large', 1, 'large'), (2, 'small', 2, 'red'), (3, NULL, 3, NULL), (4, 'medium', 1, 'medium'), (5, 'large', 2, 'small');
"""

# Where bqlite differs on purpose: the reason, and statements with the answers of PostgreSQL and of bqlite. An answer is a list
# of rows, or None for an error. The random statements below avoid these.
DIFFERENT = [
    ("BETWEEN compares all three values as one type. PostgreSQL compares a pair of two texts as texts", [
        ("SELECT count(*) FROM t WHERE 'medium' BETWEEN s AND 'large'", ["0"], ["2"]),
        ("SELECT count(*) FROM t WHERE 'medium' BETWEEN s AND 'wrong'", ["2"], None),
    ]),
    ("IN compares all values as one type too, so a wrong label is an error in every place", [
        ("SELECT count(*) FROM t WHERE 'medium' IN (s, 'wrong')", ["1"], None),
    ]),
    ("|| and concat_ws take the label on every side, because their result is a text in any case", [
        ("SELECT s || s FROM t WHERE id = 1", None, ["smallsmall"]),
        ("SELECT s || c FROM t WHERE id = 1", None, ["smallred"]),
        ("SELECT s || 1 FROM t WHERE id = 1", None, ["small1"]),
        ("SELECT concat_ws(s, 'a', 'b') FROM t WHERE id = 1", None, ["asmallb"]),
    ]),
    ("In a UNION, one part with an enum is enough to make labels of the texts in all others. PostgreSQL decides for two parts at a time", [
        ("SELECT 'small' UNION ALL SELECT 'large' UNION ALL SELECT s FROM t WHERE id = 1", None, ["small", "large", "small"]),
        ("SELECT s FROM t WHERE id = 1 UNION ALL VALUES ('large')", None, ["small", "large"]),
    ]),
    ("In INSERT, the column makes labels of the texts in all parts of a UNION", [
        ("INSERT INTO t(id, s) SELECT 7, 'small' UNION SELECT 8, 'large'", None, []),
    ]),
    ("NULL in a query after IN fits every type. PostgreSQL gives it the type text", [
        ("SELECT count(*) FROM t WHERE s IN (SELECT NULL)", None, ["0"]),
    ]),
    ("COLLATE makes a text of a label, and a label must be a plain text in quotes", [
        ("SELECT count(*) FROM t WHERE s = 'small' COLLATE \"C\"", ["1"], None),
    ]),
    ("CAST does not check the rules of a domain, so it is refused. They run when a row is written", [
        ("SELECT CAST('a@b' AS email)", ["a@b"], None),
        ("SELECT CAST(7 AS pos)", ["7"], None),
    ]),
    ("bqlite rounds no number to store it, as in a STRICT table of SQLite", [
        ("INSERT INTO t(id, p) VALUES (7, 5.5)", [], None),
    ]),
    ("A CHECK and the WHERE of an index are in the file, and sqlite3 must find the same in them, but it does not know the labels", [
        ("CREATE TABLE z1(s size CHECK (CAST(s AS TEXT) <> 'small'))", [], None),
        ("CREATE TABLE z2(x TEXT DEFAULT (CAST('small' AS size)))", [], None),
        ("CREATE TABLE z3(s size CHECK (s || 'x' <> 'smallx'))", [], None),
    ]),
    ("A CHECK of a domain cannot use another type, so a type is in use only if a column has it", [
        ("CREATE DOMAIN z4 AS TEXT CHECK (CAST(VALUE AS size) < 'large')", [], None),
    ]),
    ("Without labels a type would have no value, and without a row in bqlite_types it would not exist", [
        ("CREATE TYPE z5 AS ENUM ()", [], None),
    ]),
    ("The file keeps the name of a type without quotes, for sqlite3", [
        ('CREATE TYPE "a b" AS ENUM (\'x\')', [], None),
        ('CREATE TYPE "select" AS ENUM (\'x\')', [], None),
    ]),
    ("sqlite3 would find INT in the name, and store numbers", [
        ("CREATE DOMAIN point2 AS TEXT", [], None),
    ]),
    ("Tables and types are in different lists", [
        ("CREATE TYPE t AS ENUM ('x')", None, []),
        ("DROP TYPE t", None, []),
    ]),
    ("A domain over an enum or over another domain is not supported, nor are the forms below", [
        ("CREATE DOMAIN z6 AS size", [], None),
        ("CREATE DOMAIN z7 AS pos", [], None),
        ("CREATE DOMAIN z8 AS VARCHAR(10)", [], None),
        ("CREATE TYPE z9 AS (a INTEGER, b TEXT)", [], None),
        ("ALTER TYPE color ADD VALUE 'new' BEFORE 'red'", [], None),
        ("ALTER TYPE color RENAME VALUE 'red' TO 'dark'", [], None),
    ]),
    ("The names of columns ignore the case, as in SQLite, and so do the names of types", [
        ('CREATE TYPE "SIZE" AS ENUM (\'x\')', [], None),
    ]),
]


def answers(command, sql):
    """Runs statements in one program. Returns the rows of each, or None if it was refused."""
    script = "".join(f"{statement};\nSELECT '=== {i}';\n" for i, statement in enumerate(sql))
    done = subprocess.run(command, input=script.encode(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    found, rows = [], []
    for line in done.stdout.decode().splitlines():
        if line == f"=== {len(found)}":
            found.append(None if any(re.match(r"(ERROR:|error near)", row) for row in rows) else rows)
            rows = []
        elif not line.startswith(("LINE ", "HINT:", "DETAIL:", "NOTICE:")) and line.strip(" ^"):
            rows.append(line)
    check(len(found) == len(sql), "a program stopped early", command, done.stdout.decode()[-500:])
    return found


def in_postgres(database, sql):
    # Docker would mix the errors into the rows at other places, so the shell in the container does it.
    return answers(["docker", "exec", "-i", CONTAINER, "sh", "-c", f"psql -U postgres -qAt -d {database} 2>&1"], sql)


def in_bqlite(db, sql):
    # PostgreSQL has other names for the functions max and min with several arguments.
    return answers([programs.bqlite, "shell", str(db)], [statement.replace("greatest(", "max(").replace("least(", "min(") for statement in sql])


class Writer:
    """Writes random SQL that means the same in both programs. An expression comes with a second value: whether PostgreSQL knows
    its type. It does not for a text in quotes, and each statement below needs one side with a type."""

    def __init__(self, seed):
        self.random = random.Random(seed)
        self.labels = ["small", "medium", "large", "it''s"]
        self.rows = 100

    def chance(self, p):
        return self.random.random() < p

    def label(self):
        return f"'{self.random.choice(['wrong', 'Small', 'red', '']) if self.chance(0.03) else self.random.choice(self.labels)}'"

    def wrong(self, a):
        """Something that must not stand next to a size, or only as a text."""
        return self.random.choice([f"{a}c", f"{a}x", f"{a}n", "1", "2.5", "(SELECT 'small')", f"CAST({a}s AS TEXT)", "CAST('red' AS color)", "'1'"]), True

    def typed(self, a, depth):
        """A value of the enum. `a` is the prefix of a table that has it."""
        kind = self.random.randrange(9 if depth else 3)
        if kind <= 1:
            return f"{a}s"
        if kind == 2:
            return f"CAST({self.label()} AS size)"
        if kind == 3:
            return self.mixed(lambda x, y: f"coalesce({x}, {y})", a, depth)
        if kind == 4:
            return f"nullif({self.typed(a, depth - 1)}, {self.size(a, depth - 1)[0]})"
        if kind == 5:
            return self.mixed(lambda x, y: f"CASE WHEN {self.condition(a, depth - 1)} THEN {x} ELSE {y} END", a, depth)
        if kind == 6:
            return f"(SELECT {self.random.choice(['min', 'max'])}(s) FROM u WHERE n < {self.random.randrange(5)})"
        if kind == 7:
            x, y = f"coalesce({self.typed(a, 0)}, 'small')", f"coalesce({self.typed(a, 0)}, {self.label()})"
            return f"{self.random.choice(['greatest', 'least'])}({x}, {y})"
        return f"CASE {self.typed(a, depth - 1)} WHEN {self.size(a, 0)[0]} THEN {self.typed(a, 0)} WHEN {self.size(a, 0)[0]} THEN {self.size(a, 0)[0]} END"

    def mixed(self, form, a, depth):
        """One side has a type, and the other can be a text in quotes."""
        sides = [self.typed(a, depth - 1), self.size(a, depth - 1)[0]]
        self.random.shuffle(sides)
        return form(*sides)

    def size(self, a, depth):
        if self.chance(0.02):
            return self.wrong(a)
        if self.chance(0.35):
            return self.label(), False
        if self.chance(0.05):
            return "NULL", False
        return self.typed(a, depth), True

    def condition(self, a, depth):
        kind = self.random.randrange(12)
        op = self.random.choice(["=", "<>", "<", "<=", ">", ">=", "IS NOT DISTINCT FROM", "IS DISTINCT FROM"])
        if kind <= 3:
            return "(" + self.mixed(lambda x, y: f"{x} {op} {y}", a, max(depth, 1)) + ")"
        if kind == 4:
            return f"({self.typed(a, depth)} {self.random.choice(['', 'NOT '])}BETWEEN {self.size(a, 0)[0]} AND {self.size(a, 0)[0]})"
        if kind == 5 and self.chance(0.5):
            return f"('{self.random.choice(self.labels)}' {self.random.choice(['', 'NOT '])}IN ({self.typed(a, 0)}, '{self.random.choice(self.labels)}'))"
        if kind == 5:
            return f"({self.typed(a, 0)} {self.random.choice(['', 'NOT '])}IN ({self.typed(a, 0)}, {self.size(a, 0)[0]}, {self.size(a, 0)[0]}))"
        if kind == 6:
            return f"({self.typed(a, depth)} IN ({', '.join(self.label() for _ in range(self.random.randint(1, 3)))}))"
        if kind == 7:
            return f"({self.size(a, 0)[0]} IN (SELECT {self.typed('', 0)} FROM u WHERE n > {self.random.randrange(4)}))"
        if kind == 8:
            return f"({self.typed(a, depth)} IS {self.random.choice(['', 'NOT '])}NULL)"
        if kind == 9 and depth:
            return f"({self.condition(a, depth - 1)} {self.random.choice(['AND', 'OR'])} {self.condition(a, depth - 1)})"
        if kind == 10 and depth:
            return f"(NOT {self.condition(a, depth - 1)})"
        if kind == 11 and self.chance(0.1):
            return self.random.choice([f"{a}s", f"(NOT {a}s)", f"({a}s LIKE 's%')", f"({a}s IS TRUE)", f"({a}s = {a}c)", f"({a}s > {a}n)"])
        return f"({a}n > {self.random.randrange(5)})"

    def value(self, a, depth):
        """A result column that prints the same in both programs."""
        kind = self.random.randrange(9)
        if kind <= 3:
            return self.typed(a, depth)
        if kind == 4:
            condition = self.condition(a, 1)
            return f"CASE WHEN {condition} THEN 1 WHEN NOT {condition} THEN 0 END"
        if kind == 5:
            return f"CAST({self.typed(a, depth)} AS TEXT)"
        if kind == 6:
            return self.random.choice([f"({self.typed(a, depth)} || '!')", f"('<' || {self.typed(a, depth)})", f"({a}x || {self.typed(a, 0)})", f"concat({self.typed(a, depth)}, '-', {a}c)"])
        if kind == 7 and self.chance(0.15):
            return self.random.choice([f"{a}s + 1", f"-{a}s", f"length({a}s)", f"upper({a}s)", f"CAST({a}s AS INTEGER)", f"CAST({a}n AS size)", f"CAST({a}c AS size)", f"abs({a}s)", f"round({a}s)", f"{a}s COLLATE \"C\"", f"substr({a}s, 1)", f"CAST({a}x AS size)", f"sum({a}s)", f"avg({a}s)", f"replace({a}s, 'a', 'b')"])
        return self.random.choice([f"{a}c", f"{a}n", f"{a}x", f"{a}e", f"{a}p"])

    def order(self, count):
        """An order of all columns, so that no tie is left. The programs put NULL at different ends."""
        return "ORDER BY " + ", ".join(f"{i + 1}{self.random.choice(['', ' DESC'])} NULLS {self.random.choice(['FIRST', 'LAST'])}" for i in range(count))

    def query(self):
        kind = self.random.randrange(9)
        where = f"WHERE {self.condition('', 2)}" if self.chance(0.6) else ""
        if kind <= 1:
            values = [self.value("", 2) for _ in range(self.random.randint(1, 3))]
            return f"SELECT {self.random.choice(['', 'DISTINCT '])}{', '.join(values)} FROM t {where} {self.order(len(values))}"
        if kind == 2:
            having = f"HAVING max(s) {self.random.choice(['<', '>=', '='])} {self.label()}" if self.chance(0.5) else ""
            return f"SELECT s, count(*), min(s), max({self.typed('', 1)}), count(DISTINCT s) FROM t {where} GROUP BY s {having} {self.order(5)}"
        if kind == 3:
            return f"SELECT n, min(s), max(s), count(s) FROM t {where} GROUP BY n {self.order(4)}"
        if kind == 4:
            join = self.random.choice(["JOIN", "LEFT JOIN", "RIGHT JOIN", "FULL JOIN"])
            on = f"ON a.s {self.random.choice(['=', '=', '<'] if 'FULL' not in join else ['='])} b.s" if self.chance(0.9) else "ON a.c = b.s"
            return f"SELECT a.id, b.id, a.s, b.s FROM t a {join} u b {on} {self.order(4)}"
        if kind == 5:
            return f"SELECT s, t.id, u.id FROM t JOIN u USING (s) WHERE s <> {self.label()} {self.order(3)}"
        if kind == 6:
            op = self.random.choice(["UNION", "UNION ALL", "INTERSECT", "EXCEPT"])
            right = self.random.choice([f"{self.typed('', 1)} FROM u", f"{self.label()}", "NULL", "c FROM t", "x FROM t"][: 5 if self.chance(0.1) else 3])
            return f"SELECT {self.typed('', 1)} FROM t {where} {op} SELECT {right} {self.order(1)}"
        if kind == 7:
            return f"SELECT k, count(*) FROM (SELECT {self.typed('', 2)} AS k FROM t {where}) AS q WHERE k {self.random.choice(['=', '<', '>', '<>'])} {self.label()} GROUP BY k {self.order(2)}"
        return f"SELECT id FROM t AS o WHERE {self.random.choice(['', 'NOT '])}EXISTS (SELECT 1 FROM u WHERE u.s {self.random.choice(['=', '<', '>='])} o.s AND u.s <> {self.label()}) {self.order(1)}"

    def new_size(self):
        return self.size("", 1)[0] if self.chance(0.4) else self.random.choice([self.label(), self.label(), "NULL"])

    def change(self):
        self.rows += 1
        kind = self.random.randrange(8)
        address = self.random.choice(["'a@b'", "'c@d'", "'ab'", "NULL", "'@'", "x", "'x' || '@y'"])
        number = self.random.choice(["5", "0", "100", "99", "NULL", "'12'", "'abc'", "id", "n", "-1"])
        plain_address, plain_number = address.replace("x", "'z'", 1) if address == "x" else address, "3" if number in ("id", "n") else number
        if number == "'abc'":
            number = "12"  # PostgreSQL refuses this text even if no row changes, for every column with numbers.
        if kind == 0:
            return f"INSERT INTO t(id, s, e, p) VALUES ({self.rows}, {self.label()}, {plain_address}, {plain_number})"
        if kind == 1:
            return self.random.choice([f"INSERT INTO t(id, n) VALUES ({self.rows}, 3)", f"INSERT INTO t(id, s, c) VALUES ({self.rows}, {self.label()}, 'red'), ({self.rows + 1000}, NULL, {self.random.choice(['1', 'NULL', self.label()])})"])
        if kind == 2:
            column = self.random.choice(["s", "x", "c", "n"] if self.chance(0.4) else ["s", "x"])
            return f"INSERT INTO t(id, {column}, p) SELECT {self.rows * 100} + id, {self.typed('', 1)}, p FROM t WHERE id < 5"
        if kind == 3:
            return f"UPDATE t SET s = {self.new_size()} WHERE id = {self.random.randint(1, 6)}"
        if kind == 4:
            return f"UPDATE t SET e = {address}, p = {number} WHERE {self.condition('', 1)}"
        if kind == 5:
            return f"UPDATE t SET {self.random.choice(['x = s', 'x = s', 'n = s', 'c = s', 's = x', 's = c', 's = n', 's = 1', 'e = s', 'x = CAST(s AS TEXT)'])} WHERE id = {self.random.randint(1, 6)}"
        if kind == 6:
            return f"INSERT INTO u(id, s, n) VALUES ({self.rows}, {self.label()}, {self.random.randrange(6)})" if self.chance(0.7) else f"INSERT INTO u(id, n) VALUES ({self.rows}, {self.random.randrange(6)})"
        return self.random.choice([f"DELETE FROM t WHERE id > 100 AND {self.condition('', 1)}", f"DELETE FROM u WHERE id > 100 AND s = {self.label()}", "DELETE FROM t WHERE id > 200"])

    def definition(self):
        """A change of the types or tables. Many are wrong."""
        self.rows += 1
        return self.random.choice([
            "DROP TYPE size", "DROP DOMAIN email", "DROP TYPE pos", "DROP DOMAIN color", "DROP TYPE missing", "DROP TYPE IF EXISTS missing", "ALTER TYPE pos ADD VALUE 'x'",
            f"ALTER TYPE size ADD VALUE {self.label()}", f"ALTER TYPE size ADD VALUE IF NOT EXISTS {self.label()}", f"ALTER TYPE color ADD VALUE 'c{self.rows}'",
            "CREATE TYPE size AS ENUM ('a')", "CREATE TYPE pos AS ENUM ('a')", "CREATE TYPE twice AS ENUM ('a', 'b', 'a')", "CREATE DOMAIN size AS TEXT",
            f"CREATE TYPE y{self.rows} AS ENUM ('a', 'b')", f"CREATE DOMAIN y{self.rows} AS TEXT CHECK (VALUE <> 'a')", f"CREATE DOMAIN y{self.rows} AS TEXT CHECK (other <> 'a')",
            f"CREATE TABLE y{self.rows}(s size DEFAULT {self.label()} CHECK (s <> {self.label()}))", f"CREATE TABLE y{self.rows}(s size CHECK (s <> 1))",
            f"CREATE TABLE y{self.rows}(s size DEFAULT 1)", f"CREATE TABLE y{self.rows}(k color, s size REFERENCES t(id))",
            f"CREATE INDEX y{self.rows} ON t(s) WHERE s = {self.label()}", f"CREATE INDEX y{self.rows} ON u(s, n)", f"CREATE INDEX y{self.rows} ON t(c, s DESC)", f"CREATE INDEX y{self.rows} ON t(s) WHERE s = c",
        ])

    def statement(self):
        kind = self.random.random()
        return self.query() if kind < 0.75 else self.change() if kind < 0.95 else self.definition()


def compare_random(folder, number):
    """One group of statements on tables of its own. Now and then the whole tables are compared."""
    writer = Writer(SEED * 1000 + number)
    sql = SETUP.replace(";\n", "\n").strip().split("\n")
    for i in range(STATEMENTS):
        sql.append(writer.statement())
        if i % 10 == 9:
            sql += ["SELECT * FROM t ORDER BY id", "SELECT * FROM u ORDER BY id"]
    database, db = f"group{number}", folder / f"group{number}.db"
    in_postgres("postgres", [f"CREATE DATABASE {database}"])
    programs.create(db)
    refused = 0
    for statement, wanted, found in zip(sql, in_postgres(database, sql), in_bqlite(db, sql)):
        check(wanted == found, f"seed {SEED}, group {number}: another answer than PostgreSQL's", statement, f"PostgreSQL: {wanted}", f"bqlite:     {found}")
        refused += wanted is None
    check(programs.sqlite(db, "PRAGMA integrity_check") == ["ok"], f"sqlite3 finds damage in {db}")
    return len(sql), refused


def compare_different(folder):
    """The differences on purpose are still there, and are what the list says."""
    db = folder / "different.db"
    programs.create(db)
    setup = SETUP.replace(";\n", "\n").strip().split("\n")
    sql = setup + [example[0] for _, examples in DIFFERENT for example in examples]
    in_postgres("postgres", ["CREATE DATABASE different"])
    found = list(zip(in_postgres("different", sql), in_bqlite(db, sql)))[len(setup):]
    for reason, examples in DIFFERENT:
        for statement, wanted, ours in examples:
            pair = found.pop(0)
            check(pair == (wanted, ours), "a difference on purpose is not as the list says", reason, statement, f"PostgreSQL: {pair[0]}", f"bqlite:     {pair[1]}")
    return sum(len(examples) for _, examples in DIFFERENT)


def main():
    if subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode != 0:
        sys.exit(f"This check needs Docker and the image {IMAGE}. To get it, run: docker pull {IMAGE}")
    start = ["docker", "run", "--rm", "-d", "--network", "none", "--name", CONTAINER, "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "-e", "POSTGRES_INITDB_ARGS=--locale=C", IMAGE]
    subprocess.run([*start, "-c", "fsync=off"], check=True, stdout=subprocess.DEVNULL)
    try:
        # While the image prepares its files, a first server answers only on the socket, and then stops. The second one uses TCP too.
        for _ in range(100):
            if subprocess.run(["docker", "exec", CONTAINER, "pg_isready", "-h", "127.0.0.1"], capture_output=True).returncode == 0:
                break
            time.sleep(0.2)
        with tempfile.TemporaryDirectory() as name:
            folder = pathlib.Path(name)
            programs.build(folder)
            different = compare_different(folder)
            counts = run_together([(compare_random, folder, number) for number in range(GROUPS)])
        print(f"ok: {sum(count for count, _ in counts)} statements have the same answer in PostgreSQL and in bqlite, and both refuse {sum(refused for _, refused in counts)} of them. {different} statements differ on purpose, for {len(DIFFERENT)} reasons")
    finally:
        subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True)


if __name__ == "__main__":
    main()
