"""Runs the two programs that the tests compare: bqlite and the real sqlite3."""

import concurrent.futures
import fcntl
import os
import pathlib
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import zlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
PUBLIC = ROOT / ".toolchain" / "slt"
PUBLIC_FILES = 36
SQLITE = ["/usr/bin/sqlite3", "-batch", "-bail", "-init", "/dev/null"]

# What bqlite says if it cannot get a lock.
BUSY = "another program is using the file"
# With the first variable, bqlite gets BEGIN CONCURRENT for each BEGIN. That needs a write-ahead log, and with either
# variable every database of these scripts has one.
CONCURRENT = "BQLITE_TEST_CONCURRENT" in os.environ
IN_WAL_MODE = "BQLITE_TEST_WAL" in os.environ or CONCURRENT

checks = 0
bqlite = None
empty, guard, creating = None, None, threading.Lock()


def check(ok, what, *details):
    global checks
    checks += 1
    if not ok:
        print("DIFFERENCE:", what, *details, sep="\n  ")
        sys.exit(1)


# A library between bqlite and macOS that answers each sync at once. See also tests/measure_wal.py.
NO_SYNC = """
#include <fcntl.h>
#include <stdarg.h>
#include <unistd.h>
static int no_fsync(int fd) { return 0; }
static int no_full_sync(int fd, int command, ...) {
    va_list rest; va_start(rest, command); void *argument = va_arg(rest, void *); va_end(rest);
    return command == F_FULLFSYNC ? 0 : fcntl(fd, command, argument);
}
__attribute__((used, section("__DATA,__interpose"))) static struct { void *ours, *theirs; } pairs[] =
    {{(void *)no_fsync, (void *)fsync}, {(void *)no_full_sync, (void *)fcntl}};
"""


def build(folder, syncs=True):
    """Builds bqlite in the folder, or uses the program that tools/test-all built for all scripts.

    A sync matters only if the power fails, and only the unit tests can try that. But the disk does one sync after another, so
    with them the scripts mostly wait for each other. The two scripts with threads keep them, because the commits meet there.
    Without a C compiler, all scripts do."""
    global bqlite
    if "BQLITE" in os.environ:
        bqlite = os.environ["BQLITE"]
    else:
        bqlite = str(folder / "bqlite")
        subprocess.run(["tools/blood", "build", "-o", bqlite], cwd=ROOT, check=True, capture_output=True)
    if not syncs and shutil.which("cc"):
        (folder / "no_sync.c").write_text(NO_SYNC)
        subprocess.run(["cc", "-dynamiclib", "-o", str(folder / "no_sync.dylib"), str(folder / "no_sync.c")], check=True)
        os.environ["DYLD_INSERT_LIBRARIES"] = str(folder / "no_sync.dylib")


def start(command, **options):
    """Starts a program that would run for ever, such as an archiver. It is killed when this script ends, however that happens: the guard
    waits until its input closes, and then it kills its process group, which has all these programs."""
    global guard
    with creating:
        if guard is None:
            guard = subprocess.Popen(["/bin/sh", "-c", "read line; kill -KILL 0"], stdin=subprocess.PIPE, process_group=0)
    return subprocess.Popen(command, process_group=guard.pid, **options)


def stop_started():
    """Kills what still runs, so that nobody writes into a folder while it is removed."""
    global guard
    if guard is not None:
        guard.communicate()
        guard = None


def create(db):
    """An empty database of bqlite. It is made only once, because each commit waits for the disk, and all scripts share it."""
    global empty
    with creating:
        if empty is None:
            with tempfile.TemporaryDirectory() as folder:
                subprocess.run([bqlite, "create", folder, "empty.db"], check=True, capture_output=True)
                empty = (pathlib.Path(folder) / "empty.db").read_bytes()
    check(not db.exists(), f"{db} exists already")
    db.write_bytes(empty)
    use_wal(db)


def use_wal(db, always=False):
    """Turns the log on if all files must have one: the two version numbers in the header become 2."""
    if (always or IN_WAL_MODE) and db.exists() and db.stat().st_size and not db.with_name(db.name + "-journal").exists():
        with db.open("r+b") as file:
            file.seek(18)
            if file.read(2) == b"\1\1":
                file.seek(18)
                file.write(b"\2\2")


def for_bqlite(sql, always=False):
    """The same SQL, but if all transactions must be concurrent, with BEGIN CONCURRENT. In one session, nobody may notice that."""
    return re.sub(r"\bBEGIN;", "BEGIN CONCURRENT;", sql) if always or CONCURRENT else sql


def settings(name, joins="", log=""):
    """The environment for bqlite, with the settings that may change no answer. `joins` says how to join: see TestJoins in
    src/exec/order.blood. In half of the runs, only so few new entries of indexes may wait that they go into their pages in the
    middle of a statement: see src/storage/waiting.blood. With `log`, the log starts again after so many frames instead of 1,000: see
    `Pager.shorten_log`. The same name always gives the same settings."""
    few = ["", "", "", "1", "2", "7"][zlib.crc32(name.encode()) % 6]
    return {"BQLITE_TEST_WAITING": few, "BQLITE_TEST_LOG": log, **os.environ, "BQLITE_TEST_JOINS": joins}


def unit_test_files(folder, variable, test):
    """Runs one unit test that writes files into the folder which the environment variable names."""
    folder.mkdir()
    environment = {**os.environ, variable: str(folder), "BLOOD_NO_VERDICT_CACHE": "1", "BLOOD_TEST_TIMEOUT_MS": "120000"}
    # Blood cannot build one checkout twice at the same time, so the scripts wait for each other.
    with open(pathlib.Path(tempfile.gettempdir()) / "bqlite-unit-tests.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        done = subprocess.run(["tools/blood", "test", "-k", test], cwd=ROOT, env=environment, capture_output=True, text=True)
    check(done.returncode == 0, f"the unit test {test} failed", done.stdout, done.stderr)
    files = sorted(folder.iterdir())
    check(len(files) > 50, f"the unit test {test} wrote only {len(files)} files")
    return files


def old_and_new(folder, tag, test):
    """Two copies of this repository, one as it was at the tag and one as it is now. Both get the file `test` of today."""
    old, new = folder / "old", folder / "new"
    for copy in (old, new):
        copy.mkdir()
        (copy / ".toolchain").symlink_to((ROOT / ".toolchain").resolve())
    archive = subprocess.run(["git", "archive", tag], cwd=ROOT, check=True, capture_output=True).stdout
    subprocess.run(["tar", "-x", "-C", old], input=archive, check=True)
    for part in ("src", "tools"):
        shutil.copytree(ROOT / part, new / part)
    shutil.copy(ROOT / "package.blood", new)
    shutil.copy(ROOT / test, old / test)
    return old, new


def public_files():
    """The files of sqllogictest, the largest first."""
    files = sorted((path for path in PUBLIC.rglob("*.test") if path.stat().st_size), key=lambda path: -path.stat().st_size)
    if len(files) != PUBLIC_FILES:
        sys.exit(
            f"This check needs {PUBLIC_FILES} public test files of sqllogictest in .toolchain/slt, but it found {len(files)}.\n"
            "They are not a part of this repository. Copy them from the folder test/ of https://www.sqlite.org/sqllogictest/ with the same folders:\n"
            "select1.test to select5.test; from evidence/, the files in*.test and slt_lang_*.test; from random/*/ and index/*/10 and index/*/1000,\n"
            "each time only slt_good_0.test, without index/view/10."
        )
    return files


def public_records(path):
    """The records of such a file that are meant for SQLite, as lists of lines."""
    for record in re.split(r"\n\s*\n", path.read_text()):
        lines = [line for line in record.split("\n") if line and not line.startswith("#")]
        wanted = True
        while lines and lines[0].startswith(("skipif ", "onlyif ")):
            condition, program = lines.pop(0).split()[:2]
            wanted = wanted and (condition == "onlyif") == (program == "sqlite")
        if wanted and lines:
            yield lines


# How many jobs of one script run at the same time. The computer should stay usable for other work.
JOBS = int(os.environ.get("BQLITE_TEST_JOBS", "3"))


def run_together(jobs, at_once=JOBS):
    """Runs (function, arguments...) tuples, a few at the same time. The first difference ends the program."""
    with concurrent.futures.ThreadPoolExecutor(at_once) as pool:
        return [job.result() for job in [pool.submit(*job) for job in jobs]]


def sqlite(db, sql):
    """Runs SQL in the real sqlite3 and returns its output lines."""
    done = subprocess.run([*SQLITE, str(db)], input=sql.encode(), capture_output=True)
    check(done.returncode == 0 and not done.stderr, f"sqlite3 failed on {db}", sql[:300], done.stderr.decode())
    lines = done.stdout.decode().splitlines()
    if sql.lower().startswith("pragma integrity_check") and lines[0] == "ok":
        # So the check of bqlite meets the files of all scripts. Some of them have things that only sqlite3 understands.
        ours = subprocess.run([bqlite, str(db), "PRAGMA integrity_check"], capture_output=True, text=True)
        check(ours.stdout == "ok\n" or not ours.stdout and ours.stderr.startswith("error: bqlite cannot check "), f"bqlite finds a problem in {db}, and sqlite3 does not", ours.stdout[:1000], ours.stderr[:500])
    use_wal(db)
    return lines


def shell(db, sql):
    """Runs SQL in one bqlite shell. Returns the bytes that it printed, and its errors."""
    done = subprocess.run([bqlite, "shell", str(db)], input=for_bqlite(sql).encode(), capture_output=True, env=settings(sql))
    check(done.returncode == (1 if "error" in done.stderr.decode() else 0), f"the bqlite shell stopped on {db}", sql[-300:], done.stderr.decode()[:500])
    return done.stdout, done.stderr.decode()


def run_bqlite(db, sql):
    """Runs SQL that must work in bqlite, and returns its output lines."""
    out, errors = shell(db, sql)
    check(errors == "", f"bqlite refused good SQL on {db}", sql[:300], errors[:500])
    return out.decode().splitlines()


def both(db, sql):
    """Runs queries that must print the same in both programs, and returns the lines."""
    lines, wanted = run_bqlite(db, sql), sqlite(db, sql)
    different = next((pair for pair in zip(lines, wanted) if pair[0] != pair[1]), (len(lines), len(wanted)))
    check(lines == wanted, f"bqlite and sqlite3 print other rows on {db}", sql[:300], f"bqlite:  {different[0]}", f"sqlite3: {different[1]}")
    return lines


class Session:
    """A program that stays open, so that its transaction does too."""

    def __init__(self, db, command, ask, end, translate=str, joins="", log=""):
        """After each answer, the line `ask` makes the program print something that matches `end`. It must not read the file,
        because that would start a transaction after BEGIN."""
        self.ask, self.end, self.translate = ask, re.compile(end), translate
        self.process = subprocess.Popen([*command, str(db)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=settings(db.name, joins, log))

    def run(self, sql):
        """Runs SQL and returns what the program printed for it, errors too."""
        answer = self.run_if_alive(sql)
        check(answer is not None, "a program stopped too early, or did not answer in a minute", sql[-300:])
        return answer

    def run_if_alive(self, sql):
        """The same, but returns None if the program ends before its answer does."""
        # A program that cannot answer must end this test, and not hold it forever.
        limit = threading.Timer(60, self.process.kill)
        limit.start()
        out = b""
        try:
            self.process.stdin.write(f"{self.translate(sql)}\n{self.ask}\n".encode())
            self.process.stdin.flush()
            while not (out.endswith(b"\n") and (end := self.end.search(out))):
                byte = self.process.stdout.read(1)
                if not byte:
                    return None
                out += byte
        except BrokenPipeError:
            return None
        finally:
            limit.cancel()
        return out[: end.start()].decode()

    def leave(self):
        try:
            self.process.stdin.close()
        except BrokenPipeError:
            pass  # It was killed before it read everything.
        return self.process.stdout.read().decode(), self.process.wait()

    def kill(self):
        """Ends the program without a chance to clean up."""
        self.process.kill()
        self.leave()


def sqlite_session(db):
    return Session(db, [arg for arg in SQLITE if arg != "-bail"], ".print end of answer", rb"end of answer\n$")


def bqlite_session(db, joins="", log=""):
    return Session(db, [bqlite, "shell"], ".stats", rb"pages used: \d+, read from the file: \d+\n$", for_bqlite, joins, log)


def with_statistics(seed, statements):
    """Puts statistics before two of the queries: none, right ones, or random wrong ones. They must not change any answer."""
    rng = random.Random(f"numbers {seed}")
    names = [(table, index) for _, index, table in re.findall(r"CREATE (UNIQUE )?INDEX (\w+) ON (\w+)", "\n".join(statements))]
    names += [(table, None) for table, _ in names] + [("t", "gone"), ("gone", None), (None, None)]
    number = lambda: rng.choice(["0", "1", "2", "7", "1000", "1000000", str(10 ** rng.randint(7, 40)), "9" * 400, "-5", "1.5", "x", ""])
    stat = lambda: rng.choice([None, 12, 1.5, b"3 1", *[" ".join(number() for _ in range(rng.randint(0, 5))) + rng.choice(["", " unordered", " sz=0", " noskipscan"])] * 12])
    quoted = lambda value: "NULL" if value is None else f"X'{value.hex()}'" if isinstance(value, bytes) else f"'{value}'" if isinstance(value, str) else str(value)

    def numbers():
        rows = [(table, index, stat()) for table, index in names for _ in range(rng.choice([0, 1, 1, 2]))] or [("t", None, "5")]
        return f"ANALYZE; DELETE FROM sqlite_stat1; INSERT INTO sqlite_stat1 VALUES {', '.join(f'({', '.join(map(quoted, row))})' for row in rows)}; "

    kind = rng.choice(["none", "right", "wrong", "wrong"])
    queries = [i for i, sql in enumerate(statements) if sql.startswith("SELECT")]
    changed = [*statements]
    for i in {queries[0], queries[len(queries) // 2]} if kind != "none" else ():
        changed[i] = ("ANALYZE; " if kind == "right" else numbers()) + changed[i]
    return changed


# Both take SQL that changes a file, so one test can let the two programs take turns.
PROGRAMS = {"bqlite": run_bqlite, "sqlite3": sqlite}


def refused(db, sql, reason):
    """Runs a statement that must be refused for `reason`, without changing the file."""
    before = db.read_bytes()
    out, errors = shell(db, sql)
    check(out == b"" and errors.startswith("error near line 1: ") and reason in errors, f"expected a refusal: {sql[:100]}", f"wanted: {reason}", out[:200], errors)
    check(db.read_bytes() == before, f"a refused statement changed the file: {sql[:100]}")
