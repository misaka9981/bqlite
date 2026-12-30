"""`bqlite watch` next to bqlite and the real sqlite3: do its lines say exactly what each commit changed?

The JSON lines are applied to a copy of the rows from the start. After each commit, this copy must be what the writer saw after it. The
watcher is stopped now and then, so that it also finds several commits at once, and logs that started again meanwhile.

  python3 -I tests/compare_watch.py [NUMBER OF SEEDS]
"""

import json
import os
import pathlib
import random
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from programs import check, run_together

SEEDS = 5
STEPS = 60


class Watcher:
    """A running `bqlite watch`. Its lines go into a file, so nobody has to read them at once."""

    def __init__(self, db, *arguments, env=None):
        self.out, self.errors = (db.with_name(f"{db.name}.{len(list(db.parent.iterdir()))}.{kind}") for kind in ("out", "err"))
        with self.out.open("wb") as out, self.errors.open("wb") as errors:
            self.process = programs.start([programs.bqlite, "watch", str(db), *arguments], stdout=out, stderr=errors, env=env)
        self.wait_for(lambda: "watching " in self.errors.read_text(), "it did not start")

    def wait_for(self, is_done, what):
        limit = time.monotonic() + 20
        while not is_done():
            check(self.process.poll() is None or is_done(), f"the watcher ended: {what}", self.errors.read_text())
            check(time.monotonic() < limit, f"the watcher is too slow: {what}", self.out.read_text()[-500:], self.errors.read_text())
            time.sleep(0.005)

    def wait_for_text(self, text):
        self.wait_for(lambda: text in self.out.read_text(), f"there is no {text}")

    def lines(self):
        return self.out.read_text().splitlines()

    def end(self):
        self.process.kill()
        self.process.wait()

    def status(self):
        """The exit status of a watcher that ends by itself, and what it said."""
        try:
            return self.process.wait(10), self.errors.read_text().splitlines()[-1]
        except subprocess.TimeoutExpired:
            check(False, "the watcher did not end", self.out.read_text()[-500:])


def new_file(folder, name, *statements, page_size=4096):
    db = folder / name
    file = connect(db)
    for sql in (f"PRAGMA page_size = {page_size}", "PRAGMA journal_mode = WAL", *statements):
        file.execute(sql).fetchall()
    file.close()
    return db


def connect(db):
    """Without syncs, as for bqlite in `programs.build`."""
    file = sqlite3.connect(db, isolation_level=None, timeout=20, check_same_thread=False)
    file.execute("PRAGMA synchronous = OFF")
    return file


def rows_of(file, tables):
    """The rows of these tables as the JSON lines show them. A BLOB is there a text with one character for each byte, as in `.mode json`."""
    plain = lambda value: value.decode("latin-1") if isinstance(value, bytes) else value
    state = {}
    for table in tables:
        cursor = file.execute(f"SELECT rowid, * FROM {table}")
        names = [column[0] for column in cursor.description[1:]]
        state[table] = {row[0]: dict(zip(names, map(plain, row[1:]))) for row in cursor}
    return state


def apply(state, line):
    """Applies one line to the rows. What the line says about the old row must be true."""
    rows = state.setdefault(line["table"], {})
    old, new, rowid = line.get("old"), line.get("new"), line["rowid"]
    check(line["change"] == {(False, True): "insert", (True, False): "delete", (True, True): "update"}[old is not None, new is not None], "the kind of change is wrong", line)
    check(rows.get(rowid) == old and old != new, f"the old row {rowid} is not what the line says", str(line)[:500], str(rows.get(rowid))[:500])
    if new is None:
        del rows[rowid]
    else:
        rows[rowid] = new


def commits_of(lines):
    """The lines, grouped by commit. The numbers only go up."""
    commits, last = [], 0
    for line in map(json.loads, lines):
        check(line["commit"] >= last and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", line["time"]), "a line has a wrong commit or time", line)
        if line["commit"] > last:
            commits.append([])
        last = line["commit"]
        commits[-1].append(line)
    return commits


# --- Random commits ---

TABLES = {"plain": "id INTEGER PRIMARY KEY, x, y REAL", "keyed": "k TEXT PRIMARY KEY, v", "long": "id INTEGER PRIMARY KEY, n, body"}


def random_change(rng):
    """SQL for both programs that changes a few or many rows."""
    id, few = rng.randint(1, 300), rng.choice([0, 1, 3, 40])
    size = rng.choice([10, 600, 5000, 9000])
    return rng.choice([
        f"INSERT INTO plain(x, y) SELECT x || '-', n FROM (SELECT id AS x, id * 0.5 AS n FROM plain LIMIT {few + 1})",
        f"INSERT OR REPLACE INTO plain VALUES ({id}, 'it''s {id}\n', {rng.choice(['NULL', '1', '2.5', '9e999'])})",
        f"INSERT OR REPLACE INTO plain VALUES ({id + 300}, x'00ff{id % 90 + 10}', -7)",
        f"UPDATE plain SET y = y + 1 WHERE id BETWEEN {id} AND {id + few}",
        f"UPDATE plain SET id = id + 1000 WHERE id = {id}",
        f"DELETE FROM plain WHERE id BETWEEN {id} AND {id + few}",
        f"INSERT OR REPLACE INTO keyed VALUES ('key {id % 40}', {id})",
        f"DELETE FROM keyed WHERE rowid % 7 = {id % 7}",
        f"INSERT OR REPLACE INTO long VALUES ({id % 30}, {id}, '{chr(97 + id % 26) * size}')",
        f"UPDATE long SET n = n + 1 WHERE id % 5 = {id % 5}",
        # sqlite3 writes only the last overflow page of each row then.
        f"UPDATE long SET body = substr(body, 1, length(body) - 1) || '{id % 10}' WHERE id % 9 = {id % 9}",
        "DELETE FROM long" if rng.random() < 0.2 else f"DELETE FROM long WHERE id = {id % 30}",
    ])


def check_random(folder, seed):
    """Both programs take turns. Returns how many commits had lines."""
    rng = random.Random(f"watch {seed}")
    db = new_file(folder, f"random-{seed}.db", *(f"CREATE TABLE {name}({columns})" for name, columns in TABLES.items()), "CREATE INDEX by_x ON plain(x)", "CREATE TABLE unseen(x)", "INSERT INTO unseen VALUES (zeroblob(9000))",
                  "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 300) INSERT INTO plain SELECT i, 'row ' || i, i FROM n", page_size=[512, 4096][seed % 2])
    file = connect(db)
    other = programs.bqlite_session(db, log=rng.choice(["", "20"]))
    states = [rows_of(file, TABLES)]
    watcher = Watcher(db, "--json", *TABLES)
    stopped = False

    def in_sqlite(statements):
        try:
            for sql in statements:
                file.execute(sql).fetchall()
        except sqlite3.IntegrityError:
            if file.in_transaction:
                file.execute("ROLLBACK")

    def in_bqlite(statements):
        # An error in it is as good as a rollback.
        other.run(";\n".join(statements) + ";")

    for step in range(STEPS):
        if rng.random() < 0.15:
            os.kill(watcher.process.pid, signal.SIGCONT if stopped else signal.SIGSTOP)
            stopped = not stopped
        run = rng.choice([in_sqlite, in_bqlite])
        changes = [random_change(rng) for _ in range(rng.choice([1, 1, 4]))]
        kind = rng.randint(0, 11)
        if kind == 0:
            file.execute(f"PRAGMA wal_checkpoint({rng.choice(['PASSIVE', 'FULL', 'RESTART', 'TRUNCATE'])})").fetchall() if not stopped else None
        elif kind == 1:
            file.execute("VACUUM") if seed % 3 else None
        elif kind == 2:
            run(["BEGIN", *changes, "ROLLBACK"])
        elif kind == 3:
            # The second row breaks a rule, so the first one goes too.
            run(["INSERT INTO plain VALUES (99999, 1, 1), (99999, 2, 2)"])
        elif kind == 4:
            run(["UPDATE unseen SET x = zeroblob(8999) || x'01'"])
        elif len(changes) == 1:
            run(changes)
        else:
            run(["BEGIN" if run == in_sqlite else rng.choice(["BEGIN", "BEGIN CONCURRENT"]), *changes, "COMMIT"])
        states.append(rows_of(file, TABLES))
        if not stopped and rng.random() < 0.3:
            time.sleep(rng.random() * 0.15)
    if stopped:
        os.kill(watcher.process.pid, signal.SIGCONT)
    file.execute("INSERT INTO plain VALUES (77777, 'the end', 0)")
    states.append(rows_of(file, TABLES))
    watcher.wait_for_text("the end")
    watcher.end()
    # A commit without a line changed none of these rows.
    expected = [state for before, state in zip(states, states[1:]) if state != before]
    commits, state = commits_of(watcher.lines()), states[0]
    for number, lines in enumerate(commits):
        for line in lines:
            apply(state, line)
        check(number < len(expected) and state == expected[number], f"seed {seed}: after commit {number + 1} of {len(expected)}, the rows are not those of the writer", *[str(line)[:300] for line in lines[:5]])
    check(len(commits) == len(expected), f"seed {seed}: commits are missing", len(commits), len(expected))
    other.leave()
    file.close()
    return len(commits)


# --- The length of the log ---

WRITERS, ROWS, TRANSACTIONS = 8, 3, 400


def salts_of(log):
    """Two numbers that change when the log starts again."""
    with log.open("rb") as file:
        return file.read(24)[16:]


def check_busy(folder):
    """Eight sessions of bqlite never pause. They give the write lock back every two seconds, and then the log must start again.
    The lines have each transaction as one commit."""
    db = new_file(folder, "busy.db", "CREATE TABLE t(id INTEGER PRIMARY KEY, n, filler)", *(f"INSERT INTO t VALUES ({id}, 0, '{'x' * 3000}')" for id in range(WRITERS * ROWS)))
    log = db.with_name(db.name + "-wal")
    # The waits must have their real length, so these programs wait for the disk.
    env = {name: value for name, value in os.environ.items() if name != "DYLD_INSERT_LIBRARIES"}
    watcher = Watcher(db, "--json", env=env)
    files = [folder / f"busy-{session}.sql" for session in range(WRITERS)]
    for session, file in enumerate(files):
        change = f"UPDATE t SET n = n + 1 WHERE id BETWEEN {session * ROWS} AND {session * ROWS + ROWS - 1};"
        file.write_text(f"{change if session % 2 else f'BEGIN CONCURRENT; {change} COMMIT;'}\n" * TRANSACTIONS)
    writers = subprocess.Popen([programs.bqlite, "parallel", str(db), *map(str, files)], stdout=subprocess.PIPE, text=True, env=env)
    largest, logs = 0, set()
    while writers.poll() is None:
        largest = max(largest, log.stat().st_size)
        logs.add(salts_of(log))
        time.sleep(0.005)
    check("error" not in writers.communicate()[0] and writers.returncode == 0, "a transaction failed next to a watcher")
    check(len(logs) > 2, "the log did not start again next to a watcher", len(logs), largest)
    watcher.wait_for(lambda: watcher.out.read_bytes().count(b"\n") == WRITERS * TRANSACTIONS * ROWS, "it did not report every row")
    watcher.end()
    counts = [0] * (WRITERS * ROWS)
    for lines in commits_of(watcher.lines()):
        first = lines[0]["rowid"] // ROWS * ROWS
        check([line["rowid"] for line in lines] == list(range(first, first + ROWS)), "a commit has other rows than its transaction", lines[0]["commit"])
        for line in lines:
            counts[line["rowid"]] += 1
            check(line["new"]["n"] == counts[line["rowid"]] == line["old"]["n"] + 1, "commits are missing or in the wrong order", line["commit"])
    return f"{WRITERS} busy sessions: the log started again {len(logs) - 1} times, and had at most {largest / 1e6:.0f} MB"


def check_short_log(folder, with_archiver):
    """sqlite3 writes with short pauses. After its commit it copies the log only up to the oldest reader, and a watcher is always one commit
    behind at that moment. An archiver starts the log again itself, but only if the watcher does not need it."""
    db = new_file(folder, f"short-{with_archiver}.db", "CREATE TABLE t(id INTEGER PRIMARY KEY, n, filler)", *(f"INSERT INTO t VALUES ({id}, 0, zeroblob(3000))" for id in range(40)))
    archive = folder / "archive"
    archiver = programs.start([programs.bqlite, "archive", str(db), str(archive)], stdout=subprocess.DEVNULL) if with_archiver else None
    watcher, file, largest, logs, log = Watcher(db), connect(db), 0, set(), db.with_name(db.name + "-wal")
    number = 0
    # The archiver waits only 10 ms for the watcher. With a low priority, that can be too short until sqlite3 writes less.
    while number < 150 or with_archiver and len(logs) == 1 and number < 190:
        number += 1
        file.execute(f"UPDATE t SET n = {number}")
        largest = max(largest, log.stat().st_size)
        logs.add(salts_of(log))
        time.sleep(0.01 if number < 150 else 0.3)
    watcher.wait_for_text(f"-> {number}")
    watcher.end()
    file.close()
    check(len(watcher.lines()) == number * 40, "lines are missing", len(watcher.lines()))
    # 150 commits have 25 MB.
    check(len(logs) > 1 and (with_archiver or largest < 16_000_000), f"the log is too long next to a watcher{' and an archiver' * with_archiver}", len(logs), largest)
    if archiver:
        check(archiver.poll() is None, "the archiver ended")
        archiver.kill()
        archiver.wait()
        done = [subprocess.run([programs.bqlite, *command], capture_output=True, text=True) for command in (["archive", str(db), str(archive), "--once"], ["history", str(archive)])]
        check(all(part.returncode == 0 for part in done) and "can be missing" not in done[1].stdout, "the archive has a gap", *(part.stdout + part.stderr for part in done))
    return f"sqlite3 with pauses{' and an archiver' * with_archiver}: the log had at most {largest / 1e6:.1f} MB"


# --- Fixed cases ---


def without_times(lines):
    return [re.sub(r"^\d\d:\d\d:\d\d\.\d{3}Z  ", "", line) for line in lines]


def check_tables(folder):
    """Tables that come, change, and go. Each step is one commit."""
    db = new_file(folder, "tables.db", "CREATE TABLE t(id INTEGER PRIMARY KEY, a, b)", "INSERT INTO t VALUES (1, 'one', 1), (2, 'two', 2)", "CREATE TABLE side(a PRIMARY KEY) WITHOUT ROWID",
                  "CREATE TABLE posts(id INTEGER PRIMARY KEY, title)", "CREATE VIRTUAL TABLE words USING fts5(x)")
    every, named, file = Watcher(db), Watcher(db, "T"), connect(db)
    left_out = lambda: re.findall(r"watch: (\w+) is left out", every.errors.read_text())
    every.wait_for(lambda: len(left_out()) == 2, "two tables are left out")
    check(left_out() == ["side", "words"], "the wrong tables are left out", left_out())
    steps = [
        (["CREATE TABLE new(x INTEGER PRIMARY KEY AUTOINCREMENT, y)", "INSERT INTO new(y) VALUES (x'0102'), (NULL)"], ["new    create  CREATE TABLE new(x INTEGER PRIMARY KEY AUTOINCREMENT, y)", "new    insert 1  y=x'0102'", "new    insert 2  y=NULL"]),
        (["ALTER TABLE t ADD COLUMN c DEFAULT 'c'", "UPDATE t SET c = 'd' WHERE id = 2"], ["t      alter  CREATE TABLE t(id INTEGER PRIMARY KEY, a, b, c DEFAULT 'c')", "t      update 2  c='c' -> 'd'"]),
        (["ALTER TABLE t DROP COLUMN a"], ["t      alter  CREATE TABLE t(id INTEGER PRIMARY KEY, b, c DEFAULT 'c')  (all 2 rows were written again)"]),
        (["INSERT INTO words VALUES ('nobody sees this')"], []),
        (["INSERT INTO t(b) VALUES ('" + "é" * 100 + "')"], ["t      insert 3  b='" + "é" * 30 + "'... (200 bytes), c='c'"]),
        # The usual way to change what ALTER TABLE cannot. The copied rows have the same bytes as before.
        (["CREATE TABLE copy(id INTEGER PRIMARY KEY, b NOT NULL, c)", "INSERT INTO copy SELECT id, b, c FROM t", "DROP TABLE t", "ALTER TABLE copy RENAME TO t", "DELETE FROM t WHERE id = 3"],
         ['t      alter  CREATE TABLE "t"(id INTEGER PRIMARY KEY, b NOT NULL, c)', "t      delete 3  b='" + "é" * 30 + "'... (200 bytes), c='c'"]),
        (["ALTER TABLE t RENAME TO other"], ['other  alter  CREATE TABLE "other"(id INTEGER PRIMARY KEY, b NOT NULL, c)  (its name was t)']),
        (["UPDATE other SET b = 5 WHERE id = 1"], ["other  update 1  b=1 -> 5"]),
        (["DROP TABLE other"], ["other  drop"]),
        (["CREATE TABLE two(a, \"b c\")", "INSERT INTO two VALUES (1.0, 'x\ny')"], ["two    create  CREATE TABLE two(a, \"b c\")", "two    insert 1  a=1.0, \"b c\"=unistr('x\\u000ay')"]),
    ]
    seen = 0
    for number, (statements, wanted) in enumerate(steps, 1):
        for sql in ("BEGIN", *statements, "COMMIT"):
            file.execute(sql)
        every.wait_for(lambda: len(every.lines()) >= seen + len(wanted), f"step {number} has no lines")
        lines = without_times(every.lines()[seen:])
        # The names are as wide as the widest one of that moment.
        squeeze = lambda lines: [re.sub(r"^(#\d+ +)?(\S+) +", r"\2 ", line) for line in lines]
        check(squeeze(lines) == squeeze(wanted), f"step {number} has the wrong lines", *lines, "wanted:", *wanted)
        seen += len(wanted)
    file.execute("DROP TABLE side")
    file.execute("DROP TABLE new")
    programs.run_bqlite(db, "CREATE TYPE size AS ENUM ('small', 'large'); CREATE FULLTEXT INDEX s ON posts(title); INSERT INTO posts VALUES (1, 'rain'); CREATE TABLE shirts(s size); INSERT INTO shirts VALUES ('large');")
    every.wait_for_text("s='large'")
    check(squeeze(without_times(every.lines()[seen:])) == ["new drop", "posts insert 1  title='rain'", "shirts create  CREATE TABLE shirts(s size INTEGER)", "shirts insert 1  s='large'"], "the inner tables of bqlite have lines", *every.lines()[seen:])
    lines = without_times(named.lines())
    check([line.split()[1:3] for line in lines] == [["t", "alter"], ["t", "update"], ["t", "alter"], ["t", "insert"], ["t", "alter"], ["t", "delete"], ["other", "alter"], ["other", "update"], ["other", "drop"]], "a watcher with a name does not follow its table", *lines)
    every.end()
    named.end()
    file.close()


def check_ends(folder):
    """What it refuses, and how it ends."""
    db = new_file(folder, "ends.db", "CREATE TABLE t(id INTEGER PRIMARY KEY, a)", "CREATE VIEW v AS SELECT 1", "CREATE TABLE side(a PRIMARY KEY) WITHOUT ROWID")
    plain = folder / "plain.db"
    programs.create(plain)
    for arguments, status, reason in [
        ([plain], 0 if programs.IN_WAL_MODE else 1, "has no write-ahead log"), ([folder / "missing.db"], 1, "missing.db: No such file"), ([db, "nothing"], 1, "there is no table nothing"),
        ([db, "t", "v"], 1, "v is a view"), ([db, "side"], 1, "nobody can watch side: bqlite does not support WITHOUT ROWID"), ([], 2, "usage: "), ([db, "--jsno"], 2, "usage: "),
    ]:
        if status:
            done = subprocess.run([programs.bqlite, "watch", *map(str, arguments)], capture_output=True, text=True, timeout=10)
            check(done.returncode == status and reason in done.stderr and not done.stdout, "a wrong start does not say why", arguments, done.stderr)
    check(not (folder / "missing.db").exists(), "a watcher made a file")

    # The reader goes away: once while nothing happens, and once with a change on its way.
    file = connect(db)
    for changes in (False, True):
        process = programs.start([programs.bqlite, "watch", str(db)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        while "watching" not in process.stderr.readline():
            pass
        file.execute("INSERT INTO t(a) VALUES ('first')")
        check("insert" in process.stdout.readline(), "a line does not come at once")
        if changes:
            os.kill(process.pid, signal.SIGSTOP)
            file.execute("INSERT INTO t(a) VALUES ('second')")
        process.stdout.close()
        os.kill(process.pid, signal.SIGCONT)
        rest = process.stderr.read()
        # Mostly, the system ends a program that writes into a closed pipe.
        check(process.wait(10) in (0, -signal.SIGPIPE) and "watch: " not in rest.replace("watch: side is left out", ""), "a closed pipe is an error", process.returncode, changes, rest)

    # A commit that changed another table is not the first change.
    watcher = Watcher(db, "t", "--once")
    for sql in ("CREATE TABLE other(a)", "INSERT INTO other VALUES (1)", "INSERT INTO t VALUES (50, 'a'), (51, 'b')", "DELETE FROM t WHERE id = 50"):
        file.execute(sql)
    check(watcher.status()[0] == 0 and [line.split()[2:5] for line in watcher.lines()] == [["t", "insert", "50"], ["t", "insert", "51"]], "--once does not end after the first commit with a change", watcher.lines())

    # A damaged log, and another file with the same name.
    watcher = Watcher(db)
    os.kill(watcher.process.pid, signal.SIGSTOP)
    file.execute("INSERT INTO t(a) VALUES ('third')")
    with db.with_name("ends.db-wal").open("r+b") as log:
        log.seek(-4096 - 16, os.SEEK_END)
        log.write(b"damaged!")
    os.kill(watcher.process.pid, signal.SIGCONT)
    status, error = watcher.status()
    check(status == 1 and "is damaged" in error and not watcher.lines(), "a damaged log is no error", status, error)
    file.close()
    db = new_file(folder, "gone.db", "CREATE TABLE t(a)")
    watcher = Watcher(db)
    new_file(folder, "instead.db", "CREATE TABLE t(a)").rename(db)
    status, error = watcher.status()
    check(status == 1 and "somebody replaced or removed" in error, "another file is no error", status, error)


def main():
    started = time.monotonic()
    seeds = int(sys.argv[1]) if len(sys.argv) > 1 else SEEDS
    with tempfile.TemporaryDirectory(prefix="bqlite-watch-") as name:
        folder = pathlib.Path(name)
        programs.build(folder, syncs=False)
        try:
            began = time.monotonic()
            # This one waits for the disk, and would hold up the others.
            busy = check_busy(folder)
            jobs = [(check_short_log, folder, False), (check_short_log, folder, True), (check_tables, folder), (check_ends, folder)]
            done = run_together([*jobs, *((check_random, folder, seed) for seed in range(seeds))])
        finally:
            programs.stop_started()
    print(f"compare_watch: {programs.checks} checks, {time.monotonic() - started:.0f} seconds, {time.monotonic() - began:.0f} of them without the build")
    print(f"  {sum(done[len(jobs) :])} random commits in {seeds} files have the right lines")
    for line in filter(None, [busy, *done[: len(jobs)]]):
        print(f"  {line}")


if __name__ == "__main__":
    main()
