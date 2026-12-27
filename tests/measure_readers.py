"""Measures how often bqlite refuses a reader or a writer while another program works on the same file, with a journal and
with a write-ahead log. Then how long the log gets while one reader stays open. This is not a check.

Run from the repository root: python3 -I tests/measure_readers.py
"""

import pathlib
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from programs import bqlite_session, check, run_bqlite

SECONDS = 10
COMMITS = 10000
ROWS = 2000
READ = "SELECT sum(n) FROM t;"
WRITE = "UPDATE t SET n = n + 1 WHERE id = 7;"


def start_file(db, mode):
    programs.create(db)
    run_bqlite(db, f"PRAGMA journal_mode = {mode}; CREATE TABLE t(id INTEGER PRIMARY KEY, n, filler);")
    run_bqlite(db, "BEGIN;" + "".join(f"INSERT INTO t VALUES({i}, 0, zeroblob(100));" for i in range(ROWS)) + "COMMIT;")


def together(db):
    """One program reads and one writes, both as fast as they can. Returns for each how often it was refused, and how often it tried."""
    counts = {}
    ends = time.monotonic() + SECONDS

    def work(name, sql):
        session = bqlite_session(db)
        refused = tries = 0
        while time.monotonic() < ends:
            answer = session.run(sql)
            check("rror" not in answer or "another program" in answer, "a statement failed", answer)
            refused += "rror" in answer
            tries += 1
        session.leave()
        counts[name] = refused, tries

    threads = [threading.Thread(target=work, args=each) for each in (("reads", READ), ("commits", WRITE))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return counts


def long_reader(db):
    """Prints the size of the log while a transaction stays open."""
    log = db.with_name(db.name + "-wal")
    reader, writer = bqlite_session(db), bqlite_session(db)
    before = reader.run("BEGIN; " + READ)
    print(f"One reader stays open for {COMMITS} commits:")
    for done in range(COMMITS // 5, COMMITS + 1, COMMITS // 5):
        began = time.monotonic()
        check(writer.run(WRITE * (COMMITS // 5)) == "", "a commit failed")
        print(f"  after {done:6} commits, the log has {log.stat().st_size / 1e6:6.1f} MB. The last {COMMITS // 5} took {time.monotonic() - began:.1f} seconds")
    check(reader.run(READ) == before, "the reader sees a later commit")
    reader.run("COMMIT;")
    copied = writer.run("PRAGMA wal_checkpoint;").strip()
    writer.run(WRITE * 2000)
    print(f"  the reader ended. The next checkpoint prints {copied}. After 2000 more commits, the log still has {log.stat().st_size / 1e6:.1f} MB")
    check(writer.run("PRAGMA wal_checkpoint(TRUNCATE);") == "0|0|0\n" and log.stat().st_size == 0, "TRUNCATE left a log")
    print("  PRAGMA wal_checkpoint(TRUNCATE) makes it empty again")
    reader.leave()
    writer.leave()


def main():
    with tempfile.TemporaryDirectory(prefix="bqlite-readers-") as name:
        folder = pathlib.Path(name)
        programs.build(folder)
        print(f"One program reads {ROWS} rows and one changes a row, both as often as they can, for {SECONDS} seconds:")
        for mode in ("DELETE", "WAL"):
            db = folder / f"{mode}.db"
            start_file(db, mode)
            for what, (refused, tries) in sorted(together(db).items()):
                print(f"  journal_mode = {mode:6} {what:7} {refused:6} of {tries:6} refused ({100 * refused / tries:.1f} %), {tries - refused} done")
        print("  A refusal takes much less time than a commit, so a refused program tries very often. Compare the numbers of done ones too.")
        long_reader(folder / "WAL.db")


if __name__ == "__main__":
    main()
