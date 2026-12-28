"""Checks ANALYZE, and the plans that bqlite chooses with its numbers. Exits with 1 at the first difference.

1. On random tables and indexes, ANALYZE writes the same rows into sqlite_stat1 as sqlite3 does. Each program then goes on
   with the file of the other one.
2. For random queries, the scan and each index that can be used give the rows of sqlite3.
3. On a table with 100,000 rows, the chosen plan reads not many more pages than the best one. This needs no clock.

Run from the repository root: python3 -I tests/compare_statistics.py [--full]
"""

import collections
import pathlib
import random
import re
import sqlite3
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from programs import check

FULL = "--full" in sys.argv
STATISTICS = "SELECT quote(tbl), quote(idx), quote(stat) FROM sqlite_stat1;"

# --- The same numbers ---


class Tables:
    """Two random tables with random indexes."""

    def __init__(self, seed):
        self.rng = random.Random(f"statistics {seed}")
        self.columns = {"t": ["a", "b", "c", "id"], "Other": ["a", "b", "c"]}
        self.indexes = {}

    def setup(self):
        yield "BEGIN"
        for table, columns in self.columns.items():
            types = [f"{name} {self.rng.choice(['', 'INT', 'TEXT', 'REAL'])}{self.rng.choice(['', '', ' COLLATE NOCASE'])}" for name in columns if name != "id"]
            yield f"CREATE TABLE {table}({', '.join(types)}{', id INTEGER PRIMARY KEY' if 'id' in columns else ''})"
            for number in range(self.rng.randint(0, 4)):
                name = f"{table}_{number}"
                self.indexes[name] = table
                parts = [column + self.rng.choice(["", "", " COLLATE NOCASE", " COLLATE RTRIM"]) + self.rng.choice(["", " DESC"]) for column in self.rng.sample(columns, self.rng.randint(1, 3))]
                where = self.rng.choice(["", "", f" WHERE {self.rng.choice(columns)} {self.rng.choice(['> 1', 'IS NOT NULL', '= 77'])}"])
                yield f"CREATE INDEX {name} ON {table}({', '.join(parts)}){where}"
            size, kinds = self.rng.choice([0, 1, 2, 9, 11, 60, 300]), self.rng.choice([1, 2, 10, 280])
            for _ in range(size):
                yield f"INSERT INTO {table}(a, b, c) VALUES ({', '.join(self.value(kinds) for _ in range(3))})"
        yield "COMMIT"

    def value(self, kinds):
        number = self.rng.randrange(kinds)
        return self.rng.choice([str(number), str(number), f"{number}.0", "NULL", f"'{number}'", f"'x{number}'", f"'X{number}'", f"'x{number} '"])

    def changes(self):
        """Statements after which sqlite_stat1 must be the same."""
        names = [*self.columns, *self.indexes]
        for _ in range(8):
            table = self.rng.choice([*self.columns])
            yield self.rng.choice([
                "ANALYZE", "ANALYZE main", "ANALYZE sqlite_schema", *[f"ANALYZE {self.rng.choice(names)}"] * 3, f"ANALYZE {self.rng.choice(names).upper()}", f"DELETE FROM {table} WHERE a = 1",
                f"INSERT INTO {table}(a, b, c) VALUES ({', '.join(self.value(9) for _ in range(3))})", "DELETE FROM sqlite_stat1 WHERE idx LIKE '%1'",
            ])
        if self.indexes:
            yield f"DROP INDEX {self.rng.choice([*self.indexes])}"
        # A view has no numbers, but ANALYZE takes it.
        yield "CREATE VIEW seen AS SELECT a FROM t"
        yield "ANALYZE seen"
        yield "DROP TABLE t"
        yield "ANALYZE"


def same_numbers(folder, seed):
    tables = Tables(seed)
    ours, theirs = folder / f"{seed}-bqlite.db", folder / f"{seed}-sqlite.db"
    programs.create(ours)
    first = ";\n".join([*tables.setup(), "ANALYZE"]) + ";\n"
    counts = collections.Counter()
    for sql in [first, *(f"{sql};\n" for sql in tables.changes())]:
        out, _ = programs.run_bqlite(ours, sql), programs.sqlite(theirs, sql)
        one, other = sorted(programs.run_bqlite(ours, STATISTICS)), sorted(programs.sqlite(theirs, STATISTICS))
        check(one == other, f"seed {seed}: other rows in sqlite_stat1 after {sql[-200:]}", first, f"bqlite:  {one}", f"sqlite3: {other}")
        counts["rows of sqlite_stat1"] += len(one)
        # Now each program goes on with the file of the other one.
        ours, theirs = theirs, ours
    for db in (ours, theirs):
        check(programs.sqlite(db, "PRAGMA integrity_check;") == ["ok"], f"seed {seed}: sqlite3 finds damage in {db}")
    return counts


def old_examples(folder):
    """Some builds of sqlite3 keep examples of the rows in sqlite_stat4. DROP and ANALYZE in bqlite must not leave old ones."""
    connection = sqlite3.connect(folder / "examples.db")
    if ("ENABLE_STAT4",) in connection.execute("PRAGMA compile_options"):
        connection.executescript("CREATE TABLE t(a); CREATE INDEX i ON t(a); CREATE TABLE u(a); CREATE INDEX j ON u(a); INSERT INTO t VALUES (1), (2), (2); INSERT INTO u SELECT a FROM t; ANALYZE;")
        connection.close()
        left = "SELECT DISTINCT tbl FROM sqlite_stat4;"
        check(programs.run_bqlite(folder / "examples.db", f"{left} DROP TABLE t; {left} ANALYZE; {left}") == ["u", "t", "u"], "bqlite leaves old rows in sqlite_stat4")


def damaged_numbers(folder):
    """If the table with the numbers is broken, a query still answers."""
    db = folder / "damaged.db"
    programs.create(db)
    programs.run_bqlite(db, "CREATE TABLE t(a); CREATE INDEX i ON t(a); INSERT INTO t VALUES (1), (2); ANALYZE;")
    page, size = (int(n) for n in programs.sqlite(db, "SELECT rootpage FROM sqlite_schema WHERE name = 'sqlite_stat1'; PRAGMA page_size;"))
    good = db.read_bytes()
    for damage in [b"\0" * size, b"\xff" * size, good[(page - 1) * size :][:8] + b"\xff" * (size - 8)]:
        db.write_bytes(good[: (page - 1) * size] + damage + good[page * size :])
        check(programs.run_bqlite(db, "SELECT a FROM t WHERE a = 2;") == ["2"], "a damaged sqlite_stat1 stops a query")


# --- Forced plans ---

# `even` has 1,000 values, each as often as the others. In `uneven`, half of the rows have the value 0, a quarter has 1, and
# so on. `few` has 5 values. `pair` depends on `even`. `sorted` grows with the rowid.
ROWS = 100_000
COLUMNS = {"even": 1000, "uneven": 16, "few": 5, "pair": 100, "sorted": ROWS, "single": ROWS}
INDEXES = {"by_even": "even", "by_uneven": "uneven", "by_few_even": "few, even", "by_even_single": "even, single", "by_pair_even": "pair, even DESC", "by_sorted": "sorted", "by_single": "single", "by_some": "few) WHERE (uneven > 3"}


def make_large(db):
    rng = random.Random("large")
    singles = rng.sample(range(ROWS), ROWS)
    rows = []
    for i in range(ROWS):
        even, uneven = rng.randrange(1000), min(int(rng.expovariate(0.693)), 15)
        rows.append((even, uneven, rng.randrange(5), even // 10, i, singles[i], "x" * rng.randint(20, 60)))
    connection = sqlite3.connect(db)
    connection.execute(f"CREATE TABLE t(id INTEGER PRIMARY KEY, {', '.join(f'{name} INT' for name in COLUMNS)}, word TEXT)")
    connection.executemany(f"INSERT INTO t({', '.join(COLUMNS)}, word) VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    for name, columns in INDEXES.items():
        connection.execute(f"CREATE INDEX {name} ON t({columns})")
    connection.commit()
    connection.close()
    programs.use_wal(db)


def condition(rng, name, known):
    """A condition on one column. With `known`, the averages of ANALYZE say how many rows it finds."""
    most = COLUMNS.get(name, ROWS)
    value, width = rng.randrange(most), rng.choice([0.0001, 0.001, 0.01, 0.1, 0.5])
    kinds = [f"{name} = {value}", f"{name} = {value}", f"{name} IN ({', '.join(map(str, rng.sample(range(most), min(most, rng.choice([2, 5, 20])))))})"]
    ranges = [f"{name} BETWEEN {value} AND {value + int(most * width)}", f"{name} >= {most - 1 - int(most * width)}", f"{name} < {int(most * width) + 1}"]
    return rng.choice(ranges if name == "id" else kinds if known else kinds + ranges)


def query(rng, known):
    """What stands after SELECT, with a hole for the way to read t. Its order is fixed."""
    names = [name for name in [*COLUMNS, "id"] if not known or name != "uneven"]
    conditions = [condition(rng, name, known) for name in rng.sample(names, rng.choice([0, 1, 1, 1, 1, 2, 2, 3]))]
    where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    kind = rng.random()
    if kind < 0.4:
        return f"count(*), sum(length(word)) FROM t%s{where}"
    if kind < 0.6:
        return f"count(*), sum({rng.choice([*COLUMNS])}) FROM t%s{where}"
    if kind < 0.7:
        return f"{rng.choice(['min', 'max'])}({rng.choice([*COLUMNS])}) FROM t%s{where}"
    return f"id, word FROM t%s{where} ORDER BY {rng.choice([*COLUMNS])}{rng.choice(['', ' DESC'])}, id LIMIT {rng.choice([1, 10, 500])}"


def forced_plans(db, seed, known):
    """Runs a query with the plan that bqlite chooses, and then in every other way. Returns the pages of each way."""
    sql = query(random.Random(f"plans {seed} {known}"), known)
    connection = sqlite3.connect(db)
    right = ["|".join("" if value is None else str(value) for value in row) for row in connection.execute("SELECT " + sql % "")]
    connection.close()
    # An index whose first column is not in the query reads all its entries and then all rows, which takes long and is never the best.
    ways = ["", " NOT INDEXED", *(f" INDEXED BY {name}" for name, columns in INDEXES.items() if re.search(rf"\b{re.match(r'[a-z]+', columns)[0]}\b", sql))]
    out, errors = programs.shell(db, "".join(f"SELECT '=== {way}';\n.stats\nEXPLAIN SELECT {sql % way};\n.stats\nSELECT {sql % way};\n.stats\n" for way in ways))
    # A way that does not have all rows is refused.
    check(all("cannot be used" in line for line in errors.splitlines()), "a forced plan fails", sql, errors)
    pages = {}
    for part in out.decode().split("=== ")[1:]:
        way, answer = part.split("\n", 1)
        _, _, plan, before, rows, used, _ = re.split(r"pages used: (\d+), read from the file: \d+\n", answer)
        if plan:
            check(rows.splitlines() == right, "a plan gives other rows", f"SELECT {sql % way};", plan, f"bqlite:  {rows.splitlines()[:5]}", f"sqlite3: {right[:5]}")
            check(" INDEXED BY " not in way or f"the index {way.split()[-1]}" in plan, "INDEXED BY does not use the index", sql % way, plan)
            # EXPLAIN reads the same pages to plan the query, but it does not run it.
            pages[way] = int(used) - int(before)
    check("" in pages and " NOT INDEXED" in pages, "a query has no plan", sql, errors)
    return pages[""] / min(pages.values()), sql % "", pages


def good_choice(db, known, count):
    """How the chosen plan compares with the best one."""
    found = sorted(programs.run_together([(forced_plans, db, seed, known) for seed in range(count)]), key=lambda item: item[0])
    ratios = [ratio for ratio, _, _ in found]
    what = "values that ANALYZE knows" if known else "all columns, with ranges and uneven values"
    print(f"  {what}: of {count} chosen plans, {sum(r == 1 for r in ratios)} read the fewest pages, {sum(r <= 2 for r in ratios)} at most twice as many, {sum(r <= 10 for r in ratios)} at most 10 times as many. The worst reads {ratios[-1]:.0f} times as many")
    for ratio, sql, pages in found[-14 if FULL else -1 :]:
        best = min(pages, key=pages.get)
        print(f"    {pages['']:,} pages instead of {pages[best]:,}{best or ' with the chosen plan'}: SELECT {sql}")
    # With good numbers, a bad choice is a mistake of cost.blood. Without them, it can be bad luck.
    check(sum(r <= 2 for r in ratios) >= count * (0.95 if known else 0.7), "too many plans are bad", what)


def main():
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="bqlite-statistics-") as name:
        folder = pathlib.Path(name)
        programs.build(folder, syncs=False)
        large = folder / "large.db"
        make_large(large)
        # bqlite writes the numbers, and sqlite3 must agree with them.
        programs.run_bqlite(large, "ANALYZE;")
        numbers = sorted(programs.run_bqlite(large, STATISTICS))
        programs.sqlite(large, "ANALYZE;")
        check(numbers == sorted(programs.sqlite(large, STATISTICS)), "other numbers for the large table", numbers)
        for known in (True, False):
            good_choice(large, known, 250 if FULL else 30)
        counts = sum(programs.run_together([(same_numbers, folder, seed) for seed in range(300 if FULL else 24)]), collections.Counter())
        old_examples(folder)
        damaged_numbers(folder)
    print(f"compare_statistics: {programs.checks} checks, {time.monotonic() - started:.0f} seconds. {dict(counts)}")


if __name__ == "__main__":
    main()
