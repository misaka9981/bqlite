"""`bqlite jobs` next to the real sqlite3: is no job lost, and does SQL of a job count exactly once?

The programs of the workers are small shell scripts that write into a file which job they run, which try this is, and for which worker. While
sqlite3 adds jobs, workers are killed at random moments. A power loss at each step is in src/jobs/queue_tests.blood.

  python3 -I tests/compare_jobs.py [NUMBER OF KILLS]
"""

import collections
import contextlib
import os
import pathlib
import random
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from programs import check, run_together

KILLS = 20
# With this many milliseconds in an hour, a second of a hold, a delay, or a retry has 20 ms, and a hold has 600.
HOUR = 72000
NAMES = "id queue body key due tries state worker error".split()


def settings(hour):
    return {**os.environ, "BQLITE_TEST_HOUR": str(hour)}


def jobs(*words, hour="", status=0):
    """Runs a command that ends by itself, and returns what it printed and its errors."""
    done = subprocess.run([programs.bqlite, "jobs", *map(str, words)], capture_output=True, env=settings(hour), timeout=30)
    out, errors = done.stdout.decode(), done.stderr.decode()
    check(done.returncode == status, f"bqlite jobs {' '.join(map(str, words))[:200]}: the status is {done.returncode} and not {status}", out, errors)
    return out, errors


@contextlib.contextmanager
def opened(db):
    """A connection of sqlite3 that waits for others. It has no syncs, as bqlite in `programs.build`."""
    file = sqlite3.connect(db, isolation_level=None, timeout=20)
    with contextlib.closing(file):
        file.execute("PRAGMA synchronous = OFF")
        yield file


def ask(db, sql):
    with opened(db) as file:
        return file.execute(sql).fetchall()


def new_file(folder, name, *statements, mode="WAL"):
    """A database with an empty table `jobs`."""
    db = folder / name
    programs.create(db)
    ask(db, f"PRAGMA journal_mode = {mode}")
    jobs("add", db, "first", "")
    for sql in ("DELETE FROM jobs", *statements):
        ask(db, sql)
    return db


def wait_for(is_done, what, *details, limit=20):
    end = time.monotonic() + limit
    while not is_done():
        if time.monotonic() > end:
            check(False, f"this takes too long: {what}", *(detail() for detail in details))
        time.sleep(0.005)


def begin(file):
    """Waits for the lock of writers. sqlite3 itself would sleep for up to 100 ms between two tries, and next to busy workers that is long."""
    file.execute("PRAGMA busy_timeout = 0")
    while True:
        try:
            file.execute("BEGIN IMMEDIATE")
            break
        except sqlite3.OperationalError:
            time.sleep(0.001)
    # With a journal, the COMMIT must wait until nobody reads.
    file.execute("PRAGMA busy_timeout = 20000")


def is_running(process):
    try:
        os.kill(process, 0)
        return True
    except ProcessLookupError:
        return False


def shell(script, *arguments):
    """The words that start this script of the shell. It finds the arguments in $1, $2, and so on."""
    return ["/bin/sh", "-c", script, "sh", *map(str, arguments)]


class Worker:
    """A running `bqlite jobs work`."""

    def __init__(self, db, queue, *words, hour=HOUR):
        self.errors = db.with_name(f"{db.name}.{queue}.{random.getrandbits(40)}.err")
        with self.errors.open("wb") as errors:
            self.process = programs.start([programs.bqlite, "jobs", "work", str(db), queue, *map(str, words)], stdout=errors, stderr=errors, env=settings(hour))
        wait_for(lambda: "working on" in self.said() or self.process.poll() is not None, "a worker starts")

    def said(self):
        return self.errors.read_text()

    def send(self, number):
        os.kill(self.process.pid, number)

    def end(self, number=signal.SIGINT):
        """Stops the worker, or waits for one that stops itself, and returns what it said."""
        if number:
            self.send(number)
        try:
            status = self.process.wait(20)
        except subprocess.TimeoutExpired:
            status = "it still runs"
        check(status == 0, "a worker does not end with status 0", status, self.said())
        return self.said()


# --- Kills ---

# A body is a number and how long the program takes. $1 is the file for all runs.
NOTE = 'read number pause; echo "$BQLITE_JOB $BQLITE_TRY $PPID $number" >> "$1"; sleep $pause'
AS_SQL = f"""{NOTE}; echo "INSERT INTO done(number) VALUES ($number); UPDATE total SET n = n + 1;" """


def add_jobs(db, count, numbers):
    """Each job comes together with a row that belongs to it. Every fifth transaction is rolled back, so there must be no such job."""
    rng = random.Random(count)
    with opened(db) as file:
        for number in range(count):
            begin(file)
            file.execute("INSERT INTO orders VALUES (?)", (number,))
            for queue in ("mail", "totals"):
                file.execute("INSERT INTO jobs(queue, body) VALUES (?, ?)", (queue, f"{number} {rng.choice([0, 0, 0.01, 0.05])}"))
            file.execute("ROLLBACK" if number % 5 == 4 else "COMMIT")
            if number % 5 != 4:
                numbers.append(number)


def check_kills(folder, mode, kills):
    """Two workers of each queue, one of them with two threads. Any of them can be killed at any time."""
    rng = random.Random(kills)
    db = new_file(folder, f"kills-{mode}.db", "CREATE TABLE orders(number)", "CREATE TABLE done(number)", "CREATE TABLE total(n)", "INSERT INTO total VALUES (0)", mode=mode)
    runs = {queue: folder / f"kills-{mode}.{queue}" for queue in ("mail", "totals")}
    kinds = [("mail", "--jobs", 2, *shell(NOTE, runs["mail"])), ("mail", *shell(NOTE, runs["mail"])), ("totals", "--sql", "--jobs", 2, *shell(AS_SQL, runs["totals"])), ("totals", "--sql", *shell(AS_SQL, runs["totals"]))]
    numbers, killed, said = [], set(), ""
    adder = threading.Thread(target=add_jobs, args=(db, kills * 10, numbers), daemon=True)
    workers = [Worker(db, *kind) for kind in kinds]
    adder.start()
    for _ in range(kills):
        time.sleep(rng.random() * 0.1)
        at = rng.randrange(len(kinds))
        workers[at].process.kill()
        workers[at].process.wait()
        killed.add(workers[at].process.pid)
        said += workers[at].said()
        workers[at] = Worker(db, *kinds[at])
    adder.join()
    wait_for(lambda: ask(db, "SELECT count(*) FROM jobs") == [(0,)], "all jobs are done", lambda: ask(db, "SELECT * FROM jobs LIMIT 5"), lambda: [worker.said()[-500:] for worker in workers])
    said += "".join(worker.end() for worker in workers)
    check(ask(db, "PRAGMA integrity_check") == [("ok",)], "sqlite3 finds damage after the kills")

    # A worker that cannot hold a job says so. On a busy computer, that can happen without a kill.
    again, lost = 0, said.count("It can run twice")
    for queue, path in runs.items():
        tries = collections.defaultdict(list)
        for job, attempt, worker, number in map(str.split, path.read_text().splitlines()):
            tries[int(number)].append((int(attempt), int(worker)))
        check(sorted(tries) == numbers, f"some jobs of {queue} never ran, or ran without their row", set(numbers) ^ set(tries))
        for number, found in tries.items():
            check(len({attempt for attempt, _ in found}) == len(found), "two workers had one job at the same time", queue, number, found)
            # The parent of a program is 1 if its worker was killed before the shell looked.
            lost -= sum(worker not in killed and worker != 1 for _, worker in sorted(found)[:-1])
            again += len(found) - 1
    check(lost >= 0, "a job ran again although its worker was not killed", lost)
    check(sorted(number for number, in ask(db, "SELECT number FROM done")) == numbers and ask(db, "SELECT n FROM total") == [(len(numbers),)], "the SQL of a job did not count exactly once")
    return f"{kills} kills, {mode}: {len(numbers) * 2} jobs are done, {again} programs ran again"


# --- Fixed cases ---


def check_wake(folder):
    """A commit of sqlite3 wakes a worker, and so does the time of a job."""
    longest = 0
    for mode in ("WAL", "DELETE"):
        db, out = new_file(folder, f"wake-{mode}.db", mode=mode), folder / f"wake-{mode}.out"
        worker = Worker(db, "q", *shell('cat >> "$1"', out))
        for number in range(3):
            time.sleep(0.15)
            subprocess.run([*programs.SQLITE, str(db), f"INSERT INTO jobs(queue, body) VALUES ('q', '{number}')"], check=True)
            began = time.monotonic()
            wait_for(lambda: out.exists() and out.read_text().endswith(str(number)), "a worker wakes")
            longest = max(longest, time.monotonic() - began)
        began = time.time()
        jobs("add", db, "q", "late", "--delay", "20s", hour=HOUR)
        wait_for(lambda: out.read_text().endswith("late"), "a job with a delay runs")
        check(0.4 <= time.time() - began < 1.4, "a job with a delay runs at the wrong time", time.time() - began)
        worker.end()
    check(longest < 1, "a worker wakes too late", longest)
    return f"a worker started its program at most {longest * 1000:.0f} ms after a commit of sqlite3"


def check_first_job(folder):
    """A worker can start before there is a table. A journal and a file of `bqlite create` are enough."""
    db, out = folder / "first.db", folder / "first.out"
    programs.create(db)
    worker = Worker(db, "q", *shell('cat > "$1"', out))
    check(jobs("list", db) == ("there are no jobs\n", ""), "list without a table")
    jobs("add", db, "q", "x")
    wait_for(lambda: out.exists() and out.read_text() == "x", "the first job runs")
    worker.end()


def check_add_and_list(folder):
    db = new_file(folder, "add.db")
    before = time.time()
    check(jobs("add", db, "q", "it's\n\"é\" 日本", "--key", "k'1") == ("job 1 waits in q\n", ""), "add")
    check(jobs("add", db, "q", "other", "--key", "k'1") == ("job 1 of q has this key and is not done yet, so there is no new one\n", ""), "the same key again")
    jobs("add", db, "r", "x", "--key", "k'1", "--delay", "2h")
    ask(db, "INSERT INTO jobs(queue, body) VALUES ('q', 'plain')")
    rows = [dict(zip(NAMES, row)) for row in ask(db, f"SELECT {', '.join(NAMES)} FROM jobs ORDER BY id")]
    check([(row["queue"], row["body"], row["key"], row["tries"], row["state"], row["worker"], row["error"]) for row in rows] == [("q", "it's\n\"é\" 日本", "k'1", 0, "waiting", None, None), ("r", "x", "k'1", 0, "waiting", None, None), ("q", "plain", None, 0, "waiting", None, None)], "the rows of add", rows)
    check(all(before - 1.01 <= row["due"] - late <= time.time() + 0.01 for row, late in zip(rows, (0, 7200, 0))), "the times of add", before, rows)
    with contextlib.suppress(sqlite3.IntegrityError):
        ask(db, "INSERT INTO jobs(queue, key) VALUES ('q', 'k''1')")
        check(False, "sqlite3 can add the same key twice")

    # While the job runs, its key is taken. After its end, it is free. The program gets the body and three variables, and no shell reads its words.
    run = 'cat; printf " %s" "$BQLITE_QUEUE" "$BQLITE_JOB" "$BQLITE_TRY" "$2"; "$1" jobs add "$3" q again --key "k\'1"'
    out, errors = jobs("work", db, "r", "--once", "true")
    check((out, "0 jobs done" in errors) == ("", True), "a job ran before its time", errors)
    ask(db, "DELETE FROM jobs WHERE id = 3")
    out, _ = jobs("work", db, "q", "--once", *shell(run, programs.bqlite, "$HOME; *", db))
    check(out == "it's\n\"é\" 日本 q 1 1 $HOME; *job 1 of q has this key and is not done yet, so there is no new one\n", "what a program gets", out)
    check(jobs("add", db, "q", "new", "--key", "k'1")[0].endswith("waits in q\n"), "a key is not free after its job")

    ask(db, "UPDATE jobs SET state = 'dead', error = 'no' || char(10) || 'way' WHERE queue = 'r'")
    ask(db, "INSERT INTO jobs(id, queue, state, due) VALUES (50, 'r', 'running', unixepoch() + 20), (51, 'r', 'running', 0)")
    check([line.split() for line in jobs("list", db)[0].splitlines()] == [["queue", "waiting", "running", "dead"], ["-----", "-------", "-------", "----"], ["q", "1", "0", "0"], ["r", "1", "1", "1"]], "list", jobs("list", db)[0])
    lines = jobs("list", db, "r")[0].splitlines()
    check(len(lines) == 5 and re.fullmatch(r" *2 +dead +\d{4}-\d\d-\d\d \d\d:\d\d:\d\d +0 +k'1 +x +no way *", lines[2]) and [line.split()[1] for line in lines[3:]] == ["running", "waiting"], "list of a queue", *lines)


def check_wrong(folder):
    """What is refused changes nothing."""
    db = new_file(folder, "wrong.db", "INSERT INTO jobs(id, queue) VALUES (1, 'q')")
    for words in ([], ["add"], ["add", db, "q"], ["add", db, "q", "b", "--key"], ["add", db, "q", "b", "c"], ["work", db, "q"], ["work", db, "q", "--sql"], ["work", db, "q", "--what", "true"], ["list"], ["list", db, "q", "r"], ["retry", db, "q"], ["what", db]):
        check(jobs(*words, status=2)[1].startswith("usage: bqlite jobs add"), "no usage", words)
    for wanted, *words in (
        ("the name of the queue is empty", "add", db, "", "b"),
        ("5 is not a time for --delay", "add", db, "q", "b", "--delay", "5"),
        ("5日 is not a time for --delay", "add", db, "q", "b", "--delay", "5日"),
        ("--jobs needs a number from 1 to 64", "work", db, "q", "--jobs", "0", "true"),
        ("--jobs needs a number from 1 to 64", "work", db, "q", "--jobs", "65", "true"),
        ("there is no job 9 in q", "retry", db, "q", 9),
        ("there is no job 1 in r", "retry", db, "r", 1),
        ("job 1 of q is not dead", "retry", db, "q", 1),
        ("x is not the number of a job", "retry", db, "q", "x"),
        ("gone.db", "add", folder / "gone.db", "q", "b"),
        ("gone.db", "work", folder / "gone.db", "q", "true"),
        ("cannot start ./no-such-program", "work", db, "q", "./no-such-program"),
    ):
        out, errors = jobs(*words, status=1)
        check(out == "" and wanted in errors, "another answer", words, errors, wanted)
    check(ask(db, "SELECT id, state, tries, worker FROM jobs") == [(1, "waiting", 0, None)] and not (folder / "gone.db").exists(), "a program that cannot start costs a try")
    check(ask(db, "PRAGMA integrity_check") == [("ok",)], "sqlite3 finds damage")

    # Another table with this name belongs to the user.
    for number, sql in enumerate(("CREATE TABLE jobs(id INTEGER PRIMARY KEY, title)", "CREATE VIEW jobs AS SELECT 1")):
        db = folder / f"foreign{number}.db"
        ask(db, sql)
        before = db.read_bytes()
        for words in (["add", db, "q", "b"], ["list", db], ["retry", db, "q", 1], ["work", db, "q", "--once", "true"]):
            check("something else with the name jobs" in jobs(*words, status=1)[1], "a foreign table is used", words)
        check(db.read_bytes() == before, "a foreign table was changed", sql)


def check_failures(folder):
    """A job that fails waits longer and longer. After 20 tries it is dead, until somebody gives it new tries. Here, a second is a second."""
    db = new_file(folder, "fails.db", "INSERT INTO jobs(id, queue, tries) VALUES (1, 'q', 0), (2, 'q', 18)")
    fails = ["q", "--once", *shell("echo first >&2; echo no such address >&2; exit 3")]
    now = time.time()
    _, errors = jobs("work", db, *fails)
    rows = ask(db, "SELECT id, state, tries, worker, error, due FROM jobs ORDER BY id")
    check([row[:5] for row in rows] == [(1, "waiting", 1, None, "status 3: first\nno such address"), (2, "waiting", 19, None, "status 3: first\nno such address")], "a failed try", rows)
    check(0.99 <= rows[0][5] - now < 1.1 + 2 and 86399 < rows[1][5] - now < 86402, "the time of the next try", now, rows)
    check("0 jobs done, 2 failed tries" in errors and errors.count("no such address") == 4, "what a worker says about failures", errors)
    ask(db, "DELETE FROM jobs WHERE id = 1")
    ask(db, "UPDATE jobs SET due = 0")
    check("job 2 of q is dead after 20 tries" in jobs("work", db, *fails)[1], "the last try")
    check(ask(db, "SELECT state, tries, error FROM jobs") == [("dead", 20, "status 3: first\nno such address")], "a dead job", ask(db, "SELECT * FROM jobs"))
    check("0 jobs done, 0 failed tries" in jobs("work", db, *fails)[1], "a dead job runs")
    check(jobs("retry", db, "q", 2)[0] == "job 2 of q waits again, with 20 new tries\n", "retry")
    check("1 job done" in jobs("work", db, "q", "--once", "true")[1] and ask(db, "SELECT * FROM jobs") == [], "a job does not run after retry")
    # Its worker was killed in the last try.
    ask(db, "INSERT INTO jobs(id, queue, tries, state, worker, due) VALUES (3, 'q', 20, 'running', 'x', 0)")
    jobs("work", db, "q", "--once", "true")
    check(ask(db, "SELECT state, error FROM jobs") == [("dead", "the worker was gone before the end of try 20")], "a job goes on after 20 tries")
    # A signal is a failure too, and only the end of a long text stays.
    ask(db, "INSERT INTO jobs(id, queue) VALUES (4, 'q')")
    jobs("work", db, "q", "--once", *shell("yes | head -c 300000 >&2; echo end >&2; kill -9 $$"))
    (error,), = ask(db, "SELECT error FROM jobs WHERE id = 4")
    check(error.startswith("signal 9: y\ny") and error.endswith("y\nend") and len(error) < 1100, "the error of a program that was killed", error[:50], len(error))


def check_sql(folder):
    """The SQL and the end of the job are one transaction. The program may print much, read nothing, or leave another one behind."""
    db = new_file(folder, "sql.db", "CREATE TABLE done(a)")
    for body in ("INSERT INTO done VALUES (1); COMMIT", "INSERT INTO done VALUES (2); INSERT INTO nowhere VALUES (1)", "INSERT INTO done VALUES (3); INSERT INTO jobs(queue, body) VALUES ('q', 'SELECT 1')", ""):
        jobs("add", db, "q", body)
    out, errors = jobs("work", db, "q", "--sql", "--once", "cat")
    check((out, "3 jobs done, 2 failed tries" in errors) == ("", True), "the ends of jobs with SQL", out, errors)
    check(ask(db, "SELECT a FROM done") == [(3,)] and [error.split(":")[0] for error, in ask(db, "SELECT error FROM jobs")] == ["its SQL failed"] * 2, "half of the SQL of a job is there", ask(db, "SELECT error FROM jobs"))
    ask(db, "DELETE FROM jobs")
    ask(db, f"INSERT INTO jobs(queue, body) VALUES ('q', 'INSERT INTO done VALUES (''{'x' * 400000}'')'), ('r', '{'y' * 400000}')")
    check("1 job done" in jobs("work", db, "q", "--sql", "--once", "cat")[1] and ask(db, "SELECT length(a) FROM done WHERE a <> 3") == [(400000,)], "long SQL")
    left = folder / "sql.left"
    check("1 job done" in jobs("work", db, "r", "--once", *shell('sleep 15 & echo $! > "$1"', left))[1], "a program that does not read its input")
    wait_for(lambda: not is_running(int(left.read_text())), "what a program left behind ends", limit=5)


def check_together(folder):
    """20 programs of one worker run at the same time, also on a computer with fewer cores: each one waits until all have started."""
    db, here = new_file(folder, "together.db"), folder / "together.out"
    ask(db, "WITH n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 20) INSERT INTO jobs(queue) SELECT 'q' FROM n")
    worker = Worker(db, "q", "--jobs", 20, "--once", *shell('echo x >> "$1"; while [ $(wc -l < "$1") -lt 20 ]; do sleep 0.05; done', here), hour="")
    wait_for(lambda: worker.process.poll() is not None, "20 programs run at the same time", worker.said, here.read_text, limit=8)
    check("20 jobs done, 0 failed" in worker.end(0) and ask(db, "SELECT * FROM jobs") == [], "20 jobs at the same time", worker.said())


def check_stop(folder):
    """Ctrl-C lets a program finish, but not for ever. A job that is given back has no try less."""
    db, pid = new_file(folder, "stop.db"), folder / "stop.pid"
    quick, long = (shell(f'echo $$ > "$1.new"; mv "$1.new" "$1"; sleep {pause}', pid) for pause in (0.4, 15))
    for name, program, signals, hour, least, most in (
        ("the program finishes", quick, [signal.SIGINT], "", 0.2, 3),
        ("the time is over", long, [signal.SIGTERM], HOUR, 0.1, 2),
        ("Ctrl-C twice", long, [signal.SIGINT, signal.SIGINT], "", 0, 2),
    ):
        pid.unlink(missing_ok=True)
        ask(db, "DELETE FROM jobs")
        ask(db, "INSERT INTO jobs(id, queue, due) VALUES (1, 'q', 1), (2, 'q', 2)")
        worker = Worker(db, "q", *program, hour=hour)
        wait_for(pid.exists, "a program starts")
        began = time.monotonic()
        for number in signals:
            worker.send(number)
            # Two signals of the same kind at the same moment are one.
            time.sleep(0.15)
        said, took = worker.end(0), time.monotonic() - began
        check(least <= took < most, f"{name}: the worker ends at the wrong time", took, said)
        wait_for(lambda: not is_running(int(pid.read_text())), f"{name}: the program ends", limit=5)
        left = ask(db, "SELECT id, state, tries, worker FROM jobs")
        check(left == [(2, "waiting", 0, None)] if program is quick else left == [(1, "waiting", 0, None), (2, "waiting", 0, None)], f"{name}: other jobs are left", left, said)
    ask(db, "DELETE FROM jobs")
    began = time.monotonic()
    Worker(db, "q", "true").end()
    check(time.monotonic() - began < 1, "a worker without a job does not end at once")


def check_hold(folder):
    """A program can take longer than a hold. But a worker that stood still for so long lost its job, and its SQL does not count."""
    db, runs = new_file(folder, "hold.db", "CREATE TABLE done(try)"), folder / "hold.runs"
    program = shell('echo $BQLITE_TRY >> "$1"; sleep $2; echo "INSERT INTO done VALUES ($BQLITE_TRY);"', runs, 1)
    jobs("add", db, "q", "")
    first = Worker(db, "q", "--sql", *program)
    wait_for(runs.exists, "a program starts")
    second = Worker(db, "q", "--sql", *program)
    wait_for(lambda: ask(db, "SELECT * FROM jobs") == [], "a long program ends")
    check(runs.read_text() == "1\n" and ask(db, "SELECT * FROM done") == [(1,)], "a long program lost its job", runs.read_text())
    second.end()

    ask(db, "DELETE FROM done")
    jobs("add", db, "q", "")
    wait_for(lambda: runs.read_text() == "1\n1\n", "a program starts")
    first.send(signal.SIGSTOP)
    third = Worker(db, "q", "--sql", *program)
    wait_for(lambda: runs.read_text() == "1\n1\n2\n", "another worker takes the job")
    # The program of the first worker is done now, but the third one holds the job.
    time.sleep(0.5)
    first.send(signal.SIGCONT)
    wait_for(lambda: "job 1 of q belongs to another worker now" in first.said(), "a worker hears that it lost its job", first.said)
    wait_for(lambda: ask(db, "SELECT * FROM jobs") == [], "the other worker ends the job")
    check(ask(db, "SELECT * FROM done") == [(2,)], "the SQL of a job counts twice", ask(db, "SELECT * FROM done"))
    first.end(), third.end()


def check_readme(folder):
    """The example of README.md runs as it stands."""
    folder = folder / "readme"
    folder.mkdir()
    script, wanted = re.search(r"### Work for later.*?```sh\n(.*?)```.*?```text\n(.*?)```", (programs.ROOT / "README.md").read_text(), re.S).groups()
    (folder / "bqlite").symlink_to(programs.bqlite)
    done = subprocess.run(["/bin/sh", "-c", script], cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30)
    check(done.stdout == wanted, "README.md shows something else", done.stdout, "wanted:", wanted)


def main():
    started = time.monotonic()
    kills = int(sys.argv[1]) if len(sys.argv) > 1 else KILLS
    with tempfile.TemporaryDirectory(prefix="bqlite-jobs-") as name:
        folder = pathlib.Path(name)
        programs.build(folder, syncs=False)
        try:
            began = time.monotonic()
            fixed = [check_wake, check_stop, check_hold, check_together, check_failures, check_sql, check_wrong, check_add_and_list, check_first_job, check_readme]
            done = run_together([(check_kills, folder, "WAL", kills - kills // 2), (check_kills, folder, "DELETE", kills // 2), *((case, folder) for case in fixed)])
        finally:
            programs.stop_started()
    print(f"compare_jobs: {programs.checks} checks, {time.monotonic() - started:.0f} seconds, {time.monotonic() - began:.0f} of them without the build")
    for line in filter(None, done):
        print(f"  {line}")


if __name__ == "__main__":
    main()
