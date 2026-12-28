"""Who waits for a lock that somebody else holds, for how long, and who is refused at once.
Exits with 1 at the first difference.

Run from the repository root: python3 -I tests/compare_waiting.py

The first part plays the same steps with bqlite and sqlite3 in every combination, and with sqlite3 alone. All answers must be
equal, and so must be whether an answer came at once, or only when the time of PRAGMA busy_timeout was over. If it came late,
the script plays the steps again and lets the other program end its transaction in time. Then nobody may be refused.

The second part lets many sessions of `parallel` write at the same time. All of them wait for each other, so all must succeed.
"""

import collections
import concurrent.futures
import pathlib
import random
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from programs import bqlite_session, check, sqlite, sqlite_session

START = {"bqlite": bqlite_session, "sqlite3": sqlite_session}
# In milliseconds. An answer counts as late if it took more than half of the time. No step needs that long, even on a busy computer.
TIMEOUT = 3000
# How long a session has already waited when the others go on, in seconds.
A_WHILE = 0.4

READS = "BEGIN; SELECT count(*) FROM t;"
WRITES = "BEGIN IMMEDIATE; INSERT INTO t VALUES (1);"
MODES = ("PASSIVE", "FULL", "RESTART", "TRUNCATE")

# What the first program does, what the second one does before, and what it wants then. "delete" is a file with a journal.
CASES = [
    (("delete", "wal"), WRITES, "", "INSERT INTO t VALUES (2);"),
    (("delete", "wal"), WRITES, "", "UPDATE t SET x = (SELECT count(*) FROM t);"),
    (("delete", "wal"), WRITES, "", "CREATE TABLE u(x);"),
    (("delete", "wal"), WRITES, "", "BEGIN IMMEDIATE;"),
    # After BEGIN alone, the transaction knows nothing yet.
    (("delete", "wal"), WRITES, "BEGIN;", "INSERT INTO t VALUES (2);"),
    # Now it does.
    (("delete", "wal"), WRITES, READS, "INSERT INTO t VALUES (2);"),
    (("delete", "wal"), WRITES, READS, "SELECT count(*) FROM t; COMMIT;"),
    (("wal",), "INSERT INTO t VALUES (1);", READS, "INSERT INTO t VALUES (2);"),
    (("delete", "wal"), WRITES, "", "SELECT count(*) FROM t;"),
    (("delete", "wal"), WRITES, "", "PRAGMA journal_mode;"),
    (("delete", "wal"), READS, "", "INSERT INTO t VALUES (2);"),
    (("delete", "wal"), READS, "BEGIN; INSERT INTO t VALUES (2);", "COMMIT;"),
    (("delete",), WRITES, "", "PRAGMA journal_mode = WAL;"),
    (("delete",), READS, "", "PRAGMA journal_mode = WAL;"),
    (("wal",), WRITES, "", "PRAGMA journal_mode = DELETE;"),
    (("wal",), READS, "", "PRAGMA journal_mode = DELETE;"),
    (("wal",), "SELECT count(*) FROM t;", "", "PRAGMA journal_mode = DELETE;"),
    *((("delete", "wal"), WRITES, "", f"PRAGMA wal_checkpoint({mode});") for mode in MODES),
    # The reader needs the newest state, or an older one.
    *((("delete", "wal"), READS, "", f"PRAGMA wal_checkpoint({mode});") for mode in MODES),
    *((("wal",), READS, "INSERT INTO t VALUES (2);", f"PRAGMA wal_checkpoint({mode});") for mode in MODES),
]

# Longer stories about the readers of a file with a journal. The writer w, the old reader r, and the new readers n and m take steps.
# With "&", the next step does not wait for the answer, and the step without SQL takes it. n is refused at once, the others wait.
STORIES = {
    "after a COMMIT that was refused, new readers stay out until it is tried again": [
        ("w", "PRAGMA busy_timeout = 0;"), ("r", READS), ("w", "BEGIN; INSERT INTO t VALUES (1);"), ("w", "COMMIT;"), ("n", "SELECT count(*) FROM t;"), ("r", "SELECT count(*) FROM t;"),
        ("w", "SELECT count(*) FROM t;"), ("r", "COMMIT;"), ("n", "SELECT count(*) FROM t;"), ("w", "COMMIT;"), ("n", "SELECT count(*) FROM t;"),
    ],
    "after ROLLBACK, they come back": [
        ("w", "PRAGMA busy_timeout = 0;"), ("r", READS), ("w", "BEGIN; INSERT INTO t VALUES (1);"), ("w", "COMMIT;"), ("w", "ROLLBACK;"), ("n", "SELECT count(*) FROM t;"), ("n", "BEGIN IMMEDIATE;"),
    ],
    "a single statement that was refused leaves no lock behind": [
        ("w", "PRAGMA busy_timeout = 0;"), ("r", READS), ("w", "INSERT INTO t VALUES (1);"), ("n", "SELECT count(*) FROM t;"), ("n", "BEGIN IMMEDIATE;"),
    ],
    "while a COMMIT waits for a reader, new readers wait for the COMMIT, and the old reader may not write": [
        ("r", READS), ("w", "BEGIN; INSERT INTO t VALUES (1);"), ("w&", "COMMIT;"), ("n", "SELECT count(*) FROM t;"), ("m&", "SELECT count(*) FROM t;"), ("r", "INSERT INTO t VALUES (3);"),
        ("r", "SELECT count(*) FROM t;"), ("r", "COMMIT;"), ("w", None), ("m", None),
    ],
}  # fmt: skip

seen = collections.Counter()


def outcome(answer):
    """The answer without the words that each program uses for a refusal."""
    if "database is locked" in answer or "another program" in answer:
        return "refused"
    check("rror" not in answer, "a program failed", answer)
    return answer


class Table:
    """Some programs with one file. Remembers what each of them answered."""

    def __init__(self, db, mode, kinds):
        db.parent.mkdir(parents=True, exist_ok=True)
        sqlite(db, f"PRAGMA journal_mode = {mode}; CREATE TABLE t(x); INSERT INTO t VALUES (0);")
        self.db, self.answers, self.running = db, [], {}
        self.sessions = {name: START[kind](db) for name, kind in kinds.items()}
        for name, session in self.sessions.items():
            # Now each one has the log open, if there is one.
            session.run(f"PRAGMA busy_timeout = {0 if name == 'n' else TIMEOUT}; SELECT count(*) FROM t;")
        self.pool = concurrent.futures.ThreadPoolExecutor(len(kinds))

    def timed(self, name, sql):
        began = time.monotonic()
        answer = outcome(self.sessions[name].run(sql))
        seconds = time.monotonic() - began
        check(seconds < TIMEOUT / 1000 * 3, "a program waited much too long", sql, seconds)
        return answer, "late" if seconds > TIMEOUT / 2000 else "at once"

    def step(self, name, sql):
        if name.endswith("&"):
            self.running[name[0]] = self.pool.submit(self.timed, name[0], sql)
            time.sleep(A_WHILE)
            check(not self.running[name[0]].done(), f"{name[0]} does not wait", self.sessions[name[0]].process.args[0], sql)
        elif sql is None:
            self.answers.append(self.running.pop(name).result()[0])
        else:
            self.answers.append(self.timed(name, sql))

    def end(self):
        for session in self.sessions.values():
            session.leave()
        self.pool.shutdown()
        self.answers.append(sqlite(self.db, "PRAGMA integrity_check; PRAGMA journal_mode; SELECT name FROM sqlite_master; SELECT * FROM t;"))
        return self.answers


def play(db, mode, kinds, steps):
    table = Table(db, mode, kinds)
    for name, sql in steps:
        if sql != "":
            table.step(name, sql)
    return table.end()


def compare(folder, mode, names, steps, title):
    """Plays the steps with all kinds of programs. The first name is the program that the steps are about. Returns the answers."""
    (folder / mode).mkdir(parents=True)
    kinds = [("sqlite3", "sqlite3"), ("bqlite", "sqlite3"), ("sqlite3", "bqlite"), ("bqlite", "bqlite")]
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        wanted, *others = pool.map(lambda pair: play(folder / mode / f"{'-'.join(pair)}.db", mode, dict.fromkeys(names, pair[1]) | {names[0]: pair[0]}, steps), kinds)
    for (first, second), answers in zip(kinds[1:], others):
        wrong = next((i for i, (ours, theirs) in enumerate(zip(answers, wanted)) if ours != theirs), None)
        check(wrong is None, f"{title}, with {mode}: {names[0]} is {first} and the others are {second}", steps[wrong:][:1], f"sqlite3 alone: {wanted[wrong or 0]}", f"answered:      {answers[wrong or 0]}")
    return wanted


def case(folder, mode, number, before, prepare, sql):
    folder = folder / f"case-{number}"
    title = f"{before} And then: {prepare} {sql}"
    # For an old state, the second program must make its commit after the first one began to read.
    steps = [("h", before), ("w", prepare)] if not prepare.startswith("BEGIN; SELECT") else [("w", prepare), ("h", before)]
    held = [*steps, ("w", sql), ("h", "COMMIT;" if before.startswith("BEGIN") else "")]
    answer, when = compare(folder / "held", mode, "wh", held, title)[2 if prepare else 1]
    kind = "waited until the time was over" if when == "late" else "refused at once" if answer == "refused" else "answered at once"
    seen[kind] += 1
    if when == "late":
        answers = compare(folder / "released", mode, "wh", [*steps, ("w&", sql), ("h", "COMMIT;"), ("w", None)], title)
        check(not any("refused" in answer for answer in answers[:-1]), "sqlite3 does not succeed after it waited", title, answers)
        seen["waited and succeeded"] += 1


# --- Many sessions ---


def parallel(db, texts, allowed="no error"):
    """Runs a file for each text at the same time. Nobody may be refused, except with the allowed error. Returns the answers."""
    files = [db.with_name(f"{db.name}-{number}.sql") for number in range(1, len(texts) + 1)]
    for file, text in zip(files, texts):
        file.write_text(text)
    done = subprocess.run([programs.bqlite, "parallel", str(db), *map(str, files)], capture_output=True, text=True, timeout=120, env=programs.settings(db.name))
    errors = [line for line in done.stdout.splitlines() if "error" in line and allowed not in line]
    check(done.returncode in (0, 1) and not errors and not done.stderr, f"{len(errors)} statements were refused in {db.name}", *errors[:3], done.stderr)
    return re.split(r"^--- .*\n", done.stdout, flags=re.M)[1:]


def new_file(folder, name, mode, *statements):
    db = folder / f"{name}-{mode}.db"
    programs.create(db)
    programs.run_bqlite(db, f"PRAGMA journal_mode = {mode}; " + "; ".join(statements) + ";")
    return db


def single_inserts(folder, mode):
    """The rowids say in which order the rows came. Each session must find its own rows in its own order."""
    sessions, rows = 8, 150
    db = new_file(folder, "inserts", mode, "CREATE TABLE t(id INTEGER PRIMARY KEY, session, n)")
    parallel(db, ["".join(f"INSERT INTO t(session, n) VALUES ({session}, {n});\n" for n in range(rows)) for session in range(sessions)])
    found = [tuple(map(int, line.split("|"))) for line in sqlite(db, "SELECT session, n FROM t ORDER BY id")]
    check(len(found) == sessions * rows, "rows are missing", len(found))
    for session in range(sessions):
        check([n for other, n in found if other == session] == [*range(rows)], f"the rows of session {session} are not in their order")
    check(sqlite(db, "PRAGMA integrity_check") == ["ok"], "integrity_check fails")
    seen["single INSERTs from 8 sessions"] += len(found)


def settings(folder):
    """The time that a session has at the start, and what the pragma prints and remembers."""
    db = new_file(folder, "settings", "DELETE", "CREATE TABLE t(a)")
    changes = "".join(f"PRAGMA busy_timeout = {time}; PRAGMA busy_timeout;\n" for time in (70, 0, 2147483647, 2147483648, -5, "0x10", "+12")) + "PRAGMA busy_timeout(30);\n"
    ask = "PRAGMA busy_timeout;\n" + changes
    expected = sqlite(db, ask)
    check(programs.run_bqlite(db, ask) == expected, "the times are different", expected)
    check(expected[0] == "0", "sqlite3 waits by itself", expected)
    # Each session of `parallel` has a thread, so there it waits by itself.
    for answer in parallel(db, [ask, ask]):
        check(answer.splitlines() == ["5000", *expected[1:]], "the times are different", answer)


def single_updates(folder, mode):
    """After the first ones, nobody parses these statements any more, because they share a plan. They must still know that they write."""
    db = new_file(folder, "updates", mode, "CREATE TABLE t(id INTEGER PRIMARY KEY, b)", "INSERT INTO t VALUES (1, 0), (2, 0), (3, 0), (4, 0)")
    parallel(db, ["".join(f"UPDATE t SET b = {n} WHERE id = {session};\n" for n in range(1, 401)) for session in range(1, 5)])
    check(sqlite(db, "SELECT * FROM t; PRAGMA integrity_check;") == ["1|400", "2|400", "3|400", "4|400", "ok"], "updates are lost")
    seen["single UPDATEs from 4 sessions"] += 1600


def every_kind(folder, mode, seed):
    """All kinds of writers add 1 to one row, and readers look at it. No addition may be lost, and nobody may see an older state than before."""
    rng = random.Random(f"every kind {seed}")
    db = new_file(folder, f"kinds-{seed}", mode, "CREATE TABLE t(id INTEGER PRIMARY KEY, b)", "INSERT INTO t VALUES (1, 0)", "CREATE TABLE notes(session, n)")
    add = "UPDATE t SET b = b + 1 WHERE id = 1"
    kinds = {
        "alone": f"{add};",
        "immediate": f"BEGIN IMMEDIATE; SELECT b FROM t; {add}; COMMIT;",
        "deferred": f"BEGIN; {add}; SELECT b FROM t; COMMIT;",
        "rollback": f"BEGIN IMMEDIATE; {add}; ROLLBACK;",
        "read": "SELECT b FROM t;",
        "wrong": "INSERT OR IGNORE INTO t VALUES (1, 1);",
    }
    if mode == "WAL":
        # These read nothing that others change. But one can fail if a writer began before the second session was open.
        kinds |= {"concurrent": "BEGIN CONCURRENT; INSERT INTO notes VALUES (1, 1); COMMIT;", "checkpoint": "BEGIN; COMMIT; PRAGMA wal_checkpoint(TRUNCATE);"}
    plans = [rng.choices([*kinds], k=60) for _ in range(8)]
    again = "somebody else changed the file after"
    answers = parallel(db, ["\n".join(kinds[kind] for kind in plan) for plan in plans], again)
    for answer in answers:
        looks = [int(line) for line in answer.splitlines() if "|" not in line and again not in line]
        check(looks == sorted(looks), "a session saw an older state than before", looks)
    count = lambda *names: sum(plan.count(name) for plan in plans for name in names)
    check(sqlite(db, "SELECT b, (SELECT count(*) FROM notes) FROM t; PRAGMA integrity_check;") == [f"{count('alone', 'immediate', 'deferred')}|{count('concurrent') - str(answers).count(again)}", "ok"], "additions are lost")
    seen["transactions of every kind from 8 sessions"] += 480


def main():
    if programs.IN_WAL_MODE:
        return print("compare_waiting: not run. It chooses the journal mode and the kind of each transaction itself.")
    began = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="bqlite-waiting-") as name:
        folder = pathlib.Path(name)
        programs.build(folder, syncs=False)
        jobs = [(case, folder, mode, number, *rest) for number, (modes, *rest) in enumerate(CASES) for mode in modes]
        jobs += [(compare, folder / f"story-{number}", "delete", "wrnm", steps, title) for number, (title, steps) in enumerate(STORIES.items())]
        jobs += [(job, folder, mode) for job in (single_inserts, single_updates) for mode in ("DELETE", "WAL")]
        jobs += [(settings, folder)]
        jobs += [(every_kind, folder, mode, seed) for mode in ("DELETE", "WAL") for seed in range(4)]
        # Most of them only wait.
        with concurrent.futures.ThreadPoolExecutor(24) as pool:
            for job in [pool.submit(*job) for job in jobs]:
                job.result()
    check(all(seen[kind] > 5 for kind in ("waited until the time was over", "refused at once", "answered at once")), "one kind of answer is missing", dict(seen))
    print(f"bqlite and sqlite3 wait for the same locks: {programs.checks} checks, {time.monotonic() - began:.0f} seconds")
    for kind, times in sorted(seen.items()):
        print(f"  {kind}: {times}")


if __name__ == "__main__":
    main()
