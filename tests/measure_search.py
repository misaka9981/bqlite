"""Measures full-text indexes, next to FTS5 of sqlite3 with `content='posts'` and the three triggers that its documentation gives for this.

  python3 -I tests/measure_search.py [NAME=]PATH ...       these programs, or without one this checkout
  python3 -I tests/measure_search.py --rows 20000 --runs 1

There are 100,000 rows with about 60 words each. As in real texts, a few words are in most rows, and most words are in few: word number n
comes 1/n as often as the first one. The same seed always gives the same rows. The programs take turns. Each cell shows the best time in
milliseconds, how many times that of sqlite3 this is, and the size of the file after it. The words of each index are compared once.

Then come queries. Each cell shows the milliseconds of one query, without the time that the program needs to start. Both programs must give
the same rows. The last ones ask for the best rows. There, bqlite needs the lengths of all texts, and keeps them after the first query of a
session. `first` is that first one.
"""

import argparse
import itertools
import os
import pathlib
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from compare_search import index_in
from measure_speed import FULL_SYNC, OTHER_SQLITE, SQLITE, one, run

TABLE = "CREATE TABLE posts(id INTEGER PRIMARY KEY, title TEXT, body TEXT);\n"
OURS = "CREATE FULLTEXT INDEX s ON posts(title, body);\n"
FTS5 = "CREATE VIRTUAL TABLE s USING fts5(title, body, content='posts', content_rowid='id', tokenize='unicode61');\n"
TRIGGERS = """
CREATE TRIGGER posts_ai AFTER INSERT ON posts BEGIN INSERT INTO s(rowid, title, body) VALUES (new.id, new.title, new.body); END;
CREATE TRIGGER posts_ad AFTER DELETE ON posts BEGIN INSERT INTO s(s, rowid, title, body) VALUES ('delete', old.id, old.title, old.body); END;
CREATE TRIGGER posts_au AFTER UPDATE ON posts BEGIN
  INSERT INTO s(s, rowid, title, body) VALUES ('delete', old.id, old.title, old.body);
  INSERT INTO s(rowid, title, body) VALUES (new.id, new.title, new.body);
END;
"""


class Texts:
    def __init__(self, seed, words=100_000):
        self.rng = random.Random(seed)
        self.words = list(dict.fromkeys("".join(self.rng.choices("etaoinshrdlucmfwypvbgkjqxz", range(26, 0, -1), k=self.rng.randint(2, 11))) for _ in range(words)))
        self.weights = list(itertools.accumulate(1 / n for n in range(1, len(self.words) + 1)))

    def text(self, count):
        return " ".join(self.rng.choices(self.words, cum_weights=self.weights, k=count)).capitalize() + "."

    def row(self, id):
        return f"INSERT INTO posts VALUES ({id}, '{self.text(self.rng.randint(3, 9))}', '{self.text(self.rng.randint(20, 90))}');"


def words_in(db, ours):
    """Every word with its row, column, and place."""
    with sqlite3.connect(db) as file:
        file.text_factory = bytes if ours else str
        if ours:
            return index_in(file, "s")[0]
        file.execute("CREATE VIRTUAL TABLE temp.v USING fts5vocab(main, s, instance)")
        return {(word, doc, ("title", "body").index(column), place) for word, doc, column, place in file.execute("SELECT term, doc, col, offset FROM v")}


# A single short query takes less time than the start of the program, so its time needs more runs.
ONCE = 20


def queries(texts):
    """name: (what it is, how often it runs in one script, the query with MATCH)"""
    first, second, third, rare, common = texts.words[0], texts.words[1], texts.words[2], texts.words[20_000], texts.words[300]
    # These letters start many words.
    start = "ta"
    ids = "SELECT id FROM posts WHERE posts MATCH "
    best = lambda query, columns="title": f"SELECT id, {columns} FROM posts WHERE posts MATCH '{query}' ORDER BY rank LIMIT 10"
    marked = "highlight(posts, 0, '[', ']'), snippet(posts, 1, '[', ']', '...', 12)"
    return {
        "rare": ("a rare word", 300, f"{ids}'{rare}'"),
        "often": ("a word in most rows", 10, f"{ids}'{first}'"),
        "rare-and": ("a rare word AND one in most rows", 300, f"{ids}'{rare} AND {first}'"),
        "both": ("two words in most rows", 5, f"{ids}'{first} {second}'"),
        "phrase": ("a phrase of common words", 5, f"{ids}'\"{first} {second}\"'"),
        "column": ("a common word in one column", 5, f"{ids}'title : {third}'"),
        "prefix": ("a prefix with many words", 5, f"{ids}'{start}*'"),
        "or": ("two common words with OR", 5, f"{ids}'{second} OR {third}'"),
        "not": ("a common word NOT another one", 5, f"{ids}'{second} NOT {third}'"),
        "count": ("count(*) of a word in most rows", 10, f"SELECT count(*) FROM posts WHERE posts MATCH '{first}'"),
        "ten": ("the first 10 of two common words", 300, f"{ids}'{first} {second}' ORDER BY id LIMIT 10"),
        "last-ten": ("the last 10 of them", 300, f"{ids}'{first} {second}' ORDER BY id DESC LIMIT 10"),
        "texts": ("the texts of a common word", 5, f"SELECT id, title, body FROM posts WHERE posts MATCH '{common}'"),
        "all-texts": ("the texts of a word in most rows", 1, f"SELECT id, title, body FROM posts WHERE posts MATCH '{first}'"),
        "first": ("the 10 best rows of a rare word, once", 1, best(rare)),
        "best-rare": ("the 10 best rows of a rare word", 300, best(rare)),
        "best-often": ("... of a word in most rows", 10, best(first)),
        "best-both": ("... of two words in most rows", 5, best(f"{first} {second}")),
        "best-rare-and": ("... of a rare word AND one in most rows", 100, best(f"{rare} AND {first}")),
        "best-phrase": ("... of a phrase of common words", 5, best(f'"{first} {second}"')),
        "best-prefix": ("... of a prefix with many words", 5, best(f"{start}*")),
        "best-or": ("... of two common words with OR", 5, best(f"{second} OR {third}")),
        "marks-rare": ("the marks in the best rows of a rare word", 300, best(rare, marked)),
        "marks-often": ("... of a word in most rows", 10, best(first, marked)),
        "marks-phrase": ("... of a phrase of common words", 5, best(f'"{first} {second}"', marked)),
        "marks-prefix": ("... of a prefix with many words", 5, best(f"{start}*", marked)),
        "long": ("highlight of 1,000 texts of 2,000 words", 1, f"SELECT id, highlight(posts, 1, '[', ']') FROM posts WHERE posts MATCH '{third}'"),
    }


def measure_queries(commands, files, texts, options, folder):
    def milliseconds(program, sql, count, file=None):
        (folder / "script.sql").write_text(f"{sql};\n" * count)
        return run([*commands[program], str(file or files[program])], folder / "script.sql", folder / "output")

    print(f"\n{'best ms of one query':52}" + "".join(f"{name:>26}" for name in commands))
    # No program has the name of the table in FTS5, so there the table `s` stands for `posts`, and `rowid` for `id`.
    for_fts5 = lambda sql: sql.replace("(posts,", "(s,").replace("FROM posts WHERE posts", "FROM s WHERE s").replace("SELECT id", "SELECT rowid").replace("BY id", "BY rowid")
    starting = {program: min(milliseconds(program, "SELECT 1", 1) for _ in range(ONCE)) for program in commands}
    rows = [f"INSERT INTO posts VALUES ({id}, '{texts.text(5)}', '{texts.text(2000)}');" for id in range(1, 1001)]
    long = {program: folder / f"long-{program}.db" for program in commands}
    subprocess.run([*SQLITE, str(folder / "long.db")], input=TABLE + one(rows), text=True, check=True)
    for program, file in long.items():
        shutil.copyfile(folder / "long.db", file)
        subprocess.run([*commands[program], str(file)], input=OURS if program != "sqlite3" else FTS5 + "INSERT INTO s(s) VALUES ('rebuild');", text=True, check=True)
    for name, (what, count, sql) in queries(texts).items():
        if options.only and name not in options.only:
            continue
        times, right = {program: [] for program in commands}, None
        for _ in range(ONCE if name == "first" else options.runs):
            for program in commands:
                times[program].append(max(milliseconds(program, sql if program != "sqlite3" else for_fts5(sql), count, long[program] if name == "long" else None) - starting[program], 0.001) / count)
                found = (folder / "output").read_bytes()
                right = right or found
                if found != right:
                    sys.exit(f"{name}: {program} finds other rows than FTS5")
        cells = [f"{min(runs):.3f}" + (f" {min(runs) / min(times['sqlite3']):5.2f}x" if program != "sqlite3" else "") for program, runs in times.items()]
        print(f"{name + ': ' + what:52}" + "".join(f"{cell:>26}" for cell in cells) + f"   {len(right.splitlines()) // count} rows", flush=True)
    if options.only and "row-by-row" not in options.only:
        return
    for program in commands:
        if program != "sqlite3":
            took = milliseconds(program, queries(texts)["rare"][2].replace("FROM posts", "FROM posts NOT INDEXED"), 1) - starting[program]
            print(f"row-by-row: the rare word without the index, {program}: {took:.0f} ms")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("programs", nargs="*", metavar="[NAME=]PATH")
    parser.add_argument("--rows", type=int, default=100_000)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--only", type=lambda text: text.split(","))
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="bqlite-search-") as path:
        folder = pathlib.Path(path)
        commands = {"sqlite3": SQLITE}
        for text in options.programs:
            name, _, program = text.rpartition("=")
            commands[name or pathlib.Path(program).name] = [str(pathlib.Path(program).resolve()), "shell"]
        if not options.programs:
            programs.build(folder)
            commands["bqlite"] = [programs.bqlite, "shell"]

        texts, count = Texts(1), options.rows
        rows, more = [texts.row(i) for i in range(1, count + 1)], [texts.row(i) for i in range(count + 1, count + 301)]
        some = random.Random(2).sample(range(1, count + 1), 2000)
        # name: (what it is, whether the rows are there before, whether the index is, the script)
        workloads = {
            "plain": ("INSERT without any index, one transaction", False, None, one(rows)),
            "build": ("the index for rows that are there", True, False, None),
            "insert": ("INSERT row by row, one transaction", False, True, one(rows)),
            "commits": ("300 more rows, one commit each", True, True, "\n".join(more) + "\n"),
            "update": ("UPDATE of 2,000 rows: one word more", True, True, one([f"UPDATE posts SET body = body || ' again' WHERE id = {i};" for i in some])),
            "delete": ("DELETE of 2,000 rows", True, True, one([f"DELETE FROM posts WHERE id = {i};" for i in some])),
        }
        starts = {}

        def start(program, has_rows, has_index):
            """The file before the workload, made by the program itself."""
            key = (program if has_index else "sqlite3", has_rows, has_index)
            if key not in starts:
                starts[key] = folder / f"start{len(starts)}.db"
                if has_index:
                    shutil.copyfile(start("sqlite3", has_rows, False), starts[key])
                    sql = OURS if program != "sqlite3" else FTS5 + "INSERT INTO s(s) VALUES ('rebuild');" + TRIGGERS
                else:
                    sql = TABLE + (one(rows) if has_rows else "")
                subprocess.run([*commands[key[0]], str(starts[key])], input=sql, text=True, check=True)
            return starts[key]

        print(f"{'best ms, size of the file in MB':52}" + "".join(f"{name:>26}" for name in commands))
        for name, (what, has_rows, has_index, script) in workloads.items():
            if options.only and name not in options.only:
                continue
            times, sizes, right = {program: [] for program in commands}, {}, None
            for turn in range(options.runs):
                for program in commands:
                    ours, db = program != "sqlite3", folder / "work.db"
                    for old in folder.glob("work.db*"):
                        old.unlink()
                    shutil.copyfile(start(program, has_rows, has_index), db)
                    sql = script or (OURS if ours else FTS5 + "INSERT INTO s(s) VALUES ('rebuild');\n" + TRIGGERS)
                    command = [*commands[program], str(db)]
                    if name == "commits" and not ours and os.path.exists(OTHER_SQLITE):
                        # The sqlite3 of macOS has no full sync: see measure_speed.py.
                        command[0], sql = OTHER_SQLITE, FULL_SYNC + sql
                    file = folder / "script.sql"
                    file.write_text(sql)
                    times[program].append(run(command, file, folder / "output"))
                    sizes[program] = db.stat().st_size / 1e6
                    if turn == 0 and name != "plain":
                        found = words_in(db, ours)
                        right = right or found
                        if found != right:
                            sys.exit(f"{name}: {program} has other words than FTS5")
            cells = [f"{min(runs):.0f}" + (f" {min(runs) / min(times['sqlite3']):5.2f}x" if program != "sqlite3" else "") + f" {sizes[program]:7.1f}" for program, runs in times.items()]
            print(f"{name + ': ' + what:52}" + "".join(f"{cell:>26}" for cell in cells), flush=True)
        measure_queries(commands, {program: start(program, True, True) for program in commands}, texts, options, folder)


if __name__ == "__main__":
    main()
