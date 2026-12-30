"""Lets several programs, bqlite and the real sqlite3, use one file with a write-ahead log at the same time.
Exits with 1 at the first difference.

Run from the repository root: python3 -I tests/compare_shared.py

Each commit moves an amount from the table `one` to the table `two`, and writes its number into `state` and into `big`.
So a reader that sees half of a commit, or pages of two commits, finds a wrong sum or two different numbers.
"""

import collections
import pathlib
import random
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from programs import bqlite_session, check, run_bqlite, sqlite, sqlite_session

SESSIONS = {"bqlite": bqlite_session, "sqlite3": sqlite_session}
MODES = ["PASSIVE", "FULL", "RESTART", "TRUNCATE"]
TOTAL = 80000
LOOK = "SELECT (SELECT sum(n) FROM one) + (SELECT sum(n) FROM two), (SELECT v FROM state), (SELECT max(n) FROM big);"

seen, counting = collections.Counter(), threading.Lock()


def count(kind, times=1):
    with counting:
        seen[kind] += times


def start_file(db):
    db.parent.mkdir(parents=True)
    # The rows are long enough that each table has several pages.
    sqlite(db, f"""PRAGMA journal_mode = WAL; CREATE TABLE one(id INTEGER PRIMARY KEY, n, filler); CREATE TABLE two(id INTEGER PRIMARY KEY, n, filler);
        CREATE TABLE state(v); CREATE TABLE big(id INTEGER PRIMARY KEY, n, filler); CREATE TABLE extra(x);
        INSERT INTO one SELECT value, 1000, zeroblob(500) FROM generate_series(1, 40); INSERT INTO two SELECT * FROM one; INSERT INTO state VALUES(0);
        INSERT INTO big SELECT value, 0, zeroblob(700) FROM generate_series(1, 1500);""")


def change(rng, grow=""):
    """The two halves of a commit. Some are long, so that the log gets long enough for a checkpoint of its own."""
    amount = rng.randint(1, 9)
    return (f"UPDATE one SET n = n - {amount} WHERE id = {rng.randint(1, 40)};",
            f"UPDATE two SET n = n + {amount} WHERE id = {rng.randint(1, 40)}; UPDATE state SET v = v + 1; {grow}"
            f"UPDATE big SET n = (SELECT v FROM state) WHERE id <= {rng.choices([1, 1500], [10, 1])[0]};")


def open_session(kind, db):
    session = SESSIONS[kind](db)
    if kind == "sqlite3":
        # A sync matters only if the power fails.
        session.run("PRAGMA synchronous = OFF;")
    return session


def outcome(answer):
    """The answer without the words that each program uses for a refusal."""
    if "database is locked" in answer or "another program" in answer:
        return "busy"
    check("rror" not in answer, "a program failed", answer)
    return answer


def last_program(db):
    """Returns what a last bqlite sees. It must delete the log. The sqlite3 of macOS leaves an empty one."""
    lines = run_bqlite(db, LOOK)
    check(not any(db.with_name(db.name + end).exists() for end in ("-wal", "-shm")), "the last program did not delete the log")
    check(sqlite(db, "PRAGMA integrity_check;") == ["ok"], "integrity_check fails")
    return lines[0]


# --- One step at a time: sqlite3 is the judge ---


class Party:
    """Some programs that use one file."""

    def __init__(self, db, kinds):
        self.db, self.kinds = db, kinds
        self.sessions = [self.start(i) for i in range(len(kinds))]

    def start(self, i):
        session = open_session(self.kinds[i], self.db)
        # Now it has the log open. sqlite3 did that already, to run the PRAGMA.
        session.run(LOOK)
        return session

    def step(self, i, sql):
        if sql in ("leave", "kill"):
            getattr(self.sessions[i], sql)()
            self.sessions[i] = self.start(i)
            return ""
        return outcome(self.sessions[i].run(sql))


def story(folder, seed):
    """Plays the same random steps twice: with both kinds of programs, and with sqlite3 only. All answers must be equal:
    the rows, each refusal, and the numbers of each checkpoint. No table grows here, because the two programs then use
    a different number of pages."""
    rng = random.Random(seed)
    kinds = [["bqlite", "sqlite3"], ["bqlite", "sqlite3", "bqlite"], ["sqlite3", "bqlite", "sqlite3"], ["bqlite", "bqlite"]][seed % 4]
    parties = []
    for name, these in (("mixed", kinds), ("sqlite3", ["sqlite3"] * len(kinds))):
        start_file(folder / name / "shared.db")
        parties.append(Party(folder / name / "shared.db", these))
    # The newest commit, and for each program: what it does, the commit that it sees, and the second half of its change.
    newest, doing, sees, rest = 0, ["nothing"] * len(kinds), [None] * len(kinds), [""] * len(kinds)

    def step(i, sql):
        answer, wanted = (party.step(i, sql) for party in parties)
        check(answer == wanted, f"seed {seed}: sqlite3 answers something else than {kinds[i]}, program {i} of {kinds}", sql[:200], f"wanted: {wanted}", f"got: {answer}")
        count("steps")
        return answer

    def look(i):
        """Compares what the program sees with the commit that it must see."""
        answer = step(i, LOOK)
        if sees[i] is None or doing[i] == "nothing":
            sees[i] = newest
        check(answer == f"{TOTAL}|{sees[i]}|{sees[i]}\n", f"seed {seed}: {kinds[i]} does not see commit {sees[i]}", answer)
        if any(doing[j] == "writes" for j in range(len(kinds)) if j != i):
            count("reads while another program wrote")
        if sees[i] < newest:
            count("reads of an older commit")

    for _ in range(STEPS):
        i = rng.randrange(len(kinds))
        if doing[i] == "nothing":
            choice = rng.choices(["look", "begin", "write", "checkpoint", "leave", "kill", "mode"], [4, 8, 6, 4, 1, 1, 1])[0]
        elif doing[i] == "reads":
            choice = rng.choices(["look", "write", "end", "leave", "kill"], [8, 4, 3, 1, 1])[0]
        else:
            choice = rng.choices(["commit", "rollback", "leave", "kill"], [12, 2, 1, 1])[0]
        if choice == "look":
            look(i)
        elif choice == "begin":
            step(i, "BEGIN;")
            doing[i], sees[i] = "reads", None
        elif choice == "write":
            first, second = change(rng)
            alone = doing[i] == "nothing"
            answer = step(i, "BEGIN IMMEDIATE;" if alone else first)
            others = any(state == "writes" for state in doing)
            if answer == "busy":
                count("a second writer refused" if others else "an old snapshot refused")
            else:
                check(not others and (alone or sees[i] in (None, newest)), f"seed {seed}: {kinds[i]} may not write now")
                if alone:
                    step(i, first)
                doing[i], rest[i] = "writes", second
        elif choice == "commit":
            check(step(i, f"{rest[i]} COMMIT;") == "", f"seed {seed}: a commit failed")
            newest += 1
            doing[i] = "nothing"
        elif choice in ("end", "rollback"):
            step(i, "COMMIT;" if choice == "end" else "ROLLBACK;")
            doing[i] = "nothing"
        elif choice == "checkpoint":
            answer = step(i, f"PRAGMA wal_checkpoint({rng.choice(MODES)});")
            count("checkpoints that were stopped" if answer.startswith("1") else "checkpoints")
        elif choice == "mode":
            check(step(i, "PRAGMA journal_mode = DELETE;") == "busy", "the log went away while others use it")
            count("changes of the mode refused")
        else:
            step(i, choice)
            doing[i] = "nothing"
    for party in parties:
        for session in party.sessions:
            session.leave()
        check(last_program(party.db) == f"{TOTAL}|{newest}|{newest}", f"seed {seed}: the file is wrong at the end")
    count("commits", newest)


# --- All at once ---


def crowd(folder, seed):
    """Several programs work as fast as they can. Some are killed at random moments, and the others go on."""
    db = folder / "shared.db"
    start_file(db)
    # A commit whose program was killed before it answered can be there or not.
    sure, open_question = collections.Counter(), collections.Counter()
    began = time.monotonic()

    def work(name, kind, job, number):
        rng = random.Random(f"{seed} {name}")
        newest = 0
        # A busy computer gets more time, until enough has happened. If it does not happen, `main` says so.
        while time.monotonic() < began + SECONDS or (time.monotonic() < began + 60 and any(seen[kind] < ENOUGH for kind in CROWD)):
            session = open_session(kind, db)
            # Half of the programs are killed.
            killer = threading.Timer(rng.uniform(0.01, 0.15), session.process.kill)
            steps_left = rng.randint(5, 60)
            if rng.random() < 0.5:
                steps_left = sys.maxsize
                killer.start()
            while steps_left > 0:
                steps_left -= 1
                steps = JOBS[job](rng)
                results = []
                for sql in steps:
                    answer = session.run_if_alive(sql)
                    results.append(None if answer is None else outcome(answer))
                    if results[-1] in (None, "busy"):
                        break
                if results[-1] is None:
                    count(f"{kind} killed: {job}")
                    if job == "commit" and len(results) == len(steps):
                        open_question[name] += 1
                    break
                if results[-1] == "busy":
                    count(f"{kind} refused: {job}")
                    # Without this, a refused COMMIT or read would leave the transaction open.
                    if len(results) > 1:
                        session.run_if_alive("ROLLBACK;")
                    continue
                count(f"{kind} done: {job}")
                if job == "commit":
                    sure[name] += 1
                if job == "read":
                    looks = [answer.split("|") for answer in results if answer]
                    total, version, rows = looks[0]
                    check(all(other == looks[0] for other in looks), "the state changed inside a transaction", kind, looks)
                    check(int(total) == TOTAL and version == rows.strip(), f"{kind} sees half of a commit", looks)
                    check(int(version) >= newest, f"{kind} sees an older commit than before", newest, looks)
                    newest = int(version)
            killer.cancel()
            session.leave()

    kinds = [("bqlite", "sqlite3"), ("sqlite3", "bqlite")][seed]
    programs.run_together([(work, f"{job} {i}", kind, job, i) for i, (kind, job) in enumerate([
        (kinds[0], "commit"), (kinds[1], "commit"), ("bqlite", "read"), ("sqlite3", "read"), (kinds[0], "checkpoint")])], at_once=5)  # They must meet.
    total, version, rows = map(int, last_program(db).split("|"))
    check(total == TOTAL and version == rows, "there is half of a commit", total, version, rows)
    low, high = sure.total(), sure.total() + open_question.total()
    check(low <= version <= high, "a finished commit is gone, or an unfinished one is there", low, version, high)


JOBS = {
    "commit": lambda rng: ["BEGIN IMMEDIATE;", " ".join(change(rng, f"INSERT INTO extra VALUES(zeroblob({rng.randint(0, 9999)}));")), "COMMIT;"],
    "read": lambda rng: ["BEGIN;", *[LOOK] * rng.randint(2, 5), "COMMIT;"],
    "checkpoint": lambda rng: [f"PRAGMA wal_checkpoint({rng.choice(MODES)});"],
}
# What must happen in the crowd, and how often.
CROWD = [f"{kind} {what}: {job}" for kind in SESSIONS for what in ("done", "killed") for job in JOBS]
ENOUGH = 5
STEPS = 400
SECONDS = 1


def main():
    if programs.CONCURRENT:
        return print("compare_shared: not run. It is about transactions that wait for each other, and tests/compare_transactions.py is about the others.")
    began = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="bqlite-shared-") as name:
        folder = pathlib.Path(name)
        programs.build(folder, syncs=False)
        programs.run_together([(story, folder / f"story-{seed}", seed) for seed in range(6)])
        programs.run_together([(crowd, folder / f"crowd-{seed}", seed) for seed in range(2)])
    # Each of these must happen, or this test shows less than it says.
    often = ["reads while another program wrote", "reads of an older commit", "a second writer refused", "an old snapshot refused", "checkpoints that were stopped", "changes of the mode refused"]
    check(all(seen[kind] >= ENOUGH for kind in often + CROWD), "something almost never happened", dict(seen))
    # Readers do not wait for writers. Only a program that opens, closes, or repairs the log can stop them, for a moment.
    check(seen["bqlite refused: read"] * 100 <= seen["bqlite done: read"], "bqlite refused too many reads", dict(seen))
    print(f"bqlite and sqlite3 share a file with a log: {programs.checks} checks, {time.monotonic() - began:.0f} seconds")
    for kind, times in sorted(seen.items()):
        print(f"  {kind}: {times}")


if __name__ == "__main__":
    main()
