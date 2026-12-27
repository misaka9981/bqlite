"""Random transactions from several sessions of one shell at the same time, checked by the definition of serializable.

For every history, a fresh SQLite in memory runs the same transactions one after another:

  1. Each transaction, also one that failed, must have seen the state of its snapshot, and its own changes.
  2. Each transaction that was committed must give the same results again in its place in the order of the commits.
  3. In the end, the tables must be the same, and sqlite3 must find the file in order.
  4. A transaction may fail only for a commit that came after its snapshot. If its results would have been the same after
     that commit, the failure was not needed. This is allowed, and counted.

SQLite does not know what bqlite wrote down about reads. So this finds a read that is missing there.

  python3 -I tests/compare_transactions.py [NUMBER OF HISTORIES [FIRST SEED]]
"""

import collections
import concurrent.futures
import contextlib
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

HISTORIES = 120
TABLES = ("p", "c", "k")
DUMPS = [*(f"SELECT rowid, * FROM {table} ORDER BY rowid" for table in TABLES), "SELECT name FROM sqlite_master ORDER BY name"]

# What bqlite says when a statement or a commit could not run now. It has no result then, and the transaction stays as it was.
NOT_NOW = ("somebody else is changing the file", "changed the file after this transaction began to read it")
# No history comes near this rowid.
FREE = 1000000
CONFLICT = "Please try again"


class Step:
    """One statement. With `tokens`, it adds rows without a rowid, and `look` asks which ones they got. A token is in no
    other row, so asking reads nothing that somebody else changes."""

    def __init__(self, sql, tokens=(), table="", rowids=None):
        self.sql, self.tokens, self.table, self.rowids = sql, tokens, table, rowids
        self.rows, self.error = [], ""

    def text(self):
        """For bqlite."""
        return f"{self.sql};\n{self.look()};" if self.tokens else f"{self.sql};"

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

    def for_sqlite(self, free=FREE):
        """The same statement, but with the rowids that bqlite chose. The rows that bqlite did not add get those from `free` on."""
        if not self.tokens:
            return in_rowid_order(self.sql)
        chosen = dict(line.split("|") for line in self.rows)
        return self.rowids({token: int(chosen.get(str(token), free + i)) for i, token in enumerate(self.tokens)})

    def answer_of(self, db, sql):
        rows, error = [], ""
        try:
            rows = db.execute(sql).fetchall()
        except sqlite3.Error as e:
            error = str(e)
        if self.tokens:
            rows += db.execute(self.look()).fetchall()
        lines = ["|".join("NULL" if value is None else str(value) for value in row) for row in rows]
        return lines if "ORDER BY" in self.sql else sorted(lines), error

    def run_first(self, db):
        """For a step of sqlite3 itself."""
        self.rows, self.error = self.answer_of(db, in_rowid_order(self.sql))

    def run_again(self, db):
        """What is different in SQLite, or an empty text."""
        sql = self.for_sqlite(self.free_rowid(db))
        lines, error = self.answer_of(db, sql)
        same = lines == self.rows and bool(error) == bool(self.error) and self.error.startswith(error)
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
    """bqlite updates rows in the order of their rowids. SQLite can take the order of an index, and then OR IGNORE can skip another row."""
    return re.sub(r"^(UPDATE (?:OR \w+ )?\w+) SET", r"\1 NOT INDEXED SET", sql)


class Transaction:
    """`kind` is its BEGIN, or "alone" for a statement without one, or "sqlite3" for a transaction of the other program."""

    def __init__(self, session, kind):
        self.session, self.kind, self.steps = session, kind, []
        self.twin = None  # SQLite in memory, with the state of the snapshot. It gets the same steps at once.
        self.snapshot = 0  # The number of the last commit that this transaction sees.

    def begin(self, db, snapshot):
        self.twin, self.snapshot = copy_of(db), snapshot
        self.before, self.undone = self.state(), 0
        if self.kind != "alone":
            self.twin.execute("BEGIN")

    def state(self):
        return self.twin.execute("PRAGMA schema_version").fetchone()[0], self.twin.total_changes

    def changed(self):
        """Whether it changed something. If not, its commit writes nothing, and its place in the order is its snapshot."""
        version, changes = self.state()
        return (version, changes - self.undone) != self.before

    def run_first(self, step):
        """Runs a step in the state of the snapshot. Returns what is different."""
        changes = self.twin.total_changes
        different = step.run_again(self.twin)
        if step.error.startswith("FOREIGN KEY"):
            # The whole statement was undone, but SQLite still counts the rows that OR REPLACE deleted.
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


def copy_of(db):
    copy = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
    db.backup(copy)
    copy.execute("PRAGMA foreign_keys = ON")
    return copy


class Generator:
    """Tables with few different values, so that the transactions meet often. In some histories there are more, so that they
    often miss each other. With long names, the tables and indexes have several pages, and a commit splits and merges them."""

    def __init__(self, rng):
        self.rng, self.token = rng, 0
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
        yield f"CREATE TABLE p(id INTEGER PRIMARY KEY, token INT UNIQUE, a INT, name TEXT{pick(['', ' COLLATE NOCASE'])}{pick(['', ' UNIQUE', ' UNIQUE ON CONFLICT REPLACE', ' UNIQUE ON CONFLICT IGNORE'])})"
        yield f"CREATE TABLE c(id INTEGER PRIMARY KEY, token INT UNIQUE, p INT{pick(['', ' NOT NULL'])} REFERENCES p{action()}{deferred}, b INT CHECK (b < {9 * self.width}))"
        yield f"CREATE TABLE k(token INT UNIQUE, x INT, y TEXT{pick(['', ', UNIQUE (x, y)', ', UNIQUE (y, x) ON CONFLICT REPLACE'])})"
        yield from self.indexes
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
        if explicit is None and self.rng.random() < 0.15:
            # What it adds depends on what it counts. Two of these at the same time are a write skew.
            token, other = self.new_token(), self.rng.choice(TABLES)
            text = f"SELECT {token}{{}}, count(*), {self.name()} FROM {other} WHERE {self.condition(other)}"
            return Step(f"INSERT INTO k(token, x, y) {text.format('')}", [token], "k", lambda rowids: f"INSERT INTO k(token, rowid, x, y) {text.format(f', {rowids[token]}')}")
        rows = {self.new_token(): values() for _ in range(self.rng.choice([1, 1, 1, 2, 3]))}
        with_rowids = lambda rowids: f"INSERT {words}INTO {table}(token, rowid, {columns}) VALUES {', '.join(f'({token}, {rowids[token]}, {row})' for token, row in rows.items())}"
        if explicit or explicit is None and self.rng.random() < 0.4:
            return Step(with_rowids({token: self.rowid() for token in rows}))
        return Step(f"INSERT {words}INTO {table}(token, {columns}) VALUES {', '.join(f'({token}, {row})' for token, row in rows.items())}", list(rows), table, with_rowids)

    def condition(self, table):
        number, text = {"p": ("a", "name"), "c": ("b", "p"), "k": ("x", "y")}[table]
        text_value = self.rowid() if table == "c" else self.name()
        low = self.number()
        return self.rng.choice([
            f"rowid = {self.rowid()}", f"rowid = {self.rowid()}", f"rowid BETWEEN {low} AND {low + 2}", f"rowid > {self.rowid()}", f"rowid IN ({self.rowid()}, {self.rowid()})",
            f"{number} = {low}", f"{number} > {low}", f"{number} BETWEEN {low} AND {low + 1}", f"{number} IN ({low}, {self.number()})", f"{number} IS NULL",
            f"{text} = {text_value}", f"{text} >= {text_value}", f"{text} = {text_value} AND {number} < {low}", "1",
        ])  # fmt: skip

    def select(self):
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
            "SELECT id FROM p WHERE NOT EXISTS (SELECT 1 FROM c WHERE c.p = p.id)",
            f"SELECT EXISTS (SELECT 1 FROM {table} WHERE {where})",
        ]))  # fmt: skip

    def change(self):
        table, kind = self.rng.choice(TABLES), self.rng.random()
        if kind < 0.45:
            return self.insert(table)
        where = self.condition(table) if self.rng.random() < 0.4 else f"rowid = {self.rowid()}"
        if kind < 0.65:
            return Step(f"DELETE FROM {table} WHERE {where}")
        words = self.rng.choice(["", "", "", "OR REPLACE ", "OR IGNORE "])
        number, text = {"p": ("a", "name"), "c": ("b", "p"), "k": ("x", "y")}[table]
        value = self.rowid() if table == "c" else self.name()
        change = self.rng.choice([
            f"{number} = {number} + 1", f"{number} = {self.number()}", f"{text} = {value}", f"{text} = {value}, {number} = {self.number()}",
            f"rowid = {self.rowid()}", "rowid = rowid + 1", f"{number} = (SELECT count(*) FROM c WHERE {self.condition('c')})", f"{number} = (SELECT max(rowid) FROM k) % {9 * self.width}",
        ])  # fmt: skip
        return Step(f"UPDATE {words}{table} SET {change} WHERE {where}")

    def change_list(self):
        return Step(self.rng.choice(["CREATE INDEX IF NOT EXISTS extra ON c(b, p)", "CREATE INDEX IF NOT EXISTS extra ON k(x)", "DROP INDEX IF EXISTS extra", "CREATE TABLE IF NOT EXISTS more(x)", "DROP TABLE IF EXISTS more"]))


class History:
    """Plays one random history, and checks it while it runs."""

    def __init__(self, path, seed):
        self.path, self.seed, self.seen, self.log = path, seed, collections.Counter(), []
        self.rng = random.Random(f"transactions {seed}")
        self.generator = Generator(self.rng)
        # The commits so far, one after another.
        self.serial = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        self.serial.execute("PRAGMA foreign_keys = ON")
        self.other = None
        self.open = {}
        self.now = 1  # The current session of the shell.
        self.commits = {}  # The transaction of each commit, by its number.
        self.last = 0

    def fail(self, what, *details):
        file = pathlib.Path(tempfile.gettempdir(), f"bqlite-history-{self.seed}.sql")
        file.write_text("\n".join(self.log))
        check(False, f"{what}. The history with seed {self.seed} is in {file}", *details)

    def say(self, session, text):
        if session != self.now:
            text, self.now = f".session {session}\n{text}", session
        answer = self.shell.run(text)
        self.log += [text, *(f"-- {line}" for line in answer.splitlines())]
        return answer

    def play(self):
        programs.create(self.path)
        programs.use_wal(self.path, always=True)
        self.shell = programs.bqlite_session(self.path)
        self.shell.run(".nullvalue NULL")
        schema = list(self.generator.schema())
        for sql in schema:
            with contextlib.suppress(sqlite3.IntegrityError):
                self.serial.execute(sql)
        # SQLite refused some of the random rows. bqlite gets the others in one commit.
        rows = [f"INSERT INTO {table}({columns}) VALUES ({', '.join('NULL' if v is None else repr(v) for v in row)})" for table, columns in (("p", "id, token, a, name"), ("c", "id, token, p, b"), ("k", "rowid, token, x, y")) for row in self.serial.execute(f"SELECT {columns} FROM {table}")]
        self.say(1, "".join(f"{sql};\n" for sql in ["BEGIN", *(sql for sql in schema if sql.startswith("CREATE")), *rows, "COMMIT"]))
        self.last = self.newest()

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
        if not transaction.twin and (not refused or step.tokens):
            transaction.begin(self.serial, self.last)
        if refused:
            self.seen["statements refused because of a lock or an old snapshot"] += 1
            return
        if different := transaction.run_first(step):
            self.fail(f"session {transaction.session} did not see its snapshot, commit {transaction.snapshot}", different)
        transaction.steps.append(step)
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
            self.other = sqlite3.connect(self.path, isolation_level=None, timeout=0, check_same_thread=False)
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

    def check_failure(self, transaction, error):
        """The message must name a commit that came after the snapshot."""
        later = {number: self.commits[number] for number in range(transaction.snapshot + 1, self.last + 1)}
        if found := re.match(r"commit (\d+) of session (\d+) ", error):
            blamed = later.get(int(found[1]))
            fits = blamed is not None and blamed.session == int(found[2])
        else:
            fits = "somebody else changed the file" in error and any(other.kind == "sqlite3" for other in later.values())
        if not fits or transaction.kind != "BEGIN CONCURRENT" or not transaction.changed():
            self.fail("a transaction failed without a reason", error, f"it saw commit {transaction.snapshot}, and the last one is {self.last}")
        db = copy_of(self.serial)
        if not transaction.run_again(db):
            why = "sqlite3 made a commit" if not found else "the list of tables changed" if "a table or an index" in error else "same rows or empty places, but nothing that mattered"
            self.seen[f"not needed: {why}"] += 1
        db.close()

    def check_end(self):
        if self.other:
            self.other.close()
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
        self.serial.close()


def play(folder, seed):
    path = folder / f"history-{seed}.db"
    seen = History(path, seed).play()
    path.unlink()
    return seen + collections.Counter({"histories": 1})


def main():
    if programs.CONCURRENT:
        return print("compare_transactions: not run. It chooses the kind of each transaction itself.")
    started = time.monotonic()
    count = int(sys.argv[1]) if len(sys.argv) > 1 else HISTORIES
    first = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    with tempfile.TemporaryDirectory(prefix="bqlite-transactions-") as name:
        folder = pathlib.Path(name)
        programs.build(folder)
        seen = collections.Counter()
        with concurrent.futures.ThreadPoolExecutor(12) as pool:
            for job in concurrent.futures.as_completed([pool.submit(play, folder, seed) for seed in range(first, first + count)]):
                seen += job.result()
    for what in ("made again on newer pages", "read an old state", "commits refused because of a deferred key", "BEGIN CONCURRENT: failed", "BEGIN CONCURRENT: ended by OR ROLLBACK", "sqlite3: committed"):
        check(seen[what], f"this never happened: {what}", seen)
    failed, committed = seen["BEGIN CONCURRENT: failed"], seen["BEGIN CONCURRENT: committed"]
    print(f"compare_transactions: {count} random histories are serializable, {time.monotonic() - started:.0f} seconds")
    print(f"  of {failed + committed} concurrent transactions with changes, {failed} failed, and {sum(number for what, number in seen.items() if what.startswith('not needed'))} of these failures were not needed")
    print("  " + ", ".join(f"{what}: {number}" for what, number in sorted(seen.items())))


if __name__ == "__main__":
    main()
