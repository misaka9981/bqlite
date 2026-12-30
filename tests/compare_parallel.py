"""`bqlite parallel` from the outside: what it prints, what is left when it is killed, whether sqlite3 gets its turn next to it, and how
long the log gets.
Whether the results are right is the question of compare_transactions.py.

  python3 -I tests/compare_parallel.py [NUMBER OF KILLS]
"""

import pathlib
import random
import re
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from programs import check, run_together

KILLS = 20
KILLS_OF_ONE_FILE = 10
WRITERS = 8
# One transaction of each kind of writer.
KINDS = {"concurrent": "BEGIN CONCURRENT;\n{};\nCOMMIT;", "immediate": "BEGIN IMMEDIATE;\n{};\nCOMMIT;", "alone": "{};"}
MADE = re.compile(r"\* \d+: no transaction\. The last one saw commit \d+ and made commit (\d+)\. Its sync saved \d+\n")


def new_file(folder, name, *statements):
    """A file with a log."""
    db = folder / name
    programs.create(db)
    programs.use_wal(db, always=True)
    programs.run_bqlite(db, "".join(f"{sql};\n" for sql in statements))
    return db


def write_files(db, texts):
    files = [db.with_name(f"{db.name}-{number}.sql") for number in range(1, len(texts) + 1)]
    for file, text in zip(files, texts):
        file.write_text(text)
    return files


def parallel(db, files):
    """Runs the files. Returns what was printed for each one, and the exit status."""
    done = subprocess.run([programs.bqlite, "parallel", str(db), *map(str, files)], capture_output=True, timeout=120)
    check(done.stderr == b"", "parallel prints everything to its standard output", done.stderr.decode())
    parts = re.split(r"^--- (.*)\n", done.stdout.decode(), flags=re.M)
    check(parts[0] == "" and parts[1::2] == [str(file) for file in files], "parallel does not print one header line for each file", parts)
    return parts[2::2], done.returncode


def log_is_gone(db):
    return not any(db.with_name(db.name + end).exists() for end in ("-wal", "-shm"))


# --- What it prints ---


def check_output(folder):
    db = new_file(folder, "output.db", "CREATE TABLE t(x)", "INSERT INTO t VALUES (1), (2), (NULL)")
    # The first file takes the longest, and its rows still come first.
    slow = "SELECT count(*) FROM t a, t b, t c, t d, t e, t f, t g, t h, t i;\n"
    texts = [slow + "SELECT 'end of file 1';\n", "SELECT x FROM t;\nSELECT y FROM t;\n.nullvalue NULL\nSELECT x FROM t", "", "INSERT INTO t VALUES (3);\n.session 2\n", "BEGIN;"]
    files = write_files(db, texts)
    answers, status = parallel(db, [*files, folder / "nothing.sql"])
    check(answers[0] == "19683\nend of file 1\n" or answers[0] == "262144\nend of file 1\n", "wrong rows for file 1", answers[0])
    first, second = answers[1].split("error near line 2: ")
    check(first in ("1\n2\n\n", "1\n2\n\n3\n") and second.split("\n", 1)[1] in ("1\n2\nNULL\n", "1\n2\nNULL\n3\n"), "the error is not where it happened", answers[1])
    check(answers[2] == "", "an empty file prints something", answers[2])
    check("each file is one session" in answers[3], "a file could change its session", answers[3])
    check("the open transaction was rolled back" in answers[4], "nobody says that a transaction was open", answers[4])
    check("cannot read" in answers[5], "a missing file is not an error", answers[5])
    check(status == 1, "the exit status hides an error", status)
    # Without errors, the answers are those of the shell.
    texts = ["SELECT x, x + 1 FROM t WHERE x > 1;\n", ".nullvalue -\nSELECT * FROM t ORDER BY x DESC;\nEXPLAIN SELECT * FROM t;"]
    answers, status = parallel(db, write_files(db, texts))
    check(answers == [programs.shell(db, text)[0].decode() for text in texts] and status == 0, "parallel and shell print other rows", answers, status)
    # With .output, the answers are in the file at once.
    kept = folder / "kept.txt"
    answers, _ = parallel(db, write_files(db, [f"SELECT 1;\n.output {kept}\nSELECT 2;\nSELECT nothing;\n.output\nSELECT 3;"]))
    check(answers == ["1\n3\n"] and kept.read_text().startswith("2\nerror near line 4: "), ".output does not keep the answers", answers, kept.read_text())


# --- Sessions that come and go ---


def check_closing(folder, number):
    """Short files, so that some sessions open the log while others leave it or remove it. The last one must remove it."""
    rng = random.Random(f"closing {number}")
    db = new_file(folder, f"closing-{number}.db", "CREATE TABLE t(x)")
    rows = 0
    for _ in range(60):
        # With two sessions, the second one often begins while the first one removes the log.
        counts = [rng.choice([0, 0, 0, 1]) for _ in range(rng.choice([2, 2, 8]))]
        # The lines at the start of a file do nothing, but they take up to 10 milliseconds. The last line opens the log in any case.
        files = write_files(db, [".nullvalue X\n" * rng.randint(0, 100000) + "BEGIN CONCURRENT;\nINSERT INTO t VALUES (1);\nCOMMIT;\n" * count + "SELECT 1 FROM t WHERE 0;" for count in counts])
        rows += sum(counts)
        answers, status = parallel(db, files)
        check(status == 0 and not any(answers), "sessions of one program disturb each other", *answers)
        check(log_is_gone(db), "all sessions are closed, and the log is still there")
        check(programs.run_bqlite(db, "SELECT count(*) FROM t;") == [str(rows)], f"there should be {rows} rows")


# --- Kill ---


def check_kills(folder, number, kills):
    """Kills the program in the middle of its commits, again and again with the same file. Each commit adds one row, some of
    them by a statement without BEGIN. So the rows say how many commits are left, and each answer says which number its commit had.
    Returns how many commits had no answer yet."""
    rng = random.Random(f"kill {number}")
    db = new_file(folder, f"kill-{number}.db", "CREATE TABLE t(id INTEGER PRIMARY KEY, x)")
    before, unanswered = set(), 0
    for round in range(kills):
        sessions = rng.randint(4, 8)
        ids = [[(round * 1000 + i) * 10 + session for i in range(1000)] for session in range(sessions)]
        answers = [folder / f"kill-{number}-{session}.txt" for session in range(sessions)]
        files = write_files(db, [f".output {answer}\n" + "".join(KINDS[rng.choice(["concurrent", "alone"])].format(f"INSERT INTO t VALUES ({id}, '{'x' * rng.choice([1, 100, 3000])}')") + "\n.sessions\n" for id in rows) for answer, rows in zip(answers, ids)])
        for answer in answers:
            answer.write_text("")
        # Half of the time, the log starts again every few commits.
        settings = programs.settings(db.name, log=rng.choice(["", "20"]))
        process = subprocess.Popen([programs.bqlite, "parallel", str(db), *map(str, files)], stdout=subprocess.DEVNULL, env=settings)
        while not any(answer.stat().st_size for answer in answers) and process.poll() is None:
            time.sleep(0.001)
        time.sleep(rng.random() * 0.08)
        check(process.poll() is None, "the program ended before it was killed")
        process.kill()
        process.wait()

        if rng.random() < 0.5:
            check(programs.run_bqlite(db, "SELECT count(*) > 0 FROM t;") == ["1"], "bqlite cannot read the file after a kill")
        with sqlite3.connect(db) as file:
            left = {row[0] for row in file.execute("SELECT id FROM t")}
            check(file.execute("PRAGMA integrity_check").fetchall() == [("ok",)], f"integrity_check fails after kill {round} of {db}")
        file.close()
        check(before <= left, "commits from before the start of the program are gone")
        numbers = []
        for answer, rows in zip(answers, ids):
            text = answer.read_text()
            made = [int(commit) for commit in MADE.findall(text)]
            check("error" not in text and len(made) >= text.count("\n"), "a commit failed without a reason", text[-500:])
            found = [id in left for id in rows]
            count = found.index(False)
            check(count >= len(made), f"{len(made)} commits were answered, and {count} are left")
            check(count <= len(made) + 1 and not any(found[count:]), "the commits of a session are not left in their order", count, len(made))
            numbers += made
        commits = len(left) - len(before)
        # A commit that is left in spite of a missing one before it would have a number that is too high.
        check(len(set(numbers)) == len(numbers) and max(numbers) <= commits, f"{commits} commits are left, but commit {max(numbers)} was answered")
        unanswered += commits - len(numbers)
        before = left
    return unanswered


# --- Another program ---


def check_other_program(folder, name, has_log, kinds, transactions):
    """sqlite3 waits at most 5 seconds for the lock while the sessions write all the time, and everybody waits for everybody. The
    sessions of bqlite have the kinds in turn. If there is a log, both programs start it again and again, also while sqlite3 reads.
    Returns what happened."""
    db = new_file(folder, f"other-{name}.db", *(f"CREATE TABLE t{number}(x)" for number in range(WRITERS + 1)))
    if not has_log:
        programs.run_bqlite(db, "PRAGMA journal_mode = DELETE;")
    texts = ["".join(KINDS[kinds[number % len(kinds)]].format(f"INSERT INTO t{number} VALUES ({i})") + "\n" for i in range(transactions)) for number in range(1, WRITERS + 1)]
    process = subprocess.Popen([programs.bqlite, "parallel", str(db), *map(str, write_files(db, texts))], stdout=subprocess.PIPE, text=True, env=programs.settings(db.name, log="20"))
    time.sleep(0.2)
    other, reader = (sqlite3.connect(db, isolation_level=None, timeout=5) for _ in range(2))
    longest, turns = 0, 0
    everything = "SELECT " + ", ".join(f"(SELECT count(*) FROM t{number})" for number in range(WRITERS + 1))
    while process.poll() is None:
        started = time.monotonic()
        try:
            other.execute("INSERT INTO t0 VALUES (1)")
        except sqlite3.OperationalError as e:
            process.kill()
            check(False, f"sqlite3 did not get the lock in {time.monotonic() - started:.1f} seconds next to {name}", e)
        longest, turns = max(longest, time.monotonic() - started), turns + 1
        if has_log:
            reader.execute("BEGIN")
            seen = reader.execute(everything).fetchall()
        time.sleep(0.3)
        if has_log:
            check(reader.execute(everything).fetchall() == seen, "what sqlite3 reads changes inside a transaction")
            reader.execute("COMMIT")
            other.execute(f"PRAGMA wal_checkpoint({['PASSIVE', 'FULL', 'RESTART', 'TRUNCATE'][turns % 4]})").fetchall()
    answers = process.communicate()[0]
    # Only a transaction that began before a commit of sqlite3 can fail.
    known = "somebody else changed the file after"
    wrong = [line for line in answers.splitlines() if "error" in line and known not in line]
    failed = answers.count(known)
    check(not wrong and failed <= turns * WRITERS * ("concurrent" in kinds), f"commits failed next to {name}, but not because of the {turns} commits of sqlite3", *wrong[:3])
    rows = other.execute("SELECT " + " + ".join(f"(SELECT count(*) FROM t{number})" for number in range(1, WRITERS + 1))).fetchone()[0]
    check(rows == WRITERS * transactions - failed, "commits of bqlite are missing", rows, failed)
    check(other.execute("SELECT count(*) FROM t0").fetchone() == (turns,) and other.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "the commits of sqlite3 are not there")
    other.close()
    reader.close()
    check(turns > 1, "sqlite3 tried only once")
    return f"next to {WRITERS} busy sessions with {name}, sqlite3 made {turns} commits and waited at most {longest:.1f} seconds"


# --- The size of the log ---

LOG_LIMIT = 16_000_000
# Each of these changes the ten rows of its session, which are on ten pages.
CHANGE = "UPDATE t SET n = n + 1 WHERE id BETWEEN {0}1 AND {0}9 + 1"
READ = "SELECT sum(n) FROM t WHERE id < 25;"
MIXES = {
    "INSERT and UPDATE alone": ["alone"],
    "BEGIN CONCURRENT": ["concurrent"],
    "all kinds of transactions and short reads": ["concurrent", "alone", "immediate", "read", "alone", "concurrent", "read"],
}


def log_size(db):
    try:
        return db.with_name(db.name + "-wal").stat().st_size
    except FileNotFoundError:  # No session has opened it yet, or the last one removed it.
        return 0


def start_writers(folder, name, kinds, transactions, first=""):
    """A table of 3,000 bytes in each row, so each page has one. One session after another gets a kind. `first` is what session 1 does
    before that. It can take seconds on a busy disk, so the others get more patience."""
    db = new_file(folder, f"{name}.db", "CREATE TABLE t(id INTEGER PRIMARY KEY, n, filler)", "CREATE TABLE added(x)", "CREATE TABLE big(id INTEGER PRIMARY KEY, filler)",
                  *(f"INSERT INTO t VALUES ({id}, 0, '{'x' * 3000}')" for id in range(1, 91)))
    texts, patience = [], "PRAGMA busy_timeout = 60000;\n" if first else ""
    for number in range(WRITERS):
        kind = kinds[number % len(kinds)]
        change = KINDS.get(kind, READ).format(CHANGE.format(number or ""))
        texts.append(patience + (first if number == 1 else "") + (change + "\n") * transactions)
    process = subprocess.Popen([programs.bqlite, "parallel", str(db), *map(str, write_files(db, texts))], stdout=subprocess.PIPE, text=True)
    return db, process


def finish_writers(db, process, kinds, transactions, started):
    """Waits for the end, and looks whether all commits are there. Returns the commits per second."""
    answers = process.communicate()[0]
    seconds = time.monotonic() - started
    check(process.returncode == 0 and "error" not in answers, "a transaction was refused because the log is long", [line for line in answers.splitlines() if "error" in line][:3])
    writers = [number for number in range(WRITERS) if kinds[number % len(kinds)] != "read"]
    check(programs.sqlite(db, "SELECT DISTINCT n FROM t WHERE n > 0; SELECT count(*) FROM t WHERE n > 0; PRAGMA integrity_check;") == [str(transactions), str(10 * len(writers)), "ok"], "commits are missing")
    return len(writers) * transactions / seconds


def check_log_size(folder, name):
    """The sessions never pause, and the log stays below the limit all the time."""
    kinds, transactions = MIXES[name], 150
    started = time.monotonic()
    db, process = start_writers(folder, f"size-{len(name)}", kinds, transactions)
    largest = 0
    while process.poll() is None:
        largest = max(largest, log_size(db))
        check(largest < LOG_LIMIT, f"the log is too long next to {WRITERS} sessions with {name}", largest)
        time.sleep(0.002)
    speed = finish_writers(db, process, kinds, transactions, started)
    return f"{WRITERS} sessions with {name}: the log had at most {largest / 1e6:.1f} MB, and there were {speed:,.0f} commits per second"


def wait_for_size(db, process, is_right, what):
    started = time.monotonic()
    while not is_right(size := log_size(db)):
        check(process.poll() is None, f"the sessions were done before the log was {what}", size)
        time.sleep(0.002)
    return time.monotonic() - started


def check_long_log(folder, reads):
    """A long read of sqlite3, or one large transaction, may make the log longer than the limit. When it is over, the file is small
    again before the sessions are done. On a busy disk that can take seconds, because all pages must be copied first."""
    kinds, transactions = MIXES["all kinds of transactions and short reads"], 500
    name = "a long read" if reads else "a large transaction"
    # 6,000 rows of 3,000 bytes, one on each page.
    large = "BEGIN IMMEDIATE;\nINSERT INTO big SELECT NULL, a.filler FROM t a, t b LIMIT 6000;\nCOMMIT;\n"
    started = time.monotonic()
    db, process = start_writers(folder, "read" if reads else "large", kinds, transactions, "" if reads else large)
    if reads:
        reader = sqlite3.connect(db, isolation_level=None)
        reader.execute("BEGIN")
        seen = reader.execute("SELECT * FROM t").fetchall()
    wait_for_size(db, process, lambda size: size > LOG_LIMIT, f"long next to {name}")
    if reads:
        check(reader.execute("SELECT * FROM t").fetchall() == seen, "a long read lost its snapshot")
        reader.execute("COMMIT")
    seconds = wait_for_size(db, process, lambda size: size < LOG_LIMIT, f"small again after {name}")
    if reads:
        reader.close()
    finish_writers(db, process, kinds, transactions, started)
    return f"after {name}, the log was below {LOG_LIMIT / 1e6:.0f} MB again in {seconds:.2f} seconds"


def main():
    started = time.monotonic()
    kills = int(sys.argv[1]) if len(sys.argv) > 1 else KILLS
    with tempfile.TemporaryDirectory(prefix="bqlite-parallel-") as name:
        folder = pathlib.Path(name)
        programs.build(folder)
        others = [
            (check_other_program, folder, "BEGIN CONCURRENT", True, ["concurrent"], 200),
            (check_other_program, folder, "all kinds of transactions", True, ["concurrent", "alone", "immediate"], 80),
            (check_other_program, folder, "a journal", False, ["alone", "immediate"], 15),
            *((check_log_size, folder, name) for name in MIXES),
            (check_long_log, folder, True),
            (check_long_log, folder, False),
        ]
        jobs = [*others, (check_output, folder), *((check_closing, folder, number) for number in range(2))]
        done = run_together([*jobs, *((check_kills, folder, number, KILLS_OF_ONE_FILE) for number in range(kills // KILLS_OF_ONE_FILE))], at_once=6)  # Mostly they wait for the disk.
    unanswered = sum(done[len(jobs) :])
    check(unanswered, "no kill came between a commit and its answer")
    print(f"compare_parallel: {programs.checks} checks, {time.monotonic() - started:.0f} seconds")
    print(f"  {kills} times killed: all answered commits are left, and {unanswered} that had no answer yet")
    for line in done[: len(others)]:
        print(f"  {line}")


if __name__ == "__main__":
    main()
