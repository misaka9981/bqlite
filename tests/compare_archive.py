"""Checks `bqlite archive`, `history`, and `restore`: every commit is in the archive, and each one comes back exactly.

In a quiet run, sqlite3 says after each commit which bytes the database has now, and `restore --commit N` must give the same bytes. If many
write at the same time, each commit leaves a row that says what it changed, so one can repeat the first N commits. A power loss, a clock that
goes backwards, and calls that fail are in src/archive/archiver_tests.blood.

  python3 -I tests/compare_archive.py [NUMBER OF KILLS]
"""

import collections
import contextlib
import os
import pathlib
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import compare_backup
import programs
from programs import check, run_together

KILLS = 15
KILLS_OF_ONE_ARCHIVE = 5
GAP = "  commits can be missing here"
TIME = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}Z"
RANGE = re.compile(rf"commits? (\d+)(?: to (\d+))?, from {TIME}(?: to {TIME})?")
LINE = re.compile(rf"(\d+)  ({TIME})  (\d+) pages?(, a complete copy)?")


def settings(log="", copy="", hour=""):
    """The log starts again after `log` frames, a new complete copy comes after `copy` bytes, and an hour of --keep has `hour` milliseconds."""
    return {**os.environ, "BQLITE_TEST_LOG": str(log), "BQLITE_TEST_COPY": str(copy), "BQLITE_TEST_HOUR": str(hour)}


def bqlite(*words, **shorter):
    """Runs a command, and returns what it said and its exit status."""
    done = subprocess.run([programs.bqlite, *map(str, words)], capture_output=True, text=True, timeout=120, env=settings(**shorter))
    return done.stdout, done.stderr, done.returncode


def works(*words, **shorter):
    out, errors, status = bqlite(*words, **shorter)
    check((errors, status) == ("", 0), f"bqlite {' '.join(map(str, words))} fails", out, errors)
    return out


def refused(wanted, *words):
    out, errors, status = bqlite(*words)
    check(status == 1 and out == "" and wanted in errors, f"bqlite {' '.join(map(str, words))}: another answer", out, errors, f"wanted: {wanted}")
    return errors


class Archiver:
    """An archiver that follows a database until it is killed."""

    def __init__(self, db, folder, log="", *words, **shorter):
        self.process = programs.start([programs.bqlite, "archive", str(db), str(folder), *words], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=settings(log, **shorter))

    def wait_for_start(self):
        """Returns the line that says how it starts."""
        said = self.process.stdout.readline()
        check(self.process.stdout.readline().startswith("following "), "the archiver does not start", said, self.process.poll() is not None and self.process.stderr.read())
        return said

    def kill(self, warning=""):
        """Returns what it said since its start."""
        self.process.kill()
        out, errors = self.process.communicate()
        check(warning in errors if warning else errors == "", "the archiver ended before it was killed, or has another warning", errors, f"wanted: {warning}")
        return out


def runs_of(folder, begins=1):
    """The ranges of commits without a gap, as `history` says. With `begins` None, old files can be gone."""
    lines = works("history", folder).splitlines()
    ranges = [(int(found[1]), int(found[2] or found[1])) for line in lines if (found := RANGE.fullmatch(line))]
    check(ranges and lines.count(GAP) == len(ranges) - 1, "history does not say where commits can be missing", *lines)
    check(ranges[0][0] == (begins or ranges[0][0]) and all(a[1] + 1 == b[0] for a, b in zip(ranges, ranges[1:])), "the numbers of the commits have a hole", ranges)
    return ranges


def restore(folder, number, to):
    said = works("restore", folder, to, "--commit", number)
    check(re.match(rf"{re.escape(str(to))} is the database after commit {number}, from {TIME}\n", said), "restore says another commit", said, number)
    return to


def sample(rng, first, last, most):
    """Some numbers of a range, and always both ends."""
    return range(first, last + 1) if last - first < most else sorted({first, last, *rng.sample(range(first, last + 1), most)})


# --- One writer, and the bytes after each commit ---


def image(db):
    """The bytes that the database has now, with the pages that are only in the log."""
    with contextlib.closing(sqlite3.connect(db, timeout=60)) as file:
        return file.serialize()


def random_commit(rng, turn, tables):
    """One transaction. All of them change the mark, so no two states are the same."""
    mark = f"UPDATE mark SET n = {turn};"
    kind = rng.randrange(9)
    if kind == 0:
        tables.append(f"t{turn}")
        return f"BEGIN; CREATE TABLE t{turn}(a, b); INSERT INTO t{turn} VALUES (1, zeroblob({rng.randrange(20000)})); {mark} COMMIT;"
    if kind == 1 and tables:
        return f"BEGIN; DROP TABLE {tables.pop(rng.randrange(len(tables)))}; {mark} COMMIT;"
    if kind == 2:
        return f"BEGIN; DELETE FROM rows WHERE id % {rng.randint(2, 5)} = 1; {mark} COMMIT;"
    if kind == 3:
        return "VACUUM;"
    if kind == 4:
        return mark
    return f"BEGIN; INSERT INTO rows VALUES ({turn}, '{'some text ' * rng.randrange(600)}'); {mark} COMMIT;"


def check_quiet(folder, seed):
    """Both programs write, one after the other, with checkpoints of all kinds and long readers between them."""
    rng = random.Random(f"archive {seed}")
    size = (4096, 512, 65536)[seed % 3]
    folder = folder / f"quiet-{seed}"
    folder.mkdir()
    db, archive = folder / "source.db", folder / "archive"
    programs.sqlite(db, f"PRAGMA page_size = {size}; PRAGMA journal_mode = WAL; CREATE TABLE rows(id INTEGER PRIMARY KEY, text); CREATE TABLE mark(n); INSERT INTO mark VALUES (0);")
    # In a quarter of the runs, the archiver only looks from time to time. Then nobody may start the log again.
    follows = seed % 4 != 3
    log = rng.choice([1, 7, 30]) if follows else 100000
    sessions = [programs.sqlite_session(db), programs.bqlite_session(db, log="7" if follows else "100000")]
    for session in sessions:
        session.run("PRAGMA busy_timeout = 60000; SELECT * FROM mark;")
    if not follows:
        sessions[0].run("PRAGMA wal_autocheckpoint = 0; UPDATE mark SET n = -1;")
    images, tables, reader = [image(db)], [], None
    archiver = Archiver(db, archive, log) if follows else None
    if follows:
        check(archiver.wait_for_start() == f"commit 1 is a complete copy of {db}\n", "another answer to the first start")
    else:
        works("archive", db, archive, "--once", log=log)
    for turn in range(1, 31):
        sql = random_commit(rng, turn, tables)
        # bqlite has no VACUUM.
        answer = sessions[0 if sql == "VACUUM;" else rng.randrange(2)].run(sql)
        check("rror" not in answer, "a commit fails", sql, answer)
        images.append(image(db))
        if follows and rng.random() < 0.3:
            # The archiver holds a mark all the time, so the last two kinds would wait until the time is over.
            rng.choice(sessions).run(f"PRAGMA busy_timeout = 10; PRAGMA wal_checkpoint({rng.choice(['PASSIVE', 'FULL', 'RESTART', 'TRUNCATE'])}); PRAGMA busy_timeout = 60000;")
        if rng.random() < 0.2:
            if reader:
                reader.close()
            reader = sqlite3.connect(db, isolation_level=None)
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM mark").fetchall()
        if rng.random() < 0.2:
            if follows:
                time.sleep(0.12)
            else:
                works("archive", db, archive, "--once", log=log)
    if reader:
        reader.close()
    if follows:
        time.sleep(0.25)
        archiver.kill()
    works("archive", db, archive, "--once", log=log)
    check(runs_of(archive) == [(1, len(images))], f"seed {seed}: the archive has not all commits in one run", runs_of(archive), len(images))
    for number, wanted in enumerate(images, 1):
        copy = restore(archive, number, folder / f"copy{number}.db")
        check(copy.read_bytes() == wanted, f"seed {seed}: commit {number} has other bytes", len(wanted), copy.stat().st_size)
        copy.unlink()
    check([int(LINE.fullmatch(line)[1]) for line in works("history", archive, "--from", "2000-01-01").splitlines()] == list(range(1, len(images) + 1)), "history leaves out a commit")
    # The first copy is an ordinary database.
    check((archive / "000001.db").read_bytes() == images[0], "the first copy has other bytes")
    check(all(session.leave()[1] == 0 for session in sessions), "a session failed")
    shutil.rmtree(folder)


# --- Many writers ---

ROUNDS = 3


def check_while_writing(folder, transactions, syncs):
    """Eight sessions of bqlite and one sqlite3 write. Between two rounds, only sqlite3 does, because it seldom gets the lock otherwise. It also runs VACUUM and checkpoints, and somebody reads for long.
    Meanwhile, restore reads the archive that grows."""
    folder = folder / f"writers-{syncs}"
    folder.mkdir()
    db, archive, rng = folder / "source.db", folder / "archive", random.Random(f"archive writers {syncs}")
    kinds = ["IMMEDIATE", "CONCURRENT"] * (compare_backup.WRITERS // 2)
    programs.create(db)
    tables = "CREATE TABLE accounts(id INTEGER PRIMARY KEY, n, filler); CREATE TABLE commits(id INTEGER PRIMARY KEY, writer, turn, a, b, n);"
    tables += "".join(f"CREATE TABLE own{number}(turn INTEGER PRIMARY KEY, n, filler);" for number in range(1, len(kinds) + 1))
    rows = "".join(f"INSERT INTO accounts VALUES ({id}, 0, '{'x' * 3000}');" for id in range(1, compare_backup.ACCOUNTS + 1))
    programs.run_bqlite(db, f"PRAGMA journal_mode = WAL; {tables} BEGIN; {rows} COMMIT;")
    environment = programs.settings("archive", log="50")
    if syncs:
        environment.pop("DYLD_INSERT_LIBRARIES", None)
    files = [[folder / f"writer{number}-{turn}.sql" for number in range(1, len(kinds) + 1)] for turn in range(ROUNDS)]
    for number, kind in enumerate(kinds, 1):
        _, patience, *lines = compare_backup.writer_text(rng, number, kind, transactions * ROUNDS, "").splitlines()
        for turn in range(ROUNDS):
            file = files[turn][number - 1]
            # Each transaction has two lines.
            file.write_text("\n".join([f".output {file}.txt", patience, *lines[turn * 2 * transactions :][: 2 * transactions]]) + "\n")
    archiver = Archiver(db, archive, 50)
    archiver.wait_for_start()
    done, vacuums, stop, longest_log = [0], [0], threading.Event(), [0]

    def other_program():
        with contextlib.closing(sqlite3.connect(db, isolation_level=None, timeout=60)) as file:
            while not stop.is_set():
                a, b = rng.sample(range(1, compare_backup.ACCOUNTS + 1), 2)
                file.execute("BEGIN IMMEDIATE")
                file.execute("UPDATE accounts SET n = n - 5 WHERE id = ?", [a])
                file.execute("INSERT INTO commits VALUES (NULL, 0, ?, ?, ?, 5)", [done[0] + 1, a, b])
                file.execute("UPDATE accounts SET n = n + 5 WHERE id = ?", [b])
                file.execute("COMMIT")
                done[0] += 1
                if done[0] % 4 == 0:
                    # The archiver holds a mark all the time, so the last two kinds would wait until the time is over.
                    file.execute("PRAGMA busy_timeout = 10")
                    with contextlib.suppress(sqlite3.OperationalError):
                        file.execute(f"PRAGMA wal_checkpoint({['PASSIVE', 'FULL', 'RESTART', 'TRUNCATE'][done[0] // 4 % 4]})").fetchall()
                    file.execute("PRAGMA busy_timeout = 60000")
                if done[0] % 5 == 0:
                    file.execute("VACUUM")
                    vacuums[0] += 1
                longest_log[0] = max(longest_log[0], db.with_name(db.name + "-wal").stat().st_size)
                time.sleep(0.01)

    def long_reader():
        with contextlib.closing(sqlite3.connect(db, isolation_level=None, timeout=60)) as file:
            while not stop.is_set():
                file.execute("BEGIN")
                before = file.execute("SELECT max(id) FROM commits").fetchone()
                time.sleep(0.2)
                check(file.execute("SELECT max(id) FROM commits").fetchone() == before, "a reader sees another state")
                file.execute("COMMIT")
                time.sleep(0.4)

    others = [threading.Thread(target=job) for job in (other_program, long_reader)]
    for thread in others:
        thread.start()
    live = 0
    try:
        for turn in range(ROUNDS):
            process = programs.start([programs.bqlite, "parallel", str(db), *map(str, files[turn])], stdout=subprocess.DEVNULL, env=environment)
            # On a busy computer, sqlite3 needs more time for its next VACUUM.
            until, enough = time.monotonic() + 10, vacuums[0] + 1
            while process.poll() is None or (vacuums[0] < enough and time.monotonic() < until):
                works("restore", archive, folder / f"live{live}.db")
                compare_backup.check_state(folder / f"live{live}.db", kinds)
                live += 1
            process.wait()
    finally:
        stop.set()
        for thread in others:
            thread.join()
    time.sleep(0.3)
    archiver.kill()
    said = works("archive", db, archive, "--once")
    check(said.startswith("the archive goes on"), "the archive does not go on after many writers", said)
    made = [[commit for turn in range(ROUNDS) for commit in compare_backup.made_commits(pathlib.Path(f"{files[turn][number]}.txt").read_text(), True)] for number in range(len(kinds))]
    check(all(len(commits) == transactions * ROUNDS for commits in made), "a session has another number of answers", *map(len, made))
    numbers = {number: (session, turn) for session, commits in enumerate(made, 1) for turn, number in enumerate(commits, 1) if number}
    total = len(numbers) + done[0]
    [(first, last)] = runs_of(archive)
    check(last - first == total + vacuums[0], "the archive has another number of commits", last - first, total, vacuums[0])

    def look(commit):
        inside = compare_backup.check_state(restore(archive, commit, folder / f"copy{commit}.db"), kinds)
        there = [number for number, (session, turn) in numbers.items() if turn in inside[session]]
        newest = max(there, default=0)
        check(len(there) == sum(number <= newest for number in numbers), f"commit {commit} has a later commit, but not all before it")
        count = len(there) + len(inside[0])
        # Only VACUUM leaves no row.
        check(0 <= commit - first - count <= vacuums[0], f"commit {commit} is another state", count)
        (folder / f"copy{commit}.db").unlink()
        return commit - count

    commits = sample(rng, first, last, 40)
    without = run_together([(look, commit) for commit in commits])
    check(without == sorted(without) and without[-1] - without[0] == vacuums[0], "the commits have another order", without)
    check(vacuums[0] > 0 and live > 10, "too little happened at the same time", vacuums[0], live)
    shutil.rmtree(folder)
    return f"{total} commits of {len(kinds) + 1} sessions{' with syncs' * syncs}, {vacuums[0]} VACUUM, {live} restored meanwhile, longest log {longest_log[0] / 1e6:.1f} MB"


# --- Killed ---


def newest_row(db):
    """Checks a restored file, and returns how many commits it has. Each commit adds one row and moves one number."""
    with contextlib.closing(sqlite3.connect(db)) as file:
        check(file.execute("PRAGMA integrity_check").fetchall() == [("ok",)], f"sqlite3 finds a problem in {db}")
        rows = file.execute("SELECT id FROM done ORDER BY id").fetchall()
        check([id for id, in rows] == list(range(1, len(rows) + 1)), f"{db} misses a commit in the middle")
        check(file.execute("SELECT n FROM total").fetchone() == (len(rows),), f"{db} has a half of a commit")
    return len(rows)


def check_kills(folder, number, kills):
    """Kills the archiver, and in some turns the writers too. No commit is missing, unless `history` says so."""
    rng = random.Random(f"kill an archiver {number}")
    folder = folder / f"kills-{number}"
    folder.mkdir()
    db, archive = folder / "source.db", folder / "archive"
    programs.sqlite(db, "PRAGMA journal_mode = WAL; CREATE TABLE done(id INTEGER PRIMARY KEY, filler); CREATE TABLE total(n); INSERT INTO total VALUES (0);")
    one = "BEGIN IMMEDIATE; INSERT INTO done VALUES (NULL, zeroblob(2000)); UPDATE total SET n = n + 1; COMMIT;\n"
    # In half of the archives, others start the log again as soon as nobody holds a mark.
    script = folder / "writer.sql"
    script.write_text("PRAGMA busy_timeout = 60000;\n" + one * 400)
    keeper = programs.sqlite_session(db)
    keeper.run("SELECT * FROM total;")
    log = str(rng.choice([5, 40]))
    # In a third of the archives, the archiver makes new complete copies and removes old files. An hour has 20 milliseconds.
    removes = number % 3 == 2
    words, shorter = (["--keep", "2h"], {"copy": 50000, "hour": 20}) if removes else ([], {})

    def start_writer():
        return programs.start([programs.bqlite, "parallel", str(db), str(script), str(script)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={**os.environ, "BQLITE_TEST_LOG": "20" if number % 2 else "100000"})

    writer, seen = start_writer(), collections.Counter()
    for turn in range(kills):
        archiver = Archiver(db, archive, log, *words, **shorter)
        if turn % 2:
            time.sleep(rng.random() * 0.03)
        else:
            archiver.wait_for_start()
            time.sleep(rng.random() * 0.25)
        if turn % 3 == 1:
            writer.kill()
            writer.wait()
        archiver.kill()
        if writer.poll() is not None:
            writer = start_writer()
        if turn % 4 == 3:
            time.sleep(0.05)
    writer.kill()
    writer.wait()
    said = works("archive", db, archive, "--once", *words, log=log, **shorter)
    check(not list(archive.glob("*-unfinished-*")), "the archiver leaves unfinished files", *archive.iterdir())
    runs = runs_of(archive, begins=None if removes else 1)
    check(removes == (runs[0][0] > 1), "old files stay, or they go without --keep", runs)
    before = -1
    for first, last in runs:
        seen["runs"] += 1
        for i, commit in enumerate(sample(rng, first, last, 6)):
            copy = restore(archive, commit, folder / "copy.db")
            rows = newest_row(copy)
            if i == 0:
                start = rows - commit
                check(rows >= before, "a later commit has fewer rows", rows, before)
            check(rows - commit == start, f"a commit is missing, and history does not say so: {runs}", commit, rows, start)
            before = rows
            copy.unlink()
    check(before == newest_row(db), "the newest commit is not in the archive", before)
    seen["files that go on"] = len(list(archive.glob("*.log"))) - len(list(archive.glob("*.db")))
    keeper.leave()
    shutil.rmtree(folder)
    return seen


# --- An archive that does not grow for ever ---


def check_keep(folder):
    """With --keep, each state of the last 800 milliseconds comes back, and older files go. Others read the archive meanwhile."""
    folder = folder / "keep"
    folder.mkdir()
    db, archive, keep = folder / "source.db", folder / "archive", 0.8
    programs.sqlite(db, "PRAGMA journal_mode = WAL; CREATE TABLE t(id INTEGER PRIMARY KEY, text);")
    writer, images, times = programs.sqlite_session(db), [image(db)], [time.time()]
    writer.run("PRAGMA busy_timeout = 60000;")
    start = lambda: Archiver(db, archive, 20, "--keep", "2h", copy=60000, hour=400)
    archiver, stop, answers, said = start(), threading.Event(), collections.Counter(), []
    archiver.wait_for_start()

    def reader():
        rng = random.Random("read an archive that loses files")
        while not stop.is_set():
            out, errors, status = bqlite("history", archive)
            check(status == 0 or "removed old files" in errors, "history finds damage while old files go", out, errors)
            number = rng.choice([None, 1, max(1, len(images) - 60), max(1, len(images) - 30)])
            to = folder / "read.db"
            out, errors, status = bqlite("restore", archive, to, *([] if number is None else ["--commit", number]))
            if status == 0:
                commit = int(re.match(r".* is the database after commit (\d+),", out)[1])
                while len(images) < commit:
                    time.sleep(0.01)
                check(commit == (number or commit) and to.read_bytes() == images[commit - 1], f"commit {commit} is wrong while old files go")
                to.unlink()
            else:
                check(number is not None and ("removed old files" in errors or f"there is no commit {number} in the archive. It has commit " in errors), "another error while old files go", number, errors)
            answers["right" if status == 0 else "gone"] += 1

    thread = threading.Thread(target=reader)
    thread.start()
    try:
        for turn in range(80):
            answer = writer.run("BEGIN IMMEDIATE; INSERT INTO t VALUES (NULL, zeroblob(3000)); DELETE FROM t WHERE id < (SELECT max(id) FROM t) - 5; COMMIT;")
            check("rror" not in answer, "a commit fails while old files go", answer)
            times.append(time.time())
            images.append(image(db))
            time.sleep(0.02)
            if turn in (25, 50):
                # As in `check_away`, nobody can tell what happened if the first commit after a new start of the log was not archived.
                time.sleep(0.25)
                said.append(archiver.kill())
                archiver = start()
                again = archiver.wait_for_start()
                check(again.startswith(GOES_ON), "the archive does not go on", again)
        time.sleep(0.25)
    finally:
        stop.set()
        thread.join()
    end = time.time()
    said.append(archiver.kill())
    [(first, last)] = runs_of(archive, begins=None)
    check(last == len(images), "the archive has another number of commits", last, len(images))
    needed = max(number for number, moment in enumerate(times, 1) if moment <= end - keep)
    check(1 < first <= needed, "a state that must stay is gone, or nothing went", first, needed, last)
    check("is a new complete copy of commit" in said[0] and f"the archive begins with commit {first} from " in said[-1], "the archiver does not say what it does", *said)
    begins = sorted(archive.glob("*.first"))[-1].stem
    check(all(path.name[:6] >= begins for path in archive.iterdir() if path.name != "lock") and (archive / f"{begins}.db").exists(), "old files are left", *archive.iterdir())
    for number in range(first, last + 1):
        copy = restore(archive, number, folder / "copy.db")
        check(images[number - 1] == copy.read_bytes(), f"commit {number} has other bytes after old files went")
        copy.unlink()
    refused(f"there is no commit {first - 1} in the archive. It has commit {first} from ", "restore", archive, folder / "x.db", "--commit", first - 1)
    before = {path.name for path in archive.iterdir()}
    works("archive", db, archive, "--once", copy=1)
    check(before <= {path.name for path in archive.iterdir()}, "files go without --keep", *before)
    check(answers["right"] > 5 and answers["gone"] > 0, "too little happened at the same time", answers)
    writer.leave()
    shutil.rmtree(folder)


def check_damaged_source(folder):
    """A damaged database gives no new complete copy. The archiver says so, and goes on from the old one."""
    folder = folder / "damaged-source"
    folder.mkdir()
    db, archive = folder / "source.db", folder / "archive"
    programs.sqlite(db, "PRAGMA journal_mode = WAL; CREATE TABLE t(a); CREATE TABLE other(a); INSERT INTO other VALUES (zeroblob(3000)); PRAGMA wal_checkpoint(TRUNCATE);")
    page = int(programs.sqlite(db, "SELECT rootpage FROM sqlite_schema WHERE name = 'other'")[0])
    writer = programs.sqlite_session(db)
    writer.run("PRAGMA busy_timeout = 60000; SELECT * FROM t;")
    archiver = Archiver(db, archive, "", "--keep", "1h", copy=30000, hour=1)
    archiver.wait_for_start()
    with db.open("r+b") as file:
        file.seek((page - 1) * 4096)
        file.write(b"x" * 4096)
    for _ in range(12):
        writer.run("INSERT INTO t VALUES (zeroblob(2000));")
    time.sleep(0.4)
    writer.run("INSERT INTO t VALUES (1);")
    time.sleep(0.25)
    archiver.kill("there is no new complete copy, but the archive goes on: the database is damaged")
    check(runs_of(archive) == [(1, 14)] and len(list(archive.glob("*.db"))) == 1, "the archive does not go on from the old copy", *archive.iterdir())
    copy = restore(archive, 14, folder / "copy.db")
    check(programs.sqlite(copy, "SELECT count(*), (SELECT length(a) FROM other) FROM t") == ["13|3000"], "the restored database is not right")
    writer.leave()


# --- While no archiver runs ---


def commit(db, count=1):
    """New connections write, and close the file again."""
    for _ in range(count):
        programs.run_bqlite(db, "INSERT INTO t VALUES (NULL, 'a new row');")


def another_database(db, rows=3):
    """Puts another database at the same path."""
    for end in ("-wal", "-shm"):
        db.with_name(db.name + end).unlink(missing_ok=True)
    new = db.with_name("another.db")
    programs.sqlite(new, f"PRAGMA journal_mode = WAL; CREATE TABLE t(id INTEGER PRIMARY KEY, text); INSERT INTO t VALUES ({rows}, 'another');")
    new.replace(db)


def in_place(db):
    """Writes another database into the same file."""
    other = db.with_name("other.db")
    another_database(other)
    for end in ("-wal", "-shm"):
        db.with_name(db.name + end).unlink(missing_ok=True)
    db.write_bytes(other.read_bytes())


def old_log(db):
    """The log loses its last commits, as if somebody took it from an old copy."""
    log = db.with_name(db.name + "-wal")
    with log.open("r+b") as file:
        file.truncate(32 + (log.stat().st_size - 32) // 4120 * 4120 - 4120)
    db.with_name(db.name + "-shm").unlink()


def damaged_log(db):
    """One byte of the frame before the last one is wrong. So the log ends before it, although the last frame is still there."""
    log = db.with_name(db.name + "-wal")
    data = bytearray(log.read_bytes())
    data[32 + (len(data) - 32) // 4120 * 4120 - 4120 - 100] ^= 1
    log.write_bytes(data)
    db.with_name(db.name + "-shm").unlink()


def other_end(db):
    """The log loses its last commit and gets another one. So it is as long as before, and has the same salts."""
    old_log(db)
    file = sqlite3.connect(db, isolation_level=None)
    file.execute("INSERT INTO t VALUES (NULL, 'another row')")
    return file


GOES_ON, NEW_COPY = "the archive goes on after commit ", " is a new complete copy, and commits can be missing before it: "
OTHER_LOG = "is not the one that the archive knows"
SQL = lambda text: lambda db: programs.sqlite(db, text)
# What happens, whether another program keeps the file open meanwhile, and how the archiver must start then.
AWAY = {
    "nothing": (lambda db: None, True, GOES_ON),
    "more commits": (lambda db: commit(db, 5), True, GOES_ON),
    "commits and a checkpoint": (lambda db: (commit(db, 5), programs.sqlite(db, "PRAGMA wal_checkpoint")), True, GOES_ON),
    "everybody closes the file": (lambda db: commit(db), False, OTHER_LOG),
    "everybody closes the file, and nothing changes": (SQL("SELECT * FROM t"), False, OTHER_LOG),
    "the log starts again": (lambda db: programs.sqlite(db, "PRAGMA wal_checkpoint(RESTART); INSERT INTO t VALUES (NULL, 'x')"), True, OTHER_LOG),
    "the log starts again and gets longer": (lambda db: (programs.sqlite(db, "PRAGMA wal_checkpoint(RESTART); INSERT INTO t VALUES (NULL, 'x')"), commit(db, 30)), True, OTHER_LOG),
    "the log is empty": (SQL("PRAGMA wal_checkpoint(TRUNCATE)"), True, OTHER_LOG),
    "another journal mode and back": (SQL("PRAGMA journal_mode = DELETE; INSERT INTO t VALUES (NULL, 'x'); PRAGMA journal_mode = WAL;"), False, OTHER_LOG),
    "another database": (another_database, False, "is another file than before"),
    "other bytes in the same file": (in_place, False, OTHER_LOG),
    "a restored database": (lambda db: ([db.with_name(db.name + end).unlink(missing_ok=True) for end in ("-wal", "-shm")], db.unlink(), works("restore", db.with_name("archive"), db, "--commit", 3)), False, "is another file than before"),
    "killed, and a log that lost its end": (old_log, False, OTHER_LOG),
    "killed, and a damaged log": (damaged_log, False, OTHER_LOG),
    "killed, and a log with another end": (other_end, False, OTHER_LOG),
    # The archiver may not delete the log, also if it is the last one that has the file open.
    "killed, and another archiver": (lambda db: works("archive", db, db.with_name("archive"), "--once"), False, GOES_ON),
    "commits of sqlite3": (lambda db: programs.sqlite(db, "INSERT INTO t VALUES (NULL, 'x')"), True, GOES_ON),
}


def check_away(folder, what, log):
    """Something happens to the database while no archiver runs. With a small `log`, the archiver itself has just started the log again."""
    act, stays_open, wanted = AWAY[what]
    if log and what == "commits of sqlite3":
        # A new connection gives an empty log other salts, so nobody can tell whether something is missing.
        wanted = OTHER_LOG
    folder = folder / re.sub(r"\W+", "_", f"away {what} {log}")
    folder.mkdir()
    db, archive = folder / "source.db", folder / "archive"
    programs.sqlite(db, "PRAGMA journal_mode = WAL; CREATE TABLE t(id INTEGER PRIMARY KEY, text);")
    keeper = programs.sqlite_session(db)
    keeper.run("SELECT * FROM t;")
    works("archive", db, archive, "--once")
    commit(db, 4)
    works("archive", db, archive, "--once", log=log)
    images = {5: image(db)}
    if not stays_open:
        if what.startswith("killed"):
            keeper.kill()
        else:
            keeper.leave()
    before = {path.name: path.read_bytes() for path in archive.iterdir()}
    # Some of them keep the file open.
    still_open = act(db)
    said = works("archive", db, archive, "--once").splitlines()
    if wanted == GOES_ON:
        more = {"nothing": 0, "killed, and another archiver": 0, "commits of sqlite3": 1}.get(what, 5)
        check(said == [f"{GOES_ON}5", f"{more} more commit{'s' * (more != 1)}, now up to commit {5 + more}"], f"{what}: the archive does not go on", *said)
        check(runs_of(archive) == [(1, 5 + more)], f"{what}: history says something else")
        check(more or {path.name: path.read_bytes() for path in archive.iterdir()} == before, f"{what}: the archive changed without a new commit")
    else:
        check(said[0].startswith(f"commit 6{NEW_COPY}") and wanted in said[0], f"{what}: another answer", *said)
        check(runs_of(archive) == [(1, 5), (6, 6)], f"{what}: history does not say that commits can be missing")
        check("Commits can be missing between the two" in works("restore", archive, folder / "before.db", "--commit", 5), f"{what}: restore says nothing about the gap")
    check(all((archive / name).read_bytes() == data for name, data in before.items()), f"{what}: an old file changed")
    for number, data in {**images, runs_of(archive)[-1][1]: image(db)}.items():
        check(restore(archive, number, folder / f"copy{number}.db").read_bytes() == data, f"{what}: commit {number} has other bytes")
    if stays_open:
        keeper.leave()
    if isinstance(still_open, sqlite3.Connection):
        still_open.close()
    shutil.rmtree(folder)


# --- Damage ---


def make_archive(folder, name):
    """An archive with two runs of seven commits: 000001.db to 000004.log, and all files behind that. In the first one, the last .log has three
    records with commits. The second one has another complete copy in its middle. Returns the bytes after each commit."""
    db, archive = folder / f"{name}.db", folder / name
    programs.sqlite(db, f"PRAGMA page_size = 1024; PRAGMA journal_mode = WAL; CREATE TABLE t(id INTEGER PRIMARY KEY, text); INSERT INTO t VALUES (100, '{name}');")
    images = []
    for part in range(2):
        with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as file:

            def commit(sql="INSERT INTO t VALUES (NULL, ?)"):
                file.execute(sql, [name * 300])
                images.append(image(db))

            commit()
            works("archive", db, archive, "--once")
            for _ in range(3):
                commit()
            works("archive", db, archive, "--once")
            archiver = Archiver(db, archive, copy=1 if part else "")
            archiver.wait_for_start()
            for turn in range(3):
                # This writes all rows again. So the .log files are longer than the database, and the next look makes a new copy.
                commit("UPDATE t SET text = ? || id") if part and turn == 0 else commit()
                time.sleep(0.2)
            archiver.kill()
    return archive, images


def damages(archive, foreign):
    """Pairs of a description and a function that damages a copy of the archive."""
    names = sorted(path.name for path in archive.iterdir() if path.name != "lock")
    rng = random.Random("damage an archive")

    def flip(name, at, bit):
        def act(folder):
            data = bytearray((folder / name).read_bytes())
            data[at] ^= 1 << bit
            (folder / name).write_bytes(data)

        return act

    def exchange(a, b):
        def act(folder):
            (folder / a).rename(folder / "x")
            (folder / b).rename(folder / a)
            (folder / "x").rename(folder / b)

        return act

    for name in names:
        size = (archive / name).stat().st_size
        yield f"{name} is missing", name, lambda folder, name=name: (folder / name).unlink()
        yield f"{name} is of another archive", name, lambda folder, name=name: shutil.copy(foreign / name, folder / name)
        for at in sorted({0, 1, size - 1, size - 200, size - 201, size - 400, *(rng.randrange(size) for _ in range(3))}):
            if at >= 0:
                yield f"{name} is cut at {at} of {size}", name, lambda folder, name=name, at=at: os.truncate(folder / name, at)
        for at in sorted({0, 16, 24, 32, 40, 64, 96, 128, size - 1, size - 200, *(rng.randrange(size) for _ in range(8))}):
            yield f"{name} has another bit at {at} of {size}", name, flip(name, at, rng.randrange(8))
        if name.endswith(".log"):
            data, other = (archive / name).read_bytes(), (foreign / name).read_bytes()
            records = [found.start() for found in re.finditer(rb"commits:", data)]
            check(records == [found.start() for found in re.finditer(rb"commits:", other)], "the two archives are not alike")
            for record in records:
                for at in (0, 30, 40, 70, 130, 199):
                    yield f"{name} has another bit at {record + at} of {size}", name, flip(name, record + at, rng.randrange(8))
            for record in records:
                if data[record + 128 : record + 136] != bytes(8):
                    # The number of the page in the first frame.
                    yield f"{name} has a page 0 at {record + 200} of {size}", name, lambda folder, name=name, data=data[: record + 200] + bytes(4) + data[record + 204 :]: (folder / name).write_bytes(data)
            for record in records[1:]:
                yield f"{name} has the end of another archive from {record}", name, lambda folder, name=name, data=data[:record] + other[record:]: (folder / name).write_bytes(data)
        yield f"{name} is longer", name, lambda folder, name=name: (folder / name).open("ab").write(b"\0" * 77)
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            if a[-3:] == b[-3:]:
                yield f"{a} and {b} are exchanged", a, exchange(a, b)


def check_damage(folder, archive, images, number, what, name, act):
    """After any damage, there is the right file, or none and an error. What `history` and the errors promise is there."""
    rng = random.Random(what)
    folder = folder / f"damage-{number}"
    shutil.copytree(archive, folder)
    act(folder)
    out, errors, status = bqlite("history", folder)
    newest = sorted(path.name for path in archive.iterdir() if path.name.endswith(".log"))[-1]
    size = (archive / newest).stat().st_size
    # Only the end of the newest file can look as if the archiver was stopped there: see src/archive/format.blood. Behind the end of the others,
    # there can be half of a record too.
    place = re.search(r"(?:cut at|bit at) (\d+)", what)
    at_end = "longer" in what and name.endswith(".log") or name == newest and ("missing" in what or "cut" in what or "bit" in what and int(place[1]) >= size - 200)
    if not at_end:
        check(status == 1 and "damaged" in errors, f"{what}: history finds nothing", out, errors)
    ranges = [range(int(found[1]), int(found[2] or found[1]) + 1) for line in out.splitlines() if (found := RANGE.fullmatch(line))]
    promised = {commit for part in ranges for commit in part}
    results = collections.Counter()
    for wanted in [None, *rng.sample(range(1, len(images) + 1), 4)]:
        to = folder.with_name(f"{folder.name}-{wanted}.db")
        out, errors, status = bqlite("restore", folder, to, *([] if wanted is None else ["--commit", wanted]))
        if status == 0:
            commit = int(re.match(r".* is the database after commit (\d+),", out)[1])
            check(commit == (wanted or commit) and (wanted or commit == len(images) or at_end), f"{what}: restore gives an old commit and does not say why", wanted, out)
            check(to.read_bytes() == images[commit - 1], f"{what}: commit {commit} is wrong")
            check(commit in promised, f"{what}: history does not know commit {commit}", ranges)
            to.unlink()
            results["right"] += 1
        else:
            check(status == 1 and out == "" and not list(folder.parent.glob(f"{to.name}*")), f"{what}: a file after an error", out, errors)
            check(wanted is None or wanted not in promised, f"{what}: history promises commit {wanted}", errors)
            left = re.search(r"These commits can still be restored: (.*)\.", errors)
            check(left or "No commit can be restored" in errors or "there is no commit" in errors, f"{what}: another error", errors)
            if left:
                said = {commit for part in left[1].split(", ") for commit in range(int(part.split(" to ")[0]), int(part.split(" to ")[-1]) + 1)}
                check(said == promised, f"{what}: the error and history promise other commits", said, promised)
                check("damaged: " in errors and re.search(r"0000\d\d\.(db|log)", errors), f"{what}: the error names no file", errors)
            results["refused"] += 1
    # A copy in the middle of a run only saves time.
    if name == sorted(path.name for path in archive.glob("*.db"))[-1] and "exchanged" not in what:
        check(promised == set(range(1, len(images) + 1)), f"{what}: a commit is gone, although an older copy is there", ranges)
    # The other run does not know about the damage.
    if name >= "000005" and "exchanged" not in what:
        check(set(range(1, len(images) // 2 + 1)) <= promised, f"{what}: the first run is gone too", ranges)
    shutil.rmtree(folder)
    return results


def check_all_damage(folder):
    folder = folder / "damage"
    folder.mkdir()
    (archive, images), (foreign, _) = make_archive(folder, "first"), make_archive(folder, "other")
    names = sorted(path.name for path in archive.iterdir() if path.name != "lock")
    check(runs_of(archive) == [(1, 7), (8, 14)] and names[0] == "000001.db" and sum(name.endswith(".db") for name in names) == 3, "the archive for the damages has other files", runs_of(archive), *names)
    jobs = [(check_damage, folder, archive, images, number, *damage) for number, damage in enumerate(damages(archive, foreign))]
    return sum(run_together(jobs), collections.Counter())


def check_common_start(folder):
    """Two archives begin with the same files, because somebody copied everything and went on with both. Each file fits only into its own."""
    folder = folder / "common"
    folder.mkdir()
    db, archive, kept, other = folder / "source.db", folder / "archive", folder / "kept", folder / "other"
    log = db.with_name("source.db-wal")
    programs.sqlite(db, "PRAGMA journal_mode = WAL; CREATE TABLE t(id INTEGER PRIMARY KEY, text);")

    def write(text):
        """One commit and one archiver. Everybody is killed, so the log stays."""
        session = programs.sqlite_session(db)
        session.run(f"INSERT INTO t VALUES (NULL, '{text}');")
        said = works("archive", db, archive, "--once")
        session.kill()
        return said

    write("both")
    write("both")
    files = db.read_bytes(), log.read_bytes()
    shutil.copytree(archive, kept)
    for text in ("one", "two"):
        check(write(text).startswith(GOES_ON), "the archive does not go on")
    archive.rename(other)
    kept.rename(archive)
    # The same file in the file system, with its old bytes.
    db.with_name("source.db-shm").unlink()
    db.write_bytes(files[0]), log.write_bytes(files[1])
    for text in ("six", "ten"):
        check(write(text).startswith(GOES_ON), "the archive does not go on after the copy came back")
    name = sorted(path.name for path in archive.glob("*.log"))[-2]
    check((archive / name).stat().st_size == (other / name).stat().st_size, "the two files have different lengths")
    shutil.copy(other / name, archive / name)
    out, errors, status = bqlite("history", archive)
    check(status == 1 and f"{name} is damaged" in errors, "history accepts a file of an archive with the same beginning", out, errors)
    refused(f"{name} is damaged", "restore", archive, folder / "x.db")


# --- Times, refusals, and memory ---


def check_times(folder):
    """--time gives the last commit up to a moment."""
    folder = folder / "times"
    folder.mkdir()
    archive, images = make_archive(folder, "times")
    lines = [LINE.fullmatch(line) for line in works("history", archive, "--from", "2000-01-01").splitlines()]
    times = [line[2] for line in lines]
    check([int(line[1]) for line in lines] == list(range(1, 15)) and [bool(line[4]) for line in lines] == [number in (1, 8) for number in range(1, 15)], "history has other commits", *times)
    check(times == sorted(times), "the times go backwards", *times)
    ahead = lambda text, hours, minutes=0, more=0: time_plus(text, hours * 3600 + minutes * 60, more)
    asked = 0
    for number, moment in enumerate(times, 1):
        last_same = max(i for i, other in enumerate(times, 1) if other == moment)
        before = max((i for i, other in enumerate(times, 1) if other < moment), default=0)
        for text, wanted in [(moment, last_same), (moment[:-1], last_same), (moment.replace(" ", "T"), last_same), (ahead(moment, 9) + "+09:00", last_same), (ahead(moment, -3, -30) + "-03:30", last_same), (ahead(moment, 0, 0, -1), before)]:
            if not wanted:
                errors = refused("the archive has no commit from ", "restore", archive, folder / "no.db", "--time", text)
                check(f"It has commit 1 from {times[0]} to commit 14 from {times[-1]}." in errors, "the error does not say which times exist", errors)
                continue
            to = folder / f"at{asked}.db"
            said = works("restore", archive, to, "--time", text)
            check(said.startswith(f"{to} is the database after commit {wanted}, from {times[wanted - 1]}\n"), f"--time {text} gives another commit", said, wanted)
            check((f"the next commit in the archive is {wanted + 1}, from {times[wanted]}" if wanted < 14 else "this is the newest commit in the archive") in said, "restore says another next commit", said)
            check(("Commits can be missing between the two" in said) == (wanted == 7), "restore is wrong about the gap", said)
            check(to.read_bytes() == images[wanted - 1], f"--time {text} gives other bytes")
            asked += 1
    for begin, end in [(3, 9), (1, 1), (14, 14), (8, 8)]:
        found = [int(LINE.fullmatch(line)[1]) for line in works("history", archive, "--from", times[begin - 1], "--to", times[end - 1]).splitlines()]
        check(found == [i for i, moment in enumerate(times, 1) if times[begin - 1] <= moment <= times[end - 1]], "history --from --to has other commits", found, begin, end)
    check(works("history", archive, "--to", "2000-01-01") == "", "history has commits before the first one")


def time_plus(text, seconds, milliseconds=0):
    import datetime

    moment = datetime.datetime.strptime(text, "%Y-%m-%d %H:%M:%S.%fZ") + datetime.timedelta(seconds=seconds, milliseconds=milliseconds)
    return moment.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def check_refusals(folder):
    folder = folder / "refusals"
    folder.mkdir()
    db, archive = folder / "source.db", folder / "archive"
    programs.sqlite(db, "PRAGMA journal_mode = DELETE; CREATE TABLE t(a);")
    refused('To turn it on, run: bqlite', "archive", db, archive)
    refused("No such file", "archive", folder / "missing.db", archive)
    check(not archive.exists() and not (folder / "missing.db").exists(), "a refused archive leaves something", *folder.iterdir())
    programs.sqlite(db, "PRAGMA journal_mode = WAL;")
    db.chmod(0o640)
    refused("nobody can write into the folder", "archive", db, folder / "missing" / "archive")
    for words in (["archive"], ["archive", db], ["archive", db, archive, "--twice"], ["archive", db, archive, "--keep"], ["archive", db, archive, "--keep", "7d", "--keep", "7d"], ["archive", db, archive, "--keep", "--once"], ["history"], ["history", archive, "--from"], ["history", archive, "--since", "2020-01-01"], ["restore", archive], ["restore", archive, "x.db", "--commit"], ["restore", archive, "x.db", "--commit", 1, "--time", "2020-01-01"], ["restore", archive, "x.db", "--commit", 1, "--commit", 2]):
        out, errors, status = bqlite(*words)
        check(status == 2 and out == "" and errors.startswith(f"usage: bqlite {words[0]} "), "wrong arguments are accepted", *words, out, errors)

    for text in ("7", "d", "0d", "-1d", "1.5h", "7m", "7 d", "7D", "", "99999999999999999999d", "9999999999h"):
        refused(f"{text} is not a time for --keep. Write it like 7d", "archive", db, archive, "--keep", text)
    check(not archive.exists(), "a wrong --keep makes an archive")

    archiver = Archiver(db, archive, "", "--keep", "36h")
    archiver.wait_for_start()
    refused("another archiver writes into", "archive", db, archive)
    check(archive.stat().st_mode & 0o777 == 0o750, "the folder has other permissions than the database", oct(archive.stat().st_mode))
    commit = lambda: programs.sqlite(db, "PRAGMA busy_timeout = 60000; INSERT INTO t VALUES (1);")
    commit()
    time.sleep(0.25)
    for path in archive.iterdir():
        check(path.stat().st_mode & 0o777 == 0o640 and path.stat().st_nlink == 1, "a file has other permissions than the database, or two names", path, oct(path.stat().st_mode))
    archiver.kill()

    other = folder / "other.db"
    programs.sqlite(other, "PRAGMA journal_mode = WAL; CREATE TABLE t(a);")
    refused(f"belongs to the database {db.resolve()}, and not to {other.resolve()}", "archive", other, archive)
    before = {path.name: path.read_bytes() for path in archive.iterdir()}
    refused("exists already, and it was not changed", "restore", archive, other)
    refused("would be in the folder of the archive", "restore", archive, archive / "000009.db")
    refused("there is no folder", "restore", archive, folder / "missing" / "x.db")
    refused("belongs to the database before it", "restore", archive, folder / "x.db-wal")
    for number in (0, 99):
        refused(f"there is no commit {number} in the archive. It has commit 1 from ", "restore", archive, folder / "x.db", "--commit", number)
    refused("is not the number of a commit", "restore", archive, folder / "x.db", "--commit", "-1")
    refused("is not a time", "restore", archive, folder / "x.db", "--time", "yesterday")
    refused("cannot be read", "restore", folder / "missing", folder / "x.db")
    (folder / "empty").mkdir()
    refused("there is no commit in", "restore", folder / "empty", folder / "x.db")
    refused("there is no archive in", "history", folder / "empty")
    check({path.name: path.read_bytes() for path in archive.iterdir()} == before and not (folder / "x.db").exists(), "a refused command changes something")
    restore(archive, 1, folder / "right.db")
    check((folder / "right.db").stat().st_mode & 0o777 == 0o640, "the restored database has other permissions")

    def ends_with(what, act, *wanted):
        """The archiver must end with an error, and give its locks back."""
        archiver = Archiver(db, archive)
        archiver.wait_for_start()
        act()
        try:
            errors = archiver.process.communicate(timeout=20)[1]
        except subprocess.TimeoutExpired:
            check(False, f"{what}: the archiver goes on")
        check(archiver.process.returncode == 1 and all(text in errors for text in wanted), f"{what}: another error", errors)
        # Nobody stops a checkpoint now.
        with contextlib.closing(sqlite3.connect(db)) as file:
            check(file.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0, f"{what}: a lock is left")

    keeper = programs.sqlite_session(db)
    keeper.run("SELECT * FROM t;")
    ends_with("the folder is gone", lambda: (shutil.move(archive, folder / "moved"), commit()), "Everything up to commit ", " is safe in ")
    shutil.move(folder / "moved", archive)
    ends_with("a file is gone", lambda: (commit(), time.sleep(0.3), sorted(archive.glob("*.log"))[-1].unlink(), commit()), "is not in", "Everything up to commit ")
    shutil.rmtree(archive)
    keeper.leave()

    def another_file():
        shutil.copy(other, folder / "new.db")
        (folder / "new.db").replace(db)

    ends_with("another database", another_file, "somebody replaced or removed", "Everything up to commit 1 is safe in ")


def check_readme(folder):
    """The example of README.md runs as it stands. Only the times are different."""
    folder = folder / "readme"
    folder.mkdir()
    text = (programs.ROOT / "README.md").read_text()
    script, wanted = re.search(r"### Every commit in a folder.*?```sh\n(.*?)```.*?```text\n(.*?)```", text, re.S).groups()
    (folder / "bqlite").symlink_to(programs.bqlite)
    out, errors = programs.start(["/bin/sh", "-c", script], cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).communicate()
    same = lambda text: re.sub(r"UTC[+-]\d\d:\d\d", "UTC", re.sub(TIME, "TIME", text))
    check(errors == "" and same(out) == same(wanted), "README.md shows something else", out, errors)


def check_memory(folder):
    """A database and a log that are much larger need the same memory, for the archiver and for restore."""
    folder = folder / "memory"
    folder.mkdir()
    used = []
    for rows in (1_000, 30_000):
        db, archive = folder / f"{rows}.db", folder / f"archive{rows}"
        with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as file:
            for sql in ("PRAGMA journal_mode = WAL", "PRAGMA wal_autocheckpoint = 0", "CREATE TABLE t(id INTEGER PRIMARY KEY, text)"):
                file.execute(sql).fetchall()
            measured = []
            fill = f"WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < {rows}) INSERT INTO t SELECT NULL, zeroblob(500) FROM n"
            for sql, words in ((fill, ["archive", db, archive, "--once"]), (fill, ["archive", db, archive, "--once"]), (None, ["restore", archive, folder / f"copy{rows}.db"])):
                if sql:
                    file.execute(sql)
                done = subprocess.run(["/usr/bin/time", "-l", programs.bqlite, *map(str, words)], capture_output=True, text=True)
                check(done.returncode == 0, "a large archive fails", done.stderr)
                measured.append(int(re.search(r"(\d+)  maximum resident set size", done.stderr)[1]))
        used.append(measured)
    check(all(large < small + 8_000_000 for small, large in zip(*used)), "a large database needs more memory", *used)
    return "memory for a full copy, for a long log, and for restore: " + ", then ".join(" ".join(f"{memory / 1e6:.0f}" for memory in measured) for measured in used) + " MB with 30 times as much"


def main():
    started = time.monotonic()
    kills = int(sys.argv[1]) if len(sys.argv) > 1 else KILLS
    with tempfile.TemporaryDirectory(prefix="bqlite-archive-") as name:
        folder = pathlib.Path(name).resolve()
        programs.build(folder, syncs=False)
        try:
            jobs = [(check_while_writing, folder, 20, False), (check_while_writing, folder, 10, True), (check_memory, folder), (check_times, folder), (check_refusals, folder), (check_readme, folder), (check_common_start, folder), (check_keep, folder), (check_damaged_source, folder)]
            quiet = [(check_quiet, folder, seed) for seed in range(6)]
            killed = [(check_kills, folder, number, KILLS_OF_ONE_ARCHIVE) for number in range(kills // KILLS_OF_ONE_ARCHIVE)]
            away = [(check_away, folder, what, log) for what in AWAY for log in ("", 1)]
            done = run_together(jobs + killed + quiet + away)
            damage = check_all_damage(folder)
        finally:
            programs.stop_started()
    seen = sum(done[len(jobs) :][: len(killed)], collections.Counter())
    check(kills < KILLS or min(seen["runs"], seen["files that go on"]) > len(killed), "the kills are too much alike", seen)
    check(min(damage.values()) > 200, "the damages are too much alike", damage)
    print(f"archive: {programs.checks} checks passed, {time.monotonic() - started:.0f} seconds. After {kills} kills: {dict(seen)}. Damaged archives: {dict(damage)}")
    for line in done[:3]:
        print(f"  {line}")


if __name__ == "__main__":
    main()
