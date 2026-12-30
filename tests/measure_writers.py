"""Measures how many commits per second several sessions of one program make together, how many of them share a sync, and how long
one commit takes with its wait for the others. Then the same for SQLite, and how fast several sessions read together. This is not a
check.

Run from the repository root: python3 -I tests/measure_writers.py [--archive]

With --archive, it only compares bqlite without and with `bqlite archive`, which follows the database meanwhile.

Both programs sync with F_FULLFSYNC, which waits until the disk has written everything: see measure_wal.py. Each writer adds
rows to one table, with one row in each commit. It starts the next commit at once, so the lock is never free.
"""

import contextlib
import fcntl
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import measure_wal
import programs
from programs import check

COMMITS = 600  # Of each session whose commits can share a sync.
ONE_BY_ONE = 800  # Of all sessions together, for commits that cannot share a sync, because more sessions do not make them faster.
KINDS = {
    "BEGIN CONCURRENT": "BEGIN CONCURRENT; {insert} COMMIT;",
    "INSERT": "{insert}",
    "BEGIN IMMEDIATE": "BEGIN IMMEDIATE; {insert} COMMIT;",
}
ROWS = 300000
SCANS = 4

# Each writer has its own connection and thread, as in bqlite. Prints how many seconds each commit took.
SQLITE = """
import sqlite3, sys, threading, time
def write(file):
    db = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=300)
    db.execute("PRAGMA synchronous = FULL")
    db.execute("PRAGMA fullfsync = ON")
    for line in open(file):
        began = time.perf_counter()
        for statement in line.split(";")[:-1]: db.execute(statement)
        times.append(time.perf_counter() - began)
times = []
threads = [threading.Thread(target=write, args=(file,)) for file in sys.argv[2:]]
for thread in threads: thread.start()
for thread in threads: thread.join()
print(*times)
"""


def timed(command, folder):
    """Runs the command. Returns the seconds, how often it called F_FULLFSYNC, and what it printed."""
    counts = folder / "counts"
    environment = {**os.environ, "DYLD_INSERT_LIBRARIES": str(folder / "counter.dylib"), "SYNC_COUNT": str(counts)}
    began = time.perf_counter()
    out = subprocess.run(list(map(str, command)), capture_output=True, text=True, check=True, env=environment).stdout
    return time.perf_counter() - began, int(counts.read_text().split()[0]), out


def note_times(pipe, times):
    """Reads the answers of one session of bqlite while it runs. After each commit it prints one line, so the time between two lines
    is that of one commit."""
    with open(pipe) as answers:
        before = None
        for line in answers:
            check(line == "5000\n", "a commit failed", line)
            now = time.perf_counter()
            if before: times.append(now - before)
            before = now


@contextlib.contextmanager
def archived(db):
    """An archiver follows the database. In the end, the archive must have all commits."""
    archive = db.with_name(f"{db.name}-archive")
    process = programs.start([programs.bqlite, "archive", db, archive], stdout=subprocess.PIPE, text=True)
    process.stdout.readline(), process.stdout.readline()
    yield
    time.sleep(0.5)
    process.kill()
    process.communicate()
    commits = len(subprocess.run([programs.bqlite, "history", archive, "--from", "2000-01-01"], capture_output=True, text=True, check=True).stdout.splitlines())
    with sqlite3.connect(db) as file:
        # The first one is the complete copy.
        check(file.execute("SELECT count(*) FROM t").fetchone() == (commits - 1,), "the archive misses a commit", commits)


@contextlib.contextmanager
def watched(db, sizes):
    """Looks again and again how long the log is."""
    log, done = db.with_name(f"{db.name}-wal"), threading.Event()

    def watch():
        while not done.wait(0.005):
            with contextlib.suppress(FileNotFoundError): sizes.append(log.stat().st_size)

    thread = threading.Thread(target=watch)
    thread.start()
    yield
    done.set()
    thread.join()


def write(folder, name, kind, writers, archive=False):
    with contextlib.ExitStack() as stack:
        write_with(stack, folder, name, kind, writers, archive)


def write_with(stack, folder, name, kind, writers, archive):
    db = folder / f"{name}-{kind}-{writers}{'-archived' * archive}.db".replace(" ", "-")
    programs.create(db)
    programs.run_bqlite(db, "PRAGMA journal_mode = WAL; CREATE TABLE t(id INTEGER PRIMARY KEY, writer, n);")
    each = COMMITS if name == "bqlite" and kind != "BEGIN IMMEDIATE" else ONE_BY_ONE // writers
    files = [folder / f"{number}.sql" for number in range(writers)]
    lines = [[KINDS[kind].format(insert=f"INSERT INTO t(writer, n) VALUES ({number}, {i});") + "\n" for i in range(each)] for number in range(writers)]
    times, sizes = [], [0]
    if archive: stack.enter_context(archived(db))
    stack.enter_context(watched(db, sizes))
    if name == "bqlite":
        # This statement prints a line without a transaction, so it waits for nobody.
        pipes = [folder / f"{number}.pipe" for number in range(writers)]
        for pipe, file, commits in zip(pipes, files, lines):
            os.mkfifo(pipe)
            answer = "PRAGMA busy_timeout;\n"
            file.write_text(f".output {pipe}\n{answer}" + "".join(commit + answer for commit in commits))
        threads = [threading.Thread(target=note_times, args=(pipe, times)) for pipe in pipes]
        for thread in threads: thread.start()
        seconds, syncs, _ = timed([programs.bqlite, "parallel", db, *files], folder)
        for thread in threads: thread.join()
        for pipe in pipes: pipe.unlink()
    else:
        for file, commits in zip(files, lines): file.write_text("".join(commits))
        seconds, syncs, out = timed([sys.executable, "-I", "-c", SQLITE, db, *files], folder)
        times = list(map(float, out.split()))
    commits = writers * each
    check(len(times) == commits, "a session did not make all commits", len(times))
    with sqlite3.connect(db) as file:
        check(file.execute("SELECT count(*) FROM t").fetchone() == (commits,), "rows are missing")
    times.sort()
    print(f"{'archive' if archive else name:7} {kind:16} {writers:7} {commits / seconds:9,.0f} {syncs / seconds:8,.0f} {commits / syncs:16.2f} "
          f"{times[len(times) // 2] * 1000:7.1f} {times[len(times) * 99 // 100] * 1000:7.1f} {times[-1] * 1000:8.1f} {max(sizes) / 1e6:7.1f}", flush=True)


def read(folder, db, sessions, alone):
    """Each session scans the whole table a few times. Returns the scans per second."""
    files = [folder / f"{number}.sql" for number in range(sessions)]
    for file in files:
        file.write_text(f"SELECT count(*), sum(n) FROM t WHERE n % 7 = 3;\n" * SCANS)
    seconds = min(timed([programs.bqlite, "parallel", db, *files], folder)[0] for _ in range(3))
    scans = sessions * SCANS / seconds
    print(f"{sessions:8} {scans:9.1f} {scans * ROWS / 1e6:15.1f} {scans / (alone or scans):13.1f}")
    return scans


def main():
    with tempfile.TemporaryDirectory(prefix="bqlite-writers-") as name:
        folder = pathlib.Path(name)
        programs.build(folder)
        (folder / "counter.c").write_text(measure_wal.COUNTER)
        subprocess.run(["cc", "-dynamiclib", "-o", str(folder / "counter.dylib"), str(folder / "counter.c")], check=True)
        sync = measure_wal.one_sync(folder, lambda fd: fcntl.fcntl(fd, fcntl.F_FULLFSYNC))
        print(f"One sync takes {sync:.2f} ms, so there can be at most {1000 / sync:.0f} per second, one after another.\n")
        print(f"{'':42} {'commits':>17}  ms for one commit, with its wait")
        print(f"{'program':7} {'each commit':16} {'writers':>7} {'commits/s':>9} {'syncs/s':>8} {'per sync':>16} {'median':>7} {'99 %':>7} {'longest':>8} {'log MB':>7}")
        if "--archive" in sys.argv:
            for kind in KINDS:
                for writers in (1, 4, 16):
                    for archive in (False, True):
                        write(folder, "bqlite", kind, writers, archive)
            return
        for writers in (1, 2, 4, 8, 16):
            write(folder, "bqlite", "BEGIN CONCURRENT", writers)
        for kind in ("INSERT", "BEGIN IMMEDIATE"):
            for program in ("bqlite", "SQLite"):
                for writers in (1, 4, 8, 16):
                    write(folder, program, kind, writers)
        print("  While a sync saves one half of the writers, the other half appends. So N writers get about N / 2 commits per sync.")
        print("  If sessions wait for each other, or use BEGIN CONCURRENT, bqlite makes a break of 0.2 seconds after each 2 seconds, for other programs.\n")

        db = folder / "read.db"
        programs.create(db)
        programs.run_bqlite(db, "PRAGMA journal_mode = WAL; CREATE TABLE t(id INTEGER PRIMARY KEY, n, text);")
        rows = "".join(f"INSERT INTO t VALUES ({i}, {i * 7919 % 1000}, 'some text of row {i}');\n" for i in range(ROWS))
        programs.run_bqlite(db, f"BEGIN;\n{rows}COMMIT;")
        print(f"Sessions that read a table of {ROWS:,} rows, {db.stat().st_size / 1e6:.0f} MB. This computer has {os.cpu_count()} cores.")
        print(f"{'sessions':>8} {'scans/s':>9} {'million rows/s':>15} {'times as fast':>13}")
        alone = None
        for sessions in (1, 2, 4, 8):
            scans = read(folder, db, sessions, alone)
            alone = alone or scans


if __name__ == "__main__":
    main()
