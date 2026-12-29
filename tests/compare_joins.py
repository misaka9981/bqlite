"""Joins of random tables, with every way to join them that can be forced. Exits with 1 at the first difference.

1. On small tables whose columns have values that are almost equal, such as 1, 1.0, '1', and 2^53 + 1, each join gives the
   rows of sqlite3: with the plan that bqlite chooses, with hash joins or loops wherever they are possible, and with random
   orders. The statistics are missing, right, or wrong.
2. On tables with up to 30,000 rows, the chosen plan is compared with the other ones: the pages that it reads, and its time.

Run from the repository root: python3 -I tests/compare_joins.py [--full]
"""

import collections
import os
import pathlib
import random
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from compare_queries import is_known
from compare_sql import run, same_look
from programs import SQLITE, check

FULL = "--full" in sys.argv

# --- The same rows ---

LOOKALIKES = [
    *["1", "1.0", "'1'", "'1.0'", "' 1'", "X'31'"], *["0", "0.0", "-0.0", "'0'", "'-0'"], *["NULL"] * 4, *["2", "2.5", "'2'", "'2.5'"], *["'a'", "'A'", "'a '", "'A '", "X'61'", "''", "' '", "X''"],
    *["9007199254740992", "9007199254740993", "9007199254740992.0", "'9007199254740993'", "9223372036854775807", "9223372036854775808.0", "'9223372036854775807'"],
]
KINDS = ["JOIN", "JOIN", "JOIN", ",", ",", "CROSS JOIN", "LEFT JOIN", "LEFT JOIN", "RIGHT JOIN", "FULL JOIN"]
OUTER = ("LEFT", "RIGHT", "FULL")


class Joins:
    """Random tables t0 to t4, and joins of them."""

    def __init__(self, seed):
        self.rng = random.Random(f"joins {seed}")
        # With few different values, most rows have a partner.
        self.values = self.rng.sample(LOOKALIKES, self.rng.choice([3, 5, 8, len(LOOKALIKES)]))

    def pick(self, *choices):
        return self.rng.choice(choices)

    def setup(self):
        for table in range(5):
            types = [f"{name} {self.pick('INT', 'TEXT', 'REAL', 'NUMERIC', 'BLOB', '')}{self.pick('', '', '', ' COLLATE NOCASE', ' COLLATE RTRIM')}" for name in "abc"]
            yield f"CREATE TABLE t{table}(id INTEGER PRIMARY KEY, {', '.join(types)})"
            for _ in range(self.pick(0, 4, 6, 8, 8, 10, 10)):
                yield f"INSERT INTO t{table}(a, b, c) VALUES ({', '.join(self.rng.choice(self.values) for _ in 'abc')})"
        for number in range(self.pick(0, 3, 6)):
            columns = [name + self.pick("", "", " DESC", " COLLATE NOCASE") for name in self.rng.sample("abc", self.pick(1, 1, 2))]
            yield f"CREATE INDEX i{number} ON t{self.rng.randrange(5)}({', '.join(columns)}){self.pick('', '', '', f' WHERE {columns[0][0]} IS NOT NULL')}"

    def column(self, names):
        value = f"{self.rng.choice(names)}.{self.pick('a', 'a', 'b', 'b', 'c', 'id')}"
        return self.pick(*[value] * 12, f"+{value}", f"({value} + 1)", f"coalesce({value}, 1)", f"CAST({value} AS TEXT)", f"{value} COLLATE NOCASE")

    def link(self, left, right):
        """A condition for a join. Most are fit for a hash join, and some have more than one column on a side."""
        one, other = self.column(left), self.column(right)
        if self.rng.random() < 0.1:
            one = f"({one} || {self.column(left)})"
        sides = [one, other] if self.rng.random() < 0.5 else [other, one]
        return f"{sides[0]} {self.pick('=', '=', '=', '=', '=', 'IS', '<', '<>')} {sides[1]}"

    def alone(self, names):
        return self.pick(f"{self.column(names)} {self.pick('=', '<', '>=', '<>', 'IS', 'IS NOT')} {self.rng.choice(self.values)}", f"{self.rng.choice(names)}.id < {self.rng.randrange(9)}", f"{self.rng.choice(names)}.a IS NULL")

    def source(self, count, outside=(), prefix="x"):
        """The text after FROM, with this many tables, and their names. A condition can use tables outside."""
        text, names, conditions = "", [], []
        # In most queries, all joins may change places.
        kinds = self.pick(["JOIN", ","], ["JOIN"], KINDS, KINDS, ["LEFT JOIN", "JOIN"])
        for i in range(count):
            name, kind = f"{prefix}{i}", self.rng.choice(kinds)
            table = f"t{self.rng.randrange(5)} AS {name}"
            if i == 0:
                text, names = table, [name]
                continue
            links = [self.link(names + [*outside] * (self.rng.random() < 0.2), [name]) for _ in range(self.pick(1, 1, 1, 1, 2))]
            if self.rng.random() < 0.15:
                links.append(self.alone([*names, name]))
            if kind in (",", "CROSS JOIN"):
                text += f"{'' if kind == ',' else ' '}{kind} {table}"
                # WHERE comes after a later outer join, so then the condition stays up there.
                conditions += links if self.rng.random() < 0.8 else []
            elif i == 1 and self.rng.random() < 0.12:
                text += f" {self.pick('', 'NATURAL ')}{kind} {table}"
                text += "" if "NATURAL" in text else f" USING ({', '.join(self.rng.sample(['a', 'b', 'c'], self.pick(1, 2)))})"
            else:
                text += f" {kind} {table} ON {' AND '.join(links)}"
            names.append(name)
        if self.rng.random() < 0.2:
            conditions.append(self.alone(names))
        return text + (f" WHERE {' AND '.join(conditions)}" if conditions else ""), names

    def query(self):
        """A query, and whether its order is fixed."""
        source, names = self.source(self.pick(2, 2, 3, 3, 4, 5))
        ids = ", ".join(f"{name}.id" for name in names)
        kind = self.rng.random()
        if kind < 0.25:
            # The query inside runs again for each row outside, and may keep a table from one run to the next.
            inside, inner = self.source(self.pick(2, 2, 3), names, "y")
            join = "AND" if " WHERE " in inside else "WHERE"
            inside += f" {join} {self.link([self.rng.choice(names)], [self.rng.choice(inner)])}"
            return f"SELECT {ids}, (SELECT {self.pick('count(*)', f'sum({inner[0]}.id)', f'max({inner[1]}.id)')} FROM {inside}) FROM {source}", False
        if kind < 0.35:
            return f"SELECT * FROM {source}", False
        if kind < 0.6:
            keys = [f"{name}.id" for name in names]
            self.rng.shuffle(keys)
            if self.rng.random() < 0.5:
                # Many rows have the same value here, but the ids behind it leave only one order.
                keys.insert(0, f"{self.rng.choice(names)}.{self.pick('a', 'b')} COLLATE BINARY")
            return f"SELECT {ids} FROM {source} ORDER BY {', '.join(key + self.pick('', '', ' DESC') for key in keys)}{self.pick('', ' LIMIT 1', ' LIMIT 3')}", True
        return f"SELECT {ids} FROM {source}", False


def same_rows(folder, seed):
    joins = Joins(seed)
    setup, queries = [*joins.setup()], [joins.query() for _ in range(60)]
    texts = [*setup, *(sql for sql, _ in queries)]
    # The answers of sqlite3 come from the tables alone.
    wanted, refused = run([part for part in SQLITE if part != "-bail"] + [":memory:"], ["SELECT 1" if sql.startswith("CREATE INDEX") else sql for sql in texts])
    counts = collections.Counter()
    for number, way in enumerate(["", "loops", "hashes", str(seed), str(seed + 10_000), str(seed + 20_000)]):
        ours = folder / f"{seed}-{number}.db"
        programs.create(ours)
        given = programs.with_statistics(seed + number, texts)
        found, errors = run([programs.bqlite, "shell", str(ours)], ["BEGIN", *given], joins=way)
        for at, (sql, ordered) in enumerate(queries, len(setup)):
            a, b, reason = same_look(found[at + 1]), same_look(wanted[at]), errors.get(at + 1)
            if is_known(sql, reason, refused.get(at)):
                counts["refused only by sqlite3"] += 1
                continue
            if not ordered:
                a, b = sorted(a), sorted(b)
            check(a == b and (reason is None) == (at not in refused), f"seed {seed}, query {at}, joins {way or 'by cost'}", ";\n  ".join(setup) + ";", f"\n  {sql};\n", f"bqlite:  {a[:20]} {reason}", f"sqlite3: {b[:20]} {refused.get(at)}")
            counts["queries"] += 1
            counts["with rows"] += len(a) > 1
            counts["refused by both"] += reason is not None
        plans, _ = run([programs.bqlite, "shell", str(ours)], ["BEGIN", *given[: len(setup)], *(f"EXPLAIN {sql}" for sql, _ in queries)], joins=way)
        for plan in plans[len(setup) + 1 :]:
            plan = plan.decode()
            for word in ("left hash join", "right hash join", "full hash join", "hash join", "keep the first input", "keep the second input", "run the second one", "compare each row", "with the index i"):
                counts[f"{word}, by cost" if not way else word] += word in plan
            names = re.findall(r"scan t\d AS x(\d)", plan)
            counts["in another order than the text"] += names != sorted(names)
    return counts


# --- The chosen plan ---

# A shop: the first number is the count of rows. An item belongs to an order and to a product, and so on.
SHOP = {
    "country": (40, []),
    "customer": (1500, [("country", "country")]),
    "maker": (100, [("country", "country")]),
    "product": (800, [("maker", "maker")]),
    "orders": (8000, [("customer", "customer")]),
    "item": (30000, [("orders", "orders"), ("product", "product")]),
}
SHOP_INDEXES = ["customer(country)", "orders(customer)", "item(orders)", "item(product)", "item(day)"]


def make_shop(db):
    rng = random.Random("shop")
    connection = sqlite3.connect(db)
    for table, (rows, parents) in SHOP.items():
        connection.execute(f"CREATE TABLE {table}(id INTEGER PRIMARY KEY, {''.join(f'{name} INT, ' for name, _ in parents)}kind INT, day INT, note TEXT)")
        values = [[None, *(rng.randint(1, SHOP[parent][0]) for _, parent in parents), rng.randrange(10), rng.randrange(1000), "x" * rng.randint(5, 40)] for _ in range(rows)]
        connection.executemany(f"INSERT INTO {table} VALUES ({', '.join('?' * len(values[0]))})", values)
    for i, columns in enumerate(SHOP_INDEXES):
        connection.execute(f"CREATE INDEX shop{i} ON {columns}")
    connection.commit()
    connection.close()
    programs.use_wal(db)


def shop_query(rng):
    """A join of 2 to 5 tables. Each one belongs to one that is there, or the other way round."""
    links = [(child, name, parent) for child, (_, parents) in SHOP.items() for name, parent in parents]
    tables, conditions = [rng.choice([*SHOP])], []
    for _ in range(rng.randint(1, 4)):
        child, name, parent = rng.choice([link for link in links if (link[0] in tables) != (link[2] in tables)] or [(None, None, None)])
        if child:
            tables.append(parent if child in tables else child)
            conditions.append(f"{child}.{name} = {parent}.id")
    for table in tables:
        if rng.random() < 0.5:
            conditions.append(rng.choice([f"{table}.kind = {rng.randrange(10)}", f"{table}.day < {rng.choice([10, 100, 500])}", f"{table}.id = {rng.randint(1, 40)}", f"{table}.id < {rng.choice([20, 1000])}"]))
    rng.shuffle(tables)
    what = rng.choice([f"SELECT count(*), sum({rng.choice(tables)}.day) FROM %s", f"SELECT {tables[0]}.id, {tables[-1]}.id FROM %s ORDER BY {', '.join(f'{table}.id' for table in tables)} LIMIT 5"])
    source = f"{', '.join(tables)}{' WHERE ' if conditions else ''}{' AND '.join(conditions)}"
    head, tail = what.split("%s")
    return f"{head}{source}{tail}"


def measure(db, sql, way, limit):
    """The rows, the pages, the milliseconds of the processor, and the plan of a query. None if it takes longer than the
    limit, in seconds. Other programs run at the same time, so the time on the clock would say little."""
    with tempfile.TemporaryFile() as given, tempfile.TemporaryFile() as printed:
        given.write(f".nullvalue NULL\n.stats\nEXPLAIN {sql};\n.stats\n{sql};\n.stats\n".encode())
        given.seek(0)
        process = subprocess.Popen([programs.bqlite, "shell", str(db)], stdin=given, stdout=printed, stderr=subprocess.STDOUT, env={**os.environ, "BQLITE_TEST_JOINS": way})
        # Not `process.kill`: if the program just ended, that takes its status away, and `wait4` finds no process.
        clock = threading.Timer(limit, os.kill, (process.pid, signal.SIGKILL))
        clock.start()
        _, status, usage = os.wait4(process.pid, 0)
        process.returncode = os.waitstatus_to_exitcode(status)
        clock.cancel()
        printed.seek(0)
        text = printed.read().decode()
    if process.returncode == -signal.SIGKILL:
        return None
    check(process.returncode == 0, "a plan fails", sql, way, text)
    _, _, plan, to_plan, rows, used, _ = re.split(r"pages used: (\d+), read from the file: \d+\n", text)
    return rows, int(used) - int(to_plan), (usage.ru_utime + usage.ru_stime) * 1000, plan


def compare_plans(db, seed):
    """Runs a query with the chosen plan, and in other ways. Returns how many times the pages and the time of the best one it needs."""
    sql = shop_query(random.Random(f"shop {seed}"))
    wanted = "".join(f"{line}\n" for line in programs.sqlite(db, f".nullvalue NULL\n{sql};"))
    # Starting the shell takes a few milliseconds.
    chosen = measure(db, sql, "", 60)
    others = {way: measure(db, sql, way, max(1, chosen[2] / 200)) for way in ["loops", "hashes", *(str(i) for i in range(1, 40 if FULL else 9))]}
    # One run can be slow by chance. The best of the others is the fastest of many, so the chosen plan gets more runs too.
    chosen = min([chosen, *(measure(db, sql, "", 60) for _ in range(3))], key=lambda run: run[2])
    found = {"": chosen, **{way: run for way, run in others.items() if run}}
    for way, (rows, _, _, plan) in found.items():
        check(rows == wanted, "a plan gives other rows", f"{sql};", f"joins {way or 'by cost'}", plan, f"bqlite:  {rows[:300]}", f"sqlite3: {wanted[:300]}")
    fewest, fastest = (min(found, key=lambda way: found[way][at]) for at in (1, 2))
    return max(chosen[1], 1) / max(found[fewest][1], 1), chosen[2] / found[fastest][2], sql, found[fewest], found[fastest], chosen, len(others) - len(found) + 1


def good_choice(db, count):
    found = programs.run_together([(compare_plans, db, seed) for seed in range(count)])
    for at, what in ((0, "pages"), (1, "time")):
        ratios = sorted(run[at] for run in found)
        _, _, sql, *best, chosen, _ = max(found, key=lambda run: run[at])
        print(f"  {what}: of {count} chosen plans, {sum(ratio < 1.1 for ratio in ratios)} are as good as the best one, {sum(ratio <= 2 for ratio in ratios)} need at most twice as much, and the worst needs {ratios[-1]:.1f} times as much:")
        print(f"    {chosen[1]:,} pages and {chosen[2]:.0f} ms, instead of {best[at][1]:,} pages and {best[at][2]:.0f} ms: {sql}")
        if FULL:
            print(f"  chosen:\n{chosen[3]}  best:\n{best[at][3]}")
        # The statistics know only averages, so some mistakes are bad luck.
        check(sum(ratio <= 2 for ratio in ratios) >= count * 0.7, f"too many plans are bad: {what}")
    print(f"  {sum(run[-1] for run in found)} of the forced plans were stopped, because they took much longer than the chosen one")


def main():
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="bqlite-joins-") as name:
        folder = pathlib.Path(name)
        programs.build(folder, syncs=False)
        shop = folder / "shop.db"
        make_shop(shop)
        programs.run_bqlite(shop, "ANALYZE;")
        good_choice(shop, 300 if FULL else 40)
        counts = sum(programs.run_together([(same_rows, folder, seed) for seed in range(1500 if FULL else 60)]), collections.Counter())
    print("  " + ", ".join(f"{what}: {count:,}" for what, count in counts.items()))
    check(counts["with rows"] > counts["queries"] / 3 and counts["refused by both"] < counts["queries"] / 50, "the queries are too boring", counts)
    for what, count in counts.items():
        check(count > counts["queries"] / 200 or what.startswith("refused"), f"too few queries: {what}", counts)
    print(f"compare_joins: bqlite and sqlite3 give the same rows for {counts['queries']:,} joins ({time.monotonic() - started:.0f} s)")


if __name__ == "__main__":
    main()
