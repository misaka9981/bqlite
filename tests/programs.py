"""Runs the two programs that the tests compare: bqlite and the real sqlite3."""

import concurrent.futures
import fcntl
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading

ROOT = pathlib.Path(__file__).resolve().parent.parent
PUBLIC = ROOT / ".toolchain" / "slt"
PUBLIC_FILES = 36
SQLITE = ["/usr/bin/sqlite3", "-batch", "-bail", "-init", "/dev/null"]

checks = 0
bqlite = None
empty, creating = None, threading.Lock()


def check(ok, what, *details):
    global checks
    checks += 1
    if not ok:
        print("DIFFERENCE:", what, *details, sep="\n  ")
        sys.exit(1)


def build(folder):
    """Builds bqlite in the folder, or uses the program that tools/test-all built for all scripts."""
    global bqlite
    if "BQLITE" in os.environ:
        bqlite = os.environ["BQLITE"]
        return
    bqlite = str(folder / "bqlite")
    subprocess.run(["tools/blood", "build", "-o", bqlite], cwd=ROOT, check=True, capture_output=True)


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


def run_together(jobs):
    """Runs (function, arguments...) tuples at the same time. The first difference ends the program."""
    with concurrent.futures.ThreadPoolExecutor(12) as pool:
        return [job.result() for job in [pool.submit(*job) for job in jobs]]


def sqlite(db, sql):
    """Runs SQL in the real sqlite3 and returns its output lines."""
    done = subprocess.run([*SQLITE, str(db)], input=sql.encode(), capture_output=True)
    check(done.returncode == 0 and not done.stderr, f"sqlite3 failed on {db}", sql[:300], done.stderr.decode())
    return done.stdout.decode().splitlines()


def shell(db, sql):
    """Runs SQL in one bqlite shell. Returns the bytes that it printed, and its errors."""
    done = subprocess.run([bqlite, "shell", str(db)], input=sql.encode(), capture_output=True)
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


# Both take SQL that changes a file, so one test can let the two programs take turns.
PROGRAMS = {"bqlite": run_bqlite, "sqlite3": sqlite}


def refused(db, sql, reason):
    """Runs a statement that must be refused for `reason`, without changing the file."""
    before = db.read_bytes()
    out, errors = shell(db, sql)
    check(out == b"" and errors.startswith("error near line 1: ") and reason in errors, f"expected a refusal: {sql[:100]}", f"wanted: {reason}", out[:200], errors)
    check(db.read_bytes() == before, f"a refused statement changed the file: {sql[:100]}")
