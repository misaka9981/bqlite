"""Checks `.backup FILE` of bqlite: the copy has the pages of exactly one commit, and nothing is ever overwritten or left behind.

What a copy must be is known from the other side. If nobody writes, sqlite3 copies the log into a second copy of the source, and all
bytes must be the same. If others write, each commit leaves a row that says what it changed, so one can repeat the first N commits.

  python3 -I tests/compare_backup.py [NUMBER OF KILLS]
"""

import collections
import contextlib
import os
import pathlib
import random
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import compare_check
import programs
from programs import check, run_together

KILLS = 100
KILLS_OF_ONE_FILE = 10
STEP = 1 << 20  # COPY_STEP in src/exec/backup.blood.
PATIENCE = "PRAGMA busy_timeout = 60000"
NO_PROBLEM = "The check found no problem."


def back_up(db, to, *before):
    """Runs the command, and returns what it said and its exit status."""
    done = subprocess.run([programs.bqlite, str(db), *before, f'.backup "{to}"'], capture_output=True, text=True, timeout=120)
    return done.stdout, done.stderr, done.returncode


def files_in(folder):
    """Each name with its bytes, its time, and its number in the file system. -shm is only memory that programs share."""
    return {path.name: (path.lstat().st_ino, path.lstat().st_mtime_ns, path.read_bytes() if path.is_file() else None) for path in folder.iterdir() if not path.name.endswith("-shm")}


def connect(db):
    return contextlib.closing(sqlite3.connect(db, isolation_level=None))


def page_count(data):
    return struct.unpack_from(">I", data, 28)[0]


def pages_of(db, twin):
    """The bytes that a copy must have. sqlite3 copies the log of `twin` into its file, and `db` stays as it is."""
    shutil.copy(db, twin)
    if (log := db.with_name(db.name + "-wal")).exists():
        shutil.copy(log, twin.with_name(twin.name + "-wal"))
        with connect(twin) as file:
            check(file.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0, f"sqlite3 cannot copy the log of {twin}")
            # The last program that closes the file would remove the log, but not change a page.
    data = twin.read_bytes()
    return data[: page_count(data) * compare_check.page_size_of(data)]


# --- One source after another, and nobody writes ---


def plain(*statements, size=4096, vacuum=0):
    """Makes a source with sqlite3."""

    def make(db):
        with connect(db) as file:
            for sql in [f"PRAGMA page_size = {size}", f"PRAGMA auto_vacuum = {vacuum}", *statements]:
                file.execute(sql)

    return make


def with_pages(count, size, vacuum=0):
    """A database with exactly `count` pages. Each row has overflow pages until the file is long enough."""

    def make(db):
        plain("CREATE TABLE t(id INTEGER PRIMARY KEY, b)", size=size, vacuum=vacuum)(db)
        with connect(db) as file:
            pages = lambda: file.execute("PRAGMA page_count").fetchone()[0]
            file.execute("BEGIN")
            while (missing := count - pages()) > 0:
                file.execute("INSERT INTO t VALUES (NULL, randomblob(?))", [max(1, (missing - 3) * (size - 4))])
            file.execute("COMMIT")
            # Pointer maps come on top.
            check(pages() == count or vacuum, "the source has another size", pages(), count)

    return make


def from_check(vacuum):
    """The file with a case for almost every rule."""

    def make(db):
        folder = db.with_name(db.stem + "-rules")
        folder.mkdir()
        db.write_bytes(compare_check.rules_file(folder, vacuum))

    return make


def random_one(seed):
    def make(db):
        folder = db.with_name(db.stem + "-random")
        folder.mkdir()
        db.write_bytes(compare_check.make(folder, seed)[1])

    return make


def longer_than_its_pages(db):
    """A file can have bytes behind the last page of the database. They are no part of it."""
    from_check(0)(db)
    with db.open("ab") as file:
        file.write(b"\7" * 5000)


CANNOT = "All pages were copied, but not everything was checked: bqlite cannot check "
UTF_16 = CANNOT + "the list of tables: the file stores text as UTF-16, and bqlite reads only UTF-8"
MANY = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 900) "
SOURCES = {
    # What bqlite cannot read, or reads and does not use. The pages must be right all the same.
    "utf-16le": (plain("PRAGMA encoding = 'UTF-16le'", "CREATE TABLE t(a)", MANY + "INSERT INTO t SELECT 'Zoë ' || i FROM n"), UTF_16),
    "utf-16be": (plain("PRAGMA encoding = 'UTF-16be'", "CREATE TABLE t(a)"), UTF_16),
    "without rowid": (plain("CREATE TABLE t(a PRIMARY KEY, b) WITHOUT ROWID", MANY + "INSERT INTO t SELECT 'key ' || i, i FROM n", "CREATE INDEX i ON t(b)"), CANNOT + "table t: bqlite does not support WITHOUT ROWID, which t has"),
    "fts5": (plain("CREATE VIRTUAL TABLE t USING fts5(a)", MANY + "INSERT INTO t SELECT 'word ' || i FROM n"), [CANNOT + "table t: line 1, column 8: bqlite does not support virtual tables", CANNOT + "table t_idx: bqlite does not support WITHOUT ROWID, which t_idx has"]),
    "computed": (plain("CREATE TABLE t(a, b AS (a + 1) STORED, c AS (a + 2))", "INSERT INTO t VALUES (1)", "CREATE INDEX i ON t(c)"), CANNOT + "table t: bqlite does not support computed columns such as t.b"),
    "expression": (plain("CREATE TABLE t(a)", "INSERT INTO t VALUES (1)", "CREATE INDEX i ON t(a + 1)"), CANNOT + "index i: line 1, column 26: bqlite does not support an index on an expression"),
    "trigger": (plain("CREATE TABLE t(a)", "CREATE TRIGGER r AFTER INSERT ON t BEGIN INSERT INTO t SELECT new.a + 1 WHERE new.a < 9; END", "INSERT INTO t VALUES (1)"), NO_PROBLEM),
    "foreign key": (plain("CREATE TABLE p(id INTEGER PRIMARY KEY)", "CREATE TABLE t(a REFERENCES p)", "INSERT INTO t VALUES (1)", "PRAGMA application_id = 77", "PRAGMA user_version = -5"), NO_PROBLEM),
    # Sizes: one page, and one page before, at, and after the end of a step.
    "nothing": (plain("CREATE TABLE t(a)", "DROP TABLE t", "VACUUM"), NO_PROBLEM),
    "one page": (plain("PRAGMA user_version = 1"), NO_PROBLEM),
    **{f"{size} bytes, {STEP // size + more:+} pages": (with_pages(STEP // size + more, size), NO_PROBLEM) for size in (512, 4096, 65536) for more in (-1, 0, 1)},
    "three steps": (with_pages(3 * STEP // 1024 + 5, 1024), NO_PROBLEM),
    "pointer maps": (with_pages(700, 512, 1), NO_PROBLEM),
    "free pages": (plain("CREATE TABLE t(a)", MANY + "INSERT INTO t SELECT randomblob(3000) FROM n", "DELETE FROM t WHERE rowid % 9"), NO_PROBLEM),
    "last page free": (plain("CREATE TABLE t(a)", "CREATE TABLE u(a)", "INSERT INTO u VALUES (randomblob(9000))", "DROP TABLE u"), NO_PROBLEM),
    "longer": (longer_than_its_pages, NO_PROBLEM),
    **{f"rules {vacuum}": (from_check(vacuum), NO_PROBLEM) for vacuum in (0, 1, 2)},
    **{f"random {seed}": (random_one(seed), NO_PROBLEM) for seed in range(16)},
}
# How the source is while it is copied. In the last three, the newest pages are only in the log.
STATES = ["journal", "log", "log is not copied", "half of the log is copied", "smaller in the log"]


@contextlib.contextmanager
def in_state(db, state):
    """Puts the source into a state, and keeps it there. Another process has it open, because the locks of this one would go as soon as
    it closes any file that reads the source."""
    if state == "journal":
        yield
        return
    changes = ["PRAGMA journal_mode = WAL", "PRAGMA wal_autocheckpoint = 0", "SELECT count(*) FROM sqlite_schema"]
    if state != "log":
        changes += ["CREATE TABLE more(b)", "INSERT INTO more VALUES (randomblob(2000000))"]
    if state == "half of the log is copied":
        changes += ["PRAGMA wal_checkpoint", "INSERT INTO more VALUES (randomblob(50000))"]
    if state == "smaller in the log":
        changes += ["PRAGMA wal_checkpoint", "DROP TABLE more", "VACUUM"]
    session = programs.sqlite_session(db)
    answer = session.run("; ".join(changes) + ";")
    check("rror" not in answer, f"sqlite3 cannot put {db} into the state: {state}", answer)
    log = db.with_name(db.name + "-wal").stat().st_size
    check((log > 0) == (state != "log"), f"{state}: the log has {log} bytes")
    yield
    check(session.leave()[1] == 0, f"sqlite3 cannot close {db}")


def check_source(folder, name, state):
    make, checked = SOURCES[name]
    folder = folder / re.sub(r"\W+", "_", f"{name} {state}")
    folder.mkdir()
    db, copies = folder / "source.db", folder / "copies"
    copies.mkdir()
    make(db)
    db.chmod(0o640)
    with in_state(db, state):
        wanted = pages_of(db, folder / "twin.db")
        copy = copies / "it's a copy.db"
        before = files_in(folder)
        said = back_up(db, copy)
        size = compare_check.page_size_of(wanted)
        # VACUUM changes the order of the tables, and the answer has the first one that bqlite cannot check.
        answers = [f"{copy} is a backup of {db} with {len(wanted) // size} pages, {len(wanted)} bytes. {end}\n" for end in (checked if isinstance(checked, list) else [checked])]
        check(said[0] in answers and said[1:] == ("", 0), f"{name}, {state}: another answer", *said, f"wanted: {answers[0]}")
        check({path.name for path in copies.iterdir()} == {copy.name}, f"{name}, {state}: something is beside the copy", *copies.iterdir())
        data = copy.read_bytes()
        check(len(data) == len(wanted), f"{name}, {state}: the copy has {len(data)} bytes and not {len(wanted)}")
        different = [] if data == wanted else [page for page in range(len(data) // size) if data[page * size : (page + 1) * size] != wanted[page * size : (page + 1) * size]]
        check(not different, f"{name}, {state}: these pages are different, counted from 0", different[:20])
        after = files_in(folder)
        del before["copies"], after["copies"]
        check(after == before, f"{name}, {state}: the backup changed the source")
        check(copy.stat().st_mode & 0o777 == 0o640 and copy.stat().st_nlink == 1, f"{name}, {state}: the copy has other permissions, or a second name", oct(copy.stat().st_mode), copy.stat().st_nlink)
        dumps = []
        for file in (db, copy):
            check(compare_check.by_python(file) == ["ok"], f"{name}, {state}: sqlite3 finds a problem in {file}")
            dumps.append(subprocess.run([*programs.SQLITE, str(file), ".dump"], capture_output=True))
        check(dumps[0].stdout == dumps[1].stdout and dumps[0].returncode == dumps[1].returncode == 0, f"{name}, {state}: the copy has other rows", dumps[1].stderr[:300])
        if checked == NO_PROBLEM:
            check(compare_check.by_bqlite(copy) == ["ok"], f"{name}, {state}: bqlite finds a problem in the copy", *compare_check.by_bqlite(copy)[:3])
            ours = [subprocess.run([programs.bqlite, str(file), ".dump"], capture_output=True) for file in (db, copy)]
            check(ours[0].stdout == ours[1].stdout and ours[0].returncode == ours[1].returncode, f"{name}, {state}: .dump is different")
    shutil.rmtree(folder)


def check_sources(folder, part):
    """A third of the sources. With more threads, Python itself takes most of the time."""
    pairs = [(name, state) for number, name in enumerate(SOURCES) for state in (STATES if name.startswith(("rules", "pointer")) else ["journal", STATES[1 + number % 4]])]
    for name, state in pairs[part::3]:
        check_source(folder, name, state)


# --- Refusals ---


def check_refusal(folder, db, to, wanted, *before, what=None):
    """The backup must be refused with exactly this message, and nothing in the folders may change."""
    places = [folder, *(path for path in folder.iterdir() if path.is_dir())]
    files = [files_in(place) for place in places]
    said = back_up(db, to, *before)
    check(said == ("", f"error: {wanted}\n", 1), f"{what or to}: another answer", *said, f"wanted: error: {wanted}")
    check([files_in(place) for place in places] == files, f"{what or to}: something changed in the folder", *(sorted(files_in(place)) for place in places))


def check_refusals(folder, state):
    folder = folder / f"refusals-{state}"
    folder.mkdir()
    db = folder / "source.db"
    from_check(0)(db)
    shutil.rmtree(folder / "source-rules")
    taken = "{} exists already, and it was not changed. Choose another name for the backup, or move that file away first."
    left = "{} is left from another database with this name. Choose another name for the backup, or move that file away first."
    other = "a file whose name ends with {} belongs to the database before it. Choose another name for the backup."
    with in_state(db, state):
        (folder / "old.db").write_bytes(b"the last good backup")
        (folder / "empty.db").write_bytes(b"")
        (folder / "a folder").mkdir()
        (folder / "link to nothing.db").symlink_to(folder / "nothing.db")
        (folder / "link to source.db").symlink_to(db)
        os.link(db, folder / "second name.db")
        for name in ("old.db", "empty.db", "a folder", "link to nothing.db", "link to source.db", "second name.db", "source.db"):
            check_refusal(folder, db, folder / name, taken.format(folder / name))
        os.unlink(folder / "second name.db")
        for end in ("-wal", "-journal"):
            beside = folder / f"new{end[1:]}.db{end}"
            beside.write_bytes(b"")
            check_refusal(folder, db, str(beside)[: -len(end)], left.format(beside))
        for end in ("-wal", "-journal", "-shm", "-WAL"):
            check_refusal(folder, db, folder / f"other.db{end}", other.format(end.lower()))
        check_refusal(folder, db, folder / "missing" / "new.db", f"there is no folder {folder / 'missing'} for the backup")
        check_refusal(folder, folder / "missing.db", folder / "new.db", f"there is no database in {folder / 'missing.db'} yet, so there is nothing to back up")
        check_refusal(folder, folder / "empty.db", folder / "new.db", f"there is no database in {folder / 'empty.db'} yet, so there is nothing to back up")
        locked = folder / "locked"
        locked.mkdir()
        locked.chmod(0o555)
        check_refusal(folder, db, locked / "new.db", f"there is no backup, because {locked / 'new.db'}-unfinished-1 cannot be written: Permission denied")
        locked.chmod(0o755)
        check_refusal(folder, db, folder / "new.db", "a backup cannot run inside a transaction, because it has only what is committed. End the transaction with COMMIT or ROLLBACK first.\nthe open transaction was rolled back. To keep its changes, run COMMIT; before you leave.", "BEGIN")
        check_refusal(folder, db, "", "the name of the backup is empty")
        for file in (db, folder / "missing.db"):
            done = subprocess.run([programs.bqlite, str(file), ".restore old.db"], cwd=folder, capture_output=True, text=True)
            check(done.returncode == 1 and done.stdout == "" and done.stderr.startswith("error: bqlite has no .restore, because it never writes over a database."), "another answer to .restore", done.stdout, done.stderr)
        if state == "journal":
            # Who may only read the database can still back it up. With a log, even a reader must write into its index.
            db.chmod(0o440)
            said = back_up(db, folder / "read only.db")
            check(said[1:] == ("", 0) and (folder / "read only.db").stat().st_mode & 0o777 == 0o440, "no backup of a file that is read-only", *said)
            db.chmod(0o640)
        # A folder without a name is the one where the program runs.
        done = subprocess.run([programs.bqlite, "source.db", ".backup new.db"], cwd=folder, capture_output=True, text=True)
        check(done.returncode == 0 and done.stdout.startswith("new.db is a backup of source.db with ") and (folder / "new.db").exists(), "no backup into the folder of the program", done.stdout, done.stderr)
        # Unfinished files of others stay, and nobody writes into them.
        for number in (1, 2, 4):
            (folder / f"next.db-unfinished-{number}").write_bytes(b"of somebody else")
        said = back_up(db, folder / "next.db")
        check(said[2] == 0 and (folder / "next.db").read_bytes() == (folder / "new.db").read_bytes(), "an unfinished file stops the next backup", *said)
        check(sorted(path.read_bytes() for path in folder.glob("next.db-unfinished-*")) == [b"of somebody else"] * 3, "the unfinished files of others changed")


def check_damaged(folder, seed, sources):
    """Damages a source. If the check finds a problem in it, there is no backup, and the answer has the first problem."""
    rng = random.Random(f"backup {seed}")
    folder = folder / f"damaged-{seed}"
    folder.mkdir()
    db, to = folder / "source.db", folder / "copy.db"
    healthy = rng.choice(sources)
    data = bytearray(healthy)
    size = compare_check.page_size_of(healthy)
    what = rng.choice(compare_check.IN_BYTES)(rng, data, size)
    if compare_check.page_size_of(data) == size and data[:20] == healthy[:20]:
        # Behind the last page, a file can be cut or longer. That is another question, and has its own source above.
        db.write_bytes(data)
    else:
        db.write_bytes(healthy)
    problems = compare_check.by_bqlite(db)
    before = files_in(folder)
    out, errors, status = back_up(db, to)
    if problems == ["ok"]:
        check(status == 0 and out.endswith(f"{NO_PROBLEM}\n") and errors == "" and to.exists(), f"seed {seed}: no backup of a file without a problem: {what}", out, errors)
        result = "backups"
    elif problems[0].startswith("error: bqlite cannot check "):
        check(status == 0 and out.endswith(f"{CANNOT.removesuffix('bqlite cannot check ')}{problems[0].removeprefix('error: ')}\n"), f"seed {seed}: another answer: {what}", out, errors, problems)
        result = "not all checked"
    elif problems[0].startswith("error") or "is not a SQLite database: " in problems[0]:
        check(status == 1 and out == "" and files_in(folder) == before, f"seed {seed}: a file that nobody can open has a backup: {what}", out, errors)
        result = "cannot be opened"
    else:
        # The check says at most 100 problems, and then the PRAGMA ends too.
        more = f" This is the first of {len(problems)} problems." if len(problems) > 1 else ""
        wanted = f"error: the database is damaged, so there is no backup: {problems[0]}.{more} To see all, run: PRAGMA integrity_check;\n"
        check((out, errors, status) == ("", wanted, 1), f"seed {seed}: another answer: {what}", out, errors, f"wanted: {wanted}")
        check(files_in(folder) == before, f"seed {seed}: something of the refused backup is left: {what}", *files_in(folder))
        result = "refused"
    shutil.rmtree(folder)
    return result


# --- Killed ---


def check_kills(folder, number, kills):
    """Kills backups at random moments. Then there is no FILE, or a right one, and the next backup works."""
    rng = random.Random(f"kill a backup {number}")
    folder = folder / f"kills-{number}"
    folder.mkdir()
    db = folder / "source.db"
    with_pages(rng.choice([1500, 4000, 8000]), 4096)(db)
    seen = collections.Counter()
    with in_state(db, rng.choice(["journal", "log is not copied"])):
        wanted = pages_of(db, folder / "twin.db")

        def start(to):
            return subprocess.Popen([programs.bqlite, str(db), f".backup {to}"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def wait_until(path, process):
            while not path.exists() and process.poll() is None:
                time.sleep(0.0001)
            return time.monotonic()

        # How long it takes until there is an unfinished file, and from there until the backup has its name.
        began, process = time.monotonic(), start(folder / "first.db")
        made = wait_until(folder / "first.db-unfinished-1", process)
        named = wait_until(folder / "first.db", process)
        check(process.communicate()[1] == "" and process.returncode == 0, "a backup fails before anybody is killed")
        for turn in range(kills):
            to = folder / f"copy{turn}.db"
            process = start(to)
            # The times change with the load of the computer, so most kills wait until the backup has come so far.
            if turn % 5 == 0:
                time.sleep(rng.choice([0, rng.random()]) * (made - began))
            elif turn % 5 < 4:
                wait_until(folder / f"{to.name}-unfinished-1", process)
                time.sleep(rng.random() * (named - made))
            else:
                wait_until(to, process)
            process.kill()
            said = process.communicate()
            unfinished = list(folder.glob(f"{to.name}-unfinished-*"))
            check(said[1] == "" and len(unfinished) <= 1, "a killed backup says something, or leaves two files", said[1], *unfinished)
            check(to.exists() or not said[0], "a backup was answered, and it is not there", said[0])
            seen["complete" if to.exists() else "unfinished" if unfinished else "nothing"] += 1
            if to.exists():
                check(to.read_bytes() == wanted, "a killed backup left a wrong file")
                to = folder / f"next{turn}.db"
            out, errors, status = back_up(db, to)
            check(status == 0 and to.read_bytes() == wanted, "the next backup fails", out, errors)
            check({path.name for path in folder.glob(f"copy{turn}.db*")} <= {f"copy{turn}.db", *(path.name for path in unfinished)}, "a backup left more than its copy", *folder.glob(f"copy{turn}.db*"))
            for path in [to, *folder.glob(f"copy{turn}.db*")]:
                path.unlink(missing_ok=True)
    shutil.rmtree(folder)
    return seen


# --- While others write ---

WRITERS = 8
ACCOUNTS = 40
ANSWER = re.compile(r"\* \d+: no transaction(?:\. The last one saw commit \d+ and made (?:no commit|commit (\d+)\.[^\n]*))?\n")


def writer_text(rng, number, kind, transactions, answers):
    """Moves numbers between two accounts, which are on two pages, so a mix of two commits has another sum. A writer that shares the
    accounts writes a row into `commits`, and these rows have the order of the commits. The others use their own table."""
    lines = [f".output {answers}", f"{PATIENCE};"]
    for turn in range(1, transactions + 1):
        a, b = rng.sample(range(1, ACCOUNTS + 1), 2)
        n = rng.randint(1, 1000)
        if kind == "CONCURRENT":
            change = f"INSERT INTO own{number} VALUES ({turn}, {n}, '{'x' * 2000}'); INSERT INTO own{number} VALUES (-{turn}, -{n}, '{'x' * 2000}');"
        else:
            change = f"UPDATE accounts SET n = n - {n} WHERE id = {a}; INSERT INTO commits VALUES (NULL, {number}, {turn}, {a}, {b}, {n}); UPDATE accounts SET n = n + {n} WHERE id = {b};"
        lines.append(f"BEGIN {kind}; {change} COMMIT;\n.sessions")
    return "\n".join(lines) + "\n"


def made_commits(text, has_log):
    """The numbers of the commits of one session, one for each transaction, and None for one that failed. With a journal, commits have no
    numbers, and none may fail. Then this says -1 for each."""
    return [int(found[1]) if found[1] else None if has_log else -1 for found in ANSWER.finditer(text)]


def check_state(copy, kinds):
    """Repeats the commits that the copy has. Returns how many commits of each session are in it, and the ones of sqlite3."""
    with connect(copy) as file:
        check(file.execute("PRAGMA integrity_check").fetchall() == [("ok",)], f"sqlite3 finds a problem in {copy}")
        balance = [0] * (ACCOUNTS + 1)
        inside = collections.defaultdict(set)
        rows = file.execute("SELECT id, writer, turn, a, b, n FROM commits ORDER BY id").fetchall()
        for i, (id, writer, turn, a, b, n) in enumerate(rows, 1):
            check(id == i, "a commit is missing in the middle", i, id)
            balance[a] -= n
            balance[b] += n
            inside[writer].add(turn)
        found = [0] + [n for n, in file.execute("SELECT n FROM accounts ORDER BY id")]
        check(found == balance, f"{copy} is not the state after its {len(rows)} commits", found, balance)
        for number, kind in enumerate(kinds, 1):
            if kind == "CONCURRENT":
                own = dict(file.execute(f"SELECT turn, n FROM own{number}"))
                check(all(own.get(-turn) == -n for turn, n in own.items()), f"{copy} has a half of a commit of session {number}")
                inside[number] = {turn for turn in own if turn > 0}
    return inside


def check_while_writing(folder, has_log, transactions, syncs=False):
    """Eight sessions of bqlite and one sqlite3 write all the time, and backups run again and again. Without syncs there are many more
    commits during each backup. With them, several commits go into the log together."""
    folder = folder / f"writers-{has_log}-{syncs}"
    folder.mkdir()
    db, rng = folder / "source.db", random.Random(f"writers {has_log}")
    kinds = ["IMMEDIATE", "CONCURRENT"] * (WRITERS // 2) if has_log else ["IMMEDIATE"] * WRITERS
    programs.create(db)
    tables = "CREATE TABLE accounts(id INTEGER PRIMARY KEY, n, filler); CREATE TABLE commits(id INTEGER PRIMARY KEY, writer, turn, a, b, n); CREATE TABLE big(b);"
    tables += "".join(f"CREATE TABLE own{number}(turn INTEGER PRIMARY KEY, n, filler);" for number in range(1, WRITERS + 1))
    # The large table makes a backup take longer than many commits.
    rows = "".join(f"INSERT INTO accounts VALUES ({id}, 0, '{'x' * 3000}');" for id in range(1, ACCOUNTS + 1)) + "INSERT INTO big VALUES (zeroblob(15000000));"
    programs.run_bqlite(db, f"PRAGMA journal_mode = {'WAL' if has_log else 'DELETE'}; {tables} BEGIN; {rows} COMMIT;")
    answers = [folder / f"answers{number}.txt" for number in range(1, WRITERS + 1)]
    files = [folder / f"writer{number}.sql" for number in range(1, WRITERS + 1)]
    for number, (kind, answer, file) in enumerate(zip(kinds, answers, files), 1):
        answer.write_text("")
        file.write_text(writer_text(rng, number, kind, transactions, answer))
    # The log starts again every few commits, if no backup reads it.
    environment = programs.settings("writers", log="50")
    if syncs:
        environment.pop("DYLD_INSERT_LIBRARIES", None)
    process = subprocess.Popen([programs.bqlite, "parallel", str(db), *map(str, files)], stdout=subprocess.PIPE, text=True, env=environment)
    done_by_sqlite, stop = [0], threading.Event()

    def other_program():
        with contextlib.closing(sqlite3.connect(db, isolation_level=None, timeout=60)) as file:
            while not stop.is_set():
                a, b = rng.sample(range(1, ACCOUNTS + 1), 2)
                file.execute("BEGIN IMMEDIATE")
                file.execute("UPDATE accounts SET n = n - 5 WHERE id = ?", [a])
                file.execute("INSERT INTO commits VALUES (NULL, 0, ?, ?, ?, 5)", [done_by_sqlite[0] + 1, a, b])
                file.execute("UPDATE accounts SET n = n + 5 WHERE id = ?", [b])
                file.execute("COMMIT")
                done_by_sqlite[0] += 1
                time.sleep(0.02)

    other = threading.Thread(target=other_program)
    other.start()
    copies = []
    try:
        while process.poll() is None:
            answered = [len(made_commits(answer.read_text(), has_log)) for answer in answers], done_by_sqlite[0]
            copy = folder / f"copy{len(copies)}.db"
            out, errors, status = back_up(db, copy, PATIENCE)
            check(status == 0 and errors == "" and out.endswith(f" {NO_PROBLEM}\n"), "a backup fails while others write", out, errors)
            copies.append((copy, answered))
    finally:
        stop.set()
        other.join()
        printed = process.communicate()[0]
    check(not list(folder.glob("copy*-*")), "a backup left a file beside the copy", *folder.glob("copy*-*"))
    check(process.returncode in (0, 1) and "error" not in printed, "a session failed", printed[-500:])
    texts = [answer.read_text() for answer in answers]
    wrong = [line for text in texts for line in text.splitlines() if "error" in line and "somebody else changed the file after" not in line]
    check(not wrong, "a writer was refused because of a backup", *wrong[:3])
    made = [made_commits(text, has_log) for text in texts]
    check(all(len(numbers) == transactions for numbers in made), "a session has another number of answers", *map(len, made))
    middle = 0
    for copy, (answered, by_sqlite) in copies:
        inside = check_state(copy, kinds)
        check(inside[0] == set(range(1, len(inside[0]) + 1)) and len(inside[0]) >= by_sqlite, "a commit of sqlite3 is missing", by_sqlite, len(inside[0]))
        numbers = {number: n in inside[session] for session, commits in enumerate(made, 1) for n, number in enumerate(commits, 1) if number and number > 0}
        last = max((number for number, is_there in numbers.items() if is_there), default=0)
        # So the copy has the first N commits, whoever made them.
        gone = [number for number, is_there in numbers.items() if number < last and not is_there]
        check(not gone, f"{copy} has commit {last}, but not these before it", *sorted(gone)[:9])
        for session, count in enumerate(answered):
            missing = [n for n in range(1, count + 1) if made[session][n - 1] and n not in inside[session + 1]]
            check(not missing, f"commits of session {session + 1} were answered before {copy} began, and are not in it", *missing[:9])
        middle += 0 < sum(map(len, inside.values())) < sum(map(len, made)) and copy != copies[-1][0]
    check(middle >= 3, "too few backups ran in the middle of the commits", middle, len(copies))
    commits = sum(number is not None for numbers in made for number in numbers)
    shutil.rmtree(folder)
    return f"{'with a log' if has_log else 'with a journal'}{' and syncs' * syncs}, {middle} backups while {WRITERS} sessions made {commits} commits and sqlite3 made {done_by_sqlite[0]}"


# --- Sessions of the same program, memory, and the cache ---


def check_sessions(folder):
    """The changes of another session that are not committed are not in the copy, and the pages of the copy do not fill the cache."""
    folder = folder / "sessions"
    folder.mkdir()
    db, first, second = (folder / name for name in ("source.db", "first.db", "second.db"))
    with_pages(12000, 4096)(db)
    programs.use_wal(db, always=True)
    script = f"""CREATE TABLE small(x, filler); INSERT INTO small VALUES (1, NULL);
WITH RECURSIVE n(i) AS (SELECT 2 UNION ALL SELECT i + 1 FROM n WHERE i < 200) INSERT INTO small SELECT i, zeroblob(1500) FROM n;
.session 2
BEGIN IMMEDIATE; INSERT INTO small VALUES (201, NULL);
.session 1
.backup {first}
.session 2
COMMIT;
.session 1
SELECT count(*) FROM small WHERE filler IS NULL;
.stats
.backup {second}
SELECT count(*) FROM small WHERE filler IS NULL;
.stats
"""
    out, errors = programs.shell(db, script)
    lines = out.decode().splitlines()
    check(errors == "" and len(lines) == 6 and lines[0].endswith(NO_PROBLEM) and lines[3].endswith(NO_PROBLEM) and lines[1] == lines[4] == "2", "a backup next to an open transaction fails", *lines, errors)
    used, read = map(int, re.findall(r"\d+", lines[5]))
    check(used > 60 and read == 0, "a backup pushes pages out of the cache", lines[5])
    for copy, rows in ((first, 200), (second, 201)):
        check(programs.run_bqlite(copy, "SELECT count(*), max(x) FROM small;") == [f"{rows}|{rows}"], f"{copy} should have {rows} rows")


def check_memory(folder):
    """A database that is thirty times as large needs the same memory."""
    folder = folder / "memory"
    folder.mkdir()
    used = []
    for rows in (10_000, 300_000):
        db = folder / f"{rows}.db"
        plain("CREATE TABLE t(id INTEGER PRIMARY KEY, a TEXT, n INT)", "CREATE INDEX i ON t(n)", f"WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < {rows}) INSERT INTO t SELECT i, '{'some text ' * 9}', i * 7919 % {rows} FROM n")(db)
        done = subprocess.run(["/usr/bin/time", "-l", programs.bqlite, str(db), f".backup {folder / f'copy{rows}.db'}"], capture_output=True, text=True)
        check(done.returncode == 0, "no backup of a large file", done.stderr)
        used.append((db.stat().st_size, int(re.search(r"(\d+)  maximum resident set size", done.stderr).group(1))))
    check(used[1][0] > 20 * used[0][0] and used[1][1] < used[0][1] + 6_000_000, "a large database needs more memory", *used)
    return "memory: " + ", ".join(f"{memory / 1e6:.1f} MB for a file of {size / 1e6:.1f} MB" for size, memory in used)


def main():
    started = time.monotonic()
    kills = int(sys.argv[1]) if len(sys.argv) > 1 else KILLS
    with tempfile.TemporaryDirectory(prefix="bqlite-backup-") as name:
        folder = pathlib.Path(name)
        programs.build(folder, syncs=False)
        sources = [compare_check.make(folder, seed)[1] for seed in range(100, 112)]
        jobs = [(check_while_writing, folder, True, 1500), (check_while_writing, folder, True, 100, True), (check_while_writing, folder, False, 1000), (check_memory, folder), (check_sessions, folder), *((check_sources, folder, part) for part in range(3))]
        killed = [(check_kills, folder, number, KILLS_OF_ONE_FILE) for number in range(kills // KILLS_OF_ONE_FILE)]
        damaged = [(check_damaged, folder, seed, sources) for seed in range(300)]
        rest = [(check_refusals, folder, state) for state in ("journal", "log is not copied")]
        done = run_together(jobs) + run_together([*killed, *damaged, *rest])
    seen = sum(done[len(jobs) :][: len(killed)], collections.Counter())
    results = collections.Counter(done[len(jobs) + len(killed) :][: len(damaged)])
    check(kills < KILLS or min(seen[kind] for kind in ("nothing", "unfinished", "complete")) > 2, "the kills are too much alike", seen)
    check(min(results["refused"], results["backups"]) > 50, "the damages are too much alike", results)
    print(f"backup: {programs.checks} checks passed, {time.monotonic() - started:.0f} seconds. Killed: {dict(seen)}. Damaged sources: {dict(results)}")
    for line in done[:4]:
        print(f"  {line}")


if __name__ == "__main__":
    main()
