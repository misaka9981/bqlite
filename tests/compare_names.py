"""Gives the same random queries with WITH, recursive WITH, and views to bqlite and sqlite3. Exits with 1 at the first difference.

The queries are those of compare_queries.py, but in FROM there can also be a view, or a name of a WITH, and each query inside
another one can have its own WITH. Views read other views. INSERT, UPDATE, and DELETE have a WITH too. Some statements are wrong
on purpose, and then both programs must refuse them for the same reason.

Counting to a million must take no more memory than counting to ten. A part of the files goes to the other program: each one reads the views that the other one made, and SQLite finds no damage.

Run from the repository root: python3 -I tests/compare_names.py [--full]
"""

import collections
import pathlib
import re
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import compare_queries
import compare_tree
import programs
from compare_queries import TABLES, Scope
from compare_sql import run
from programs import SQLITE, check

FULL = "--full" in sys.argv

# How the errors of SQLite and of bqlite begin, or what they contain. None if bqlite says it in other words.
SAME_WORDS = [
    "circular reference: ", "duplicate WITH table name: ", "multiple references to recursive table: ", "multiple recursive references: ", "recursive aggregate queries not supported",
    "because it is a view", "use DROP VIEW to delete view ", "use DROP TABLE to delete table ", "is circularly defined", "views may not be indexed", r"has \d+ values for \d+ columns", r"expected \d+ columns for '\w+' but got \d+",
]

WRONG = [
    "WITH q AS (SELECT * FROM q) SELECT * FROM q", "WITH q AS (SELECT * FROM p), p AS (SELECT a FROM q) SELECT * FROM p", "WITH q AS (SELECT 1 EXCEPT SELECT * FROM q) SELECT * FROM q",
    "WITH q(a) AS (SELECT a, b FROM r) SELECT * FROM q", "WITH q(a, b) AS (SELECT 1 UNION ALL SELECT a + 1 FROM q) SELECT * FROM q", "WITH q AS (SELECT 1), Q AS (SELECT 2) SELECT 3",
    "WITH q(a) AS (SELECT 1 UNION ALL SELECT 1 FROM q JOIN q AS p) SELECT * FROM q", "WITH q(a) AS (SELECT 1 UNION ALL SELECT a + 1 FROM q WHERE a IN (SELECT a FROM q)) SELECT * FROM q",
    "WITH q(a) AS (SELECT 1 UNION ALL SELECT max(a) + 1 FROM q) SELECT * FROM q", "WITH q(a) AS (SELECT 1 UNION ALL SELECT a + 1 FROM q GROUP BY a) SELECT * FROM q",
    "WITH q(a) AS (SELECT 1 UNION ALL SELECT 1, 2 FROM q) SELECT * FROM q", "WITH q(a) AS (SELECT 1 UNION ALL SELECT a + 1 FROM q ORDER BY b) SELECT * FROM q",
    "WITH q(a) AS (SELECT 1 UNION ALL SELECT a + 1 FROM (SELECT * FROM q)) SELECT * FROM q", "WITH q AS (SELECT 1 AS a) SELECT b FROM q", "WITH q AS (SELECT 1 AS a) SELECT rowid FROM q",
    "WITH q AS (SELECT 1 AS a) SELECT * FROM q INDEXED BY i1", "WITH q AS (SELECT 1 AS a) INSERT INTO q VALUES (1)", "WITH q AS (SELECT 1 AS a) SELECT (SELECT a FROM p)",
    "INSERT INTO fine VALUES (1)", "UPDATE fine SET a = 1", "DELETE FROM fine", "DROP TABLE fine", "DROP TABLE IF EXISTS fine", "DROP VIEW r", "DROP VIEW IF EXISTS r", "DROP VIEW nowhere", "CREATE UNIQUE INDEX i99 ON fine(a)",
    "CREATE VIEW fine AS SELECT 1", "CREATE VIEW r AS SELECT 1", "CREATE TABLE fine(a)", "CREATE VIEW sqlite_v AS SELECT 1", "SELECT rowid FROM fine", "SELECT * FROM fine INDEXED BY i1",
    "SELECT * FROM looks", "SELECT * FROM wide", "SELECT * FROM self", "SELECT * FROM lost", "SELECT count(*) FROM r JOIN lost",
    "CREATE VIEW v(a, b)", "WITH q() AS (SELECT 1) SELECT 1", "WITH q AS (DELETE FROM r) SELECT 1", "SELECT 1 UNION WITH q AS (SELECT 1) SELECT * FROM q", "WITH q AS (SELECT 1) CREATE TABLE n(a)",
]
# Views that nobody can read, although CREATE VIEW takes them.
UNREADABLE = ["CREATE VIEW looks AS SELECT nowhere FROM r", "CREATE VIEW wide(a, b) AS SELECT a FROM r", "CREATE VIEW self AS SELECT * FROM again", "CREATE VIEW again AS SELECT * FROM self", "CREATE VIEW lost AS SELECT * FROM gone"]


class Writer(compare_queries.Writer):
    def __init__(self, seed):
        super().__init__(seed + 1_000_000)
        # The names of WITH and the views that a query can read here, with their columns.
        self.readable = {}
        self.views = {}
        self.weights = {}
        # Real tables whose name means something else here.
        self.taken = set()
        # Whether the next query has a WITH already.
        self.has_with = False

    def create(self):
        yield from super().create()
        for number in range(1, 5):
            yield self.view(f"v{number}")
        yield "CREATE VIEW fine AS SELECT a, b FROM r"
        yield from UNREADABLE

    def view(self, name, columns=None):
        # The query inside knows only the tables and the views, and it reads only older ones, so there is no circle.
        self.readable, self.taken = {other: columns for other, columns in self.views.items() if other < name}, set()
        columns = columns or self.rng.sample(["a", "b", "c", "d"], self.rng.randint(1, 3))
        # An ambiguous name in a view would make each query that reads it wrong.
        self.ambiguous, usual = 0, self.ambiguous
        text, listed = self.body(columns, [], 2)
        while self.weight(text) > 7:
            text, listed = self.body(columns, [], 2)
        self.ambiguous = usual
        self.views[name], self.weights[name] = columns, self.weight(text)
        self.readable = dict(self.views)
        return f"CREATE VIEW {self.pick('', 'IF NOT EXISTS ')}{name}{listed} AS {text}"

    def weight(self, text):
        """How many tables this reads, also inside the views. A join of many without a condition can need minutes."""
        return len(re.findall(r" AS x\d+", text)) + sum(self.weights.get(name, 0) for name in re.findall(r"\b(v[1-4]) AS x", text))

    def body(self, columns, outer, depth):
        """A query with these columns, and the list of names that must stand before it."""
        text = self.query(len(columns), outer, depth, columns if (inside := self.chance(0.5)) else ())
        if re.search("UNION|INTERSECT|EXCEPT", text):
            # See `source` in compare_queries.py.
            text += " LIMIT -1"
        elif self.chance(0.15):
            text += f" ORDER BY {', '.join(str(i + 1) + self.binary() for i in range(len(columns)))}{self.pick('', '', ' LIMIT 2')}"
        return text, "" if inside else f"({', '.join(columns)})"

    def source(self, outer, depth):
        if self.readable and self.chance(0.45):
            name, columns = self.pick(*self.readable.items())
            shown = self.name()
            return f"{name} AS {shown}", shown, columns, False
        text, name, columns, real = super().source(outer, depth)
        # A real table whose name is taken now would mean another thing.
        return (text, name, columns, real) if not (real and text.split()[0] in self.taken) else self.source(outer, depth)

    def query(self, width, outer, depth, names=()):
        has_with, self.has_with = self.has_with, False
        if depth > 0 and not has_with and self.chance(0.25):
            readable, taken = dict(self.readable), set(self.taken)
            tables = self.tables(outer, depth)
            text = super().query(width, outer, depth, names)
            self.readable, self.taken = readable, taken
            return tables + text
        return super().query(width, outer, depth, names)

    # --- WITH ---

    def tables(self, outer, depth):
        """The word WITH and its tables. From here on, queries can read them."""
        tables = []
        names = self.rng.sample(["m", "n", "o", "p", "r", "s", "v1"], self.pick(1, 1, 2, 3))
        # Each table can read all others, also those after it. Here they read only those before it, so there is no circle.
        self.taken |= {*names} & {*TABLES}
        for name in names:
            self.readable.pop(name, None)
        for name in names:
            columns = self.rng.sample(["a", "b", "c", "d"], self.rng.randint(1, 3))
            if self.chance(0.35):
                columns, text = self.recursion(name, depth)
                listed = f"({', '.join(columns)})"
            else:
                text, listed = self.body(columns, outer if self.chance(0.3) else [], depth - 1)
            self.readable[name] = columns
            tables.append(f"{name}{listed} AS {self.pick('', '', '', 'MATERIALIZED ', 'NOT MATERIALIZED ')}({text})")
        return f"WITH {self.pick('', 'RECURSIVE ')}{', '.join(tables)} "

    def recursion(self, name, depth):
        """A query that reads itself. The column d counts the rounds, so it always ends."""
        columns = self.rng.sample(["a", "b", "c"], self.pick(1, 1, 2)) + ["d"]
        op = self.pick("UNION", "UNION ALL", "UNION ALL")
        # Between the first parts there can be any word, but not the one before the recursive parts, if that would make them one group.
        parts = [f"SELECT {', '.join(self.first_values(len(columns) - 1))}, 0{self.pick('', f' FROM {self.table()}')}" for _ in range(self.pick(1, 1, 2))]
        text = f" {self.pick('UNION', 'UNION ALL', 'EXCEPT')} ".join(parts)
        for _ in range(self.pick(1, 1, 1, 2)):
            text += f" {op} {self.step(name, columns)}"
        if self.chance(0.3):
            if self.chance(0.5):
                # Only if the order is total, it is sure which rows LIMIT keeps.
                numbers = self.rng.sample(range(len(columns)), len(columns))
                text += f" ORDER BY {', '.join(f'{i + 1}{self.binary()}' + self.pick('', ' DESC') for i in numbers)} LIMIT {self.pick(0, 1, 5, 20, -1)}{self.pick('', '', ' OFFSET 2')}"
            else:
                text += f" ORDER BY {self.pick('1', str(len(columns)))}{self.binary()}{self.pick('', ' DESC')}"
        return columns, text

    def table(self):
        return self.pick(*(table for table in TABLES if table not in self.taken)) + ("" if not self.indexed else compare_queries.NOT_INDEXED) if len(self.taken & {*TABLES}) < len(TABLES) else "(SELECT 1 AS a)"

    def first_values(self, count):
        return [self.literal() for _ in range(count)]

    def step(self, name, columns):
        one, other = self.name(), self.name()
        scope = Scope([f"{one}.{c}" for c in columns], False)
        source = f"{name} AS {one}"
        if self.chance(0.55):
            table = self.table()
            keys = [c for c in TABLES.get(table.split()[0], ["a"])]
            second = f"{table.split()[0] if table[0] != '(' else table} AS {other}{compare_queries.NOT_INDEXED if self.indexed and table[0] != '(' else ''}"
            on = f"{other}.{self.pick(*keys)} {self.pick('=', '=', '=', '<', 'IS')} {one}.{columns[0]}"
            # sqlite3 gives the wrong rows if the recursive table is on the side of an outer join that can be missing.
            source = f"{source} {self.pick('JOIN', 'JOIN', 'LEFT JOIN')} {second} ON {on}" if self.chance(0.6) else f"{second} JOIN {source} ON {on}"
            scope = Scope(scope.columns + [f"{other}.{c}" for c in keys], False)
        depth = self.pick(0, 0, 1)
        values = [self.value([scope], depth) for _ in columns[1:]]
        # These rows can come in another order in the other program. If there is a limit in a query here, it could keep others.
        return f"SELECT {self.pick('', '', 'DISTINCT ')}{', '.join(values)}, {one}.d + 1 FROM {source} WHERE {one}.d < {self.pick(1, 2, 3)}{f' AND {self.condition([scope], 1)}' if self.chance(0.3) else ''}"

    # --- Statements ---

    def top(self):
        sql, ordered = self.any_query()
        while self.weight(sql) > 16:
            sql, ordered = self.any_query()
        return sql, ordered

    def any_query(self):
        self.readable, self.taken = dict(self.views), set()
        if self.chance(0.05):
            return self.pick(*WRONG), False
        if self.chance(0.6):
            tables = self.tables([], 2)
            self.has_with = True
            text, ordered = super().top()
            self.has_with = False
            return tables + text, ordered
        return super().top()

    def change(self):
        self.readable, self.taken = dict(self.views), set()
        if self.chance(0.4):
            name = self.pick("v1", "v2", "v3", "v4")
            yield f"DROP VIEW {self.pick('', 'IF EXISTS ')}{name}"
            # The views that read this one are refused for a moment.
            yield "SELECT count(*) FROM v4"
            columns = self.views.pop(name)
            # With other columns, the views that read it stay broken.
            yield self.view(name, columns if self.chance(0.9) else None)
            return
        tables = self.tables([], 1)
        for sql in super().change():
            # The rows that an INSERT chooses come from a query with ORDER BY, so they are the same in both programs.
            if self.weight(sql) <= 16:
                yield tables + sql if sql.startswith(("INSERT INTO", "UPDATE", "DELETE")) and "VALUES" not in sql else sql


def reason_of(text):
    """What is wrong, if SQLite and bqlite use the same words for it."""
    return next((found[0] for words in SAME_WORDS if text and (found := re.search(words, text, re.IGNORECASE))), None)


def compare(folder, seed):
    kinds = collections.Counter()

    def look(statements, ours, theirs):
        for number, sql in enumerate(statements):
            reason, wanted = ours.get(number), theirs.get(number)
            if wanted is not None and not compare_queries.is_known(sql, reason, wanted):
                words = reason_of(wanted)
                # A random query can have several errors. SQLite looks for more of them after the first one, and then tells the last one.
                same = words == reason_of(reason) or sql not in WRONG
                check(same and bool(reason), f"seed {seed}: refused for another reason", sql, f"bqlite:  {reason}", f"sqlite3: {wanted}")
                if words:
                    kinds[f"refused: {re.sub(r'[0-9]+', 'N', re.sub(chr(39) + '.*' + chr(39), 'V', words)).strip(': ')}"] += 1
                continue
            for kind, pattern in KINDS.items():
                kinds[kind] += bool(re.search(pattern, sql))

    counts = compare_queries.compare(folder, seed, Writer, look)
    return counts, kinds


KINDS = {
    "WITH before SELECT": r"^WITH .*\bSELECT", "WITH before INSERT": r"^WITH .*\) INSERT", "WITH before UPDATE": r"^WITH .*\) UPDATE", "WITH before DELETE": r"^WITH .*\) DELETE",
    "WITH inside a query": r"\(WITH ", "WITH inside an expression": r"(IN|EXISTS) \(WITH ", "WITH inside a view": r"^CREATE VIEW .*\bWITH ", "a name that hides a table": r"\b[rs](\([a-d, ]+\))? AS (NOT )?(MATERIALIZED )?\((SELECT|WITH)",
    "a name that hides a view": r"\bv1(\([a-d, ]+\))? AS (NOT )?(MATERIALIZED )?\((SELECT|WITH)", "MATERIALIZED": r"AS MATERIALIZED", "NOT MATERIALIZED": r"AS NOT MATERIALIZED", "a recursion with UNION": r" UNION SELECT [^()]*\.d \+ 1 FROM",
    "a recursion with UNION ALL": r" UNION ALL SELECT [^()]*\.d \+ 1 FROM", "two recursive parts": r"\.d \+ 1 FROM[^()]*UNION (ALL )?SELECT [^()]*\.d \+ 1 FROM", "two first parts": r"AS (NOT )?(MATERIALIZED )?\(SELECT [^()]*, 0[^()]*, 0[^()]*\.d \+ 1 FROM",
    "a recursion with ORDER BY": r"\.d < \d ORDER BY", "a recursion with LIMIT": r"\.d < \d ORDER BY [^()]*LIMIT", "a recursion inside a view": r"^CREATE VIEW .*\.d \+ 1 FROM",
    "a view in FROM": r"(FROM|JOIN) v[1-4] ", "a view in a view": r"^CREATE VIEW .*(FROM|JOIN) v[1-4] ", "a join with a view": r"JOIN v[1-4] ", "an outer join with a view": r"(LEFT|RIGHT|FULL) JOIN v[1-4] ", "DROP VIEW": r"^DROP VIEW",
    "a name that is read twice": r"\b([mnop]) AS x\d+.*\b\1 AS x\d+",
}


def exchange(folder, seed):
    """Each program makes views that the other one reads, drops, and makes again."""
    writer = Writer(seed)
    statements = [sql.replace(compare_queries.NOT_INDEXED, "") for sql in writer.create() if not sql.startswith("CREATE UNIQUE")]
    # The text in the list of tables must be the same to the last byte, with comments, spaces, and quotes.
    odd = ["create view\n  if not exists \"odd one\"(\"A b\", [c]) -- why\n AS select /* here */ 1,'it''s'  ", "CREATE VIEW main_v AS WITH q(a) AS (SELECT 1) SELECT * FROM q -- the end\n", "CREATE  VIEW   upper(X)AS VALUES(1),(2)"]
    count = 0
    for maker, reader in (("bqlite", "sqlite3"), ("sqlite3", "bqlite")):
        db = folder / f"{maker}-{seed}-exchange.db"
        programs.create(db)
        programs.PROGRAMS[maker](db, "BEGIN; " + ";\n".join(statements + odd) + "\n;COMMIT;")
        reads = ['SELECT * FROM "odd one"', "SELECT * FROM main_v", "SELECT x FROM upper", *(f"SELECT count(*) FROM v{i}" for i in range(1, 5))]
        # A random view can have an ambiguous name in it. Then both refuse it, and `compare` checks that.
        _, errors = run([*(part for part in SQLITE if part != "-bail"), str(db)], reads)
        ask = "".join(f"{sql};" for number, sql in enumerate(reads) if number not in errors)
        rows = programs.both(db, "SELECT type, name, tbl_name, rootpage, sql FROM sqlite_master ORDER BY rowid;" + ask)
        if maker == "bqlite":
            listed = rows
        check(rows == listed, "the list of tables is another one", *(pair for pair in zip(rows, listed) if pair[0] != pair[1]))
        check(programs.sqlite(db, "PRAGMA integrity_check;") == ["ok"], f"sqlite3 finds damage after {maker} made views")
        programs.PROGRAMS[reader](db, 'BEGIN; DROP VIEW v2; DROP VIEW "ODD ONE"; CREATE VIEW v2(a) AS SELECT count(*) FROM r; COMMIT;')
        programs.both(db, "SELECT name, sql FROM sqlite_master ORDER BY rowid; SELECT * FROM v2;")
        check(programs.sqlite(db, "PRAGMA integrity_check;") == ["ok"], f"sqlite3 finds damage after {reader} changed views")
        count += len(rows)
    return count


def triggers(folder):
    """sqlite3 can make a trigger for a view. bqlite drops both, and still refuses to change the view."""
    db = folder / "trigger.db"
    programs.sqlite(db, "CREATE TABLE t(a); CREATE VIEW v AS SELECT a FROM t; CREATE TRIGGER g INSTEAD OF INSERT ON v BEGIN INSERT INTO t VALUES (new.a); END; INSERT INTO v VALUES (5);")
    programs.refused(db, "INSERT INTO v VALUES (1);", "cannot modify v because it is a view")
    check(programs.run_bqlite(db, "SELECT * FROM v; DROP VIEW v; INSERT INTO t VALUES (6);") == ["5"], "a view with a trigger")
    check(programs.sqlite(db, "PRAGMA integrity_check; SELECT name FROM sqlite_master; SELECT * FROM t;") == ["ok", "t", "5", "6"], "a trigger stayed behind")
    programs.refused(db, "CREATE TEMP VIEW v AS SELECT 1;", "temporary tables and views")


def small_queue(folder):
    """Only the rows that wait are in memory. So with UNION ALL, counting to a million takes as much of it as counting to ten."""
    db = folder / "count.db"
    programs.create(db)
    peaks = []
    for last in (10, 1_000_000):
        sql = f"WITH RECURSIVE count(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM count WHERE n < {last}) SELECT n FROM count;"
        rows, _, peak = compare_tree.peak_memory(db, sql)
        check(rows == last, "a count has a wrong end", last, rows)
        peaks.append(peak)
    check(peaks[1] < peaks[0] + 2_000_000, "a long recursion keeps its rows in memory", *peaks)


def main():
    started = time.monotonic()
    rounds = 600 if FULL else 30
    with tempfile.TemporaryDirectory() as name:
        folder = pathlib.Path(name)
        programs.build(folder, syncs=False)
        triggers(folder)
        small_queue(folder)
        exchanged = sum(programs.run_together([(exchange, folder, seed) for seed in range(rounds // 6)]))
        found = programs.run_together([(compare, folder, seed) for seed in range(rounds)])
    counts, kinds = (sum((pair[i] for pair in found), collections.Counter()) for i in (0, 1))
    wanted = {f"refused: {re.sub(chr(39) + '.*' + chr(39), 'V', words.replace(chr(92) + 'd+', 'N')).strip(': ')}" for words in SAME_WORDS} | {*KINDS}
    missing = [kind for kind in wanted if kinds[kind] < 5]
    check(not missing, "some kinds almost never happened", *missing, kinds)
    check(counts["with rows"] > counts["statements"] / 3 and counts["search in an index"] > 100, "the queries are too boring", counts)
    print("  " + ", ".join(f"{what}: {count:,}" for what, count in (counts + kinds).items()))
    print(f"compare_names: bqlite and sqlite3 give the same answers with WITH and views for {rounds} random databases, and {exchanged:,} entries for views are the same ({time.monotonic() - started:.0f} s)")


if __name__ == "__main__":
    main()
