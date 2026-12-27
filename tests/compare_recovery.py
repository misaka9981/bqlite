"""Compares how bqlite and the real sqlite3 repair a file after an interrupted change, and how they share one.
Exits with 1 at the first difference.

Run from the repository root: python3 -I tests/compare_recovery.py
"""

import os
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
from programs import change, check, refused, shell, sqlite

MAGIC = bytes.fromhex("d9d505f920a163d7")
BUSY = "another program is using the file"

seen = {"old": 0, "new": 0, "repaired": 0, "unchanged": 0, "segments": 0}


def journal_of(db):
    return db.with_name(db.name + "-journal")


def copy(db, folder):
    """Copies a database and its journal, as a power loss would leave them, into a new folder."""
    folder.mkdir(parents=True)
    for path in (db, journal_of(db)):
        if path.exists():
            shutil.copyfile(path, folder / path.name)
    return folder / db.name


def files(db):
    """The bytes of the database and of its journal, or None without a journal."""
    journal = journal_of(db)
    return db.read_bytes(), journal.read_bytes() if journal.exists() else None


class Session:
    """A program that stays open, so that its transaction does too."""

    def __init__(self, db, command, marker, answer):
        self.marker, self.answer = marker, answer
        self.process = subprocess.Popen([*command, str(db)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.run(None)

    def run(self, line):
        """Runs a line and returns what the program printed for it, errors too."""
        self.process.stdin.write(((line + "\n" if line else "") + self.marker + "\n").encode())
        self.process.stdin.flush()
        out = b""
        while not out.endswith(self.answer):
            byte = self.process.stdout.read(1)
            check(byte, "a program stopped too early", line, out.decode())
            out += byte
        return out[: -len(self.answer)].decode()

    def leave(self):
        self.process.stdin.close()
        return self.process.stdout.read().decode(), self.process.wait()


def sqlite_session(db):
    return Session(db, [arg for arg in programs.SQLITE if arg != "-bail"], ".print end-of-answer", b"end-of-answer\n")


def bqlite_session(db):
    return Session(db, [programs.bqlite, "shell"], "end-of-answer", b"error: there is no command end-of-answer. To see all commands, run: help\n")


# --- Power losses inside a bqlite commit ---


OLD = ["1|'Ann'|30", "1|'Rex'|'Ann'"]
NEW = ["1|'Ann'|30", "2|'Bob'|31", "rooms"]


def make_images(folder):
    """The simulated disk cuts the power at every step of a commit. The unit test writes the files here."""
    environment = {**os.environ, "BQLITE_IMAGES": str(folder), "BLOOD_NO_VERDICT_CACHE": "1"}
    subprocess.run(["tools/blood", "test", "-k", "crash images"], cwd=programs.ROOT, env=environment, check=True, capture_output=True)
    images = sorted(folder.iterdir())
    check(len(images) > 100, f"the unit test wrote only {len(images)} crash images")
    return images


def crash_image(image):
    for_sqlite, for_bqlite = (copy(image / "school.db", image / program) for program in ("sqlite3", "bqlite"))
    health, *rows = sqlite(for_sqlite, """pragma integrity_check;
        select rowid || '|' || quote(name) || '|' || quote(age) from people; select rowid || '|' || quote(name) || '|' || quote(owner) from pets;
        select name from sqlite_schema where name = 'rooms';""")
    check(health == "ok" and rows in (OLD, NEW), f"sqlite3 finds a mixture in {image}", health, rows)
    out, errors = shell(for_bqlite, ["select people", "select pets", "select rooms"])
    if not errors:
        out += b"rooms\n"
    check(out.decode().splitlines() == rows, f"bqlite and sqlite3 disagree about {image}", f"bqlite:  {out}", errors, f"sqlite3: {rows}")
    check(files(for_bqlite) == files(for_sqlite), f"bqlite and sqlite3 left other bytes in {image}")
    check(sqlite(for_bqlite, "pragma integrity_check;") == ["ok"], f"integrity_check fails after bqlite repaired {image}")
    seen["old" if rows == OLD else "new"] += 1


# --- Journals that sqlite3 leaves ---


def sqlite_journal(folder, page_size, synchronous):
    """Copies the files of sqlite3 in the middle of a transaction. A small cache makes it write early."""
    db = folder / "left.db"
    folder.mkdir()
    sqlite(db, f"""pragma page_size={page_size}; create table "people"("name", "age"); insert into people values('Ann', 30);
        create table big(x); insert into big select randomblob({page_size} / 8) from generate_series(1, 3000);""")
    before = db.read_bytes()
    session = sqlite_session(db)
    session.run(f"pragma synchronous={synchronous}; pragma cache_size=20; pragma cache_spill=20; begin; insert into people values('Bob', 31);")
    session.run("update big set x = randomblob(length(x)); insert into big select x from big limit 200;")
    for_bqlite, for_sqlite = copy(db, folder / "bqlite"), copy(db, folder / "sqlite3")
    during, journal = files(for_bqlite)
    check(during != before, "sqlite3 wrote nothing before the commit, so there is nothing to undo")
    segments = sum(journal[at : at + 8] == MAGIC for at in range(0, len(journal), 512))
    seen["segments"] = max(seen["segments"], segments)
    check((journal[8:12] == b"\xff" * 4) == (synchronous == "off"), "the number of records in the journal is not what this test wants")

    # Open the file through a link. The journal lies next to the real file.
    link = folder / "link.db"
    link.symlink_to(for_bqlite)
    check(change(link, ["select people"]) == ["1|'Ann'|30"], f"bqlite does not undo the change of sqlite3 in {for_bqlite}")
    check(files(for_bqlite) == (before, None), f"bqlite did not bring back the old file {for_bqlite}")
    sqlite(for_sqlite, "select * from people;")
    check(files(for_sqlite) == (before, None), f"sqlite3 did not bring back the old file {for_sqlite}")
    change(for_bqlite, ["insert people 'Eve' 32"])
    check(sqlite(for_bqlite, "pragma integrity_check; select count(*) from people;") == ["ok", "2"], "a change after the repair is wrong")
    session.run("rollback;")
    session.leave()


def finished_journal(folder, mode):
    """In these modes, sqlite3 keeps the file of a finished journal. It must not undo anything."""
    db = folder / f"{mode}.db"
    sqlite(db, f"""pragma journal_mode={mode}; create table "people"("name", "age"); insert into people values('Ann', 30);""")
    check(journal_of(db).exists(), f"sqlite3 kept no journal in the mode {mode}")
    change(db, ["select people", "insert people 'Bob' 31"])
    check(sqlite(db, "pragma integrity_check; select * from people;") == ["ok", "Ann|30", "Bob|31"], f"rows are missing in the mode {mode}")


# --- Journals made by hand, most of them damaged ---


def made_journal(rng, before, page_size):
    """A journal for the file `before` with random segments, sector size, record counts, and page numbers."""
    sector = rng.choice([32, 512, 512, 512, 4096, 65536])
    pages = len(before) // page_size
    page_count = rng.choice([pages, pages, pages, pages, pages - 1, pages + 3, 0])
    journal = b""
    for segment in range(rng.choice([1, 1, 2, 3])):
        nonce = rng.getrandbits(32)
        numbers = [rng.randint(1, pages) for _ in range(rng.randint(0, 4))]
        count = rng.choice([len(numbers)] * 6 + [0xFFFFFFFF, len(numbers) + 1, max(len(numbers) - 1, 0), 0])
        journal += bytes(-len(journal) % sector)
        journal += (MAGIC + struct.pack(">5I", count, nonce, page_count, sector, page_size)).ljust(sector, b"\0")
        for number in numbers:
            page = before[(number - 1) * page_size : number * page_size]
            total = nonce + sum(page[at] for at in range(page_size - 200, 0, -200))
            if rng.random() < 0.05:
                number = rng.choice([0, pages + 1, pages + 9])
            journal += struct.pack(">I", number) + page + struct.pack(">I", total & 0xFFFFFFFF)
    damage = rng.choice(["none", "none", "cut", "byte", "start", "tail", "header"])
    if damage == "cut":
        journal = journal[: rng.randint(0, len(journal))]
    elif damage == "tail":
        journal += rng.randbytes(rng.randint(1, 2000))
    elif damage != "none":
        at = {"byte": rng.randrange(len(journal)), "start": rng.randrange(8), "header": rng.randrange(19, 28)}[damage]
        journal = journal[:at] + rng.choice([b"\0", b"\1", b"\xff"]) + journal[at + 1 :]
    return journal


def handmade_journals(folder, seed):
    rng = random.Random(seed)
    page_size = rng.choice([512, 1024, 4096])
    start = folder / f"start-{seed}.db"
    sqlite(start, f"pragma page_size={page_size}; create table t(a); create table u(a); insert into t values(randomblob({page_size}));")
    before = start.read_bytes()
    sqlite(start, f"insert into u values(randomblob({page_size} * 2)); delete from t;")
    for number in range(40):
        # A journal can have another page size than the file. sqlite3 uses the one of the journal.
        journal = made_journal(rng, before, rng.choice([page_size, page_size, page_size, 512]))
        # bqlite refuses these two kinds, and sqlite3 does not.
        if journal[-8:] == MAGIC or journal[24:28] == bytes(4):
            continue
        journal_of(start).write_bytes(journal)
        for_bqlite, for_sqlite = copy(start, folder / f"{seed}-{number}-b"), copy(start, folder / f"{seed}-{number}-s")
        journal_of(start).unlink()
        subprocess.run([programs.bqlite, "info", str(for_bqlite)], capture_output=True)
        # The repaired file can be damaged, and then this fails after the repair. Only the bytes matter.
        subprocess.run([*programs.SQLITE, str(for_sqlite)], input=b"select * from sqlite_schema;", capture_output=True)
        check(files(for_bqlite) == files(for_sqlite), f"bqlite and sqlite3 repair another file: seed {seed}, journal {number}")
        seen["unchanged" if files(for_bqlite)[0] == start.read_bytes() else "repaired"] += 1


def super_journal(folder):
    db = folder / "super.db"
    sqlite(db, 'create table "t"("a");')
    name = b"/somewhere/super.db-mj0"
    records = made_journal(random.Random(1), db.read_bytes(), 4096)
    journal = records[:8] + bytes(4) + records[12:28] + bytes(484)
    journal += struct.pack(">I", 262145) + name + struct.pack(">2I", len(name), sum(name)) + MAGIC
    journal_of(db).write_bytes(journal[:20] + struct.pack(">2I", 512, 4096) + journal[28:])
    before = files(db)
    done = subprocess.run([programs.bqlite, "info", str(db)], capture_output=True)
    check(done.returncode == 1 and b"across several files" in done.stderr, "bqlite must refuse a super-journal", done.stderr)
    check(files(db) == before, "bqlite changed a file with a super-journal")


# --- Both programs at once ---


def share_a_file(folder):
    db = folder / "shared.db"
    subprocess.run([programs.bqlite, "create", str(folder), db.name], check=True, capture_output=True)
    change(db, ["table people name age", "insert people 'Ann' 30"])

    # Without syncs, sqlite3 writes a valid journal header at once. Only the lock says that it is not hot.
    other = sqlite_session(db)
    other.run("pragma synchronous=off; begin; insert into people values('Bob', 31);")
    before = files(db)
    check(before[1] and before[1].startswith(MAGIC), "sqlite3 has no valid journal, so this test shows nothing")
    refused(db, "insert people 'Eve' 32", BUSY)
    check(change(db, ["select people"]) == ["1|'Ann'|30"], "bqlite must read the old rows while sqlite3 writes")
    check(files(db) == before, "bqlite touched the journal of a running transaction")
    check(other.run("commit;") == "", "sqlite3 cannot commit after bqlite read the file")
    change(db, ["insert people 'Eve' 32"])

    other.run("begin exclusive;")
    done = subprocess.run([programs.bqlite, "info", str(db)], capture_output=True)
    check(done.returncode == 1 and BUSY.encode() in done.stderr, "bqlite must not read while sqlite3 has the file for itself")
    other.run("rollback;")

    # A reader stops only the commit. The transaction of bqlite stays open and can commit later.
    ours = bqlite_session(db)
    other.run("begin; select * from people;")
    ours.run("begin")
    check(ours.run("insert people 'Dan' 33") == "inserted row 4\n", "bqlite must insert while sqlite3 reads")
    check(BUSY in ours.run("commit"), "bqlite must not commit while sqlite3 reads")
    other.run("commit;")
    check("database is locked" in other.run("insert into people values('Zoe', 1);"), "sqlite3 must find the database locked")
    check(other.run("select count(*) from people;") == "3\n", "sqlite3 must read the old rows until bqlite commits")
    check(ours.run("commit") == "committed\n", "bqlite cannot commit after the reader is gone")
    check(other.run("insert into people values('Zoe', 1);") == "", "sqlite3 cannot write after bqlite committed")
    ours.run("begin")
    ours.run("delete people 1")
    out, status = ours.leave()
    check(status == 0 and "rolled back" in out, "leaving the shell must say that the transaction was rolled back", out)
    other.leave()
    names = sqlite(db, "pragma integrity_check; select name from people;")
    check(names == ["ok", "Ann", "Bob", "Eve", "Dan", "Zoe"], "rows are missing after both programs wrote", names)


def transactions(folder):
    db = folder / "transactions.db"
    subprocess.run([programs.bqlite, "create", str(folder), db.name], check=True, capture_output=True)
    change(db, ["table people name age", "table pets name"])
    change(db, ["begin", "insert people 'Ann' 30", "delete people 1", "insert pets 'Rex'", "rollback"])
    check(sqlite(db, "select count(*) from people; select count(*) from pets;") == ["0", "0"], "rollback kept a row")
    out, errors = shell(db, ["begin", "insert people 'Ann' 30", "insert pets 1 2", "table PETS a", "begin", "insert pets 'Rex'", "commit", "commit"])
    check(errors.count("error: ") == 4 and "is open already" in errors and "no transaction is open" in errors, "expected four refusals", errors)
    check(sqlite(db, "select name from people union all select name from pets;") == ["Ann", "Rex"], "a refused command undid other changes", out)


def lock_page(folder):
    """A file of exactly 1 GiB, almost all of it empty space that takes no room on the disk."""
    db = folder / "huge.db"
    sqlite(db, "pragma page_size=65536; create table t(a);")
    with db.open("r+b") as file:
        file.seek(28)
        file.write(struct.pack(">I", 2**30 // 65536))
        file.truncate(2**30)
    change(db, ["table people name", "insert people 'Ann'"])
    found = sqlite(db, "select rootpage from sqlite_schema where name = 'people'; select name from people;")
    check(found == [str(2**30 // 65536 + 2), "Ann"], "the page with the lock bytes must stay unused", found)
    db.unlink()


def main():
    began = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="bqlite-recovery-") as name:
        folder = pathlib.Path(name)
        programs.build(folder)
        images = make_images(folder / "images")
        jobs = [(crash_image, image) for image in images]
        jobs += [(handmade_journals, folder, seed) for seed in range(20)]
        jobs += [
            (sqlite_journal, folder / f"{page_size}-{synchronous}", page_size, synchronous)
            for page_size in (512, 4096, 65536)
            for synchronous in ("full", "off")
        ]
        jobs += [(finished_journal, folder, mode) for mode in ("persist", "truncate")]
        jobs += [(job, folder) for job in (super_journal, share_a_file, transactions, lock_page)]
        programs.run_together(jobs)
    check(seen["old"] and seen["new"] and seen["repaired"] and seen["unchanged"], "a kind of result never happened", seen)
    check(seen["segments"] > 2, "sqlite3 left no journal with several segments", seen)
    print(f"bqlite and sqlite3 repair and share files alike: {programs.checks} checks, {time.monotonic() - began:.0f} seconds")
    print(f"  crash images: {seen['old']} old, {seen['new']} new. Journals made by hand: {seen['repaired']} changed the file, {seen['unchanged']} did not.")
    print(f"  sqlite3 left a journal with {seen['segments']} segments.")


main()
