"""Compares bqlite with the real sqlite3 on rows longer than a page, and on pages that are used again.
Exits with 1 at the first difference.

Run from the repository root: python3 -I tests/compare_long_rows.py
"""

import pathlib
import random
import struct
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
import compare_sqlite
from compare_sqlite import SHAPES, agree, name, new_file, some
from programs import PROGRAMS, both, check, refused, run_bqlite, sqlite

LONGEST_VALUE = 200_000
# The same number as in src/storage/overflow.blood.
LONGEST_RECORD = 100_000_000

# The most trunk pages that each program made in one list of free pages.
trunks_made = {"bqlite": 0, "sqlite3": 0}
reused = 0

# --- The sizes that the file format gives ---


def varint_size(n):
    return min(9, max(1, (n.bit_length() + 6) // 7))


def record_size(row):
    """The bytes of a record. Rows here hold only text, blobs, and null."""
    sizes = [None if v is None else len(v.encode()) if isinstance(v, str) else len(v) for v in row]
    codes = sum(1 if size is None else varint_size(13 + 2 * size) for size in sizes)
    header = next(codes + own for own in range(1, 10) if varint_size(codes + own) == own)
    return header + sum(size or 0 for size in sizes)


def local_size(record, usable):
    """How much of a record stays in its page. Written from section 1.6 of SQLite's file format."""
    x, m = usable - 35, (usable - 12) * 32 // 255 - 23
    k = m + (record - m) % (usable - 4)
    return record if record <= x else k if k <= x else m


def chain_pages(row, usable):
    record = record_size(row)
    return -(-(record - local_size(record, usable)) // (usable - 4))


def cell_size(rowid, row, usable):
    record = record_size(row)
    return varint_size(record) + varint_size(rowid) + local_size(record, usable) + (4 if chain_pages(row, usable) else 0)


# --- Changing a table, and counting its pages ---


def page_counts(db):
    """(pages in the file, free pages, trunk pages among them), from the bytes of the file."""
    data = db.read_bytes()
    page_size = struct.unpack(">H", data[16:18])[0]
    page_size = 65536 if page_size == 1 else page_size
    pages, trunk, free = struct.unpack(">3I", data[28:40])
    check(len(data) == pages * page_size, f"{db} does not have the size that its header says")
    trunks = 0
    while trunk:
        trunks += 1
        trunk = struct.unpack(">I", data[(trunk - 1) * page_size :][:4])[0]
    return pages, free, trunks


def insert(db, program, expected, rows, usable):
    """Inserts rows. The file may grow only by the pages that the free ones do not cover."""
    global reused
    pages, free, _ = page_counts(db)
    compare_sqlite.insert(db, program, "t", expected, rows)
    needed = sum(chain_pages(row, usable) for row in rows)
    now = page_counts(db)[:2]
    check(now == (pages + max(0, needed - free), max(0, free - needed)), f"{program} used other pages in {db}", f"{needed} needed, {free} free, {pages} pages before, {now} after")
    reused += min(needed, free)
    agree(db, "t", ["a", "b"], expected, f"after {program} inserted rows")


def delete(db, program, expected, rowids, usable):
    """Deletes rows. All their overflow pages must become free, and the file keeps its size."""
    pages, free, _ = page_counts(db)
    freed = sum(chain_pages(expected[rowid], usable) for rowid in rowids)
    compare_sqlite.delete(db, program, "t", expected, rowids)
    *now, trunks = page_counts(db)
    check(now == [pages, free + freed], f"{program} freed other pages in {db}", f"{freed} freed, {free} free, {pages} pages before, {now} after")
    trunks_made[program] = max(trunks_made[program], trunks)
    check(sqlite(db, "pragma integrity_check;") == ["ok"], f"integrity_check fails after {program} deleted rows in {db}")


def value(rng, size, kind):
    if kind == "blob":
        return rng.randbytes(size)
    return (rng.choice(["é", "文", "''", "|"]) * size).encode()[:size].decode(errors="ignore").ljust(size, "x") if size < 9 else "".join(rng.choices("abc '|", k=size))


# --- The scenarios ---


def sizes_to_try(usable):
    """Sizes of a value whose record lies at, or next to, a place where the format changes its mind."""
    most, least, room = usable - 35, (usable - 12) * 32 // 255 - 23, usable - 4
    last = LONGEST_VALUE // room
    records = {most} | {base + room * k for base in (most, least) for k in {1, 2, max(last - 1, 1)}}
    sizes = {0, 1, LONGEST_VALUE}
    for record in records:
        for wanted in (record - 1, record, record + 1):
            sizes |= {size for size in range(max(0, wanted - 12), wanted) if record_size([b"x" * size, None]) == wanted}
    return sorted(sizes)


def boundaries(folder, shape, maker, deleter):
    page_size, reserved = shape
    usable = page_size - reserved
    db = folder / f"boundaries-{page_size}-{reserved}-{maker}.db"
    new_file(db, shape)
    run_bqlite(db, "CREATE TABLE t(a, b);")
    rng, expected = random.Random(str(shape)), {}
    sizes = sizes_to_try(usable)
    check(len(sizes) > 15, "too few sizes", sizes)
    for number, size in enumerate(sizes):
        insert(db, maker, expected, [[value(rng, size, ("text", "blob")[number % 2]), None]], usable)
        delete(db, deleter, expected, [1], usable)


def take_turns(folder, shape, seed):
    """Both programs change one table with short and long rows, and take the free pages that the other one left."""
    page_size, reserved = shape
    usable = page_size - reserved
    rng = random.Random(f"{shape} {seed}")
    db = folder / f"turns-{page_size}-{reserved}-{seed}.db"
    new_file(db, shape)
    run_bqlite(db, "CREATE TABLE t(a, b);")
    expected = {}
    for _ in range(10):
        if expected:
            delete(db, rng.choice(["bqlite", "sqlite3"]), expected, some(rng, expected), usable)
        # Every row must fit in the only page of the table, with the first part of its record.
        used = 8 + sum(cell_size(rowid, row, usable) + 2 for rowid, row in expected.items())
        rows, rowid = [], max(expected, default=0)
        for _ in range(rng.randint(1, 6)):
            row = [value(rng, int(LONGEST_VALUE ** rng.random()), rng.choice(["text", "blob"])), rng.choice([None, "", "x" * 30])]
            used += cell_size(rowid + 1, row, usable) + 2
            if used > usable:
                break
            rows.append(row)
            rowid += 1
        if rows:
            insert(db, rng.choice(["bqlite", "sqlite3"]), expected, rows, usable)


def long_table_definitions(folder, shape):
    """The list of tables is a table too, so its rows can be long. sqlite3 frees them when it drops a table."""
    db = folder / f"definitions-{shape[0]}.db"
    new_file(db, shape)
    # The definition fills two overflow pages, and 100 bytes or so stay in page 1.
    names = [f"column {i} " + "x" * 90 for i in range(2 * shape[0] // 100)]
    row = [None] * (len(names) - 1) + ["the last value"]
    create = f"CREATE TABLE {{}}({', '.join(map(name, names))});"
    run_bqlite(db, create.format("ours") + create.format("gone"))
    sqlite(db, create.format("theirs"))
    for table in ("ours", "theirs"):
        expected = {}
        compare_sqlite.insert(db, "bqlite", table, expected, [row])
        agree(db, table, names, expected, "with a long definition")
    pages = page_counts(db)[0]
    freed = set()
    for program in ("sqlite3", "bqlite"):
        PROGRAMS[program](db, "DROP TABLE gone;")
        freed.add(page_counts(db)[1])
        run_bqlite(db, create.format("gone"))
        check(page_counts(db)[:2] == (pages, 0), "bqlite did not use the pages of a dropped table", page_counts(db))
        agree(db, "gone", names, {}, "in the pages of a dropped table")
    check(len(freed) == 1 and freed.pop() > 1, "the two programs must free the same number of pages for a long definition", freed)


def limits(folder):
    db = folder / "limits.db"
    new_file(db, None)
    run_bqlite(db, "CREATE TABLE t(a);")
    # The header of this record takes 5 bytes.
    size = LONGEST_RECORD - 5
    run_bqlite(db, f"INSERT INTO t VALUES('{'x' * size}');")
    check(sqlite(db, "pragma integrity_check;") == ["ok"], "integrity_check fails with the longest row")
    check(both(db, "SELECT rowid, length(a), replace(a, 'xxxx', '') FROM t; SELECT a FROM t;") == [f"1|{size}|{'x' * (size % 4)}", "x" * size], "the longest row is wrong")
    pages = page_counts(db)[0]
    run_bqlite(db, f"DELETE FROM t; INSERT INTO t VALUES('{'y' * size}');")
    check(page_counts(db)[:2] == (pages, 0), "the longest row did not use its own pages again")
    refused(db, f"INSERT INTO t VALUES('{'x' * (size + 1)}');", f"bqlite stores rows up to {LONGEST_RECORD} bytes")
    sqlite(db, f"update t set a = zeroblob({size + 1});")
    refused(db, "SELECT * FROM t;", f"bqlite reads rows up to {LONGEST_RECORD} bytes")
    db.unlink()


def auto_vacuum(folder):
    """These files need a note for every page that changes its use. bqlite does not write such notes."""
    db = folder / "auto-vacuum.db"
    sqlite(db, "pragma auto_vacuum = full; create table t(a, b); insert into t values(zeroblob(9000), null);")
    expected = {1: [bytes(9000), None]}
    agree(db, "t", ["a", "b"], expected, "in an auto-vacuum file")
    refused(db, "DELETE FROM t;", "auto-vacuum")
    refused(db, "DROP TABLE t;", "auto-vacuum")
    refused(db, f"INSERT INTO t VALUES('{'x' * 5000}', NULL);", "auto-vacuum")
    compare_sqlite.insert(db, "bqlite", "t", expected, [["short", None]])
    agree(db, "t", ["a", "b"], expected, "after a short insert in an auto-vacuum file")


def main():
    began = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="bqlite-long-") as path:
        folder = pathlib.Path(path)
        programs.build(folder, syncs=False)
        jobs = [(limits, folder), (auto_vacuum, folder)]
        jobs += [(long_table_definitions, folder, shape) for shape in [(1024, 0), (4096, 12)]]
        for shape in SHAPES:
            jobs += [(boundaries, folder, shape, "bqlite", "sqlite3"), (boundaries, folder, shape, "sqlite3", "bqlite")]
            jobs += [(take_turns, folder, shape, seed) for seed in range(2)]
        programs.run_together(jobs)
    check(min(trunks_made.values()) > 1, "a program never made a second trunk page, so that case was not tested", trunks_made)
    print(f"bqlite and sqlite3 agree on long rows: {programs.checks} checks, {reused} pages used again, {time.monotonic() - began:.0f} seconds")
    print(f"  most trunk pages in one list of free pages: {trunks_made}")


if __name__ == "__main__":
    main()
