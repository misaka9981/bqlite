"""Gives the same random SQL to bqlite and sqlite3. Exits with 1 at the first difference.

Each file has a table with random columns, and then queries and changes on it. Many changes have RETURNING, and many INSERTs
have ON CONFLICT clauses. Both programs must print the same bytes
and refuse the same statements. At the end, each one must read the same rows from the file of the other.

Most tables have random indexes. Then sqlite3 gets NOT INDEXED after each table, so its answers come from the table alone.
bqlite answers twice: with NOT INDEXED, and with its indexes. Then it has no statistics, right ones, or random wrong ones,
which may only change the plans. The script counts how many queries really used an index.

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

# What the changes must do sometimes. See `kinds_of`.
KINDS = ("INSERT shows a row", "UPDATE shows a row", "DELETE shows a row", "a query in RETURNING", "DO NOTHING skips a row", "DO UPDATE changes a row", "DO UPDATE changes a row with the key of an index", "DO UPDATE skips a row")


class Writer:
    """Writes random SQL for one table."""

    def __init__(self, seed):
        self.rng = random.Random(seed)
        self.has_key = self.rng.random() < 0.5
        self.indexes, self.partial = [], []
        if seed % 4:
            self.indexes = [self.index(number) for number in range(self.rng.randint(1, 5))]
        # An UPDATE that takes the rows in another order can break a unique index at another row, or not at all.
        self.table = "t NOT INDEXED" if self.indexes else "t"
        self.values = [*COLUMNS, *COLUMNS, "rowid", *(["id"] if self.has_key else []), *LITERALS]
        # What ON CONFLICT can name.
        unique = [text.split(" ON t")[1] for text in self.indexes if "UNIQUE" in text]
        self.targets = [*unique, *unique, *unique, "(id)" if self.has_key else "(rowid)", "(rowid)", ""]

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

    def index(self, number):
        columns = self.rng.sample([*COLUMNS, *(["id"] if self.has_key else [])], self.rng.choice([1, 1, 2, 2, 3]))
        parts = [name + self.rng.choice(["", "", " COLLATE NOCASE", " COLLATE BINARY", " COLLATE RTRIM"]) + self.rng.choice(["", " DESC"]) for name in columns]
        where = ""
        if self.rng.random() < 0.25:
            name = self.rng.choice(COLUMNS)
            conditions = self.rng.choice([[f"{name} IS NOT NULL"], [f"{name} IS NOT NULL"], [f"{name} > 1"], [f"{name} < 'b'", f"{self.rng.choice(COLUMNS)} IS NOT NULL"], [f"{name} IN (1, 2, 'a')"]])
            self.partial += conditions
            where = f" WHERE {' AND '.join(conditions)}"
        return f"CREATE {self.rng.choice(['UNIQUE ', '', '', '', '', ''])}INDEX i{number} ON t({', '.join(parts)}){where}"

    def simple_condition(self):
        """A condition that an index can often use."""
        name = self.rng.choice([*COLUMNS, *COLUMNS, "rowid"])
        column = name + self.rng.choice(["", "", "", "", " COLLATE NOCASE", " COLLATE BINARY", " COLLATE RTRIM"])
        value = lambda: self.rng.choice([self.literal(), self.literal(), str(self.rng.randint(-1, 3)), repr(self.rng.choice("aAbB")), f"CAST({self.literal()} AS {self.rng.choice(TYPES[:-1])})"])
        kinds = [lambda: f"{column} {self.rng.choice(['=', '=', '=', 'IS', '<', '<=', '>', '>=', '<>'])} {value()}"] * 5
        kinds += [lambda: f"{value()} {self.rng.choice(['=', '<', '<=', '>', '>='])} {column}", lambda: f"{column} BETWEEN {value()} AND {value()}", lambda: f"{column} IS NOT NULL"]
        kinds += [lambda: f"{column} IN ({', '.join(value() for _ in range(self.rng.randint(1, 5)))})"] * 2
        kinds += [lambda: f"{column} IN (SELECT {self.rng.choice(COLUMNS)} FROM {self.table} WHERE rowid < {self.rng.randint(0, 9)})"]
        kinds += [lambda: self.rng.choice(self.partial)] * 3 if self.partial else []
        return self.rng.choice(kinds)()

    def search(self):
        """A query for which an index can find the rows, or give their order."""
        where = f" WHERE {' AND '.join(self.simple_condition() for _ in range(self.rng.choice([1, 1, 2, 2, 3, 4])))}" if self.rng.random() < 0.85 else ""
        kind = self.rng.random()
        if kind < 0.15:
            # Equal texts can look different, and any of them is a right answer.
            best = lambda: f"lower(rtrim({self.rng.choice(['min', 'max'])}({self.rng.choice([*COLUMNS, 'rowid'])}{self.rng.choice(['', '', ' COLLATE NOCASE'])})))"
            return f"SELECT {', '.join(best() for _ in range(self.rng.choice([1, 1, 1, 2])))} FROM {self.table}{where}"
        if kind < 0.3:
            names = self.rng.sample(COLUMNS, self.rng.randint(1, 2))
            order = f" ORDER BY {names[0]}{self.rng.choice(['', ' DESC', ' NULLS LAST'])}, {names[-1]}, 1" if self.rng.random() < 0.5 else ""
            return f"SELECT count(*), total(rowid), lower(rtrim({names[0]})) FROM {self.table}{where} GROUP BY {', '.join(names)}{order}"
        columns = self.rng.sample(COLUMNS, self.rng.randint(1, 3)) + self.rng.choice([[], ["rowid"]])
        text = f"SELECT {', '.join(f'quote({name})' for name in columns)} FROM {self.table}{where}"
        if self.rng.random() < 0.3:
            return text
        terms = [name + self.rng.choice(["", "", "", " COLLATE NOCASE", " COLLATE RTRIM"]) for name in self.rng.sample(COLUMNS, self.rng.randint(0, 2))]
        # Often the same direction for all, so that an index can have it.
        same = self.rng.choice(["", " DESC", None])
        direction = lambda: self.rng.choice(["", " DESC", " DESC NULLS FIRST", " NULLS LAST"]) if same is None else same
        text += f" ORDER BY {', '.join(term + direction() for term in [*terms, 'rowid'])}"
        return text + self.rng.choice(["", " LIMIT 3", " LIMIT 5 OFFSET 2"])

    def like(self):
        """Texts and patterns whose parts almost fit."""
        parts = ["a", "A", "b", "ab", " ", "é", "É", "北", "京", "😀", "1", ".", "%", "%", "%", "_", "_", "!", "!%", "!_", "北%"]
        text = lambda most: "".join(self.rng.choice(parts) for _ in range(self.rng.randint(0, most)))
        tests = []
        for _ in range(6):
            value = self.rng.choice([*COLUMNS, self.literal(), f"'{text(8)}'", f"'{text(8)}'", f"'{text(8)}'", f"{self.rng.choice(COLUMNS)} || '{text(3)}'"])
            tests.append(f"{value} {self.rng.choice(['LIKE', 'LIKE', 'LIKE', 'NOT LIKE', 'GLOB'])} '{text(6)}'")
            if "GLOB" not in tests[-1] and self.rng.random() < 0.5:
                tests[-1] += f" ESCAPE {self.rng.choice(['NULL', *map(repr, '!!%_a北')])}"
        return f"SELECT {', '.join(tests)} FROM {self.table}"

    def where(self):
        kind = self.rng.random()
        if self.indexes and kind < 0.15:
            return f" WHERE {self.simple_condition()} AND {self.simple_condition()}"
        if kind < 0.25:
            return ""
        if kind < 0.55:
            key = self.rng.choice(["rowid", "id" if self.has_key else "oid"])
            bound = lambda: self.rng.choice([str(self.rng.randint(-5, 60)), str(self.rng.randint(-5, 60)), f"{self.rng.randint(0, 60)}.5", self.literal()])
            test = self.rng.choice([f"{key} {self.rng.choice(['=', '<', '<=', '>', '>=', 'IS', '<>'])} {bound()}", f"{bound()} {self.rng.choice(['=', '<', '<=', '>', '>='])} {key}", f"{key} BETWEEN {bound()} AND {bound()}", f"{key} IN ({bound()}, {bound()})"])
            return f" WHERE {test}" + (f" AND ({self.expression(3)})" if self.rng.random() < 0.4 else "")
        return f" WHERE {self.expression(self.rng.randint(1, 5))}"

    def select(self):
        if self.rng.random() < 0.05:
            return self.like()
        if self.indexes and self.rng.random() < 0.6:
            return self.search()
        # Of equal values that look different, DISTINCT keeps the one that comes first, and an index can change which one that is.
        distinct = not self.indexes and self.rng.random() < 0.25
        results = [self.expression(self.rng.randint(0, 5)) for _ in range(self.rng.randint(1, 3))]
        text = f"SELECT {'DISTINCT ' if distinct else ''}{', '.join(f'{e} AS x{i}' for i, e in enumerate(results))} FROM {self.table}{self.where()}"
        limit = self.rng.random() < 0.3
        if self.rng.random() < 0.5 or limit and self.indexes:
            terms = []
            for _ in range(self.rng.randint(1, 3)):
                # SQLite turns `1.5 NOTNULL` into 1, and that is the number of a column then. In a function, it is not.
                term = self.rng.choice([str(self.rng.randint(1, len(results))), f"x{self.rng.randrange(len(results))}", f"coalesce({self.expression(2)}, NULL)", self.rng.choice(COLUMNS)])
                term += self.rng.choice(["", "", f" COLLATE {self.rng.choice(['NOCASE', 'RTRIM', 'BINARY'])}"])
                terms.append(term + self.rng.choice(["", " ASC", " DESC"]) + self.rng.choice(["", "", " NULLS FIRST", " NULLS LAST"]))
            # Without a last term that tells all rows apart, sqlite3 orders equal rows as it likes.
            terms += [str(i + 1) for i in range(len(results))] if distinct else ["rowid"]
            text += f" ORDER BY {', '.join(terms)}"
        if limit:
            text += f" LIMIT {self.rng.choice([0, 1, 3, 10, -1, repr('2'), 2.0])}" + self.rng.choice(["", " OFFSET 2", " OFFSET -1"])
        return text

    def returning(self):
        if self.rng.random() < 0.5:
            return ""
        result = lambda: self.rng.choice([
            "*", "rowid", f"t.{self.rng.choice(COLUMNS)} AS x", f"typeof({self.rng.choice(COLUMNS)})",
            self.without_errors(lambda: self.expression(2)), self.without_errors(lambda: self.expression(3)),
            f"(SELECT count(*) FROM {self.table} WHERE {self.simple_condition()})", "(SELECT count(*) FROM t AS o NOT INDEXED WHERE o.rowid <= t.rowid)",
        ])  # fmt: skip
        return f" RETURNING {', '.join(result() for _ in range(self.rng.randint(1, 3)))}"

    def on_conflict(self):
        """Perhaps some ON CONFLICT clauses. Only the last one can have no target."""
        targets = self.rng.sample(self.targets, self.rng.choice([0, 1, 1, 2]))
        return "".join(f" ON CONFLICT {target}{self.outcome()}" for target in sorted(targets, key=lambda target: target == ""))

    def outcome(self):
        if self.rng.random() < 0.25:
            return " DO NOTHING"
        values = self.values
        self.values = [*COLUMNS, *(f"excluded.{name}" for name in [*COLUMNS, "rowid"]), *values[9:]]
        new = lambda name: self.rng.choice([f"excluded.{name}", f"typeof(excluded.{self.rng.choice(COLUMNS)})", self.without_errors(lambda: self.expression(2))])
        changes = [f"{name} = {new(name)}" for name in self.rng.sample(COLUMNS, self.rng.randint(1, 2))]
        where = f" WHERE {self.without_errors(lambda: self.expression(2))}" if self.rng.random() < 0.4 else ""
        self.values = values
        return f" DO UPDATE SET {', '.join(changes)}{where}"

    def insert(self):
        columns = [name for name in self.rng.sample(COLUMNS, self.rng.randint(1, 4))]
        if self.rng.random() < 0.3:
            columns.append(self.rng.choice(["rowid", "id" if self.has_key else "_rowid_"]))
        # sqlite3 looks for a random free rowid after the largest one, and bqlite refuses. So the largest one is not here.
        rowids = ["NULL", str(self.rng.randint(-5, 200)), "NULL", str(self.rng.randint(200, 300)), "'12'", "3.0", "1e3", "2.5", "'x'", "X'31'"]
        if clauses := self.on_conflict():
            # Often a rowid that is there already. After a wrong rowid, sqlite3 would keep the rows before it, if no rule can end in ABORT.
            # And if a column were not given, `excluded` of sqlite3 has its default with the type of the column, but not in the first row.
            columns = [*COLUMNS, "rowid"]
            rowids = ["NULL", "'12'", "3.0", *(str(self.rng.randint(1, 40)) for _ in range(6))]
        value = lambda name: self.literal() if name in COLUMNS else self.rng.choice(rowids)
        if self.rng.random() < 0.05:
            return f"INSERT INTO t DEFAULT VALUES{self.returning()}"
        if self.rng.random() < 0.05:
            return f"INSERT INTO t({', '.join(COLUMNS)}) SELECT d, c, b, a FROM {self.table} WHERE rowid < 20 ORDER BY rowid LIMIT 5{clauses}{self.returning()}"
        rows = ", ".join(f"({', '.join(map(value, columns))})" for _ in range(self.rng.randint(1, 4)))
        return f"INSERT INTO t({', '.join(columns)}) VALUES {rows}{clauses}{self.returning()}"

    def update(self):
        names = self.rng.sample(COLUMNS, self.rng.randint(1, 2))
        changes = [f"{name} = {self.without_errors(lambda: self.expression(2))}" for name in names]
        if self.rng.random() < 0.3:
            changes.append(self.rng.choice(["rowid = rowid + 1000", "rowid = rowid - 1", "rowid = 7", "rowid = -rowid"]))
        return f"UPDATE {self.table} SET {', '.join(changes)}{self.without_errors(self.where)}{self.returning()}"

    def statements(self):
        # Most statements share a transaction, because each commit waits for the disk.
        yield "BEGIN"
        yield self.create()
        yield from self.indexes
        yield self.insert()
        yield from ["COMMIT", "BEGIN"]
        for _ in range(11):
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
                yield from [f"DELETE FROM {self.table} WHERE rowid = {self.rng.randint(1, 40)}{self.returning()}", DUMP]
            elif kind < 0.95:
                yield from [f"DELETE FROM {self.table}{self.without_errors(self.where)}{self.returning()}", DUMP]
            elif kind < 0.952:
                yield from ["ROLLBACK", "BEGIN"]
            else:
                yield f"SELECT {', '.join(self.literal() + ', quote(' + self.literal() + ')' for _ in range(6))}"
        yield "COMMIT"


def run(command, statements, concurrent=False, joins=""):
    """Returns the bytes that each statement printed, and the errors by the number of their statement. `joins` tells bqlite
    how to join: see `programs.settings`."""
    text = "\n".join(f"{sql};\nSELECT '=== {number}';" for number, sql in enumerate(statements))
    if command[0] == programs.bqlite:
        text = programs.for_bqlite(text, concurrent)
    done = subprocess.run(command, input=f".nullvalue NULL\n{text}".encode(), capture_output=True, timeout=600, env=programs.settings(text, joins))
    check(done.returncode in (0, 1), "a program stopped", command, joins, done.stderr[-2000:])
    parts = re.split(rb"(?:\A|(?<=\n))=== \d+\n", done.stdout)
    check(len(parts) == len(statements) + 1, "a program did not answer everything", command, done.stderr[-2000:])
    errors = {(int(line) - 2) // 2: reason for line, reason in re.findall(r"error near line (\d+): (.*)", done.stderr.decode(), re.IGNORECASE)}
    return parts, errors


def is_known(reason, wanted):
    """Whether a query is refused, or not refused, for a reason that does not matter."""
    # They may skip different parts of `x AND y`, and rows that LIMIT hides, and so miss the wrong ESCAPE in them.
    return "ESCAPE" in f"{reason}{wanted}" or "not UTF-8" in f"{reason}"


def same_look(printed):
    """The rows, with 2 for 2.0, all digits for 2.5e+18, and one kind of zero."""
    text = re.sub(r"-?\d\.\d+e\+1[5-8]\b", lambda found: str(int(float(found[0]))), printed.decode())
    text = re.sub(r"(?<![\w.])(-?\d+)\.0(?![\d.e])", r"\1", text)
    return re.sub(r"(?<![\w.])-0(?![\w.])", "0", text).split("\n")


def kinds_of(sql, printed, before, after):
    """What a change with RETURNING or ON CONFLICT did. `before` and `after` are what `DUMP` printed."""
    if printed:
        yield from [f"{sql[:6]} shows a row", *(["a query in RETURNING"] if "(SELECT count" in sql.split(" RETURNING ")[1] else [])]
    clauses = sql.split(" RETURNING ")[0].split(" ON CONFLICT ")[1:]
    before, after = ({line.split(b"|")[0]: line for line in dump.splitlines()} for dump in (before, after))
    changed = any(line != after.get(rowid) for rowid, line in before.items())
    if len(clauses) == 1 and before == after:
        yield "DO NOTHING skips a row" if "DO NOTHING" in clauses[0] else "DO UPDATE skips a row"
    if clauses and changed:
        yield "DO UPDATE changes a row"
        if len(clauses) == 1 and not clauses[0].startswith(("DO", " DO", "(rowid)", "(id)")):
            yield "DO UPDATE changes a row with the key of an index"


def plans(db, queries):
    """Counts what bqlite does for the queries."""
    texts, _ = run([programs.bqlite, "shell", str(db)], [f"EXPLAIN {sql}" for sql in queries])
    counts = collections.Counter()
    for sql, text in zip(queries, texts):
        text = text.decode()
        search = re.search(r"\bwith the index i\d", text)
        counts["queries with indexes there"] += 1
        counts["search in an index"] += bool(search)
        counts["search with IN in an index"] += bool(search) and " IN (" in sql
        counts["all entries of an index in order"] += "all entries of the index" in text
        counts["the index is enough"] += "without reading the table" in text
        counts["backward in an index"] += bool(re.search(r"the index i\d.*, backward", text))
        counts["ORDER BY without a sort"] += "ORDER BY" in sql and "the index i" in text and "sort by" not in text
        counts["GROUP BY without a sort"] += "GROUP BY" in sql and "the index i" in text and "sort by" not in text
        counts["min or max from one entry"] += "stop at the first value" in text
    return counts


def compare(folder, seed):
    """With indexes, one file of bqlite uses them, and the others get NOT INDEXED."""
    writer = Writer(seed)
    statements = [*writer.statements(), DUMP]
    theirs = folder / f"{seed}-sqlite.db"
    other = run([*[part for part in SQLITE if part != "-bail"], str(theirs)], statements)
    counts = collections.Counter()
    for indexed in [False, True] if writer.indexes else [False]:
        ours = folder / f"{seed}-{indexed}.db"
        programs.create(ours)
        # Half of the files have a write-ahead log, and half of these get concurrent transactions. The answers must not depend on it.
        programs.use_wal(ours, always=seed % 2 == 0)
        texts = [sql.replace(" NOT INDEXED", "") for sql in statements] if indexed else statements
        given = programs.with_statistics(seed, texts) if indexed else texts
        counts += compare_answers(ours, theirs, seed, texts, other, bool(writer.indexes), given)
        if indexed:
            counts += plans(ours, [sql for sql in texts if sql.startswith("SELECT") and "FROM t" in sql and sql != DUMP])
    return counts


def compare_answers(ours, theirs, seed, statements, answers, any_order, given):
    """bqlite gets `given`: the same statements, but some have statistics before them."""
    bqlite_shell, sqlite_shell = [programs.bqlite, "shell"], [part for part in SQLITE if part != "-bail"]
    one, our_errors = run([*bqlite_shell, str(ours)], given, concurrent=seed % 4 == 0)
    other, their_errors = answers
    counts = collections.Counter(statements=len(statements))
    for number, sql in enumerate(statements):
        reason, wanted = our_errors.get(number), their_errors.get(number)
        if sql.startswith("SELECT") and is_known(reason, wanted):
            counts["not compared"] += 1
            continue
        a, b = one[number], other[number]
        if any_order and sql.startswith("SELECT") and "ORDER BY" not in sql:
            a, b = sorted(a.split(b"\n")), sorted(b.split(b"\n"))
        if sql.startswith("SELECT") and "lower(rtrim(" in sql:
            a, b = (same_look(x if isinstance(x, bytes) else b"\n".join(x)) for x in (a, b))
            if "ORDER BY" not in sql:
                a, b = sorted(a), sorted(b)
        if a != b and re.match("(INSERT|UPDATE) .* RETURNING ", sql) and same_look(a) == same_look(b):
            # After RETURNING, sqlite3 shows the 5.0 of a REAL column as 5, if the column is in a CASE or a function.
            counts["a real number that sqlite3 shows as an integer"] += 1
            a = b
        same = a == b and (reason is None) == (wanted is None)
        check(same, f"seed {seed}, statement {number}", *[text for text in given if text.startswith(("CREATE", "ANALYZE"))], sql, f"bqlite:  {one[number][-1500:]} {reason}", f"sqlite3: {other[number][-1500:]} {wanted}")
        counts["refused by both"] += reason is not None
        if statements[number + 1 : number + 2] == [DUMP] and sql != DUMP and reason is None and re.search(" RETURNING | ON CONFLICT ", sql):
            before = max((i for i in range(number) if statements[i] == DUMP), default=None)
            if before and "ROLLBACK" not in statements[before:number]:
                counts.update(kinds_of(sql, a, one[before], one[number + 1]))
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
    programs.create(db)
    one, _ = run([programs.bqlite, "shell", str(db)], queries)
    other, _ = run([*SQLITE, ":memory:"], queries)
    for sql, a, b in zip(queries, one, other):
        check(a == b, sql, a, b)
    return collections.Counter({"random reals": len(reals)})


def main():
    started = time.monotonic()
    rounds = 5000 if FULL else 100
    with tempfile.TemporaryDirectory() as name:
        folder = pathlib.Path(name)
        programs.build(folder, syncs=False)
        jobs = [(compare_reals, folder, seed, 2000) for seed in range(rounds // 25)] + [(compare, folder, seed) for seed in range(rounds)]
        counts = sum(programs.run_together(jobs), collections.Counter())
    check(counts["not compared"] < counts["statements"] / 50, "too many queries are not compared", counts)
    check(counts["a real number that sqlite3 shows as an integer"] < counts["INSERT shows a row"] / 50, "too many rows only look the same", counts)
    check(counts["search in an index"] > counts["queries with indexes there"] / 10, "too few queries use an index", counts)
    for what in ("search with IN in an index", "all entries of an index in order", "the index is enough", "backward in an index", "ORDER BY without a sort", "GROUP BY without a sort", "min or max from one entry"):
        check(counts[what] > counts["queries with indexes there"] / 400, f"too few queries: {what}", counts)
    for what in KINDS:
        check(counts[what] > rounds / 10, f"this hardly ever happens: {what}", counts)
    for what, count in counts.items():
        print(f"  {what}: {count:,}")
    print(f"compare_sql: bqlite and sqlite3 give the same answers for {rounds} random tables ({time.monotonic() - started:.0f} s)")


if __name__ == "__main__":
    main()
