"""Gives the same random queries on three small tables to bqlite and sqlite3. Exits with 1 at the first difference.

The queries have joins, groups, subqueries, and UNION and the like, inside each other. The tables have few rows, many
NULLs, equal values, and values of all types, so that conditions are often true, and often unknown.

The order of the rows is compared only if ORDER BY fixes it. If equal values look different, such as 1 and 1.0, SQLite
may keep any of them in a group. So such values count as the same here.

Half of the databases have random indexes. sqlite3 gets only the unique ones, and NOT INDEXED after each table, so its
answers come from the tables alone. bqlite answers twice: with NOT INDEXED, and with its indexes. Then it has no statistics,
right ones, or random wrong ones, which may only change the plans. The script counts how many queries used an index.

Then bqlite answers twice more: with hash joins or loops wherever they are possible, and with random orders and joins.

Expressions with a thousand parts must also have the right answer, or be refused.

Run from the repository root: python3 -I tests/compare_queries.py [--full]
"""

import collections
import pathlib
import random
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from compare_sql import plans, run, same_look
from programs import SQLITE, check

FULL = "--full" in sys.argv
QUERIES = 300
NOT_INDEXED = " NOT INDEXED"
# With two spaces, it stays there for bqlite too.
ALWAYS = " NOT  INDEXED"
TABLES = {"r": ["a", "b", "c"], "s": ["a", "b", "d"], "t": ["id", "a", "e"]}
NUMBERS = ["0", "1", "1", "2", "2", "3", "NULL", "NULL", "1.5", "2.0", "-1"]
TEXTS = ["'1'", "'2'", "'a'", "'b'", "'2.0'", "''", "X'61'"]
# These are the same for the collations NOCASE and RTRIM.
LOOKALIKES = ["'A'", "'a '", "'B'"]
COMPARE = ["=", "=", "=", "<>", "<", "<=", ">", ">=", "IS", "IS NOT"]


class Scope:
    """The columns that an expression can use. The columns of outer queries come later."""

    def __init__(self, columns, single):
        self.columns = columns
        # Whether the rows come from one real table, so that both programs read them in the same order.
        self.single = single


class Writer:
    def __init__(self, seed):
        self.rng = random.Random(f"queries {seed}")
        # With NOCASE and RTRIM, a group has texts that look different, and SQLite may keep any of them. So there are no groups then.
        self.collated = seed % 4 == 0
        self.names = 0
        self.indexed = seed % 8 >= 4
        self.unique = set()
        # The names of real tables.
        self.real = {*TABLES}
        # How often a query uses names without their table.
        self.ambiguous = 0.07

    def pick(self, *choices):
        return self.rng.choice(choices)

    def chance(self, p):
        return self.rng.random() < p

    def name(self):
        self.names += 1
        return f"x{self.names}"

    def literal(self):
        return self.rng.choice(self.rng.choice([NUMBERS, NUMBERS, TEXTS + (LOOKALIKES if self.collated else [])]))

    def create(self):
        for table, columns in TABLES.items():
            defs = []
            for name in columns:
                collation = f" COLLATE {self.pick('NOCASE', 'RTRIM')}" if self.collated and self.chance(0.5) else ""
                defs.append("id INTEGER PRIMARY KEY" if name == "id" else f"{name} {self.pick('INT', 'INT', 'TEXT', 'REAL', 'NUMERIC', '', '')}{collation}")
            yield f"CREATE TABLE {table}({', '.join(defs)})"
        for number in range(self.rng.randint(3, 8) if self.indexed else 0):
            yield self.index(number)
        for table in TABLES:
            yield from self.fill(table)

    def index(self, number):
        table = self.pick(*TABLES)
        columns = self.rng.sample(TABLES[table], self.pick(1, 1, 1, 2, 2, 3))
        unique = self.chance(0.1)
        parts = [name + self.pick("", "", "", "", " COLLATE NOCASE") + ("" if unique else self.pick("", " DESC")) for name in columns]
        where = self.pick("", "", "", f" WHERE {columns[-1]} IS NOT NULL", f" WHERE {columns[0]} > 0")
        if unique:
            self.unique.add(table)
        return f"CREATE {'UNIQUE ' if unique else ''}INDEX i{number} ON {table}({', '.join(parts)}){where}"

    def fill(self, table):
        for _ in range(self.pick(0, 2, 3, 4, 5)):
            values = ["NULL" if name == "id" else self.literal() for name in TABLES[table]]
            yield f"INSERT INTO {table} VALUES ({', '.join(values)})"

    # --- Expressions ---

    def value(self, scopes, depth):
        """An expression over the columns of the scopes. The first scope is the innermost one."""
        kind = self.rng.random()
        if depth <= 0 or kind < 0.45:
            if scopes and self.chance(0.8):
                scope = scopes[0] if self.chance(0.75) else self.rng.choice(scopes)
                if scope.columns:
                    return self.rng.choice(scope.columns)
            return self.literal()
        if kind < 0.57:
            return f"({self.value(scopes, depth - 1)} {self.pick('+', '-', '*')} {self.value(scopes, depth - 1)})"
        if kind < 0.63:
            return f"coalesce({self.value(scopes, depth - 1)}, {self.value(scopes, depth - 1)})"
        if kind < 0.70:
            return f"CASE WHEN {self.condition(scopes, depth - 1)} THEN {self.value(scopes, depth - 1)} ELSE {self.value(scopes, depth - 1)} END"
        if kind < 0.73:
            return f"CAST({self.value(scopes, depth - 1)} AS {self.pick('INT', 'REAL', 'NUMERIC')})"
        if kind < 0.85:
            return f"({self.one_value(scopes, depth - 1)})"
        return self.condition(scopes, depth - 1)

    def condition(self, scopes, depth):
        kind = self.rng.random()
        if depth <= 0 or kind < 0.45:
            left, right = self.value(scopes, depth - 1), self.value(scopes, depth - 1)
            # If two literals make a condition false, sqlite3 does not look for unknown names in the condition next to it.
            if not re.search("[a-z]", re.sub("'[^']*'", "", left + right)) and scopes:
                left = self.rng.choice(scopes[0].columns)
            return f"{left} {self.rng.choice(COMPARE)} {right}"
        if kind < 0.60:
            return f"({self.condition(scopes, depth - 1)} {self.pick('AND', 'AND', 'OR')} {self.condition(scopes, depth - 1)})"
        if kind < 0.65:
            return f"NOT ({self.condition(scopes, depth - 1)})"
        if kind < 0.70:
            return f"{self.value(scopes, 0)} BETWEEN {self.value(scopes, 0)} AND {self.value(scopes, 0)}"
        if kind < 0.76:
            return f"{self.value(scopes, 0)} {self.pick('IN', 'NOT IN')} ({', '.join(self.value(scopes, 0) for _ in range(self.rng.randint(1, 3)))})"
        if kind < 0.90:
            value = self.value(scopes, 0)
            if value.split(".")[0] not in self.real:
                # Before the search, sqlite3 can turn a value of an inner query into a number, and later show that number.
                value = f"coalesce({value}, NULL)"
            return f"{value} {self.pick('IN', 'NOT IN')} ({self.query(1, scopes, depth - 1)})"
        return f"{self.pick('EXISTS', 'NOT EXISTS')} ({self.query(self.rng.randint(1, 2), scopes, depth - 1)})"

    def one_value(self, outer, depth):
        """A query whose first row is the same in both programs."""
        if self.chance(0.6):
            source, scope = self.source_list(outer, depth)
            return f"SELECT {self.aggregate([scope, *outer], 1)} FROM {source}{self.where([scope, *outer], depth)}"
        return f"{self.query(1, outer, depth)} ORDER BY 1{self.binary()} LIMIT 1"

    def binary(self):
        return " COLLATE BINARY" if self.collated else ""

    def aggregate(self, scopes, depth):
        if self.collated or self.chance(0.2):
            return "count(*)"
        name = self.pick("count", "count", "sum", "total", "avg", "min", "max", "min", "max")
        # Whether an aggregate function belongs to an outer query is decided by its columns, and bqlite supports only this query.
        argument = self.rng.choice(scopes[0].columns)
        if self.chance(0.3):
            argument = f"{argument} {self.pick('+', '*')} {self.value(scopes, depth - 1)}"
        elif scopes[0].single and not self.indexed and self.chance(0.2):
            return f"group_concat(CAST({argument} AS INT){self.pick('', ', 7')})"
        return f"{name}({'DISTINCT ' if name in ('count', 'sum') and self.chance(0.3) else ''}{argument})"

    # --- FROM ---

    def source(self, outer, depth):
        """Returns the text, the name, and the columns of one thing after FROM, and whether it is a real table."""
        name = self.name()
        if depth > 0 and self.chance(0.25):
            count = self.rng.randint(1, 3)
            columns = self.rng.sample(["a", "b", "c", "d"], count)
            text = self.query(count, outer, depth - 1, columns)
            if re.search("UNION|INTERSECT|EXCEPT", text):
                # Without LIMIT, sqlite3 copies an outer WHERE into each part of a UNION, and then `x = '2'` can get a different answer.
                text += " LIMIT -1"
            return f"({text}) AS {name}", name, columns, False
        table = self.pick(*TABLES)
        self.real.add(name)
        return f"{table} AS {name}{NOT_INDEXED if self.indexed else ''}", name, TABLES[table], True

    def source_list(self, outer, depth):
        text, name, columns, real = self.source(outer, depth)
        seen = [(name, columns)]
        joins = self.pick(0, 0, 0, 1, 1, 1, 2, 2, 3) if depth > 0 else self.pick(0, 0, 1)
        # The names that two tables in parentheses have. After USING, sqlite3 takes the first one and bqlite refuses the name, so USING does not get them.
        twice = set()
        # sqlite3 refuses an ON condition with later tables if there is an outer join. This one only uses earlier tables.
        for _ in range(joins):
            if depth > 0 and self.chance(0.12):
                # A join in parentheses.
                one, first, some, _ = self.source(outer, 0)
                two, second, more, _ = self.source(outer, 0)
                inner = Scope([f"{first}.{c}" for c in some] + [f"{second}.{c}" for c in more], False)
                right = f"({one} {self.pick('JOIN', 'LEFT JOIN', 'FULL JOIN')} {two} ON {self.condition([inner, *outer], 1)})"
                added = [(first, some), (second, more)]
                twice.update(set(some) & set(more))
            else:
                right, name, columns, _ = self.source(outer, depth - 1)
                added = [(name, columns)]
            before, seen = seen, seen + added
            kind = self.pick(",", "CROSS JOIN", "JOIN", "JOIN", "LEFT JOIN", "LEFT JOIN", "LEFT JOIN", "RIGHT JOIN", "FULL JOIN")
            if kind in (",", "CROSS JOIN"):
                text += f"{'' if kind == ',' else ' '}{kind} {right}"
                continue
            how = self.rng.random()
            shared = [c for c in added[0][1] if c not in twice and sum(c in columns for _, columns in before) == 1]
            if how < 0.12 and not twice and (self.ambiguous or not any(sum(c in columns for _, columns in before) > 1 for c in added[0][1])):
                text += f" NATURAL {kind} {right}"
            elif how < 0.3 and shared:
                text += f" {kind} {right} USING ({', '.join(self.rng.sample(shared, self.rng.randint(1, len(shared))))})"
            else:
                scope = Scope([f"{name}.{c}" for name, columns in seen for c in columns], False)
                one = f"{added[0][0]}.{self.rng.choice(added[0][1])} {self.pick('=', '=', '=', '<', 'IS')} {before[-1][0]}.{self.rng.choice(before[-1][1])}"
                text += f" {kind} {right} ON {self.pick(one, one, f'{one} AND {self.condition([scope, *outer], depth)}', self.condition([scope, *outer], depth))}"
        columns = [f"{name}.{c}" for name, columns in seen for c in columns]
        # Without the table, a name can be ambiguous, or stand for two columns after USING. Then both must agree on that.
        if self.chance(self.ambiguous):
            columns += [c for _, columns in seen for c in columns]
        return text, Scope(columns, real and joins == 0)

    def where(self, scopes, depth):
        return "" if self.chance(0.6) else f" WHERE {' AND '.join(self.condition(scopes, depth) for _ in range(self.pick(1, 1, 2)))}"

    # --- Queries ---

    def query(self, width, outer, depth, names=()):
        """A query with this many columns."""
        text = self.simple(width, outer, depth, names)
        if not self.collated and self.chance(0.2):
            # From the results of CASE, sqlite3 takes a type for the column of a UNION. bqlite does not.
            while "CASE" in text:
                text = self.simple(width, outer, depth, names)
            for _ in range(self.pick(1, 1, 2)):
                part = self.simple(width, outer, depth) if self.chance(0.8) else f"VALUES ({', '.join(self.literal() for _ in range(width))})"
                if "CASE" not in part:
                    text += f" {self.pick('UNION', 'UNION ALL', 'INTERSECT', 'EXCEPT')} {part}"
            # SQLite does not take ORDER BY after VALUES.
            if " VALUES (" in text:
                text = f"SELECT * FROM ({text})"
        return text

    def simple(self, width, outer, depth, names=()):
        source, scope = self.source_list(outer, depth)
        scopes = [scope, *outer]
        named = lambda values: ", ".join(f"{value} AS {names[i]}" if i < len(names) else value for i, value in enumerate(values))
        if self.chance(0.3):
            keys = [] if self.chance(0.3) or self.collated else [self.value(scopes, self.pick(0, 0, 1)) for _ in range(self.pick(1, 1, 2))]
            # A number is a column number here, and sqlite3 calculates some keys without columns while it reads them.
            keys = [key for key in keys if re.search("[a-z]", key)]
            group = Scope([f"({key})" for key in keys] or ["1"], False)
            values = [self.aggregate(scopes, 1) if self.chance(0.6) else self.value([group], 1) for _ in range(width)]
            if scope.single and not self.collated and not self.indexed and self.chance(0.3):
                values[-1] = self.rng.choice(scope.columns)
            if not any(re.match(r"(count|sum|total|avg|min|max|group_concat)\(", value) for value in values) and not keys:
                values[0] = self.aggregate(scopes, 1)
            text = f"SELECT {named(values)} FROM {source}{self.where(scopes, depth)}"
            text += f" GROUP BY {', '.join(keys)}" if keys else ""
            return text + (f" HAVING {self.aggregate(scopes, 1)} {self.rng.choice(COMPARE)} {self.value([group], 0)}" if self.chance(0.3) else "")
        distinct = "DISTINCT " if not self.collated and self.chance(0.2) else ""
        return f"SELECT {distinct}{named([self.value(scopes, depth) for _ in range(width)])} FROM {source}{self.where(scopes, depth)}"

    def top(self):
        """A whole query, and whether its order is fixed."""
        depth = self.pick(1, 2, 2, 3)
        if self.chance(0.07):
            source, scope = self.source_list([], depth)
            return f"SELECT * FROM {source}{self.where([scope], depth)}", False
        width = self.rng.randint(1, 3)
        text = self.query(width, [], depth)
        if self.chance(0.5):
            return text, False
        text += " ORDER BY " + ", ".join(f"{i + 1}{self.binary()}{self.pick('', '', ' DESC', ' NULLS LAST')}" for i in self.rng.sample(range(width), width))
        return text + (f" LIMIT {self.pick(0, 1, 2, 5)}{self.pick('', '', ' OFFSET 1')}" if self.chance(0.3) else ""), True

    def change(self):
        table = self.pick(*TABLES)
        columns = [name for name in TABLES[table] if name != "id"]
        scope = Scope([f"{table}.{name}" for name in TABLES[table]], True)
        kind = self.rng.random()
        if kind < 0.35:
            width = len(columns)
            query = self.query(width, [], 2)
            while re.search("UNION|INTERSECT|EXCEPT", query):
                # If the first part has a REAL column, sqlite3 can turn the numbers of the others into REAL. In a TEXT column, that shows.
                query = self.query(width, [], 2)
            # Of equal rows that look different, LIMIT would store the first ones, and an index changes which these are.
            query = query.replace(NOT_INDEXED, ALWAYS)
            yield f"INSERT INTO {table}({', '.join(columns)}) SELECT * FROM ({query}) ORDER BY {', '.join(f'{i + 1}{self.binary()}' for i in range(width))} LIMIT 4"
        elif kind < 0.75:
            changes = []
            for name in self.rng.sample(columns, self.rng.randint(1, 2)):
                value = self.value([scope], 2)
                # For a join with the table that changes, sqlite3 can use an index that it made before the first change.
                while re.search(rf"\b{table} AS", value) and re.search(r"JOIN|, [rst(]", value):
                    value = self.value([scope], 2)
                changes.append(f"{name} = {value}".replace(NOT_INDEXED, ALWAYS))
            # The order of the changes decides whether a unique index stops them.
            hint = "" if not self.indexed else ALWAYS if table in self.unique else NOT_INDEXED
            yield f"UPDATE {table}{hint} SET {', '.join(changes)}{self.where([scope], 2)}"
        else:
            yield f"DELETE FROM {table}{NOT_INDEXED if self.indexed else ''}{self.where([scope], 2)}"
            yield from self.fill(table)

    def statements(self):
        """Statements, each with whether its order is fixed."""
        # One transaction, because each COMMIT waits for the disk.
        yield "BEGIN", True
        yield from ((sql, True) for sql in self.create())
        for _ in range(QUERIES):
            if self.chance(0.93):
                sql, ordered = self.top()
                # A longer query can need minutes, and nobody wants to read it.
                while len(sql) > 700:
                    sql, ordered = self.top()
                yield sql, ordered
            else:
                yield from ((sql, True) for sql in self.change())
                yield from ((f"SELECT rowid, * FROM {table}", True) for table in TABLES)
        yield "COMMIT", True


def is_known(sql, reason, wanted):
    """Whether only sqlite3 refuses a query, for a reason that does not matter."""
    # If a RIGHT JOIN comes after USING, sqlite3 replaces `*` by names that it then calls ambiguous. bqlite knows which columns are meant.
    return reason is None and wanted is not None and "ambiguous" in wanted and re.match(r"(WITH .*\) )?SELECT \*", sql) and re.search("USING|NATURAL", sql) and re.search("RIGHT|FULL", sql)


def compare(folder, seed, writer=None, look=None):
    """`look` gets the statements and the errors of both programs, by the number of their statement."""
    writer = (writer or Writer)(seed)
    statements = list(writer.statements())
    # sqlite3 3.54 uses an index for `2 NOT IN (SELECT a FROM t NOT INDEXED)` anyway. If its order is DESC, sqlite3 does not
    # notice a NULL in it, and gives 1 instead of NULL.
    wanted = ["SELECT 1 WHERE 0" if sql.startswith("CREATE INDEX") else sql for sql, _ in statements]
    answers = run([part for part in SQLITE if part != "-bail"] + [str(folder / f"{seed}-sqlite.db")], wanted)
    counts = collections.Counter()
    for use_indexes in [False, True] if writer.indexed else [False]:
        ours = folder / f"{seed}-{use_indexes}.db"
        programs.create(ours)
        given = [(sql.replace(NOT_INDEXED, ""), ordered) for sql, ordered in statements] if use_indexes else statements
        counts += compare_answers(ours, seed, given, answers, use_indexes, look=look)
        for joins in ("hashes" if seed % 2 else "loops", str(seed)) if use_indexes == writer.indexed else ():
            again = folder / f"{seed}-{joins}.db"
            programs.create(again)
            # Without the COMMIT at the end, nobody must wait for the disk.
            compare_answers(again, seed, given[:-1], answers, use_indexes, joins)
            counts[f"databases with {joins if joins == 'hashes' or joins == 'loops' else 'random joins'}"] += 1
        if use_indexes:
            counts += plans(ours, [sql for sql, _ in given if sql.startswith(("SELECT", "WITH")) and not sql.startswith("SELECT rowid")])
    return counts


def compare_answers(ours, seed, statements, answers, use_indexes, joins="", look=None):
    texts = [sql for sql, _ in statements]
    if use_indexes:
        texts = programs.with_statistics(seed, texts)
    one, our_errors = run([programs.bqlite, "shell", str(ours)], texts, joins=joins)
    other, their_errors = answers
    if look:
        look([sql for sql, _ in statements], our_errors, their_errors)
    counts = collections.Counter(statements=len(statements))
    for number, (sql, ordered) in enumerate(statements):
        reason, wanted = our_errors.get(number), their_errors.get(number)
        if is_known(sql, reason, wanted):
            counts["refused only by sqlite3"] += 1
            continue
        a, b = same_look(one[number]), same_look(other[number])
        if not ordered:
            a, b = sorted(a), sorted(b)
        if (reason is None) != (wanted is None) or a != b:
            setup = [text for text in texts[:number] if not text.startswith("SELECT")]
            check(False, f"seed {seed}, statement {number}, joins {joins or 'by cost'}", ";\n  ".join(setup) + ";", f"\n  {sql};\n", f"bqlite:  {one[number].decode()[:700]!r} {reason}", f"sqlite3: {other[number].decode()[:700]!r} {wanted}")
        counts["refused by both"] += reason is not None
        counts["with rows"] += len(a) > 1
        for word in ("JOIN", "GROUP BY", "EXISTS", " IN (SELECT", "UNION", "EXCEPT", "INTERSECT", "UPDATE"):
            counts[f"with {word.strip()}"] += word in sql
    programs.check(programs.sqlite(ours, "PRAGMA integrity_check;") == ["ok"], f"seed {seed}: sqlite3 finds damage")
    return counts


def check_deep(folder):
    """A tall expression has the answer of sqlite3, or is refused. The process must not stop because its stack is full."""
    parts = [" OR a", " + a", " || a", " = a", " LIKE a", " ISNULL", " COLLATE NOCASE", " NOT IN (1, 2)"]
    nested = ["(SELECT " * 60 + "a" + ")" * 60, "CASE WHEN " * 240 + "a" + " THEN 1 END" * 240, "abs(" * 240 + "a" + ")" * 240, "iif(1, " * 130 + "a" + ", 2)" * 130]
    values = ["a" + part * n for part in parts for n in (99, 998)] + nested + [value + " + a" * 700 for value in nested]
    views = [f"CREATE VIEW v{i} AS SELECT DISTINCT * FROM {f'v{i - 1}' if i else 't'}" for i in range(60)]
    statements = ["CREATE TABLE t(a)", "INSERT INTO t VALUES (1)", *views, *(sql for value in values for sql in (f"SELECT {value} FROM t", f"SELECT count(*) FROM v59 WHERE {value}"))]
    ours, theirs = folder / "deep-ours.db", folder / "deep-sqlite.db"
    sqlite = [part for part in SQLITE if part != "-bail"]
    for db in (ours, theirs):
        run([*sqlite, str(db)], ["VACUUM"])
    # 5 of the 8 MB of a stack must do. So this fails long before a program of a user could stop.
    small = ["/bin/sh", "-c", 'ulimit -s 5000 && exec "$0" shell "$1"', programs.bqlite, str(ours)]
    (got, errors), (wanted, wrong) = run(small, statements), run([*sqlite, str(theirs)], statements)
    check(len(wrong) <= 6, "sqlite3 refuses too many of the tall expressions", wrong)
    for i, sql in enumerate(statements):
        check(got[i] == wanted[i] or i in wrong or "nested inside each other" in errors.get(i, ""), "a tall expression", sql[:200], errors.get(i), got[i], wanted[i])
    # Chains that programs write are not refused.
    check(len(errors) <= 6, "too many tall expressions are refused", errors)


def main():
    started = time.monotonic()
    rounds = 1000 if FULL else 100
    with tempfile.TemporaryDirectory() as name:
        folder = pathlib.Path(name)
        programs.build(folder, syncs=False)
        check_deep(folder)
        counts = sum(programs.run_together([(compare, folder, seed) for seed in range(rounds)]), collections.Counter())
    check(counts["with rows"] > counts["statements"] / 2 and counts["refused by both"] < counts["statements"] / 10, "the queries are too boring", counts)
    check(counts["search in an index"] > counts["queries with indexes there"] / 10, "too few queries use an index", counts)
    print("  " + ", ".join(f"{what}: {count:,}" for what, count in counts.items()))
    print(f"compare_queries: bqlite and sqlite3 give the same answers for {rounds} random databases ({time.monotonic() - started:.0f} s)")


if __name__ == "__main__":
    main()
