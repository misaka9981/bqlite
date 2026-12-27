"""Runs the public test files of sqllogictest in bqlite. Their right answers come from SQLite.

Each query is right, wrong, or refused. Refused means that bqlite says which part of SQL it does not support yet.
One wrong answer ends the script with 1. So does another number of right answers than RIGHT.

Many queries of select5.test join up to 64 tables, and they name them in an order where most tables have nothing in
common with those before. bqlite joins in the order of the text until block 10, so 20 tables can already mean 10 to the
power of 8 rows. Queries on more tables than --joins (16) are not run. They are counted on their own, and never as right.

Run from the repository root: python3 -I tests/compare_slt.py [--joins 20]
"""

import argparse
import collections
import concurrent.futures
import decimal
import hashlib
import pathlib
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from programs import check

# When bqlite learns more SQL, this number grows. It must never get smaller.
RIGHT = 152_677

# In how many parts to run the files that take long.
SLOW = {"select4.test": 8, "select5.test": 3}

# One of the files has the text 'NULL' in a table.
NULL = "(null)"

ERROR = re.compile(r"error near line \d+: ")
UNSUPPORTED = re.compile(r"bqlite (?:does not support|cannot keep) (.*?)(?: yet|, because|\.|$)")
CHANGED_TABLE = re.compile(r"\s*(?:INSERT\s+(?:OR\s+\w+\s+)?INTO|REPLACE\s+INTO|UPDATE(?:\s+OR\s+\w+)?|DELETE\s+FROM)\s+(\w+)", re.IGNORECASE)
CREATED_TABLE = re.compile(r"\s*CREATE\s+(?:TABLE|VIEW)\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)", re.IGNORECASE)
FROM = re.compile(r"\bFROM\s+(\w+(?:\s*,\s*\w+)+)\s+WHERE\b", re.IGNORECASE)
WORDS = re.compile(r"\w+")


def answers(bqlite, path, records):
    """Runs the SQL of all records in one shell. Returns the lines that each one printed."""
    programs.bqlite = bqlite
    with tempfile.TemporaryDirectory() as folder:
        programs.create(pathlib.Path(folder) / "slt.db")
        # One transaction that never ends saves a sync for each statement.
        text = [f".nullvalue {NULL}", "BEGIN;"]
        for number, lines in enumerate(records):
            text += [sql_of(lines).rstrip().rstrip(";") + ";", f"SELECT '=== {number}';"]
        done = subprocess.run([bqlite, "shell", f"{folder}/slt.db"], input=programs.for_bqlite("\n".join(text)).encode(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=600)
    check(done.returncode in (0, 1), f"bqlite stopped in {path}", done.stdout[-1000:])
    parts = re.split(r"(?:\A|(?<=\n))=== \d+\n", done.stdout.decode())
    check(len(parts) == len(records) + 1, f"bqlite did not answer everything in {path}")
    return [part.split("\n")[:-1] for part in parts[:-1]]


def sql_of(lines):
    return "\n".join(lines[1:]).split("\n----")[0]


def as_type(letter, value):
    """A value as sqllogictest prints it: I is an integer, R has three digits after the point, and T is text."""
    if value == NULL:
        return "NULL"
    if letter == "T":
        return re.sub(r"[^ -~]", "@", value) or "(empty)"
    number = re.match(r"\s*[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?", value)
    number = number[0] if number else "0"
    if letter == "R":
        # SQLite prints 16 digits of a real, and then zeros.
        return f"{float(number):.3f}" if abs(float(number)) < 1e15 else f"{decimal.Decimal(f'{float(number):.16g}'):.3f}"
    return str(int(number) if re.fullmatch(r"\s*[-+]?\d+", number) else int(float(number)))


def is_right(lines, printed):
    """Whether the printed rows are what the record wants."""
    _, letters, *rest = lines[0].split()
    order = rest[0] if rest else "nosort"
    rows = [[as_type(*pair) for pair in zip(letters, line.split("|"), strict=True)] for line in printed]
    if order == "rowsort":
        rows.sort()
    values = [value for row in rows for value in row]
    if order == "valuesort":
        values.sort()
    wanted = lines[lines.index("----") + 1 :] if "----" in lines else []
    if len(wanted) == 1 and " values hashing to " in wanted[0]:
        digest = hashlib.md5("".join(f"{value}\n" for value in values).encode()).hexdigest()
        return wanted[0] == f"{len(values)} values hashing to {digest}"
    return values == wanted


def tables_joined(lines):
    tables = FROM.search(sql_of(lines))
    return tables[1].count(",") + 1 if tables else 1


def compare_file(bqlite, path, most_tables, part=0, parts=1):
    """Compares a file. With several parts, each part runs all statements, but only its share of the queries."""
    started = time.monotonic()
    every = [lines for lines in programs.public_records(path) if lines[0].startswith(("statement ", "query "))]
    queries = [number for number, lines in enumerate(every) if lines[0].startswith("query ")]
    others = {number for i, number in enumerate(queries) if i % parts != part}
    every = [lines for number, lines in enumerate(every) if number not in others]
    records = [lines for lines in every if tables_joined(lines) <= most_tables]
    counts, reasons = collections.Counter(), collections.Counter()
    counts["not run"] = len(every) - len(records)
    # The tables that bqlite could not create or change, and why. Queries on them have no right answer.
    broken = {}
    for lines, printed in zip(records, answers(bqlite, path, records)):
        sql = sql_of(lines)
        error = ERROR.match(printed[-1]) if printed else None
        unsupported = UNSUPPORTED.search(printed[-1]) if error else None
        reason = unsupported[1] if unsupported else next((broken[word] for word in WORDS.findall(sql.lower()) if word in broken), None)
        where = f"{path}:\n{sql[:2000]}"
        if lines[0].startswith("query "):
            counts["queries"] += 1
            if reason:
                counts["refused"] += 1
                reasons[reason] += 1
            else:
                # One query wants no rows because sum() stops with an error. SQLite prints the same error.
                stops = bool(error) and "integer overflow" in printed[-1] and lines[-1] == "----"
                check(stops or not error and is_right(lines, printed), "WRONG", where, "\n".join(lines)[-1000:], printed[:20])
                counts["right"] += 1
                counts["right, with rows"] += bool(printed)
            continue
        counts["statements"] += 1
        if reason:
            counts["statements refused"] += 1
            table = CREATED_TABLE.match(sql) or CHANGED_TABLE.match(sql)
            if table:
                broken.setdefault(table[1].lower(), reason)
        else:
            check(bool(error) == lines[0].startswith("statement error"), "a statement must work, or must fail", where, printed)
    return counts, reasons, (time.monotonic() - started, path.relative_to(programs.PUBLIC))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--joins", type=int, default=16, help="run queries on up to this many tables")
    most_tables = parser.parse_args().joins
    started = time.monotonic()
    files = programs.public_files()
    # Alone, one of the slow files would take as long as all others together.
    files.sort(key=lambda path: path.name not in SLOW)
    jobs = [(path, part, SLOW.get(path.name, 1)) for path in files for part in range(SLOW.get(path.name, 1))]
    counts, reasons, times = collections.Counter(), collections.Counter(), []
    with tempfile.TemporaryDirectory() as folder, concurrent.futures.ProcessPoolExecutor() as pool:
        programs.build(pathlib.Path(folder))
        for job in concurrent.futures.as_completed([pool.submit(compare_file, programs.bqlite, path, most_tables, part, parts) for path, part, parts in jobs]):
            more, why, took = job.result()
            times.append(took)
            counts.update(more)
            reasons.update(why)
    total = counts["queries"] + counts["not run"]
    print(f"compare_slt: of {total:,} public queries, {counts['right']:,} right ({counts['right, with rows']:,} of them have rows), 0 wrong, {counts['refused']:,} refused, {counts['not run']:,} not run ({time.monotonic() - started:.0f} s)")
    print(f"  not run {counts['not run']:,}: joins of more than {most_tables} tables. They need block 10, which chooses the order of the tables")
    print("  slowest files:", ", ".join(f"{path} {seconds:.1f} s" for seconds, path in sorted(times, reverse=True)[:4]))
    for reason, count in reasons.most_common():
        print(f"  refused {count:,}: {reason}")
    check(counts["right"] == RIGHT or most_tables != parser.get_default("joins"), f"the number of right answers changed from {RIGHT:,} to {counts['right']:,}. If it grew, write the new number into RIGHT.")


if __name__ == "__main__":
    main()
