"""Measures what a commit costs with a journal and with a write-ahead log, in bqlite and in SQLite. This is not a check.

Run from the repository root: python3 -I tests/measure_wal.py

macOS has two kinds of sync. fsync() gives the data to the disk, but the disk may keep it in its own memory, so a power loss
can still lose it. F_FULLFSYNC also waits until the disk has written it. bqlite always uses F_FULLFSYNC. SQLite uses fsync(),
unless PRAGMA fullfsync = ON. A small library between the program and the system counts both.
"""

import fcntl
import os
import pathlib
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs

COMMITS = 500
ROUNDS = 5
INSERT = "INSERT INTO t VALUES (1, 'one short row');"

COUNTER = """
#include <fcntl.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
static _Atomic int full, plain;
static int count_fsync(int fd) { plain++; return fsync(fd); }
static int count_fcntl(int fd, int command, ...) {
    va_list rest; va_start(rest, command); void *argument = va_arg(rest, void *); va_end(rest);
    if (command == F_FULLFSYNC) full++;
    return fcntl(fd, command, argument);
}
__attribute__((used, section("__DATA,__interpose"))) static struct { void *ours, *theirs; } pairs[] =
    {{(void *)count_fsync, (void *)fsync}, {(void *)count_fcntl, (void *)fcntl}};
__attribute__((destructor)) static void report(void) {
    FILE *file = fopen(getenv("SYNC_COUNT"), "w");
    if (file) { fprintf(file, "%d %d", full, plain); fclose(file); }
}
"""

# The part of SQLite runs in a program of its own, so that both are counted in the same way.
SQLITE = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute("PRAGMA synchronous = FULL")
db.execute("PRAGMA fullfsync = " + sys.argv[2])
for line in sys.stdin:
    db.execute(line)
"""


def run(command, commits, folder):
    """Runs the commits. Returns the seconds, and how often the program called F_FULLFSYNC and fsync()."""
    counts = folder / "counts"
    environment = {**os.environ, "DYLD_INSERT_LIBRARIES": str(folder / "counter.dylib"), "SYNC_COUNT": str(counts)}
    began = time.perf_counter()
    subprocess.run(command, input=f"{INSERT}\n" * commits, text=True, check=True, env=environment)
    seconds = time.perf_counter() - began
    full, plain = map(int, counts.read_text().split())
    counts.unlink()
    return seconds, full, plain


def measure(folder, name, mode, command):
    """The time of one commit is the difference between many commits and none, so that starting and closing do not count."""
    times, counted = [], set()
    for number in range(ROUNDS):
        db = folder / f"{name}-{mode}-{number}.db".replace(" ", "-")
        subprocess.run([programs.bqlite, "create", str(folder), db.name], check=True, capture_output=True)
        programs.run_bqlite(db, f"PRAGMA journal_mode = {mode}; CREATE TABLE t(a, b);")
        ends = [run(command(db), commits, folder) for commits in (10, COMMITS + 10)]
        programs.check(programs.sqlite(db, "PRAGMA integrity_check; SELECT count(*) FROM t;") == ["ok", str(COMMITS + 20)], "rows are missing")
        times.append((ends[1][0] - ends[0][0]) / COMMITS)
        counted.add(tuple(round((many - few) / COMMITS, 2) for few, many in zip(ends[0][1:], ends[1][1:])))
    middle = statistics.median(times)
    full, plain = max(counted)
    print(f"{name:30} {mode:8} {1 / middle:9,.0f} {middle * 1000:9.2f} {min(times) * 1000:7.2f} to {max(times) * 1000:.2f} {full:14} {plain:8}")


def one_sync(folder, sync):
    """Milliseconds for writing 4 KiB behind the end of a file and one sync. No commit can be faster."""
    times = []
    with open(folder / "raw", "wb", buffering=0) as file:
        for _ in range(200):
            began = time.perf_counter()
            file.write(bytes(4096))
            sync(file.fileno())
            times.append(time.perf_counter() - began)
    return statistics.median(times) * 1000


def main():
    with tempfile.TemporaryDirectory(prefix="bqlite-measure-") as name:
        folder = pathlib.Path(name)
        programs.build(folder)
        (folder / "counter.c").write_text(COUNTER)
        subprocess.run(["cc", "-dynamiclib", "-o", str(folder / "counter.dylib"), str(folder / "counter.c")], check=True)
        full, plain = one_sync(folder, lambda fd: fcntl.fcntl(fd, fcntl.F_FULLFSYNC)), one_sync(folder, os.fsync)
        print(f"4 KiB and one sync, without a database: {full:.2f} ms with F_FULLFSYNC, {plain:.3f} ms with fsync()")
        print(f"{COMMITS} commits with one row each, {ROUNDS} times. SQLite is version {sqlite3.sqlite_version}, with synchronous = FULL.\n")
        print(f"{'program':30} {'mode':8} {'commits/s':>9} {'ms each':>9} {'least to most':>15} {'F_FULLFSYNC':>13} {'fsync()':>8}   per commit")
        for mode in ("DELETE", "WAL"):
            measure(folder, "bqlite", mode, lambda db: [programs.bqlite, "shell", str(db)])
            for fullfsync, label in (("ON", "SQLite, fullfsync = ON"), ("OFF", "SQLite, as it is by default")):
                measure(folder, label, mode, lambda db: [sys.executable, "-I", "-c", SQLITE, str(db), fullfsync])


if __name__ == "__main__":
    main()
