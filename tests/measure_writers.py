"""Measures how many commits per second several sessions of one program make together, and how many of them share a sync. Then the
same for SQLite, and how fast several sessions read together. This is not a check.

Run from the repository root: python3 -I tests/measure_writers.py

Both programs sync with F_FULLFSYNC, which waits until the disk has written everything: see measure_wal.py. Each writer adds
rows to one table, with one row in each commit.
"""

import fcntl
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import measure_wal
import programs
from programs import check

COMMITS = 600  # Of each session of bqlite.
SQLITE_COMMITS = 800  # Of all connections together, because they do not get faster.
ROWS = 300000
SCANS = 4

# Each writer has its own connection and thread, as in bqlite.
SQLITE = """
import sqlite3, sys, threading
def write(number, commits):
    db = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=300)
    db.execute("PRAGMA synchronous = FULL")
    db.execute("PRAGMA fullfsync = ON")
    for i in range(commits):
        db.execute(f"INSERT INTO t(writer, n) VALUES ({number}, {i})")
writers, commits = int(sys.argv[2]), int(sys.argv[3])
threads = [threading.Thread(target=write, args=(number, commits // writers)) for number in range(writers)]
for thread in threads: thread.start()
for thread in threads: thread.join()
"""


def timed(command, folder):
    """Runs the command. Returns the seconds, how often it called F_FULLFSYNC, and what it printed."""
    counts = folder / "counts"
    environment = {**os.environ, "DYLD_INSERT_LIBRARIES": str(folder / "counter.dylib"), "SYNC_COUNT": str(counts)}
    began = time.perf_counter()
    out = subprocess.run(list(map(str, command)), capture_output=True, text=True, check=True, env=environment).stdout
    return time.perf_counter() - began, int(counts.read_text().split()[0]), out


def write(folder, name, writers):
    db = folder / f"{name}-{writers}.db"
    programs.create(db)
    programs.run_bqlite(db, "PRAGMA journal_mode = WAL; CREATE TABLE t(id INTEGER PRIMARY KEY, writer, n);")
    if name == "bqlite":
        commits = writers * COMMITS
        files = [folder / f"{number}.sql" for number in range(writers)]
        for number, file in enumerate(files):
            file.write_text("".join(f"BEGIN CONCURRENT; INSERT INTO t(writer, n) VALUES ({number}, {i}); COMMIT;\n" for i in range(COMMITS)))
        seconds, syncs, out = timed([programs.bqlite, "parallel", db, *files], folder)
        check(out.count("\n") == writers, "a commit failed", out[:500])
    else:
        commits = SQLITE_COMMITS
        seconds, syncs, _ = timed([sys.executable, "-I", "-c", SQLITE, db, writers, commits], folder)
    with sqlite3.connect(db) as file:
        check(file.execute("SELECT count(*) FROM t").fetchone() == (commits,), "rows are missing")
    print(f"{name:9} {writers:7} {commits / seconds:10,.0f} {syncs / seconds:9,.0f} {commits / syncs:17.2f}")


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
        print(f"{'program':9} {'writers':>7} {'commits/s':>10} {'syncs/s':>9} {'commits per sync':>17}")
        for program in ("bqlite", "SQLite"):
            for writers in (1, 2, 4, 8, 16):
                write(folder, program, writers)
        print("  While a sync saves one half of the writers, the other half appends. So N writers get about N / 2 commits per sync.")
        print("  After each 2 seconds of commits, bqlite makes a break of 0.2 seconds, so that other programs get their turn.\n")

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
