"""Gives the same random SQL to bqlite and sqlite3. Exits with 1 at the first difference.

Each file has a table with random columns, and then queries and changes on it. Both programs must print the same bytes
and refuse the same statements. At the end, each one must read the same rows from the file of the other.

Run from the repository root: python3 -I tests/compare_sql.py [--full]
"""

import collections
import pathlib
import random
import re
import struct
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import compare_parser
import programs
from programs import SQLITE, check

FULL = "--full" in sys.argv
STATEMENTS = 400
TYPES = ["INTEGER", "INT", "REAL", "FLOAT", "TEXT", "VARCHAR(8)", "NUMERIC", "DECIMAL(5,2)", "BLOB", "", "BOOLEAN", "DOUBLE PRECISION"]
LITERALS = """0 1 2 3 -1 7 2.0 2.5 -0.0 0.1 1e3 1e100 -1e-5 100000 9007199254740993 9007199254740992.0 9223372036854775807 -9223372036854775808
    4611686018427387904 1.7976931348623157e308 9e999 -9e999 5e-324 1.2345678901234567890123 146116860184273879043038 0.00000000000000000000012345678901234567890123 1e15 1e16 123456789012345678 0.000123 true false NULL NULL NULL
    '' 'a' 'A' 'b' 'ab' 'aB ' 'a  ' ' a' '1' '2.0' ' 3 ' '1e3' '-1' '+7' '.5' '5.' '12abc' '0x10' '1e' '1e400' '9223372036854775807' '9223372036854775808' '146116860184273879043038'
    'é' 'É' '北京' 'a%' '_b' '%' '*' '[a-c]' '''' 'null' 'Inf' X'' X'31' X'61' X'6162' X'312E35'""".split()
LITERALS = [text for text in re.findall(r"X?'(?:[^']|'')*'|\S+", " ".join(LITERALS))]
FUNCTIONS = """coalesce:2 coalesce:3 concat:2 concat_ws:3 glob:2 hex:1 ifnull:2 iif:2 iif:3 instr:2 length:1 like:2 lower:1 ltrim:1
    ltrim:2 max:2 max:3 min:2 min:3 nullif:2 octet_length:1 quote:1 replace:3 round:1 round:2 rtrim:1 rtrim:2 sign:1 trim:1 trim:2 typeof:1
    unicode:1 upper:1""".split()
COLUMNS = ["a", "b", "c", "d"]
DUMP = "SELECT rowid, typeof(a), a, typeof(b), b, typeof(c), c, typeof(d), d, quote(a), quote(b), quote(c), quote(d) FROM t"


class Writer:
    """Writes random SQL for one table."""

    def __init__(self, seed):
        self.rng = random.Random(seed)
        self.has_key = self.rng.random() < 0.5
        self.values = [*COLUMNS, *COLUMNS, "rowid", *(["id"] if self.has_key else []), *LITERALS]

    def literal(self):
        kind = self.rng.random()
        if kind < 0.7:
            return self.rng.choice(LITERALS)
        if kind < 0.8:
            return str(self.rng.randint(-20, 20))
        number = struct.unpack("d", self.rng.randbytes(8))[0] if kind < 0.9 else self.rng.choice([1, 1e3, 1e9, 1e-3]) * self.rng.randint(-(10**6), 10**6) / 1000
        return repr(number) if abs(number) < 1e308 else "0.5"

    def expression(self, size):
        """An expression of the generator for the parser, with more kinds of values and with functions."""
        while True:
            compare_parser.VALUES[:] = [self.small() for _ in range(12)]
            text = compare_parser.expression(self.rng, size)
            # SQLite reads `x IN ()` as the word false. So it forgets a COLLATE in x, and `IS false` has a special meaning.
            if "IN ()" not in text or not re.search(r"\bIS\b|COLLATE", text):
                return text

    def without_errors(self, write):
        """A part of a change without what `is_known` excuses, because the tables would not be the same after it."""
        while re.search("ESCAPE|substr", text := write()):
            pass
        return text

    def small(self):
        kind = self.rng.random()
        if kind < 0.35:
            return self.rng.choice(self.values[:9])
        if kind < 0.65:
            return self.literal()
        if kind < 0.72:
            return f"CAST({self.small()} AS {self.rng.choice(TYPES[:-1])})"
        if kind < 0.77:
            return f"({self.small()} COLLATE {self.rng.choice(['BINARY', 'NOCASE', 'RTRIM'])})"
        if kind < 0.79:
            return self.rng.choice([
                # A text with a zero byte, or one that is not UTF-8, is not a goal of bqlite.
                f"char(65 + coalesce({self.small()}, 0) % 30, 233)",
                # SQLite may compute a constant before the first row, or skip it, so an overflow would not be the same.
                f"abs(nullif({self.small()}, -9223372036854775808))",
                f"hex(unhex({self.small()}, {self.small()}))",
                # sqlite3 3.54 cuts places to 32 bits and returns NULL for an empty blob. SQLite 3.56 does not, and bqlite follows it.
                f"substr(coalesce(nullif({self.small()}, X''), 'text'), ({self.small()}) % 9{self.rng.choice(['', f', ({self.small()}) % 9'])})",
            ])
        name, count = self.rng.choice(FUNCTIONS).split(":")
        return f"{name}({', '.join(self.small() for _ in range(int(count)))})"

    def create(self):
        columns = ["id INTEGER PRIMARY KEY"] if self.has_key else []
        for name in COLUMNS:
            default = f" DEFAULT {self.rng.choice(['5', '-1.5', repr('x'), 'NULL', '2.0'])}" if self.rng.random() < 0.3 else ""
            collation = f" COLLATE {self.rng.choice(['NOCASE', 'RTRIM', 'BINARY'])}" if self.rng.random() < 0.4 else ""
            columns.append(f"{name} {self.rng.choice(TYPES)}{default}{collation}")
        return f"CREATE TABLE t({', '.join(columns)})"

    def where(self):
        kind = self.rng.random()
        if kind < 0.25:
            return ""
        if kind < 0.55:
            key = self.rng.choice(["rowid", "id" if self.has_key else "oid"])
            bound = lambda: self.rng.choice([str(self.rng.randint(-5, 60)), str(self.rng.randint(-5, 60)), f"{self.rng.randint(0, 60)}.5", self.literal()])
            test = self.rng.choice([f"{key} {self.rng.choice(['=', '<', '<=', '>', '>=', 'IS', '<>'])} {bound()}", f"{bound()} {self.rng.choice(['=', '<', '<=', '>', '>='])} {key}", f"{key} BETWEEN {bound()} AND {bound()}", f"{key} IN ({bound()}, {bound()})"])
            return f" WHERE {test}" + (f" AND ({self.expression(3)})" if self.rng.random() < 0.4 else "")
        return f" WHERE {self.expression(self.rng.randint(1, 5))}"

    def select(self):
        distinct = self.rng.random() < 0.25
        results = [self.expression(self.rng.randint(0, 5)) for _ in range(self.rng.randint(1, 3))]
        text = f"SELECT {'DISTINCT ' if distinct else ''}{', '.join(f'{e} AS x{i}' for i, e in enumerate(results))} FROM t{self.where()}"
        if self.rng.random() < 0.5:
            terms = []
            for _ in range(self.rng.randint(1, 3)):
                # SQLite turns `1.5 NOTNULL` into 1, and that is the number of a column then. In a function, it is not.
                term = self.rng.choice([str(self.rng.randint(1, len(results))), f"x{self.rng.randrange(len(results))}", f"coalesce({self.expression(2)}, NULL)", self.rng.choice(COLUMNS)])
                term += self.rng.choice(["", "", f" COLLATE {self.rng.choice(['NOCASE', 'RTRIM', 'BINARY'])}"])
                terms.append(term + self.rng.choice(["", " ASC", " DESC"]) + self.rng.choice(["", "", " NULLS FIRST", " NULLS LAST"]))
            # Without a last term that tells all rows apart, sqlite3 orders equal rows as it likes.
            terms += [str(i + 1) for i in range(len(results))] if distinct else ["rowid"]
            text += f" ORDER BY {', '.join(terms)}"
        if self.rng.random() < 0.3:
            text += f" LIMIT {self.rng.choice([0, 1, 3, 10, -1, repr('2'), 2.0])}" + self.rng.choice(["", " OFFSET 2", " OFFSET -1"])
        return text

    def insert(self):
        columns = [name for name in self.rng.sample(COLUMNS, self.rng.randint(1, 4))]
        if self.rng.random() < 0.3:
            columns.append(self.rng.choice(["rowid", "id" if self.has_key else "_rowid_"]))
        # sqlite3 looks for a random free rowid after the largest one, and bqlite refuses. So the largest one is not here.
        rowids = ["NULL", str(self.rng.randint(-5, 200)), "NULL", str(self.rng.randint(200, 300)), "'12'", "3.0", "1e3", "2.5", "'x'", "X'31'"]
        value = lambda name: self.literal() if name in COLUMNS else self.rng.choice(rowids)
        if self.rng.random() < 0.05:
            return "INSERT INTO t DEFAULT VALUES"
        if self.rng.random() < 0.05:
            return f"INSERT INTO t({', '.join(COLUMNS)}) SELECT d, c, b, a FROM t WHERE rowid < 20 ORDER BY rowid LIMIT 5"
        return f"INSERT INTO t({', '.join(columns)}) VALUES " + ", ".join(f"({', '.join(map(value, columns))})" for _ in range(self.rng.randint(1, 4)))

    def update(self):
        names = self.rng.sample(COLUMNS, self.rng.randint(1, 2))
        changes = [f"{name} = {self.without_errors(lambda: self.expression(2))}" for name in names]
        if self.rng.random() < 0.3:
            changes.append(self.rng.choice(["rowid = rowid + 1000", "rowid = rowid - 1", "rowid = 7", "rowid = -rowid"]))
        return f"UPDATE t SET {', '.join(changes)}{self.without_errors(self.where)}"

    def statements(self):
        yield self.create()
        for _ in range(4):
            yield self.insert()
        # Most statements share a transaction, because each commit waits for the disk.
        yield "BEGIN"
        for _ in range(8):
            yield self.insert()
        for number in range(STATEMENTS):
            if number == STATEMENTS // 2:
                yield from ["COMMIT", self.update(), "BEGIN IMMEDIATE"]
            kind = self.rng.random()
            if kind < 0.72:
                yield self.select()
            elif kind < 0.84:
                yield from [self.insert(), DUMP]
            elif kind < 0.92:
                yield from [self.update(), DUMP]
            elif kind < 0.94:
                yield from [f"DELETE FROM t WHERE rowid = {self.rng.randint(1, 40)}", DUMP]
            elif kind < 0.95:
                yield from [f"DELETE FROM t{self.without_errors(self.where)}", DUMP]
            elif kind < 0.952:
                yield from ["ROLLBACK", "BEGIN"]
            else:
                yield f"SELECT {', '.join(self.literal() + ', quote(' + self.literal() + ')' for _ in range(6))}"
        yield "COMMIT"


def run(command, statements):
    """Returns the bytes that each statement printed, and the errors by the number of their statement."""
    text = "\n".join(f"{sql};\nSELECT '=== {number}';" for number, sql in enumerate(statements))
    done = subprocess.run(command, input=f".nullvalue NULL\n{text}".encode(), capture_output=True, timeout=600)
    check(done.returncode in (0, 1), "a program stopped", command, done.stderr[-2000:])
    parts = re.split(rb"(?:\A|(?<=\n))=== \d+\n", done.stdout)
    check(len(parts) == len(statements) + 1, "a program did not answer everything", command, done.stderr[-2000:])
    errors = {(int(line) - 2) // 2: reason for line, reason in re.findall(r"error near line (\d+): (.*)", done.stderr.decode(), re.IGNORECASE)}
    return parts, errors


def is_known(reason, wanted):
    """Whether a query is refused, or not refused, for a reason that does not matter."""
    # They may skip different parts of `x AND y`, and rows that LIMIT hides, and so miss the wrong ESCAPE in them.
    return "ESCAPE" in f"{reason}{wanted}" or "not UTF-8" in f"{reason}"


def compare(folder, seed):
    ours, theirs = folder / f"{seed}.db", folder / f"{seed}-sqlite.db"
    subprocess.run([programs.bqlite, "create", str(folder), ours.name], check=True, capture_output=True)
    bqlite_shell, sqlite_shell = [programs.bqlite, "shell"], [part for part in SQLITE if part != "-bail"]
    statements = [*Writer(seed).statements(), DUMP]
    one, our_errors = run([*bqlite_shell, str(ours)], statements)
    other, their_errors = run([*sqlite_shell, str(theirs)], statements)
    counts = collections.Counter(statements=len(statements))
    for number, sql in enumerate(statements):
        reason, wanted = our_errors.get(number), their_errors.get(number)
        if sql.startswith("SELECT") and is_known(reason, wanted):
            counts["not compared"] += 1
            continue
        same = one[number] == other[number] and (reason is None) == (wanted is None)
        check(same, f"seed {seed}, statement {number}", statements[0], sql, f"bqlite:  {one[number][-1500:]} {reason}", f"sqlite3: {other[number][-1500:]} {wanted}")
        counts["refused by both"] += reason is not None
        counts["printed bytes"] += len(one[number])
    # Each program reads the file of the other.
    rows = other[-2]
    for shell, db in ((bqlite_shell, theirs), (sqlite_shell, ours)):
        check(run([*shell, str(db)], [DUMP])[0][0] == rows, f"seed {seed}: the file has other rows", shell, db)
    check(programs.sqlite(ours, "PRAGMA integrity_check;") == ["ok"], f"seed {seed}: sqlite3 finds damage")
    return counts


def compare_reals(folder, seed, count):
    """Random reals of all sizes must print the same digits."""
    rng = random.Random(f"reals {seed}")
    reals = []
    for _ in range(count):
        reals += [rng.uniform(-1000, 1000), rng.randint(-(10**9), 10**9) / 10 ** rng.randint(0, 8), rng.random() * 10.0 ** rng.randint(-25, 25)]
        bits = struct.unpack("d", rng.randbytes(8))[0]
        reals += [bits] if abs(bits) < 1e308 else []
    queries = [f"SELECT {real!r}, round({real!r}, {rng.randint(0, 9)}), CAST({real!r} AS INTEGER), CAST({real!r} AS TEXT) + 0 = {real!r}" for real in reals]
    db = folder / f"reals {seed}.db"
    subprocess.run([programs.bqlite, "create", str(folder), db.name], check=True, capture_output=True)
    one, _ = run([programs.bqlite, "shell", str(db)], queries)
    other, _ = run([*SQLITE, ":memory:"], queries)
    for sql, a, b in zip(queries, one, other):
        check(a == b, sql, a, b)
    return collections.Counter({"random reals": len(reals)})


def main():
    started = time.monotonic()
    rounds = 5000 if FULL else 150
    with tempfile.TemporaryDirectory() as name:
        folder = pathlib.Path(name)
        programs.build(folder)
        jobs = [(compare_reals, folder, seed, 2000) for seed in range(rounds // 25)] + [(compare, folder, seed) for seed in range(rounds)]
        counts = sum(programs.run_together(jobs), collections.Counter())
    check(counts["not compared"] < counts["statements"] / 50, "too many queries are not compared", counts)
    for what, count in counts.items():
        print(f"  {what}: {count:,}")
    print(f"compare_sql: bqlite and sqlite3 give the same answers for {rounds} random tables ({time.monotonic() - started:.0f} s)")


if __name__ == "__main__":
    main()
