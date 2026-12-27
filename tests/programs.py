"""Runs the two programs that the tests compare: bqlite and the real sqlite3."""

import concurrent.futures
import fcntl
import os
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
SQLITE = ["/usr/bin/sqlite3", "-batch", "-bail", "-init", "/dev/null"]

checks = 0
bqlite = None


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


def unit_test_files(folder, variable, test):
    """Runs one unit test that writes files into the folder which the environment variable names."""
    folder.mkdir()
    environment = {**os.environ, variable: str(folder), "BLOOD_NO_VERDICT_CACHE": "1"}
    # Blood cannot build one checkout twice at the same time, so the scripts wait for each other.
    with open(pathlib.Path(tempfile.gettempdir()) / "bqlite-unit-tests.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        subprocess.run(["tools/blood", "test", "-k", test], cwd=ROOT, env=environment, check=True, capture_output=True)
    files = sorted(folder.iterdir())
    check(len(files) > 100, f"the unit test {test} wrote only {len(files)} files")
    return files


def run_together(jobs):
    """Runs (function, arguments...) tuples at the same time. The first difference ends the program."""
    with concurrent.futures.ThreadPoolExecutor(12) as pool:
        for job in [pool.submit(*job) for job in jobs]:
            job.result()


def sqlite(db, sql):
    """Runs SQL in the real sqlite3 and returns its output lines."""
    done = subprocess.run([*SQLITE, str(db)], input=sql.encode(), capture_output=True)
    check(done.returncode == 0 and not done.stderr, f"sqlite3 failed on {db}", sql[:300], done.stderr.decode())
    return done.stdout.decode().splitlines()


def shell(db, commands):
    """Runs commands in one bqlite shell and returns what it printed, without the greeting."""
    done = subprocess.run([bqlite, "shell", str(db)], input="\n".join(commands).encode(), capture_output=True)
    check(done.returncode == 0, f"the bqlite shell stopped on {db}", commands[-1][:300], done.stderr.decode()[:500])
    return done.stdout.split(b"\n", 1)[1], done.stderr.decode()


def change(db, commands):
    """Runs commands that must all work."""
    out, errors = shell(db, commands)
    check(errors == "", f"bqlite refused a good command on {db}", errors)
    return out.decode().splitlines()


def refused(db, command, reason):
    """Runs a command that must be refused for `reason`, without changing the file."""
    before = db.read_bytes()
    out, errors = shell(db, [command])
    check(out == b"" and errors.startswith("error: ") and reason in errors, f"expected a refusal: {command[:100]}", f"wanted: {reason}", out[:200], errors)
    check(db.read_bytes() == before, f"a refused command changed the file: {command[:100]}")
