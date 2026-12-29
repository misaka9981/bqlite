"""Checks MATCH of bqlite against FTS5, and against a second reader of queries, which is written from the rules and not from the code of
bqlite.

The reader looks at single characters. For it, 天气 is found wherever 天 and 气 stand side by side, and it knows nothing about pairs. For
texts with only ASCII and accented letters, FTS5 must give the same rows as the reader, and refuse the same queries.

Each query runs in many statements: with the index, with NOT INDEXED, inside other conditions, in joins, in subqueries, in views, and in
UPDATE and DELETE. sqlite3 runs the same statements with a function in the place of MATCH, and that function asks the reader.

  python3 -I tests/compare_match.py [NUMBER OF SEEDS [FIRST SEED]]
"""

import collections
import pathlib
import random
import re
import sqlite3
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from compare_search import cut, kind
from programs import check

SEEDS = 60

# --- The second reader ---


def units(text):
    """The words of a text, but a character of a script without spaces is a unit alone. With each one: whether it touches the next one."""
    return [(word[0], len(word) > 1) if kind(word[0]) == "pair" else (word, False) for word in cut(text)]


TOKEN = re.compile(r'[ \t\r\n]*(?:("(?:[^"]|"")*")|([^\x00-\x19\x1b-/:-@\[-^`{-\x7f]+)|(.)|$)', re.S)


class Wrong(Exception):
    pass


class Reader:
    """Reads a query, and says for a row whether it finds it. A part of a query becomes a function from the units of each column to an answer."""

    def __init__(self, text, names):
        self.names, self.tokens = [name.lower() for name in names], []
        for quoted, word, sign in TOKEN.findall(text.split("\0")[0]):
            if quoted or word or sign:
                self.tokens.append(("text", quoted[1:-1].replace('""', '"')) if quoted else ("text", word) if word not in ("", "AND", "OR", "NOT") else (word or sign, ""))
        if not self.tokens:
            raise Wrong("empty")
        self.finds = self.some_of(None)
        if self.tokens:
            raise Wrong(self.tokens[0])

    def next(self, *wanted, ahead=0):
        return len(self.tokens) > ahead and self.tokens[ahead][0] in wanted

    def take(self, wanted):
        if not self.next(wanted):
            raise Wrong(f"no {wanted} before {self.tokens[:1]}")
        return self.tokens.pop(0)[1]

    def chain(self, word, part, columns, join):
        parts = [part(columns)]
        while self.next(word):
            self.take(word)
            parts.append(part(columns))
        return parts[0] if len(parts) == 1 else lambda row: join([one(row) for one in parts])

    def some_of(self, columns):
        return self.chain("OR", self.all_of, columns, any)

    def all_of(self, columns):
        return self.chain("AND", self.but_not, columns, all)

    def but_not(self, columns):
        return self.chain("NOT", self.neighbors, columns, lambda found: found[0] and not any(found[1:]))

    def neighbors(self, columns):
        phrases = []
        while True:
            some = self.filter()
            some = columns if some is None else some if columns is None else some & columns
            if self.next("(") and not phrases:
                self.take("(")
                inside = self.some_of(some)
                self.take(")")
                return inside
            phrases.append(self.phrase(some))
            if not self.next("text", "-", "{"):
                break
        phrases = [phrase for phrase in phrases if phrase]
        return lambda row: bool(phrases) and all(phrase(row) for phrase in phrases)

    def filter(self):
        if not (self.next("-", "{") or self.next("text") and self.next(":", ahead=1)):
            return None
        others = self.next("-") and self.take("-") == ""
        if self.next("{"):
            self.take("{")
            some = [self.take("text")]
            while not self.next("}"):
                some.append(self.take("text"))
            self.take("}")
        else:
            some = [self.take("text")]
        self.take(":")
        if any(name.lower() not in self.names for name in some):
            raise Wrong(some)
        some = {self.names.index(name.lower()) for name in some}
        return {*range(len(self.names))} - some if others else some

    def phrase(self, columns):
        wanted = []
        while True:
            wanted += [[*unit, False] for unit in units(self.take("text"))]
            star = self.next("*") and self.take("*") == ""
            if wanted:
                wanted[-1][2] = star
            if not self.next("+"):
                break
            self.take("+")
        fits = lambda unit, touches, star, found: (found[0].startswith(unit) if star else found[0] == unit) and (found[1] or not touches)
        return wanted and (lambda row: any(
            all(fits(*one, found) for one, found in zip(wanted, text[i:]))
            for column, text in row.items() if columns is None or column in columns
            for i in range(len(text) - len(wanted) + 1)
        ))


READERS = {}


def finds(query, names, texts):
    """1 or 0. `texts` has the texts that are searched, by the number of their column. NULL has no words."""
    if query is None:
        return None
    query, key = str(query), (str(query), tuple(names))
    if key not in READERS:
        READERS[key] = Reader(query, names).finds
    return int(READERS[key]({column: UNITS(text) for column, text in texts.items()}))


def UNITS(text, known={}):
    if text not in known:
        known[text] = [] if text is None else units(str(text))
    return known[text]


# --- Random texts and queries ---

LATIN = "rain Rain rains snow snowy the The of sun café Cafe a b x1 weather and or near".split()
OTHERS = "天 气 京 天气 京天 北京 北京天气 我爱你 明天 iPhone 手机 手机壳 東京 タワー ﾀﾜｰ 한국어 한국 ไทย か\u3099 𠮷野 re\u0301sume\u0301 ＡＢＣ".split()
SIGNS = [" ", " ", " ", " ", ", ", "-", "。", "", " 🙂 "]


class Maker:
    def __init__(self, rng, latin):
        self.rng, self.words = rng, LATIN if latin else LATIN + OTHERS * 2
        self.signs = [" ", " ", ", ", "-", "'"] if latin else SIGNS

    def text(self):
        return "".join(self.rng.choice(self.words) + self.rng.choice(self.signs) for _ in range(self.rng.choice([0, 1, 2, 3, 5, 8, 20])))

    def piece(self):
        """A word, or something in quotes."""
        rng = self.rng
        how = rng.random()
        if how < 0.65:
            return rng.choice(self.words)
        if how < 0.95:
            return '"' + "".join(rng.choice(self.words) + rng.choice(self.signs) for _ in range(rng.choice([1, 2, 2, 3]))).replace('"', '""') + '"'
        return rng.choice(['""', '"."', '"a""b"', "nobody", "NEAR"])

    def phrase(self):
        text = self.piece() + self.rng.choice(["", "", "", "", "*", " *"])
        while self.rng.random() < 0.15:
            text += self.rng.choice(["+", " + "]) + self.piece() + self.rng.choice(["", "", "", "*"])
        return text

    def filter(self):
        return self.rng.choice(["", "", "", "", "title : ", "body:", "{title body} : ", "- title : ", "-{ body } :", '"title" : ', "TITLE :", "{title title}: "])

    def query(self, depth=0):
        rng = self.rng
        how = rng.random()
        if depth > 3 or how < 0.35:
            return self.filter() + self.phrase()
        if how < 0.5:
            return " ".join(self.filter() + self.phrase() for _ in range(rng.choice([2, 2, 3])))
        if how < 0.65:
            return f"{self.filter()}({self.query(depth + 1)})"
        return f"{self.query(depth + 1)} {rng.choice(['AND', 'OR', 'OR', 'NOT'])} {self.query(depth + 1)}"

    def wrong(self):
        """A query with a mistake, most of the time."""
        rng, text = self.rng, self.query()
        for _ in range(rng.choice([1, 1, 2])):
            at = rng.randint(0, len(text))
            text = rng.choice([
                lambda: text[:at] + text[at + rng.randint(1, 4) :],
                lambda: text[:at] + rng.choice(list('"()*+:-{},.\'') + [" AND ", " OR ", " NOT ", " nobody : ", "\x0b", "\x1a", "\0", " ( ", " )"]) + text[at:],
            ])()
        return text


def quoted(text):
    return "NULL" if text is None else "CAST(x'" + text.encode().hex() + "' AS TEXT)" if re.search(r"[\0\r\n]", text) else "'" + text.replace("'", "''") + "'"


# --- Statements ---

# `[left | right]` is a MATCH. The left side is p or q for the whole table with this alias, or one of its columns.
STATEMENTS = """
SELECT id FROM posts AS p WHERE [p | Q]
SELECT id FROM posts AS p NOT INDEXED WHERE [p | Q]
SELECT id FROM posts AS p WHERE [p.title | Q]
SELECT id FROM posts AS p NOT INDEXED WHERE [p.body | Q]
SELECT id, title, n FROM posts AS p INDEXED BY s WHERE [p | Q]
SELECT * FROM posts AS p WHERE [p | Q] AND [p.title | R]
SELECT count(*), max(id), min(id), sum(n) FROM posts AS p WHERE [p | Q]
SELECT count(*) FROM posts AS p WHERE [p | Q]
SELECT max(id) FROM posts AS p WHERE [p | Q]
SELECT id FROM posts AS p WHERE [p | Q] ORDER BY id LIMIT 3
SELECT id, body FROM posts AS p WHERE [p | Q] ORDER BY id DESC LIMIT 3 OFFSET 1
SELECT id FROM posts AS p WHERE [p | Q] ORDER BY n DESC, id LIMIT 4
SELECT id, [p | Q], [p.title | R], [p.body | NULL] FROM posts AS p
SELECT id FROM posts AS p WHERE NOT [p | Q]
SELECT id FROM posts AS p WHERE [p.title | Q] IS NOT 1 AND id > 3
SELECT id FROM posts AS p WHERE [p | Q] OR id % 5 = 0 OR [p | R]
SELECT id, CASE WHEN [p | Q] THEN 'yes' WHEN [p | R] THEN 'other' ELSE 'no' END FROM posts AS p WHERE n < 4
SELECT id FROM posts AS p WHERE [p | Q] AND id > 4 AND n > 1
SELECT id FROM posts AS p WHERE [p | Q] AND id BETWEEN 3 AND 9 ORDER BY id DESC
SELECT id FROM posts AS p WHERE [p | Q] AND id = 7
SELECT id FROM posts AS p WHERE [p | Q] AND id IN (2, 3, 7, 11) AND id < 9.5
SELECT id FROM posts AS p WHERE [p | Q] AND n = 2
SELECT id FROM posts AS p WHERE [p | Q] AND n = 2 AND id <> 4 ORDER BY id
SELECT DISTINCT n, title FROM posts AS p WHERE [p | Q] ORDER BY n, title
SELECT n, count(*) FROM posts AS p WHERE [p | Q] GROUP BY n ORDER BY n
SELECT id FROM posts AS p WHERE [p | Q] UNION ALL SELECT -id FROM posts AS p WHERE [p.body | R]
SELECT p.id, q.id FROM queries AS q JOIN posts AS p ON [p | q.text]
SELECT p.id, q.id FROM posts AS p JOIN queries AS q ON [p | q.text] AND q.id < 4 WHERE p.id > 2
SELECT p.id, q.id FROM queries AS q LEFT JOIN posts AS p ON [p | q.text] AND p.n > 1
SELECT p.id, q.id FROM posts AS p LEFT JOIN queries AS q ON [p.title | q.text]
SELECT p.id, p.title, q.id FROM queries AS q LEFT JOIN posts AS p ON q.id = p.n AND [p | Q]
SELECT p.id, q.id FROM queries AS q LEFT JOIN posts AS p ON q.id = p.n WHERE [p | Q] IS 0
SELECT p.id, q.id FROM posts AS p FULL JOIN queries AS q ON p.n = q.id AND [p | Q]
SELECT p.id, q.id FROM posts AS p RIGHT JOIN queries AS q ON p.n = q.id AND [p | q.text]
SELECT p.id, q.id FROM posts AS p JOIN posts AS q ON p.n = q.id WHERE [p | Q] AND [q | R]
SELECT p.id, q.id FROM posts AS p JOIN posts AS q ON [q.title | p.word] WHERE p.id < 8
SELECT p.id, q.id FROM queries AS q CROSS JOIN posts AS p WHERE [p | q.text] ORDER BY q.id, p.id DESC
SELECT q.id, (SELECT count(*) FROM posts AS p WHERE [p | q.text]) FROM queries AS q
SELECT q.id FROM queries AS q WHERE EXISTS (SELECT 1 FROM posts AS p WHERE [p | q.text] AND p.n = q.id)
SELECT p.id FROM posts AS p WHERE EXISTS (SELECT 1 FROM queries AS q WHERE [p | q.text] AND q.id > 2)
SELECT id FROM posts AS p WHERE [p | (SELECT text FROM queries WHERE id = 2)]
SELECT id FROM posts AS p WHERE [p | NULL] OR [p | (SELECT text FROM queries WHERE id = 99)]
SELECT id FROM posts WHERE id IN (SELECT p.id FROM posts AS p WHERE [p | Q]) AND n IS NOT NULL
SELECT id, [p | p.word] FROM posts AS p
SELECT id FROM posts AS p WHERE [p.title || ' ' || p.body | Q]
SELECT id FROM found
SELECT id, headline FROM found WHERE [headline | R] ORDER BY id DESC
SELECT f.id, q.id FROM found AS f JOIN queries AS q ON f.id = q.id
SELECT id FROM (SELECT id, title AS t, body FROM posts AS p WHERE [p | Q]) WHERE [t | R]
SELECT id FROM (SELECT id, title AS t, count(*) AS c FROM posts AS p WHERE [p | Q] GROUP BY id) WHERE [t | R]
WITH some AS (SELECT p.id, p.body FROM posts AS p WHERE [p | Q]) SELECT count(*) FROM some AS a JOIN some AS b ON a.id = b.id
UPDATE posts AS p SET body = coalesce(body, '') || ' rain 天气', n = n + 1 WHERE [p | Q]
UPDATE posts AS p SET id = id + 100, title = body WHERE [p.title | Q] AND id < 9
DELETE FROM posts AS p WHERE [p | Q]
DELETE FROM posts AS p WHERE [p.body | Q] OR [p.title | R]
INSERT INTO posts(title, body, n) SELECT body, title, -n FROM posts AS p WHERE [p | Q]
""".strip().splitlines()

MATCH = re.compile(r"\[(.*?) \| (.*?)\](?= |$|,|\))")


def for_bqlite(sql):
    """`p.title MATCH ...`"""
    return MATCH.sub(lambda found: f"({found[1] if ' ' not in found[1] else f'({found[1]})'} MATCH {found[2]})", sql)


class Case:
    """A table with random rows, a few queries, and one of the possible indexes."""

    def __init__(self, folder, seed):
        self.seed, self.rng = seed, random.Random(f"match {seed}")
        self.latin = seed % 2 == 0
        self.maker = Maker(self.rng, self.latin)
        self.columns = self.rng.choice([["title", "body"], ["title", "body"], ["body", "title"], ["title"], ["title", "word", "body"]])
        some = lambda: self.maker.text() if self.rng.random() < 0.93 else None
        self.posts = [(id, some(), some(), self.rng.choice([None, 1, 2, 3, 4]), self.rng.choice(LATIN[:9])) for id in sorted(self.rng.sample(range(1, 40), self.rng.choice([5, 25, 30])))]
        self.db = folder / f"match{seed}.db"
        programs.create(self.db)
        self.memory = sqlite3.connect(":memory:", isolation_level=None)
        self.memory.create_function("finds", -1, self.function)

    def valid(self):
        """A query that names only columns of the index."""
        while True:
            text = self.maker.query()
            try:
                Reader(text, self.columns)
                return text
            except Wrong:
                continue

    def function(self, left, query, *texts):
        # A filter can name any column of the table, but only those that are searched have words.
        if left == "table":
            return finds(query, self.columns, dict(enumerate(texts)))
        names = {"title": ["id", "title", "body", "n", "word"], "headline": ["id", "headline"], "t": ["id", "t", "body"]}.get(left, [])
        return finds(query, names, {names.index(left) if names else 0: texts[0]})

    def for_sqlite3(self, sql):
        def call(found):
            left, right = found[1], found[2]
            if left in ("p", "q", "r"):
                return f"finds('table', {right}, {', '.join(f'{left}.{column}' for column in self.columns)})"
            what = {"p.title": "title", "q.title": "title", "p.body": "title", "headline": "headline", "t": "t"}.get(left, "")
            return f"finds('{what}', {right}, {left})"

        return MATCH.sub(call, sql).replace("INDEXED BY s", "")

    def run(self):
        rng = self.rng
        start = ["CREATE TABLE posts(id INTEGER PRIMARY KEY, title, body, n INT, word)", "CREATE TABLE queries(id INTEGER PRIMARY KEY, text)", "CREATE INDEX by_n ON posts(n)"]
        start += [f"INSERT INTO posts VALUES ({id}, {quoted(title)}, {quoted(body)}, {'NULL' if n is None else n}, {quoted(word)})" for id, title, body, n, word in self.posts]
        start += [f"INSERT INTO queries VALUES ({i}, {quoted(self.valid() if i != 3 else None)})" for i in range(1, 6)]
        for sql in start:
            self.memory.execute(sql)
        first = self.valid()
        view = f"CREATE VIEW found AS SELECT id, title AS headline FROM posts AS p WHERE [p | {quoted(first)}]"
        self.memory.execute(self.for_sqlite3(view))
        statements = [*start, f"CREATE FULLTEXT INDEX s ON posts({', '.join(self.columns)})", for_bqlite(view)]
        if rng.random() < 0.3:
            # Now the entries of the index come one by one.
            statements = [*statements[:3], *statements[-2:], *statements[3:-2]]
        wanted, checked = [], []
        for query in [self.valid() for _ in range(4)]:
            # A column of one part is a condition of its own, so that the filters in it can name everything.
            other = self.valid_everywhere()
            for sql in rng.sample(STATEMENTS, 28):
                one = re.sub(r"\| Q\]", lambda _: f"| {quoted(query)}]", re.sub(r"\| R\]", lambda _: f"| {quoted(other)}]", sql))
                if not self.fits(one):
                    continue
                if rng.random() < 0.1:
                    # Not a constant.
                    one = re.sub(r"(?<!\|)\| ('(?:[^']|'')*')\]", lambda found: f"| (SELECT {found[1]})]", one)
                changes = one.startswith(("UPDATE", "DELETE", "INSERT"))
                rows = lambda sql: ["|".join("" if v is None else str(v) for v in row) for row in self.memory.execute(sql)]
                all_rows, found = "SELECT * FROM posts ORDER BY id", f"SELECT id FROM posts AS p WHERE [p | {quoted(query)}] ORDER BY id"
                if changes:
                    self.memory.execute("BEGIN")
                    self.memory.execute(self.for_sqlite3(one))
                    wanted.append(rows(all_rows) + rows(self.for_sqlite3(found)))
                    self.memory.execute("ROLLBACK")
                    statements += ["BEGIN", for_bqlite(one), all_rows, for_bqlite(found), "ROLLBACK"]
                else:
                    wanted.append(rows(self.for_sqlite3(one)))
                    statements.append(for_bqlite(one))
                statements.append("SELECT '-----'")
                checked.append(for_bqlite(one))
        statements.append(".quit")
        env = programs.settings(str(self.seed), joins=rng.choice(["", "", "loops", "hashes", str(self.seed), str(self.seed)]))
        done = subprocess.run([programs.bqlite, "shell", str(self.db)], input="".join(f"{sql};\n" for sql in statements[:-1]).encode(), capture_output=True, env=env)
        where = [f"seed {self.seed}, index on {self.columns}, joins {env['BQLITE_TEST_JOINS']!r}", f"file: {self.db}"]
        check(done.returncode == 0 and not done.stderr, "bqlite refused a good statement", done.stderr.decode()[:600], *where)
        answers = done.stdout.decode().split("-----\n")[:-1]
        check(len(answers) == len(wanted), "a statement gave no answer", *where)
        for sql, answer, right in zip(checked, answers, wanted):
            found = answer.splitlines()
            if "ORDER BY" not in sql and not sql.startswith(("UPDATE", "DELETE", "INSERT")):
                found, right = sorted(found), sorted(right)
            check(found == right, "MATCH finds other rows than the rules say", sql, f"bqlite: {found[:12]}", f"wanted: {right[:12]}", *where)
        self.memory.close()
        return collections.Counter(statements=len(checked), rows=sum(map(len, wanted)))

    def valid_everywhere(self):
        """A query without column filters. It has the same meaning for each left side."""
        while ":" in (text := self.maker.query()):
            pass
        return text

    def fits(self, sql):
        """Whether each filter in the statement names only columns that its left side has."""
        for left, right in MATCH.findall(sql):
            if left in ("p", "q") or not right.startswith("'"):
                continue
            if ":" in right and left not in ("p.title", "p.body"):
                return False
        return not ("p.body" in sql and ":" in sql)


# --- FTS5 ---


def like_fts5(folder, seed):
    """The same rows as FTS5, and the same refusals."""
    rng = random.Random(f"fts5 {seed}")
    maker, db = Maker(rng, True), folder / f"fts5-{seed}.db"
    programs.create(db)
    rows = [(id, maker.text(), rng.choice([maker.text(), maker.text(), None])) for id in range(1, 60)]
    memory = sqlite3.connect(":memory:")
    memory.execute("CREATE TABLE posts(id INTEGER PRIMARY KEY, title, body)")
    memory.executemany("INSERT INTO posts VALUES (?, ?, ?)", rows)
    memory.execute("CREATE VIRTUAL TABLE s USING fts5(title, body, content='posts', content_rowid='id', tokenize='unicode61')")
    memory.execute("INSERT INTO s(s) VALUES ('rebuild')")
    programs.run_bqlite(db, "CREATE TABLE posts(id INTEGER PRIMARY KEY, title, body); INSERT INTO posts VALUES " + ", ".join(f"({id}, {quoted(a)}, {quoted(b)})" for id, a, b in rows) + "; CREATE FULLTEXT INDEX s ON posts(title, body);")
    queries, wanted = [], []
    while len(queries) < 250:
        query = maker.query() if rng.random() < 0.5 else maker.wrong()
        if "^" in query or re.search(r"NEAR\s*\(", query):
            continue
        left = rng.choice(["s", "s", "title", "body"])
        try:
            found = [row for (row,) in memory.execute(f"SELECT rowid FROM s WHERE {left} MATCH ? ORDER BY rowid", (query,))]
        except sqlite3.Error as error:
            check(re.search("syntax error|unterminated string|no such column|unknown special query|unable to|parser stack", str(error)), f"FTS5 fails in a new way: {error}", query)
            found = None
        try:
            names, texts = ["title", "body"], lambda row: {0: row[1], 1: row[2]} if left == "s" else {names.index(left): row[1 + names.index(left)]}
            by_reader = [row[0] for row in rows if finds(query, names, texts(row))]
        except Wrong:
            by_reader = None
        check(found == by_reader, "the reader of this script is not like FTS5", f"{left} MATCH {query!r}", f"FTS5:   {found}", f"reader: {by_reader}")
        queries.append((left.replace("s", "posts") if left == "s" else left, query))
        wanted.append(found)
    out, errors = programs.shell(db, "".join(f"SELECT 'q{i}', group_concat(id) FROM (SELECT id FROM posts {how} WHERE {left} MATCH {quoted(query)} ORDER BY id);\n" for i, (left, query) in enumerate(queries) for how in ("", "NOT INDEXED")))
    answers = collections.defaultdict(list)
    for line in out.decode().splitlines():
        name, _, ids = line.partition("|")
        answers[int(name[1:])].append([int(id) for id in ids.split(",") if id])
    for i, ((left, query), right) in enumerate(zip(queries, wanted)):
        check(answers[i] == ([] if right is None else [right, right]), "bqlite is not like FTS5", f"seed {seed}: {left} MATCH {query!r}", f"FTS5:   {right}", f"bqlite: {answers[i]}", *errors.splitlines()[:3])
    wrong = wanted.count(None)
    check(errors.count("error near line") == 2 * wrong and errors.count("the search query") == 2 * wrong, "an error has another reason", errors[:1000])
    return collections.Counter(queries=len(queries), wrong=wrong, found=sum(1 for one in wanted if one))


def many_rows(folder, seed):
    """Lists of words that fill many pages, so that the readers jump and go through the pages above."""
    rng = random.Random(f"many {seed}")
    db, memory = folder / f"many{seed}.db", sqlite3.connect(":memory:")
    programs.create(db)
    words = [("all", 1), ("alone", 0.4), ("alonely", 0.1), ("album", 0.27), ("alarm", 0.3), ("half", 0.5), ("tenth", 0.1), ("rare", 0.004), ("rarely", 0.002)]
    rows = []
    for id in sorted(rng.sample(range(-3000, 20000), 6000)):
        some = [word for word, part in words if rng.random() < part and (word != "rare" or id > 9000)] + [f"al{rng.randint(1, 900)}"]
        rng.shuffle(some)
        rows.append((id, " ".join(some), rng.choice(["half all", "alone", "tenth all all", None])))
    memory.execute("CREATE VIRTUAL TABLE posts USING fts5(title, body)")
    memory.executemany("INSERT INTO posts(rowid, title, body) VALUES (?, ?, ?)", rows)
    inserts = "INSERT INTO posts VALUES " + ", ".join(f"({id}, {quoted(a)}, {quoted(b)})" for id, a, b in rows)
    make = ["CREATE TABLE posts(id INTEGER PRIMARY KEY, title, body)", inserts, "CREATE FULLTEXT INDEX s ON posts(title, body)"]
    programs.run_bqlite(db, ";".join(make if seed % 2 else [make[0], make[2], make[1]]) + ";")
    piece = lambda: rng.choice(["all", "alone", "album", "half", "tenth", "rare", "rarely", "al*", "alo*", "al1*", "al12", "ra*", "nobody", '"half all"', '"all half"', "al* + half", "half + al*", "title : rare", "body : half", "-title : al*", '"all al5"*'])
    queries = [f" {rng.choice(['AND', 'AND', 'OR', 'NOT'])} ".join(piece() for _ in range(rng.choice([1, 2, 2, 3]))) for _ in range(60)] + ["rare AND all", "all AND rare", "al*", "alo*", "rarely AND al*", "all NOT rare"]
    shapes = ["SELECT count(*), sum({id}) FROM posts WHERE posts MATCH {q}", "SELECT {id} FROM posts WHERE posts MATCH {q} ORDER BY {id} LIMIT 7", "SELECT {id} FROM posts WHERE posts MATCH {q} ORDER BY {id} DESC LIMIT 9 OFFSET 3", "SELECT count(*), max({id}) FROM posts WHERE posts MATCH {q} AND {id} BETWEEN 500 AND 9100", "SELECT count({id}), sum(length(title)) FROM posts WHERE posts MATCH {q} AND {id} > 15000"]
    asked = [(shape, query) for query in queries for shape in shapes]
    found = programs.run_bqlite(db, "".join(f"SELECT '--', {i};{shape.format(id='id', q=quoted(query))};\n" for i, (shape, query) in enumerate(asked)))
    answers = re.split(r"^--\|\d+\n", "\n".join(found) + "\n", flags=re.M)[1:]
    for (shape, query), answer in zip(asked, answers, strict=True):
        wanted = ["|".join("" if v is None else str(v) for v in row) for row in memory.execute(shape.format(id="rowid", q=quoted(query)))]
        check(answer.splitlines() == wanted, "a long list gives other rows than FTS5", shape.format(id="id", q=quoted(query)), f"bqlite: {answer.splitlines()[:10]}", f"FTS5:   {wanted[:10]}", f"seed {seed}")
    return collections.Counter()


def main():
    count, first = (int(sys.argv[1]) if len(sys.argv) > 1 else SEEDS), (int(sys.argv[2]) if len(sys.argv) > 2 else 0)
    with tempfile.TemporaryDirectory() as folder:
        folder = pathlib.Path(folder)
        programs.build(folder, syncs=False)
        jobs = [(many_rows, folder, first), (many_rows, folder, first + 1)]
        jobs += [(job, folder, seed) for seed in range(first, first + count) for job in (like_fts5, lambda folder, seed: Case(folder, seed).run())]
        counts = sum(programs.run_together(jobs), collections.Counter())
    check(counts["wrong"] > counts["queries"] / 6 and counts["found"] > counts["queries"] / 5 and counts["rows"] > counts["statements"], "the random queries find too little", counts)
    print(f"match: {programs.checks} checks passed: {counts['queries']} queries as in FTS5, {counts['wrong']} of them wrong, and {counts['statements']} statements with MATCH")


if __name__ == "__main__":
    main()
