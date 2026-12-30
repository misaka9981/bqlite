"""Random transactions from several sessions at the same time, checked by the definition of serializable. There are two
kinds of histories: one in which the sessions of a single shell take turns, so that the same seed always gives the same
history, and one in which `bqlite parallel` runs 4 to 8 files with real threads.

For every history, a fresh SQLite in memory runs the same transactions one after another:

  1. Each transaction, also one that failed, must have seen the state of its snapshot, and its own changes.
  2. Each transaction that was committed must give the same results again in its place in the order of the commits.
  3. In the end, the tables must be the same, and sqlite3 must find the file in order.
  4. A transaction may fail only for a commit that came after its snapshot. If its results would have been the same after
     that commit, the failure was not needed. This is allowed, and counted.

SQLite does not know what bqlite wrote down about reads. So this finds a read that is missing there.

In two of three histories, a table has a full-text index. SQLite has no such index, so its words are compared with the rows in the end.
For MATCH, SQLite calls a function of compare_match.py, which reads the texts and knows nothing about the index. For rank, it calls the judge
of compare_rank.py, with all texts of the table as they are for this statement.

With threads, nobody knows before which commit comes first. But `.sessions` says of the last transaction of a session which
commit it saw, which one it made, and how many commits its sync saved. This is enough to put all of them in their order.

  python3 -I tests/compare_transactions.py [NUMBER OF HISTORIES [FIRST SEED]]
"""

import collections
import concurrent.futures
import contextlib
import functools
import json
import os
import pathlib
import random
import re
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import compare_match
import compare_rank
import compare_search
import programs
from programs import check

HISTORIES = 150
WITH_THREADS = 40
TABLES = ("p", "c", "k")
# Only some builds of SQLite have `sqlite_stat4`, for more numbers of ANALYZE.
DUMPS = [*(f"SELECT rowid, * FROM {table} ORDER BY rowid" for table in TABLES), "SELECT name FROM sqlite_master WHERE name <> 'sqlite_stat4' AND name NOT LIKE 'words%' ORDER BY name"]

# What bqlite says when a statement or a commit could not run now. It has no result then, and the transaction stays as it was.
NOT_NOW = ("somebody else is changing the file", "changed the file after this transaction began to read it")
# No history comes near this rowid.
FREE = 1000000
CONFLICT = "Please try again"
# What the changes must do sometimes. See `History.count`.
KINDS = ("RETURNING shows a row", "RETURNING has a query", "a statement without BEGIN has RETURNING", "RETURNING shows nothing, because the statement fails", "DO NOTHING skips a row", "DO UPDATE changes a row",
         "a view gives rows", "a WITH gives rows", "a WITH reads its own name", "a WITH before a change", "a view is created or dropped", "ALTER TABLE changes a table", "MATCH finds a row", "MATCH finds nothing", "a change has MATCH", "rank gives a number", "a change has rank")


class Step:
    """One statement. With `tokens`, it adds rows without a rowid. RETURNING says which ones they got, or `look` asks for them.
    A token is in no other row, so asking reads nothing that somebody else changes."""

    def __init__(self, sql, tokens=(), table="", rowids=None):
        self.sql, self.tokens, self.table, self.rowids = sql, tokens, table, rowids
        # If OR FAIL stops, the rows before it stay, but RETURNING shows none.
        self.asks = bool(tokens) and (" RETURNING " not in sql or " OR FAIL " in sql)
        self.rows, self.error = [], ""

    def text(self, between=""):
        """For bqlite. `between` comes before the question for the rowids."""
        return f"{self.sql};\n{between}{self.look()};" if self.asks else f"{self.sql};"

    def look(self):
        return f"SELECT token, rowid FROM {self.table} WHERE token IN ({', '.join(map(str, self.tokens))})"

    def take(self, answer):
        for line in answer.splitlines():
            if found := re.match(r"error near line \d+: (.*)", line):
                self.error = found[1]  # After OR FAIL, the commit can fail too. SQLite says only that then.
            else:
                self.rows.append(line)
        if "ORDER BY" not in self.sql:
            self.rows.sort()

    def for_sqlite(self, free=FREE, db=None):
        """The same statement, but with the rowids that bqlite chose. The rows that are not there in the end get those from `free` on."""
        if self.sql.startswith("REINDEX"):
            return "SELECT 1 WHERE 0"
        if not self.tokens:
            return in_rowid_order(with_judge(self.sql))
        # The rows of `look`, and the rows of RETURNING without those that DO UPDATE changed.
        answers = [line.removeprefix("new|").split("|")[:2] for line in self.rows]
        chosen = {int(token): int(rowid) for token, rowid in answers if token in map(str, self.tokens)}
        rowids = {token: chosen.get(token, free + i) for i, token in enumerate(self.tokens)}
        if db and chosen and not self.error:
            # A later row of the same statement can replace one. Until then, a row of c could refer to it. So its rowid matters,
            # and it is the one next to that of its neighbor.
            known = next(i for i, token in enumerate(self.tokens) if token in chosen)
            for i, token in enumerate(self.tokens):
                guess = chosen[self.tokens[known]] + i - known
                if guess > 0 and guess not in rowids.values() and not db.execute(f"SELECT 1 FROM {self.table} WHERE rowid = {guess}").fetchall():
                    rowids[token] = chosen.get(token, guess)
        return self.rowids(rowids)

    def answer_of(self, db, sql):
        rows, error = [], ""
        try:
            rows = db.execute(sql).fetchall()
        except sqlite3.Error as e:
            error = str(e)
        if self.asks:
            rows += db.execute(self.look()).fetchall()
        lines = ["|".join("NULL" if value is None else str(value) for value in row) for row in rows]
        return lines if "ORDER BY" in self.sql else sorted(lines), error

    def run_first(self, db):
        """For a step of sqlite3 itself."""
        self.rows, self.error = self.answer_of(db, in_rowid_order(with_judge(self.sql)))

    def run_again(self, db):
        """What is different in SQLite, or an empty text."""
        sql = self.for_sqlite(self.free_rowid(db), db)
        lines, error = self.answer_of(db, sql)
        said = re.sub("there is no (table|column|constraint) ", r"no such \1: ", self.error)
        said = re.sub(r"^the (constraint \w+) exists already", r"\1 already exists", said)
        same = lines == self.rows and bool(error) == bool(self.error) and said.startswith(error.replace('"', ""))
        return "" if same else f"{sql}\n    bqlite:  {self.rows} {self.error}\n    sqlite3: {lines} {error}"

    def free_rowid(self, db):
        """If an INSERT failed for a foreign key, nobody knows any more which rowids it chose. That can matter: a row of c can
        refer to a row of p that is not there yet. Every free rowid is right, so this looks for one with the same failure."""
        if self.tokens and self.error.startswith("FOREIGN KEY"):
            largest = db.execute(f"SELECT ifnull(max(rowid), 0) FROM {self.table}").fetchone()[0]
            for free in (FREE, *range(largest + 1, largest + 60)):
                db.execute("SAVEPOINT attempt")
                _, error = self.answer_of(db, self.for_sqlite(free))
                db.execute("ROLLBACK TO attempt")
                db.execute("RELEASE attempt")
                if error and self.error.startswith(error):
                    return free
        return FREE


def in_rowid_order(sql):
    """bqlite changes rows in the order of their rowids. SQLite can take the order of an index, and then OR IGNORE can skip another row,
    or a query in RETURNING counts something else."""
    return re.sub(r"^((?:WITH .*\) )?(?:UPDATE (?:OR \w+ )?\w+|DELETE FROM \w+)) (SET|WHERE)", r"\1 NOT INDEXED \2", sql)


def with_judge(sql):
    """Puts functions in the place of rank and highlight. `texts` are those of the whole table. SQLite reads them once, before the first change."""
    if not (found := re.search(r"(\w+) MATCH ('[^']*')", sql)):
        return sql
    column, query = found.groups()
    texts = f"(SELECT json_group_array({column}) FROM {dict(name='p', p='c', y='k')[column]})"
    sql = sql.replace("ORDER BY rank", "ORDER BY rank, rowid").replace("highlight(", f"mark({query}, ")
    return re.sub(r"\brank\b", f"fit({query}, {column}, {texts})", sql)


@functools.lru_cache(100)
def judge_of(texts):
    return compare_rank.Judge(dict(enumerate({"x": text} for text in json.loads(texts))), ["x"])


def fit(query, text, texts):
    judge = judge_of(texts)
    return judge.rank(next(id for id, row in judge.rows.items() if row["x"] == text), "", "table", query)


def mark(query, text, *_):
    return judge_of(json.dumps([text])).highlight(0, "x", "table", query)


class Transaction:
    """`kind` is its BEGIN, or "alone" for a statement without one, or "sqlite3" for a transaction of the other program."""

    def __init__(self, session, kind):
        self.session, self.kind, self.steps = session, kind, []
        self.twin = None  # SQLite in memory, with the state of the snapshot. It gets the same steps at once.
        self.snapshot = 0  # The number of the last commit that this transaction sees.

    def begin(self, db, snapshot):
        self.twin, self.snapshot = copy_of(db), snapshot
        self.before, self.undone, self.counted = self.state(), 0, False
        if self.kind != "alone":
            self.twin.execute("BEGIN")

    def state(self):
        return self.twin.execute("PRAGMA schema_version").fetchone()[0], self.twin.total_changes

    def changed(self):
        """Whether it changed something. If not, its commit writes nothing, and its place in the order is its snapshot."""
        version, changes = self.state()
        return (version, changes - self.undone) != self.before or self.counted

    def has_numbers(self):
        return "sqlite_stat1" in {name for name, in self.twin.execute("SELECT name FROM sqlite_master")} and bool(self.twin.execute("SELECT 1 FROM sqlite_stat1").fetchall())

    def run_first(self, step):
        """Runs a step in the state of the snapshot. Returns what is different."""
        changes, numbers = self.twin.total_changes, self.has_numbers()
        different = step.run_again(self.twin)
        if step.sql == "ANALYZE" and not step.error:
            # SQLite does not count the rows that ANALYZE writes. If all tables are empty, there are none.
            self.counted = self.counted or numbers or self.has_numbers()
        self.counted = self.counted or step.sql.startswith("REINDEX") and not step.error
        if step.error.startswith("FOREIGN KEY") or step.error and "OR FAIL" not in step.sql:
            # The whole statement was undone, but SQLite still counts the rows that OR REPLACE or a foreign key changed.
            self.undone += self.twin.total_changes - changes
        return different

    def run_again(self, db):
        """Runs all of it and commits. Returns the first difference."""
        if self.kind != "alone":
            db.execute("BEGIN")
        for step in self.steps:
            if different := step.run_again(db):
                return different
        try:
            if db.in_transaction:
                db.execute("COMMIT")
        except sqlite3.IntegrityError as e:
            return f"the commit fails: {e}"
        return ""


def connect(path, **settings):
    """SQLite calls the function `match` for the operator MATCH. For `fit` and `mark`, see `with_judge`."""
    db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, **settings)
    db.create_function("match", 2, lambda query, text: compare_match.finds(query, ["x"], {0: text}))
    db.create_function("fit", 3, fit)
    db.create_function("mark", 4, mark)
    return db


def copy_of(db):
    copy = connect(":memory:")
    db.backup(copy)
    copy.execute("PRAGMA foreign_keys = ON")
    return copy


class Generator:
    """Tables with few different values, so that the transactions meet often. In some histories there are more, so that they
    often miss each other. With long names, the tables and indexes have several pages, and a commit splits and merges them."""

    def __init__(self, rng):
        self.rng, self.token, self.has_words = rng, 0, False
        self.width, self.length = rng.choice([1, 1, 4]), rng.choice([1, 1, 1, 400, 1500])
        self.indexes = [
            f"CREATE INDEX i{i} ON {on}"
            for i, on in enumerate(rng.sample(["p(a)", "p(a DESC, name)", "p(name COLLATE NOCASE)", "c(p)", "c(p, b)", "c(b DESC)", "c(b) WHERE p IS NOT NULL", "k(y, x)", "k(x) WHERE x > 4", "k(y COLLATE RTRIM)"], rng.randint(0, 5)))
        ]

    def new_token(self):
        self.token += 1
        return self.token

    def number(self):
        return self.rng.randint(0, 9 * self.width)

    def rowid(self):
        return self.rng.randint(1, 12 * self.width)

    def name(self):
        letter = self.rng.choice(["a", "A", "b", "c", "d", "e", "f", ""])
        return f"'{letter * self.length}{self.rng.randint(1, self.width)}'" if letter else "NULL"

    def schema(self):
        pick = self.rng.choice
        action = lambda: pick(["", " ON DELETE CASCADE", " ON DELETE SET NULL", " ON DELETE RESTRICT", " ON DELETE CASCADE ON UPDATE CASCADE", " ON UPDATE SET NULL"])
        deferred = pick(["", " DEFERRABLE INITIALLY DEFERRED"])
        names, pairs = pick(["", " UNIQUE", " UNIQUE ON CONFLICT REPLACE", " UNIQUE ON CONFLICT IGNORE"]), pick(["", ", UNIQUE (x, y)", ", UNIQUE (y, x) ON CONFLICT REPLACE"])
        # What an ON CONFLICT can name.
        self.keys = {"p": ["(id)", *(["(name)"] * 3 if names else [])], "c": ["(id)"], "k": ["(rowid)", *(["(x, y)"] * 3 if pairs else [])]}
        yield f"CREATE TABLE p(id INTEGER PRIMARY KEY, token INT UNIQUE, a INT, name TEXT{pick(['', ' COLLATE NOCASE'])}{names})"
        yield f"CREATE TABLE c(id INTEGER PRIMARY KEY, token INT UNIQUE, p INT{pick(['', ' NOT NULL'])} REFERENCES p{action()}{deferred}, b INT CHECK (b < {9 * self.width}))"
        yield f"CREATE TABLE k(token INT UNIQUE, x INT, y TEXT{pairs})"
        yield from self.indexes
        yield f"CREATE VIEW above AS SELECT id, token, a, name FROM p WHERE a > {self.number() // 2}"
        yield "CREATE VIEW many(b, n) AS SELECT b, count(*) FROM c GROUP BY b"
        for table in TABLES:
            for _ in range(self.rng.randint(0, 6 * self.width)):
                yield self.insert(table, "OR IGNORE ", explicit=True).sql

    def insert(self, table, words=None, explicit=None):
        words = self.rng.choice(["", "", "", "OR REPLACE ", "OR IGNORE ", "OR FAIL ", "OR ROLLBACK "]) if words is None else words
        values = {
            "p": lambda: f"{self.number()}, {self.name()}",
            "c": lambda: f"{self.rng.choice([self.rowid(), self.rowid(), 'NULL'])}, {self.number()}",
            "k": lambda: f"{self.number()}, {self.name()}",
        }[table]
        columns = {"p": "a, name", "c": "p, b", "k": "x, y"}[table]
        end = "" if explicit else self.on_conflict(table) + self.returning()
        if explicit is None and self.rng.random() < 0.15:
            # What it adds depends on what it counts. Two of these at the same time are a write skew.
            token, other = self.new_token(), self.rng.choice(TABLES)
            text = f"SELECT {token}{{}}, count(*), {self.name()} FROM {other} WHERE {self.condition(other)}{self.on_conflict('k')}{self.returning()}"
            return Step(f"INSERT INTO k(token, x, y) {text.format('')}", [token], "k", lambda rowids: f"INSERT INTO k(token, rowid, x, y) {text.format(f', {rowids[token]}')}")
        rows = {self.new_token(): values() for _ in range(self.rng.choice([1, 1, 1, 2, 3]))}
        with_rowids = lambda rowids: f"INSERT {words}INTO {table}(token, rowid, {columns}) VALUES {', '.join(f'({token}, {rowids[token]}, {row})' for token, row in rows.items())}{end}"
        if explicit or explicit is None and self.rng.random() < (0.7 if " ON CONFLICT" in end else 0.4):
            return Step(with_rowids({token: self.rowid() for token in rows}))
        return Step(f"INSERT {words}INTO {table}(token, {columns}) VALUES {', '.join(f'({token}, {row})' for token, row in rows.items())}{end}", list(rows), table, with_rowids)

    def on_conflict(self, table):
        """Perhaps some ON CONFLICT clauses. They leave the token and the rowid of a row alone, because the checks need them."""
        if self.rng.random() < 0.5:
            return ""
        number, text = {"p": ("a", "name"), "c": ("b", "p"), "k": ("x", "y")}[table]
        change = lambda: self.rng.choice([f"{number} = {number} + 1", f"{number} = excluded.{number}", f"{text} = excluded.{text}, {number} = {number} + excluded.{number}", f"{number} = (SELECT count(*) FROM p WHERE {self.condition('p')})"])
        outcome = lambda: self.rng.choice(["NOTHING", f"UPDATE SET {change()}", f"UPDATE SET {change()}", f"UPDATE SET {change()} WHERE {table}.{number} < {self.number()}"])
        targets = [f"{key} " for key in self.rng.sample(self.keys[table], self.rng.randint(0, 1))] + self.rng.choice([[], [""]])
        return "".join(f" ON CONFLICT {target}DO {outcome()}" for target in targets)

    def returning(self):
        """Perhaps a RETURNING. A query in it reads more than the changed row, so a concurrent transaction must write that down."""
        if self.rng.random() < 0.5:
            return ""
        other = self.rng.choice(TABLES)
        return f" RETURNING 'new', token, rowid, *{self.rng.choice(['', f', (SELECT count(*) FROM {other} WHERE {self.condition(other)})'])}"

    def search(self, table):
        """The right side of a MATCH: words that a few rows have, or none."""
        word = lambda: str(self.rowid()) if table == "c" else self.rng.choice("abcdef") * self.length + str(self.rng.randint(1, self.width))
        one, other = word(), word()
        return "'" + self.rng.choice([one, one, f"{one} OR {other}", f"{one}*", f"{one[:-1]}*" if len(one) > 1 else one, f"{one} {other}", f"{one}* NOT {other}", f'"{one}"']) + "'"

    def condition(self, table):
        number, text = {"p": ("a", "name"), "c": ("b", "p"), "k": ("x", "y")}[table]
        text_value = self.rowid() if table == "c" else self.name()
        low = self.number()
        return self.rng.choice([
            f"rowid = {self.rowid()}", f"rowid = {self.rowid()}", f"rowid BETWEEN {low} AND {low + 2}", f"rowid > {self.rowid()}", f"rowid IN ({self.rowid()}, {self.rowid()})",
            f"{number} = {low}", f"{number} > {low}", f"{number} BETWEEN {low} AND {low + 1}", f"{number} IN ({low}, {self.number()})", f"{number} IS NULL",
            f"{text} = {text_value}", f"{text} >= {text_value}", f"{text} = {text_value} AND {number} < {low}", "1",
            *(f"{text} MATCH {self.search(table)}{self.rng.choice(['', '', f' AND rowid > {self.rowid()}', f' AND {number} > {low}'])}" for _ in range(4)),
        ])  # fmt: skip

    def with_or_view(self):
        """A query that reads its tables through a name."""
        table, low = self.rng.choice(TABLES), self.number()
        number, where = {"p": "a", "c": "b", "k": "x"}[table], self.condition(table)
        if self.rng.random() < 0.3:
            # It shows each row that its rounds find, so a change that it does not notice makes the answer wrong.
            return Step("WITH RECURSIVE w(i, a) AS (SELECT 0, NULL UNION ALL SELECT i + 1, p.a FROM w LEFT JOIN p ON p.id = w.i + 1 WHERE i < 8) SELECT * FROM w")
        return Step(self.rng.choice([
            f"SELECT * FROM above WHERE id = {self.rowid()}", f"SELECT * FROM above WHERE a BETWEEN {low} AND {low + 2}", "SELECT count(*), max(a) FROM above", f"SELECT * FROM many WHERE b = {low}", "SELECT * FROM changing",
            f"SELECT c.id, above.a FROM c LEFT JOIN above ON above.id = c.p WHERE c.b > {low}",
            f"WITH w AS (SELECT rowid AS r, {number} AS n FROM {table} WHERE {where}) SELECT * FROM w", f"WITH w(r, n) AS (SELECT rowid, {number} FROM {table} WHERE {where}) SELECT * FROM w WHERE r > (SELECT min(r) FROM w)",
            f"WITH RECURSIVE w(x, d) AS (SELECT {low}, 0 UNION SELECT p.a, d + 1 FROM w JOIN c ON c.b = w.x JOIN p ON p.id = c.p WHERE d < 3) SELECT * FROM w",
            f"WITH RECURSIVE w(x, d) AS (SELECT {number}, 0 FROM {table} WHERE {where} UNION SELECT k.x + 1, d + 1 FROM w JOIN k ON k.x = w.x WHERE d < 3) SELECT count(*), sum(x) FROM w",
        ]))  # fmt: skip

    def ranked(self):
        """A query with the rank, which depends on the texts of all rows, or with highlight, which does not. The rank is a whole number here,
        because the last digits of the two programs can differ."""
        table = self.rng.choice(TABLES)
        number, text = {"p": ("a", "name"), "c": ("b", "p"), "k": ("x", "y")}[table]
        fit, where = "CAST(round(rank * 1000000) AS INTEGER)", f"{text} MATCH {self.search(table)}"
        return Step(self.rng.choice([
            f"SELECT rowid, {fit} FROM {table} WHERE {where}", f"SELECT rowid, {fit}, {number} FROM {table} WHERE {where} AND {number} > {self.number()}", f"SELECT rowid, {fit} FROM {table} WHERE {where} ORDER BY rank LIMIT 2",
            f"SELECT rowid, {number} FROM {table} WHERE {where} ORDER BY rank LIMIT 3", f"SELECT rowid, highlight({text}, '«', '»') FROM {table} WHERE {where}",
            f"UPDATE {table} SET {number} = abs({fit}) % {self.width * 5} WHERE {where}", f"DELETE FROM {table} WHERE {where} AND {fit} < -{self.rng.choice([200000, 700000])}",
        ]))  # fmt: skip

    def select(self):
        if self.rng.random() < 0.25:
            return self.with_or_view()
        if self.rng.random() < 0.15:
            return self.ranked()
        table = self.rng.choice(TABLES)
        number, text = {"p": ("a", "name"), "c": ("b", "p"), "k": ("x", "y")}[table]
        where = self.condition(table)
        return Step(self.rng.choice([
            f"SELECT rowid, * FROM {table} WHERE {where}", f"SELECT rowid, * FROM {table} WHERE {where}",
            f"SELECT rowid FROM {table} WHERE {where}", f"SELECT {number}, rowid FROM {table} WHERE {where}",
            f"SELECT count(*), sum({number}) FROM {table} WHERE {where}", f"SELECT min({number}) FROM {table}", f"SELECT max({number}) FROM {table}", f"SELECT max(rowid) FROM {table}",
            f"SELECT rowid, {text} FROM {table} WHERE {where} ORDER BY rowid{self.rng.choice(['', ' DESC'])} LIMIT {self.rng.randint(1, 2)}",
            f"SELECT {number}, rowid FROM {table} WHERE {where} ORDER BY {number}{self.rng.choice([', rowid', ' DESC, rowid DESC'])} LIMIT {self.rng.randint(1, 3)}",
            f"SELECT {number}, count(*) FROM {table} GROUP BY {number}",
            f"SELECT p.id, c.id, c.b FROM p JOIN c ON c.p = p.id WHERE p.a > {self.number()}" if self.rng.random() < 0.8 else "SELECT p.id, c.id FROM p LEFT JOIN c ON c.p = p.id",
            f"SELECT p.id, c.id, k.rowid FROM k JOIN c ON c.b = k.x JOIN p ON p.id = c.p WHERE k.x < {self.number()}", "SELECT c.id, (SELECT count(*) FROM p JOIN k ON k.x = p.a WHERE p.id = c.p) FROM c",
            "SELECT id FROM p WHERE NOT EXISTS (SELECT 1 FROM c WHERE c.p = p.id)", f"SELECT k.rowid, p.id FROM k {self.rng.choice(['', 'LEFT '])}JOIN p ON p.name MATCH k.y WHERE k.x < {self.number()}",
            f"SELECT EXISTS (SELECT 1 FROM {table} WHERE {where})",
        ]))  # fmt: skip

    def change(self):
        table, kind = self.rng.choice(TABLES), self.rng.random()
        if kind < 0.45:
            return self.insert(table)
        where = self.condition(table) if self.rng.random() < 0.4 else f"rowid = {self.rowid()}"
        if kind < 0.60:
            return Step(f"DELETE FROM {table} WHERE {where}{self.returning()}")
        if kind < 0.65:
            other = self.rng.choice(TABLES)
            query = self.rng.choice([f"WITH w(x) AS (SELECT rowid FROM {other} WHERE {self.condition(other)})", f"WITH RECURSIVE w(x) AS (SELECT {self.rowid()} UNION SELECT c.p FROM w JOIN c ON c.id = w.x WHERE c.p > 0)"])
            return Step(f"{query} {self.rng.choice([f'DELETE FROM {table}', f'UPDATE {table} SET token = -token'])} WHERE rowid IN (SELECT x FROM w)")
        words = self.rng.choice(["", "", "", "OR REPLACE ", "OR IGNORE "])
        number, text = {"p": ("a", "name"), "c": ("b", "p"), "k": ("x", "y")}[table]
        value = self.rowid() if table == "c" else self.name()
        change = self.rng.choice([
            f"{number} = {number} + 1", f"{number} = {self.number()}", f"{text} = {value}", f"{text} = {value}, {number} = {self.number()}",
            f"rowid = {self.rowid()}", "rowid = rowid + 1", f"{number} = (SELECT count(*) FROM c WHERE {self.condition('c')})", f"{number} = (SELECT max(rowid) FROM k) % {9 * self.width}", f"{number} = (SELECT count(*) FROM above)",
        ])  # fmt: skip
        return Step(f"UPDATE {words}{table} SET {change} WHERE {where}{self.returning()}")

    def change_list(self):
        if self.has_words and self.rng.random() < 0.3:
            return Step("REINDEX words")
        return Step(self.rng.choice(["CREATE INDEX IF NOT EXISTS extra ON c(b, p)", "CREATE INDEX IF NOT EXISTS extra ON k(x)", "DROP INDEX IF EXISTS extra", "CREATE TABLE IF NOT EXISTS more(x)", "DROP TABLE IF EXISTS more", "ANALYZE", "ANALYZE",
                                     "ALTER TABLE more ADD y DEFAULT 5", "ALTER TABLE k ADD CONSTRAINT always CHECK (rowid IS NOT 'x')", "ALTER TABLE k DROP CONSTRAINT always", "ALTER TABLE k ADD wide DEFAULT 5", "ALTER TABLE k DROP wide",
                                     f"CREATE VIEW IF NOT EXISTS changing AS SELECT id, a FROM p WHERE a > {self.number()}", "CREATE VIEW IF NOT EXISTS changing(r) AS SELECT rowid FROM k", "DROP VIEW IF EXISTS changing"]))


class History:
    """Plays one random history, and checks it while it runs."""

    def __init__(self, path, seed):
        self.path, self.seed, self.seen, self.log = path, seed, collections.Counter(), []
        self.rng = random.Random(f"transactions {seed}")
        # How a query joins decides which pages it reads, and so what bqlite writes down.
        self.joins = ["", "loops", "hashes", str(seed)][seed % 4]
        # In most histories, the log starts again and again, also while transactions are open.
        self.short_log = ["", "1", "4", "12"][seed // 4 % 4]
        self.generator = Generator(self.rng)
        # The table with a full-text index, and the columns of the index.
        self.words = [None, ("p", ["name", "a"]), ("c", ["p", "b"])][seed % 3]
        self.generator.has_words = bool(self.words)
        # The commits so far, one after another.
        self.serial = connect(":memory:")
        self.serial.execute("PRAGMA foreign_keys = ON")
        self.other, self.index = None, None
        self.open = {}
        self.now = 1  # The current session of the shell.
        self.commits = {}  # The transaction of each commit, by its number.
        self.last = 0

    def log_state(self):
        """How many commits the index of the log counts, and the salt of the log. Each new start of the log has another salt."""
        while True:
            # The state is there twice. If the two differ, somebody writes it now.
            state = os.pread(self.index.fileno(), 96, 0)
            if state[:48] == state[48:]:
                return int.from_bytes(state[8:12], "little"), state[32:36]

    def fail(self, what, *details):
        file = pathlib.Path(tempfile.gettempdir(), f"bqlite-history-{self.seed}.sql")
        file.write_text("\n".join(self.log))
        check(False, f"{what}. The history with seed {self.seed} is in {file}", *details)

    def count(self, transaction, step):
        """Counts what a step with a WITH, a view, RETURNING, or ON CONFLICT did."""
        self.seen["a view gives rows"] += bool(step.rows) and bool(re.search("FROM (above|many|changing)", step.sql))
        self.seen["a WITH gives rows"] += bool(step.rows) and step.sql.startswith("WITH")
        self.seen["a WITH reads its own name"] += "UNION SELECT" in step.sql and not step.error
        self.seen["a WITH before a change"] += step.sql.startswith("WITH") and "FROM w)" in step.sql and " SELECT * FROM w" not in step.sql and not step.error
        self.seen["a view is created or dropped"] += " VIEW " in step.sql and not step.error
        self.seen["ALTER TABLE changes a table"] += "ALTER" in step.sql and not step.error
        self.seen["a full-text index is made again"] += step.sql.startswith("REINDEX") and not step.error
        if " MATCH " in step.sql and not step.error:
            is_query = step.sql.startswith("SELECT rowid")
            self.seen["MATCH finds a row"] += is_query and bool(step.rows)
            self.seen["MATCH finds nothing"] += is_query and not step.rows
            self.seen["a change has MATCH"] += step.sql.startswith(("UPDATE", "DELETE"))
            self.seen["rank gives a number"] += " rank" in step.sql.replace("(", " ") and is_query and bool(step.rows)
            self.seen["a change has rank"] += "rank" in step.sql and step.sql.startswith(("UPDATE", "DELETE"))
        if " RETURNING " not in step.sql:
            return
        shown = [line.split("|")[1] for line in step.rows if line.startswith("new|")]
        # An INSERT gives each new row a token, and writes it at the start of the row.
        given = re.findall(r"(?:\(|INSERT INTO k\(token, x, y\) SELECT )(\d+), ", step.sql) if step.sql.startswith("INSERT") else shown
        self.seen["RETURNING shows a row"] += bool(shown)
        self.seen["RETURNING has a query"] += bool(shown) and "SELECT" in step.sql.split(" RETURNING ")[1]
        self.seen["a statement without BEGIN has RETURNING"] += bool(shown) and transaction.kind == "alone"
        self.seen["RETURNING shows nothing, because the statement fails"] += bool(step.error)
        self.seen["DO UPDATE changes a row"] += "DO UPDATE" in step.sql and not set(shown) <= set(given)
        self.seen["DO NOTHING skips a row"] += "DO NOTHING" in step.sql and "DO UPDATE" not in step.sql and " OR " not in step.sql and not step.error and len(shown) < len(given)

    def say(self, session, text):
        if session != self.now:
            text, self.now = f".session {session}\n{text}", session
        answer = self.shell.run(text)
        if self.index and (salt := self.log_state()[1]) != self.salt:
            self.seen["the log started again beside an open concurrent transaction"] += any(open.kind == "BEGIN CONCURRENT" and open.twin for open in self.open.values())
            self.salt = salt
        self.log += [text, *(f"-- {line}" for line in answer.splitlines())]
        return answer

    def make_file(self):
        """The same random tables for both programs. The shell stays open as long as this history lasts."""
        programs.create(self.path)
        programs.use_wal(self.path, always=True)
        self.shell = programs.bqlite_session(self.path, self.joins, self.short_log)
        self.shell.run(".nullvalue NULL")
        schema = list(self.generator.schema())
        for sql in schema:
            with contextlib.suppress(sqlite3.IntegrityError):
                self.serial.execute(sql)
        # SQLite refused some of the random rows. bqlite gets the others in one commit.
        rows = [f"INSERT INTO {table}({columns}) VALUES ({', '.join('NULL' if v is None else repr(v) for v in row)})" for table, columns in (("p", "id, token, a, name"), ("c", "id, token, p, b"), ("k", "rowid, token, x, y")) for row in self.serial.execute(f"SELECT {columns} FROM {table}")]
        # The numbers of ANALYZE change the plans, and so what bqlite writes down about reads.
        analyze = ["ANALYZE"] if self.rng.random() < 0.5 else []
        for sql in analyze:
            self.serial.execute(sql)
        words = [f"CREATE FULLTEXT INDEX words ON {self.words[0]}({', '.join(self.words[1])})"] if self.words else []
        self.say(1, "".join(f"{sql};\n" for sql in ["BEGIN", *(sql for sql in schema if sql.startswith("CREATE")), *words, *rows, *analyze, "COMMIT"]))
        self.last = self.newest()
        # This stays open until the end. If a program closes a file, the system drops all locks that it has on it, also those of the
        # sqlite3 inside this program.
        self.index = self.path.with_name(self.path.name + "-shm").open("rb")
        self.salt = self.log_state()[1]

    def play(self):
        self.make_file()
        sessions = self.rng.randint(2, 4)
        with_other, with_lists = self.rng.random() < 0.15, self.rng.random() < 0.15
        for _ in range(self.rng.randint(12, 45)):
            if with_other and self.rng.random() < 0.08:
                self.other_program()
            else:
                self.step(self.rng.randint(1, sessions), with_lists)
        for session in list(self.open):
            self.end(session, "COMMIT")
            if session in self.open:
                self.end(session, "ROLLBACK")
        self.check_end()
        return self.seen

    def newest(self):
        """The number of the last commit, from a session that does nothing else."""
        return int(re.search(r"\* 9: .* as of commit (\d+)", self.say(9, "BEGIN; SELECT 1;\n.sessions\nCOMMIT;"))[1])

    # --- One step ---

    def step(self, session, with_lists):
        transaction, kind = self.open.get(session), self.rng.random()
        if transaction and transaction.steps and kind < 0.3:
            return self.end(session, "ROLLBACK" if self.rng.random() < 0.08 else "COMMIT")
        if not transaction and kind < 0.03:
            return self.say(session, f"PRAGMA wal_checkpoint({self.rng.choice(['PASSIVE', 'TRUNCATE'])});")
        if not transaction and kind < 0.8:
            return self.begin(session, self.rng.choice(["BEGIN CONCURRENT"] * 8 + ["BEGIN", "BEGIN IMMEDIATE"]))
        make = self.generator.change_list if with_lists and self.rng.random() < 0.08 else self.rng.choice([self.generator.select, self.generator.change])
        self.run(transaction or Transaction(session, "alone"), make())

    def begin(self, session, kind):
        answer = self.say(session, f"{kind};")
        if kind == "BEGIN IMMEDIATE" and any(reason in answer for reason in NOT_NOW):
            return
        if answer:
            self.fail(f"{kind} fails", answer)
        self.open[session] = Transaction(session, kind)
        if kind == "BEGIN IMMEDIATE":
            self.open[session].begin(self.serial, self.last)

    def run(self, transaction, step):
        step.take(self.say(transaction.session, step.text()))
        refused = any(reason in step.error for reason in NOT_NOW)
        # As in sqlite3, the first statement takes the snapshot. If an INSERT was refused, that is the question for its tokens.
        if not transaction.twin and (not refused or step.asks):
            transaction.begin(self.serial, self.last)
        if refused:
            if step.rows:
                self.fail("a refused statement shows rows", step.sql, step.rows)
            self.seen["statements refused because of a lock or an old snapshot"] += 1
            return
        if different := transaction.run_first(step):
            self.fail(f"session {transaction.session} did not see its snapshot, commit {transaction.snapshot}", different)
        transaction.steps.append(step)
        self.count(transaction, step)
        if transaction.kind == "alone":
            self.commit(transaction)
        elif "The whole transaction was rolled back" in step.error:
            self.finish(transaction, "ended by OR ROLLBACK")

    def end(self, session, how):
        transaction, step = self.open[session], Step(how)
        step.take(self.say(session, f"{how};"))
        if any(reason in step.error for reason in NOT_NOW):
            self.seen["commits refused because of a lock"] += 1
        elif step.error.startswith("FOREIGN KEY"):
            # The transaction stays open. SQLite must refuse this too.
            self.seen["commits refused because of a deferred key"] += 1
            if different := step.run_again(transaction.twin):
                self.fail("only bqlite refuses the commit", different)
            transaction.steps.append(step)
        elif CONFLICT in step.error:
            self.check_failure(transaction, step.error)
            self.finish(transaction, "failed")
        elif step.error or step.rows:
            self.fail(f"{how} fails", step.error, step.rows)
        elif how == "ROLLBACK" or not transaction.twin:
            self.finish(transaction, "rolled back" if transaction.twin else "empty")
        else:
            self.commit(transaction)

    def other_program(self):
        """sqlite3 makes a commit, if nobody writes now."""
        if not self.other:
            self.other = connect(self.path, timeout=0)
            self.other.execute("PRAGMA foreign_keys = ON")
            self.other.execute("PRAGMA synchronous = OFF")
        try:
            self.other.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            self.seen["sqlite3 had to wait"] += 1
            return
        transaction = Transaction(0, "sqlite3")
        transaction.begin(self.serial, self.last)
        for step in (self.generator.change(), self.generator.select()):
            step.run_first(self.other)
            self.log.append(f"-- sqlite3: {step.for_sqlite()}; {step.rows} {step.error}")
            if different := transaction.run_first(step):
                self.fail("sqlite3 sees another state than the commits before it left", different)
            transaction.steps.append(step)
            if not self.other.in_transaction:
                return
        try:
            self.other.execute("COMMIT")
        except sqlite3.IntegrityError:
            self.other.execute("ROLLBACK")
            return
        # sqlite3 can also write pages in which nothing changed. This counts as a commit too.
        if (newest := self.newest()) > self.last:
            self.last = newest - 1
            self.commit(transaction, True)

    # --- The checks ---

    def commit(self, transaction, wrote=False):
        """The transaction must give the same results behind all commits before it."""
        if wrote or transaction.changed():
            if different := transaction.run_again(self.serial):
                self.fail(f"not serializable: the transaction of session {transaction.session} saw commit {transaction.snapshot}, and in its place behind commit {self.last} it gives another result", different)
            self.seen["made again on newer pages"] += transaction.kind == "BEGIN CONCURRENT" and transaction.snapshot < self.last
            self.last += 1
            self.commits[self.last] = transaction
            self.finish(transaction, "committed")
        else:
            self.seen["read an old state"] += transaction.snapshot < self.last
            self.finish(transaction, "committed without a change")

    def finish(self, transaction, how):
        self.open.pop(transaction.session, None)
        self.seen[f"{transaction.kind}: {how}"] += 1
        if transaction.twin:
            transaction.twin.close()

    def was_alone(self, number):
        """Whether this commit can come from a time when only its session was open. Then nobody kept a list of its changes."""
        return False

    def check_reason(self, transaction, error, changed, last):
        """The message must name a commit that came after the snapshot."""
        later = {number: self.commits[number] for number in range(transaction.snapshot + 1, last + 1)}
        if found := re.match(r"commit (\d+) of session (\d+) ", error):
            blamed = later.get(int(found[1]))
            fits = blamed is not None and blamed.session == int(found[2])
        else:
            fits = "somebody else changed the file" in error and any(other.kind == "sqlite3" or self.was_alone(number) for number, other in later.items())
        if not fits or transaction.kind != "BEGIN CONCURRENT" or not changed:
            self.fail("a transaction failed without a reason", error, f"it saw commit {transaction.snapshot}, and the last one is {last}")

    def check_failure(self, transaction, error):
        self.check_reason(transaction, error, transaction.changed(), self.last)
        db = copy_of(self.serial)
        if not transaction.run_again(db):
            why = "sqlite3 made a commit" if "somebody else changed the file" in error else "the list of tables changed" if "a table or an index" in error else "same rows or empty places, but nothing that mattered"
            self.seen[f"not needed: {why}"] += 1
        db.close()

    def check_end(self):
        if self.other:
            self.other.close()
        self.index.close()
        out, status = self.shell.leave()
        if out or status not in (0, 1):
            self.fail("the shell stopped", out, status)
        if self.path.with_name(self.path.name + "-wal").exists():
            self.fail("the last session did not remove the log")
        file = sqlite3.connect(self.path)
        if (found := file.execute("PRAGMA integrity_check").fetchall()) != [("ok",)]:
            self.fail("integrity_check fails", found)
        for sql in DUMPS:
            if (ours := file.execute(sql).fetchall()) != (wanted := self.serial.execute(sql).fetchall()):
                self.fail("the file has other rows in the end", sql, ours, wanted)
        file.close()
        if self.words:
            self.check_words()
        self.serial.close()
        if self.joins == "hashes":
            self.seen["hash joins in commits"] += sum("JOIN" in step.sql for transaction in self.commits.values() if transaction.kind != "sqlite3" for step in transaction.steps)

    def check_words(self):
        """The full-text index must have the words of the rows. If sqlite3 changed a row, it may be old, but REINDEX makes it right."""
        table, columns = self.words
        with compare_search.connect(self.path) as file:
            is_old = compare_search.index_in(file, "words")[2] == [(b"pairs1", 1)]
        if is_old:
            if not self.seen["sqlite3: committed"]:
                self.fail("a full-text index is old, but only bqlite changed the file")
            programs.run_bqlite(self.path, "REINDEX words;")
            self.seen["a full-text index is old"] += 1
        with compare_search.connect(self.path) as file:
            found, wanted = compare_search.index_in(file, "words"), compare_search.index_of(file, table, "id", columns)
        if found != wanted:
            self.fail("the full-text index does not fit the rows", *(f"{sorted(set(a) - set(b))[:5]} are too many, {sorted(set(b) - set(a))[:5]} are missing" for a, b in zip(found, wanted)))
        self.seen["a full-text index is right"] += not is_old


# What `.sessions` says after each statement in a file of `parallel`.
STATUS = re.compile(r"\* \d+: (?:no transaction(?:\. The last one saw commit (?P<saw>\d+) and made (?:no commit|commit (?P<made>\d+)\. Its sync saved (?P<together>\d+)))?|BEGIN.*)")


class ParallelHistory(History):
    """Plays random files with `bqlite parallel`, and checks them when all are done. The shell of `make_file` stays open, so that
    nobody deletes the log. Otherwise the numbers of the commits would start again."""

    def play(self):
        self.make_file()
        self.first = self.last
        # In half of the histories, all writers can share their syncs: concurrent transactions, and statements without BEGIN.
        self.all_share = self.rng.random() < 0.5
        with_other = not self.all_share and self.rng.random() < 0.5
        with_lists = self.rng.random() < 0.1
        plans = [self.random_file(with_lists) for _ in range(self.rng.randint(4, 8))]
        files = [self.path.with_name(f"{self.path.name}-{number}.sql") for number in range(1, len(plans) + 1)]
        for file, plan in zip(files, plans):
            steps = [step if isinstance(step, str) else step.text(".sessions\n") for step in plan]
            file.write_text(".nullvalue NULL\n" + "".join(f"{step}\n.sessions\n" for step in steps))
            self.log += [f"-- {file}", file.read_text()]

        process = subprocess.Popen([programs.bqlite, "parallel", str(self.path), *map(str, files)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=programs.settings(self.path.name, self.joins, self.short_log))
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            other = pool.submit(self.write_with_sqlite3, process) if with_other else None
            starts = pool.submit(self.watch_log, process)
            out, errors = process.communicate(timeout=120)
            self.done = other.result() if other else []
            self.starts = starts.result()
        self.log.append(out.decode())
        if errors or process.returncode not in (0, 1):
            self.fail("bqlite parallel stopped", process.returncode, errors.decode())
        for session, (plan, answer) in enumerate(zip(plans, re.split(r"^--- .*\n", out.decode(), flags=re.M)[1:], strict=True), 1):
            self.read_answers(session, plan, iter(answer.splitlines()))
        self.check_order()
        self.check_end()
        for file in files:
            file.unlink()
        return collections.Counter({f"threads, {what}": number for what, number in self.seen.items()})

    def was_alone(self, number):
        """The files start one after another. On a busy computer, the first one can make commits before the second one is open."""
        until = [self.commits[i] for i in range(self.first + 1, number + 1)]
        return all(one.session == until[0].session and one.kind != "BEGIN CONCURRENT" for one in until)

    # --- What the files do ---

    def random_file(self, with_lists):
        """The steps of one session. A text is a statement that starts or ends a transaction, or a checkpoint."""
        plan = []
        for _ in range(self.rng.randint(3, 8)):
            kind = self.rng.choice(["BEGIN CONCURRENT"] * 5 + ["alone"] * 5 + ([] if self.all_share else ["BEGIN", "BEGIN IMMEDIATE"]))
            if self.rng.random() < 0.04:
                plan.append(f"PRAGMA wal_checkpoint({'PASSIVE' if self.all_share else self.rng.choice(['PASSIVE', 'TRUNCATE'])});")
            if kind == "alone":
                # Several in a row, because one is much shorter than a transaction.
                plan += [self.generator.change_list() if with_lists and self.rng.random() < 0.08 else self.random_step(False) for _ in range(self.rng.randint(1, 4))]
                continue
            plan.append(f"{kind};")
            for _ in range(self.rng.randint(1, 5)):
                plan.append(self.generator.change_list() if with_lists and self.rng.random() < 0.08 else self.random_step(True))
                if "OR ROLLBACK" in plan[-1].sql:
                    break  # After it, the transaction can be over.
            # The next one matters only if the one before was refused.
            plan += [*(["ROLLBACK;"] if self.rng.random() < 0.08 else ["COMMIT;"] * 3), "ROLLBACK;"]
        return plan

    def random_step(self, in_transaction):
        """If a statement runs alone, somebody else can change its rows before the question for their rowids. So only RETURNING can tell them."""
        while True:
            step = self.rng.choice([self.generator.select, self.generator.change, self.generator.change])()
            if in_transaction or not step.asks:
                return step

    def write_with_sqlite3(self, process):
        """sqlite3 makes commits as long as the other program runs, and returns them. Each one changes a row, so that it counts."""
        done = []
        db = connect(self.path, timeout=20)
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA synchronous = OFF")
        while process.poll() is None:
            transaction = Transaction(0, "sqlite3")
            db.execute("BEGIN IMMEDIATE")
            for step in (Step(f"INSERT OR REPLACE INTO k(rowid, x) VALUES (-5, {self.generator.number()})"), self.generator.change(), self.generator.select()):
                if db.in_transaction:
                    step.run_first(db)
                    transaction.steps.append(step)
            with contextlib.suppress(sqlite3.IntegrityError):
                if db.in_transaction:
                    db.execute("COMMIT")
                    transaction.how = "committed"
                    done.append(transaction)
            if db.in_transaction:
                db.execute("ROLLBACK")
            time.sleep(0.02)
        db.close()
        return done

    def watch_log(self, process):
        """For each new start of the log: the last commit that was seen before it, and the first one after it."""
        starts, (commit, salt) = [], self.log_state()
        while process.poll() is None:
            before, old_salt = commit, salt
            commit, salt = self.log_state()
            if salt != old_salt:
                starts.append((before, commit))
            time.sleep(0.0005)
        return starts

    # --- What they answered ---

    def read_answers(self, session, plan, lines):
        """Finds the transactions of a session in the lines that it printed."""
        transaction = None
        for step in plan:
            control = step if isinstance(step, str) else ""
            answer, statuses = [], []
            while len(statuses) < (1 if control or not step.asks else 2):
                if (line := next(lines, None)) is None:
                    self.fail(f"session {session} stopped at this step, or its status is unknown", step, *answer)
                if found := STATUS.fullmatch(line):
                    statuses.append(found)
                else:
                    answer.append(line)
            # After OR ROLLBACK, the question for the rowids can be a transaction of its own. So only the status before it counts.
            status = statuses[0]
            self.saw, self.made, self.together = (int(status[name] or 0) for name in ("saw", "made", "together"))
            if control:
                step = Step(control[:-1])
            step.take("\n".join(answer))
            refused = any(reason in step.error for reason in NOT_NOW)
            if refused:
                # Everybody waits for the lock. Only a transaction that read something and wants to write now is refused.
                if control or not transaction or transaction.kind != "BEGIN" or not transaction.steps:
                    self.fail(f"session {session} was refused, but it could wait", step.sql, step.error)
                if step.rows:
                    self.fail("a refused statement shows rows", step.sql, step.rows)
                self.seen["refused because it read something before"] += 1

            if control.startswith("BEGIN"):
                if step.error:
                    self.fail(f"{control} fails in session {session}", step.error)
                transaction = Transaction(session, control[:-1])
            elif control.startswith("PRAGMA"):
                if step.error:
                    self.fail(f"{control} fails in session {session}", step.error)
            elif control and not transaction:
                if "no transaction is open" not in step.error:
                    self.fail(f"{control} works in session {session} without a transaction", step.error)
            elif control:
                if self.end_in_file(transaction, step):
                    transaction = None
            elif not transaction:
                transaction = Transaction(session, "alone")
                transaction.steps.append(step)
                self.count(transaction, step)
                self.finish_in_file(transaction, "committed")
                transaction = None
            elif not refused:
                transaction.steps.append(step)
                self.count(transaction, step)
                if "The whole transaction was rolled back" in step.error:
                    self.finish_in_file(transaction, "ended by OR ROLLBACK")
                    transaction = None

    def end_in_file(self, transaction, step):
        """Returns whether the transaction is over."""
        if step.error.startswith("FOREIGN KEY"):
            self.seen["commits refused because of a deferred key"] += 1
            transaction.steps.append(step)
            return False
        if step.error and CONFLICT not in step.error or step.rows:
            self.fail(f"{step.sql} fails in session {transaction.session}", step.error, step.rows)
        transaction.error = step.error
        self.finish_in_file(transaction, "failed" if step.error else "rolled back" if step.sql == "ROLLBACK" else "committed")
        return True

    def finish_in_file(self, transaction, how):
        transaction.how, transaction.snapshot, transaction.made = how, self.saw, self.made if how == "committed" else 0
        transaction.together = self.together
        self.done.append(transaction)
        if transaction.made:
            self.seen[f"commits whose sync saved {self.together}"] += 1
        elif how == "committed":
            how = "committed without a change"
        self.seen[f"{transaction.kind}: {how}"] += 1

    # --- The order ---

    def check_order(self):
        """Runs all transactions again, one after another. Each one also runs in the state of its snapshot."""
        last = self.newest()
        ours = [transaction for transaction in self.done if transaction.kind != "sqlite3" and transaction.made]
        self.commits = {transaction.made: transaction for transaction in ours}
        # sqlite3 made the commits that nobody else made, in the same order.
        free = [number for number in range(self.first + 1, last + 1) if number not in self.commits]
        theirs = [transaction for transaction in self.done if transaction.kind == "sqlite3"]
        if len(self.commits) != len(ours) or len(free) != len(theirs):
            self.fail(f"the numbers of the commits are wrong. sqlite3 made {len(theirs)}, and these belong to nobody", free, f"the others go from {self.first + 1} to {last}", sorted(transaction.made for transaction in ours))
        for number, transaction in zip(free, theirs):
            transaction.snapshot, self.commits[number] = number - 1, transaction
        self.seen["sqlite3: committed"] += len(theirs)
        self.check_syncs(last)
        # Who saw an older commit began before the log started again, and who made a newer one ended after it.
        self.seen["the log started again beside an open concurrent transaction"] += sum(
            any(transaction.kind == "BEGIN CONCURRENT" and transaction.snapshot < before and transaction.made > after for transaction in ours) for before, after in self.starts)

        for self.last in range(self.first, last + 1):
            if self.last > self.first:
                transaction = self.commits[self.last]
                if transaction.snapshot >= self.last:
                    self.fail(f"commit {self.last} says that it saw commit {transaction.snapshot}")
                if transaction.kind == "alone" and transaction.snapshot != self.last - 1:
                    self.fail(f"a statement without BEGIN made commit {self.last}, but it did not see the commit before it, only commit {transaction.snapshot}")
                if different := transaction.run_again(self.serial):
                    self.fail(f"not serializable: the transaction of session {transaction.session} saw commit {transaction.snapshot}, and in its place as commit {self.last} it gives another result", different)
                self.seen["made again on newer pages"] += transaction.kind == "BEGIN CONCURRENT" and transaction.snapshot < self.last - 1
            for transaction in self.done:
                if transaction.snapshot == self.last:
                    self.check_transaction(transaction, last)
        if wrong := [transaction.snapshot for transaction in self.done if not self.first <= transaction.snapshot <= last]:
            self.fail("transactions saw commits that nobody made", wrong)

    def check_syncs(self, last):
        """The commits of one sync come one after another, and all of them know how many they are."""
        number = self.first + 1
        while number <= last:
            together = 1 if self.commits[number].kind == "sqlite3" else self.commits[number].together
            group = [self.commits.get(other) for other in range(number, number + together)]
            if together > 1 and not all(other and other.kind != "sqlite3" and other.together == together for other in group):
                self.fail(f"commit {number} says that its sync saved {together} commits, but the next ones say something else", [other and (other.kind, other.made, other.kind != "sqlite3" and other.together) for other in group])
            kinds = {other.kind for other in group}
            if together > 1 and "alone" in kinds:
                self.seen["syncs that statements without BEGIN shared"] += 1
                self.seen["syncs that they shared with concurrent transactions"] += "BEGIN CONCURRENT" in kinds
            number += together

    def check_transaction(self, transaction, last):
        """Here the serial copy is in the state of its snapshot."""
        transaction.begin(self.serial, transaction.snapshot)
        for step in transaction.steps:
            if different := transaction.run_first(step):
                self.fail(f"session {transaction.session} did not see its snapshot, commit {transaction.snapshot}", different)
        changed = transaction.changed()
        transaction.twin.close()
        if transaction.how == "committed" and transaction.kind != "sqlite3" and changed != bool(transaction.made):
            self.fail(f"session {transaction.session} made commit {transaction.made}, but whether it changed something is: {changed}", *(step.sql for step in transaction.steps))
        if transaction.how == "failed":
            self.check_reason(transaction, transaction.error, changed, last)


def play(folder, kind, seed):
    path = folder / f"{kind.__name__}-{seed}.db"
    seen = kind(path, seed).play()
    path.unlink()
    return seen


def main():
    if programs.CONCURRENT:
        return print("compare_transactions: not run. It chooses the kind of each transaction itself.")
    started = time.monotonic()
    counts = {History: HISTORIES, ParallelHistory: WITH_THREADS}
    if len(sys.argv) > 1:
        counts = dict.fromkeys(counts, int(sys.argv[1]))
    first = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    with tempfile.TemporaryDirectory(prefix="bqlite-transactions-") as name:
        folder = pathlib.Path(name)
        programs.build(folder)
        seen = collections.Counter()
        with concurrent.futures.ThreadPoolExecutor(programs.JOBS) as pool:
            for job in concurrent.futures.as_completed([pool.submit(play, folder, kind, seed) for kind, count in counts.items() for seed in range(first, first + count)]):
                seen += job.result()
    both = ("made again on newer pages", "commits refused because of a deferred key", "BEGIN CONCURRENT: failed", "BEGIN CONCURRENT: ended by OR ROLLBACK", "sqlite3: committed", "hash joins in commits", "the log started again beside an open concurrent transaction", "a full-text index is right", *KINDS)
    for what in ("syncs that statements without BEGIN shared", "syncs that they shared with concurrent transactions"):
        check(seen[f"threads, {what}"] > counts[ParallelHistory] / 20, f"there are hardly any {what}", seen)
    check(seen["threads, refused because it read something before"], "no transaction of a thread was refused", seen)
    for what in ("read an old state", "a full-text index is made again", *both, *(f"threads, {what}" for what in both)):
        check(seen[what], f"this never happened: {what}", seen)
    print(f"compare_transactions: {counts[History]} random histories in turns and {counts[ParallelHistory]} with threads are serializable, {time.monotonic() - started:.0f} seconds")
    for where, name in (("", "in turns"), ("threads, ", "with threads")):
        failed, committed, again = (seen[f"{where}{what}"] for what in ("BEGIN CONCURRENT: failed", "BEGIN CONCURRENT: committed", "made again on newer pages"))
        print(f"  {name}: of {failed + committed} concurrent transactions with changes, {failed} failed, and {again} were made again on newer pages")
    print(f"  in turns: {sum(number for what, number in seen.items() if what.startswith('not needed'))} of the failures were not needed")
    # Each commit says how many its sync saved.
    commits = {together: seen[f"threads, commits whose sync saved {together}"] for together in range(1, 9)}
    shared = sum(number / together for together, number in commits.items() if together > 1)
    check(shared > counts[ParallelHistory] / 10, "hardly any sync saved more than one commit", commits)
    print(f"  with threads: {sum(commits.values())} commits needed {shared + commits[1]:.0f} syncs, and {shared:.0f} of these saved more than one commit")
    print("  " + ", ".join(f"{what}: {number}" for what, number in sorted(seen.items())))


if __name__ == "__main__":
    main()
