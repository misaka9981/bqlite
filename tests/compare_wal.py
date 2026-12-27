"""Compares how bqlite and the real sqlite3 use a write-ahead log, and what each makes of a log that the other left.
Exits with 1 at the first difference.

Run from the repository root: python3 -I tests/compare_wal.py
"""

import pathlib
import random
import shutil
import struct
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from programs import BUSY, PROGRAMS, bqlite_session, check, refused, run_bqlite, shell, sqlite, sqlite_session

seen = {"images": 0, "left by sqlite3": 0, "left by bqlite": 0, "damaged": 0, "damaged, but nothing lost": 0, "turns": 0}


def beside(db, end):
    return db.with_name(db.name + end)


def copy(db, folder, ends=("-wal",)):
    """Copies a database and its log, as a crash would leave them, into a new folder."""
    folder.mkdir(parents=True)
    for path in (db, *(beside(db, end) for end in ends)):
        if path.exists():
            shutil.copyfile(path, folder / path.name)
    return folder / db.name


# --- The log's bytes ---


def add(sums, data, order):
    one, two = sums
    words = struct.unpack(f"{order}{len(data) // 4}I", data)
    for at in range(0, len(words), 2):
        one = (one + words[at] + two) & 0xFFFFFFFF
        two = (two + words[at + 1] + one) & 0xFFFFFFFF
    return one, two


def high_byte_first(log):
    """The same log as a computer with the other byte order writes it. Only the sums change."""
    page_size = struct.unpack(">I", log[8:12])[0]
    start = struct.pack(">I", 0x377F0683) + log[4:24]
    sums = add((0, 0), start, ">")
    parts = [start + struct.pack(">2I", *sums)]
    for at in range(32, len(log) - page_size - 23, page_size + 24):
        frame = log[at : at + page_size + 24]
        if frame[8:16] != log[16:24]:
            # An old frame behind the end.
            parts.append(frame)
            continue
        sums = add(add(sums, frame[:8], ">"), frame[24:], ">")
        parts.append(frame[:16] + struct.pack(">2I", *sums) + frame[24:])
    return b"".join(parts)


# --- What both programs make of the same files ---


def same_recovery(db, folder, sql, what):
    """Opens copies of a database and its log in both programs. Both must print the same and leave the same file."""
    for_bqlite, for_sqlite = copy(db, folder / "bqlite"), copy(db, folder / "sqlite3")
    out, errors = shell(for_bqlite, sql)
    # The files are copies, so sqlite3 does not need to wait for the disk.
    done = subprocess.run([*programs.SQLITE, str(for_sqlite)], input=f"PRAGMA synchronous = OFF; {sql}".encode(), capture_output=True)
    check(bool(errors) == bool(done.returncode), f"only one program can read {what}", errors, done.stderr.decode())
    check(errors or out == done.stdout, f"bqlite and sqlite3 find other rows in {what}", out[-300:], done.stdout[-300:])
    check(for_bqlite.read_bytes() == for_sqlite.read_bytes(), f"bqlite and sqlite3 leave another file after they read {what}")
    check(not beside(for_bqlite, "-wal").exists(), f"bqlite did not delete the log of {what}")
    return for_bqlite, out.decode().splitlines()


def log_image(image, folder):
    """The files after a power loss, from the simulated disk of the unit tests."""
    story, _, finished, started = image.name.rsplit("-", 3)
    sql = """SELECT n FROM numbers WHERE trim(filler, 'x') = '' AND rows = (SELECT count(*) FROM rows WHERE length(x) = 5000 AND trim(x, 'x') = '')
        GROUP BY n HAVING count(*) = 3;"""
    if beside(image / "school.db", "-journal").exists():
        rows = sqlite(image / "school.db", sql)
    else:
        db, rows = same_recovery(image / "school.db", folder / image.name, sql, str(image))
        check(sqlite(db, "pragma integrity_check;") == ["ok"], f"integrity_check fails after bqlite recovered {image}")
    check(len(rows) == 1 and int(finished) <= int(rows[0]) <= int(started), f"the finished commits are gone, or there is a mixture in {image}", rows)
    seen["images"] += 1


def log_images(folder):
    images = programs.unit_test_files(folder / "images", "BQLITE_LOG_IMAGES", "log images")
    check(len({image.name.rsplit("-", 3)[0] for image in images}) == 5, "a kind of power loss is missing", *images[:5])
    programs.run_together([(log_image, image, folder / "copies") for image in images])


ALL_ROWS = "SELECT rowid, length(a), a, b FROM t ORDER BY rowid; SELECT a FROM t ORDER BY a; SELECT count(*) FROM u;"


def random_change(rng, page_size):
    """One statement that both programs know."""
    size = rng.choice([5, 50, page_size // 3, page_size * 2])
    row = rng.randint(1, 60)
    return rng.choice([
        f"INSERT INTO t(a, b) VALUES('{rng.randint(0, 999)}{'y' * size}', {row});",
        f"INSERT INTO t(a, b) VALUES('{rng.randint(0, 999)}{'y' * size}', {row});",
        f"INSERT INTO t(a, b) SELECT a || '{row}', b FROM t LIMIT {rng.randint(1, 20)};",
        f"UPDATE t SET a = a || '{'z' * (size // 4)}' WHERE rowid % 7 = {row % 7};",
        f"UPDATE t SET b = b + 1 WHERE rowid = {row};",
        f"DELETE FROM t WHERE rowid % 11 = {row % 11};",
        "INSERT INTO u VALUES(1);",
    ])


def random_changes(rng, page_size):
    """Several commits, some of several statements, and some checkpoints between them."""
    parts = []
    for _ in range(rng.randint(1, 12)):
        kind = rng.random()
        if kind < 0.15:
            parts.append(f"PRAGMA wal_checkpoint({rng.choice(['PASSIVE', 'FULL', 'RESTART', 'TRUNCATE'])});")
        elif kind < 0.3:
            parts.append(" ".join(["BEGIN;", *(random_change(rng, page_size) for _ in range(3)), rng.choice(["COMMIT;", "COMMIT;", "ROLLBACK;"])]))
        else:
            parts.append(random_change(rng, page_size))
    return "\n".join(parts)


def start_file(db, page_size):
    db.parent.mkdir(parents=True)
    sqlite(db, f"""pragma page_size={page_size}; pragma journal_mode=wal; create table t(a, b); create index i on t(a); create table u(x);
        insert into t select value || 'start', value from generate_series(1, 30);""")


def left_by_sqlite(folder, seed):
    """sqlite3 is killed. Both programs must recover the same. Then the same log again, cut and changed at random places."""
    rng = random.Random(seed)
    page_size = [512, 1024, 4096, 65536][seed % 4]
    db = folder / "left.db"
    start_file(db, page_size)
    session = sqlite_session(db)
    session.run(f"pragma synchronous={rng.choice(['full', 'normal', 'off'])}; pragma cache_size=10; pragma cache_spill=10; {random_changes(rng, page_size)}")
    if seed % 3 == 0:
        # The database gets smaller, but the file stays long until the checkpoint.
        session.run("insert into t select zeroblob(5000), 1 from generate_series(1, 30); pragma wal_checkpoint; delete from t where rowid > 5; vacuum;")
    session.run("insert into u values(2);")
    if seed % 2 == 0:
        # A small cache makes sqlite3 write frames before their commit.
        session.run("begin; insert into t select randomblob(500), 'lost' from generate_series(1, 200);")
    session.kill()
    log = beside(db, "-wal").read_bytes()
    check(len(log) > 32 + page_size, "sqlite3 left no log")
    _, rows = same_recovery(db, folder / "whole", ALL_ROWS, f"the log of seed {seed}")
    check("lost" not in "".join(rows), "a transaction without its commit counts")
    seen["left by sqlite3"] += 1

    # With the index file of sqlite3, and more changes after the recovery.
    with_index = copy(db, folder / "with-index", ("-wal", "-shm"))
    check(beside(with_index, "-shm").exists(), "sqlite3 left no index file")
    check(run_bqlite(with_index, ALL_ROWS) == rows, "bqlite finds other rows if there is an index file")
    run_bqlite(with_index, random_changes(rng, page_size))
    check(sqlite(with_index, "pragma integrity_check;") == ["ok"], f"integrity_check fails after changes to a recovered file, seed {seed}")

    logs = [log, high_byte_first(log)]
    for number in range(12):
        damaged = bytearray(logs[number % 2])
        kind = rng.choice(["none", "cut", "byte", "byte", "frame", "header"])
        if kind == "cut":
            del damaged[rng.randint(0, len(damaged)) :]
        elif kind != "none":
            frame = 32 + (24 + page_size) * rng.randrange((len(damaged) - 32) // (24 + page_size))
            at = {"byte": rng.randrange(len(damaged)), "frame": frame + rng.randrange(24), "header": rng.randrange(32)}[kind]
            damaged[at] ^= 1 << rng.randrange(8)
        beside(db, "-wal").write_bytes(damaged)
        _, found = same_recovery(db, folder / f"damaged-{number}", ALL_ROWS, f"the log of seed {seed} with damage {number}: {kind}")
        check(kind != "none" or found == rows, "another byte order gives other rows")
        seen["damaged, but nothing lost" if found == rows else "damaged"] += 1


def left_by_bqlite(folder, seed):
    """bqlite is killed. sqlite3 must find every commit."""
    rng = random.Random(seed)
    page_size = [512, 1024, 4096, 65536][seed % 4]
    db = folder / "left.db"
    start_file(db, page_size)
    twin = copy(db, folder / "twin")
    changes = random_changes(rng, page_size) + "\nINSERT INTO u VALUES(3);"
    # An index file of sqlite3 for an older log of the same database. It must not mislead sqlite3 later.
    other = sqlite_session(copy(db, folder / "other"))
    other.run("insert into u values(1); insert into u values(2);")
    shutil.copyfile(folder / "other" / "left.db-shm", beside(db, "-shm"))
    stale = beside(db, "-shm").read_bytes()
    check(stale[12:16] != bytes(4) and struct.unpack("<I", stale[16:20])[0] > 0, "the index file is empty, so this test shows nothing")
    other.leave()

    session = bqlite_session(db)
    check("error" not in session.run(changes), "bqlite refused a change")
    session.run("BEGIN; INSERT INTO t VALUES('lost', 1);")
    session.kill()
    check(beside(db, "-shm").read_bytes() == stale, "bqlite must leave the index file alone")
    rows = sqlite(twin, "PRAGMA synchronous = OFF; " + changes + ALL_ROWS)
    wanted = rows[-len(sqlite(twin, ALL_ROWS)) :]
    same_recovery(db, folder / "without-index", ALL_ROWS, f"the log of bqlite, seed {seed}")
    check(sqlite(db, ALL_ROWS) == wanted, f"sqlite3 does not find all commits of bqlite, seed {seed}")
    check(sqlite(db, "pragma integrity_check;") == ["ok"], f"integrity_check fails after bqlite was killed, seed {seed}")
    seen["left by bqlite"] += 1


def take_turns(folder, seed):
    """Both programs change one file in turns. Some are killed, and some change the journal mode."""
    rng = random.Random(seed)
    page_size = rng.choice([512, 4096])
    db = folder / "shared.db"
    start_file(db, page_size)
    twin = copy(db, folder / "twin")
    for _ in range(8):
        program = rng.choice(["bqlite", "sqlite3"])
        changes = random_changes(rng, page_size)
        if rng.random() < 0.3:
            changes += f"\nPRAGMA journal_mode = {rng.choice(['WAL', 'DELETE'])};"
        if rng.random() < 0.5:
            session = {"bqlite": bqlite_session, "sqlite3": sqlite_session}[program](db)
            answer = session.run(changes)
            check("rror" not in answer, f"{program} refused a change", answer)
            session.kill()
        else:
            PROGRAMS[program](db, changes)
        sqlite(twin, "PRAGMA synchronous = OFF; " + changes)
        reader = rng.choice(["bqlite", "sqlite3"])
        check(PROGRAMS[reader](db, ALL_ROWS) == sqlite(twin, ALL_ROWS), f"{reader} finds other rows after {program}, seed {seed}")
        check(sqlite(db, "pragma integrity_check;") == ["ok"], f"integrity_check fails after {program}, seed {seed}")
        seen["turns"] += 1


def share_a_file(folder):
    """Until block 8b, only one program can use a file with a log. The others are refused, and nothing changes."""
    db = folder / "shared.db"
    start_file(db, 4096)
    insert = "INSERT INTO t VALUES('more', 1);"
    count = "SELECT count(*) FROM t;"
    # sqlite3 keeps its lock after a transaction too.
    theirs = sqlite_session(db)
    theirs.run(insert)
    log = beside(db, "-wal").read_bytes()
    for sql in (count, insert, "PRAGMA journal_mode = DELETE;", "PRAGMA wal_checkpoint;"):
        refused(db, sql, BUSY)
    check(beside(db, "-wal").read_bytes() == log, "bqlite changed the log of a running sqlite3")
    check(theirs.run(insert + count) == "32\n", "sqlite3 cannot go on after bqlite was refused")
    theirs.leave()

    ours = bqlite_session(db)
    check(ours.run(count) == "32\n", "bqlite does not find all rows")
    for sql in (count, insert, "pragma journal_mode=delete;", "pragma wal_checkpoint;"):
        before = db.read_bytes(), beside(db, "-wal").read_bytes()
        done = subprocess.run([*programs.SQLITE, str(db)], input=sql, capture_output=True, text=True)
        # Such a checkpoint prints that it was stopped.
        check("database is locked" in done.stderr or done.stdout.startswith("1|"), "sqlite3 must find the file locked", sql, done.stdout, done.stderr)
        check((db.read_bytes(), beside(db, "-wal").read_bytes()) == before, "sqlite3 changed a file that bqlite uses", sql)
    check(ours.run(insert + count) == "33\n", "bqlite cannot go on after sqlite3 was refused")
    ours.leave()
    check(sqlite(db, count) == ["33"], "rows are missing after both programs")

    # Another program that only reads stops the change of the mode.
    run_bqlite(db, "PRAGMA journal_mode = DELETE;")
    theirs = sqlite_session(db)
    theirs.run("begin; " + count)
    refused(db, "PRAGMA journal_mode = WAL;", BUSY)
    theirs.leave()


# The numbers of frames must be equal too, so both programs must write the same pages in each commit.
PRAGMAS = f"""
PRAGMA journal_mode; PRAGMA wal_checkpoint; PRAGMA journal_mode = WAL; PRAGMA wal_checkpoint;
CREATE TABLE t(a, b); INSERT INTO t VALUES(1, 2); PRAGMA wal_checkpoint; PRAGMA wal_checkpoint(FULL);
INSERT INTO t VALUES(3, 4); PRAGMA wal_checkpoint = restart; PRAGMA wal_checkpoint;
INSERT INTO t VALUES(5, 6); INSERT INTO t VALUES(7, 8); PRAGMA wal_checkpoint('truncate'); PRAGMA wal_checkpoint;
BEGIN; PRAGMA journal_mode; PRAGMA journal_mode = WAL; INSERT INTO t VALUES(9, 10); COMMIT; PRAGMA journal_mode(wal);
INSERT INTO t VALUES(zeroblob({998 * 4092}), 1); INSERT INTO t VALUES(1, 1); PRAGMA wal_checkpoint;
INSERT INTO t VALUES(zeroblob({990 * 4092}), 1); INSERT INTO t VALUES(1, 1); PRAGMA wal_checkpoint;
PRAGMA journal_mode = DELETE; PRAGMA wal_checkpoint; PRAGMA journal_mode; SELECT b FROM t;
"""


def pragmas(folder):
    folder.mkdir()
    ours, theirs = folder / "ours.db", folder / "theirs.db"
    for db in (ours, theirs):
        programs.create(db)
        db.write_bytes(db.read_bytes().replace(b"\2\2\0@", b"\1\1\0@", 1))
    lines, wanted = run_bqlite(ours, PRAGMAS), sqlite(theirs, PRAGMAS)
    check(lines == wanted, "the PRAGMAs print something else in sqlite3", lines, wanted)
    check(any(int(line.split("|")[1]) > 900 for line in lines if "|" in line), "no log was long", lines)
    # In sqlite3 a checkpoint is refused only after the transaction read something.
    for sql in ("BEGIN; INSERT INTO t VALUES(1, 1); PRAGMA wal_checkpoint;", "PRAGMA journal_mode = WAL; BEGIN; PRAGMA journal_mode = DELETE;"):
        done = subprocess.run([*programs.SQLITE, str(theirs)], input=sql.encode(), capture_output=True)
        check(done.returncode and "inside a transaction" in shell(ours, sql)[1], f"both programs must refuse {sql}")


def new_salt(folder):
    """The rules of the format for a log that starts again: the first salt goes up by 1, and all frames of a commit have it."""
    db = folder / "salt.db"
    start_file(db, 4096)
    session = bqlite_session(db)
    salts = []
    for _ in range(3):
        session.run("INSERT INTO u VALUES(1); INSERT INTO u VALUES(1);")
        log = beside(db, "-wal").read_bytes()
        check(log[40:48] == log[16:24], "a frame has another salt than its log")
        salts.append(struct.unpack(">I", log[16:20])[0])
        session.run("PRAGMA wal_checkpoint;")
    check(salts == [salts[0], salts[0] + 1, salts[0] + 2], "the salt does not go up when the log starts again", salts)
    session.leave()


def read_only(folder):
    db = folder / "read-only.db"
    start_file(db, 4096)
    db.chmod(0o444)
    refused(db, "SELECT count(*) FROM t;", "needs the permission to write it")


def log_without_header(folder):
    """sqlite3 uses a log that is there even if the header of the database does not ask for one."""
    db = folder / "header.db"
    start_file(db, 4096)
    session = sqlite_session(db)
    session.run("insert into u values(1);")
    session.kill()
    data = bytearray(db.read_bytes())
    data[18:20] = b"\1\1"
    db.write_bytes(data)
    _, rows = same_recovery(db, folder / "copies", "SELECT count(*) FROM u; PRAGMA journal_mode;", "a log that the header does not mention")
    check(rows == ["1", "wal"], "the log does not count", rows)


def main():
    began = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="bqlite-wal-") as name:
        folder = pathlib.Path(name)
        programs.build(folder)
        jobs = [(log_images, folder)]
        jobs += [(job, folder / f"{job.__name__}-{seed}", seed) for seed in range(12) for job in (left_by_sqlite, left_by_bqlite)]
        jobs += [(take_turns, folder / f"turns-{seed}", seed) for seed in range(8)]
        jobs += [(job, folder / job.__name__) for job in (share_a_file, pragmas, new_salt, read_only, log_without_header)]
        programs.run_together(jobs)
    check(all(seen.values()), "a kind of result never happened", seen)
    print(f"bqlite and sqlite3 use and recover logs alike: {programs.checks} checks, {time.monotonic() - began:.0f} seconds")
    print("  " + ", ".join(f"{kind}: {count}" for kind, count in seen.items()))


if __name__ == "__main__":
    main()
