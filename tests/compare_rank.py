"""Checks rank, bm25, highlight, and snippet of bqlite against FTS5, and against a second program, which is written from the rules and not
from the code of bqlite.

The judge counts words with Python, and finds the marks in the characters of a text. It knows nothing about indexes, bytes, or pairs.

Each statement of the judge runs with the index, with NOT INDEXED, with an index that sqlite3 made old, and after REINDEX: in joins, views,
subqueries, groups, UPDATE, and DELETE. sqlite3 runs the same statements with functions in the place of rank and the others, and these ask
the judge.

  python3 -I tests/compare_rank.py [NUMBER OF SEEDS [FIRST SEED]]
"""

import collections
import functools
import math
import pathlib
import random
import re
import sqlite3
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from compare_match import LATIN, MATCH, Case, Maker, Reader, Wrong, for_bqlite, quoted
from compare_search import cut, kind
from programs import check

SEEDS = 50

# --- The judge: where a phrase stands ---

Unit = collections.namedtuple("Unit", "word touches start end")


@functools.cache
def units_of(text):
    """As `units` of compare_match.py, but each unit also knows its characters in the text: a word, or a character of a script without spaces."""
    found, start = [], None
    kinds = [kind(c) for c in text]
    for i, c in enumerate(text):
        joins = bool(found) and start is None and found[-1].end == i and kind(text[found[-1].start]) == "pair"
        if kinds[i] == "accent" and (joins or start is not None):
            if joins:
                found[-1] = found[-1]._replace(end=i + 1)
            continue
        if joins and kinds[i] != "sign" and len(cut(text[found[-1].start : i + 1])) == 1:
            # A character that is written in parts.
            found[-1] = found[-1]._replace(end=i + 1)
            continue
        if start is not None and kinds[i] != "letter":
            found.append(Unit("", False, start, i))
            start = None
        if kinds[i] == "letter" and start is None:
            start = i
        elif kinds[i] == "pair":
            found.append(Unit("", False, i, i + 1))
    if start is not None:
        found.append(Unit("", False, start, len(text)))
    pairs = [kind(text[one.start]) == "pair" for one in found]
    return [one._replace(word=cut(text[one.start : one.end])[0], touches=pairs[i] and i + 1 < len(found) and pairs[i + 1] and found[i + 1].start == one.end) for i, one in enumerate(found)]


class Finder(Reader):
    """Reads a query as `Reader` does, but a part of it becomes a function from the texts to: whether the row fits, the places of each
    phrase, and the places of each phrase that counts. A place is the column, the first unit, the number of units, and that of the words in the
    index: there, two characters side by side are one word."""

    def chain(self, word, part, columns, join):
        parts = [part(columns)]
        while self.next(word):
            self.take(word)
            parts.append(part(columns))
        return parts[0] if len(parts) == 1 else self.joined(parts, join)

    def joined(self, parts, join):
        def look(row):
            found = [one(row) for one in parts]
            fits, places = join([one[0] for one in found]), [some for one in found for some in one[1]]
            return fits, places, [some for one in found for some in one[2]] if fits else [[] for _ in places]

        return look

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
        return self.joined([phrase for phrase in phrases if phrase] or [lambda row: (False, [], [])], all)

    def phrase(self, columns):
        wanted = []
        while True:
            wanted += [[one.word, one.touches, False] for one in units_of(self.take("text"))]
            star = self.next("*") and self.take("*") == ""
            if wanted:
                wanted[-1][2] = star
            if not self.next("+"):
                break
            self.take("+")
        if not wanted:
            return None
        fits = lambda word, touches, star, found: (found.word.startswith(word) if star else found.word == word) and (found.touches or not touches)

        def look(row):
            places = [(column, i, len(wanted), len(wanted) - (len(wanted) > 1 and wanted[-2][1])) for column, text in row.items() if columns is None or column in columns for i in range(len(text) - len(wanted) + 1) if all(fits(*one, found) for one, found in zip(wanted, text[i:]))]
            return bool(places), [places], [places]

        return look


@functools.cache
def finder(query, names):
    return Finder(query, names).finds


# --- The judge: rank, highlight, and snippet ---


class Judge:
    """`rows` has the values of each row by the names of the columns, and `columns` the names of those that the index has."""

    def __init__(self, rows, columns):
        self.rows, self.columns, self.known = rows, columns, {}
        # What gave each rank, and whether two rows got the same one from different numbers. Such ranks can differ in the last digit, for
        # example one word of 7 and three of 28, if the average is 10.5. Then nobody can say which row comes first.
        self.reasons, self.is_unsure = collections.defaultdict(set), False

    def look(self, left, query, id):
        """The search `left MATCH query` in this row: the texts by their number for column filters, and what `Finder` finds there."""
        names = tuple(self.columns) if left == "table" else ("id", "title", "body", "n", "word")
        texts = {names.index(name): units_of("" if self.rows[id][name] is None else str(self.rows[id][name])) for name in (self.columns if left == "table" else [left])}
        return names, texts, finder(str(query), names)(texts)

    def numbers(self, left, query):
        """The number of rows, the average number of words, and what each phrase counts."""
        if (left, query) not in self.known:
            found = [self.look(left, query, id) for id in self.rows]
            words = [sum(map(len, texts.values())) for _, texts, _ in found]
            phrases = len(found[0][2][1])
            having = [sum(1 for _, _, (_, places, _) in found if places[i]) for i in range(phrases)]
            weights = [math.log((len(found) - n + 0.5) / (n + 0.5)) for n in having]
            self.known[left, query] = sum(words) / len(found), [one if one > 0 else 1e-6 for one in weights]
        return self.known[left, query]

    def rank(self, id, weights, *searches):
        if id is None or None in searches[1::2]:
            return None
        weights, total, reason = [float(one) for one in weights.split()], None, []
        for left, query in zip(searches[::2], searches[1::2]):
            average, counts = self.numbers(left, query)
            _, texts, (_, _, places) = self.look(left, query, id)
            length, score = sum(map(len, texts.values())), 0.0
            for i, (count, some) in enumerate(zip(counts, places)):
                often = sum(weights[column] if column < len(weights) else 1.0 for column, *_ in some)
                if often:
                    reason.append((left, query, i, often, length))
                    score += count * (often * 2.2) / (often + 1.2 * (0.25 + 0.75 * length / average))
            total = -score if total is None else total - score
        # Two rows can have the same rank, and Python must not see a difference in the last digit.
        total = total and float(f"{total:.13g}")
        reasons = self.reasons[*searches, *weights, total]
        reasons.add(tuple(reason))
        self.is_unsure |= len(reasons) > 1
        return total

    def places(self, id, name, searches):
        """What to mark in one text: the number of the phrase, the first unit, the unit after the last one, and the number of words."""
        marks, before = [], 0
        for left, query in zip(searches[::2], searches[1::2]):
            if query is None:
                continue
            names, texts, (_, _, places) = self.look(left, query, id)
            at = names.index(name) if name in names else None
            marks += [(first, before + i, first + size, words) for i, some in enumerate(places) for column, first, size, words in some if column == at and at in texts]
            before += len(places)
        return [(phrase, first, end, words) for first, phrase, end, words in sorted(marks)]

    def highlight(self, id, name, *searches):
        text = None if id is None else self.rows[id][name]
        if text is None:
            return None
        text = str(text)
        return self.marked(text, units_of(text), self.places(id, name, searches), 0, None)

    def marked(self, text, units, places, first, end):
        """Puts « and » around the characters of the places, in the words from `first` to `end`."""
        cut_start, cut_end = first > 0, end is not None and end < len(units) and word_end(units, end - 1) < units[-1].end
        shown = word_end(units, end - 1) if cut_end else len(text)
        groups = []
        for _, start, stop, _ in places:
            a, b = units[start].start, units[stop - 1].end
            if groups and a < groups[-1][2]:
                groups[-1][2] = max(groups[-1][2], b)
            else:
                groups.append([start, a, b])
        out, at = "", units[first].start if cut_start else 0
        for start, a, b in groups:
            if start >= first and (end is None or start < end):
                b = min(b, shown)
                out, at = f"{out}{text[at:a]}«{text[a:b]}»", b
        return ("..." if cut_start else "") + out + text[at:shown] + ("..." if cut_end else "")

    def snippet(self, id, name, count, *searches):
        if id is None:
            return None
        best = None
        for one in self.columns if name == "" else [name]:
            text = "" if self.rows[id][one] is None else str(self.rows[id][one])
            units, places = units_of(text), self.places(id, one, searches)
            score, first = self.best(text, units, places, count)
            if best is None or score > best[0]:
                best = score, self.rows[id][one], text, units, places, first
        _, value, text, units, places, first = best
        return None if value is None else self.marked(text, units, places, first, first + count)

    def best(self, text, units, places, count):
        """The number of points of the best piece, and its first word."""
        best = (0, 0)
        sentences = [0] + [i for i, one in enumerate(units) if re.search(r"[.:][ \t\r\n]+$", text[: one.start])]

        def points(first):
            inside = [(phrase, start, start + words) for phrase, start, _, words in places if first <= start < first + count]
            different = len({phrase for phrase, _, _ in inside})
            return 1000 * different + len(inside) - different, inside

        for _, start, *_ in places:
            score, inside = points(start)
            room = count - (inside[-1][2] - inside[0][1])
            first = max(min(start - int(room / 2), len(units) - count), 0)
            if score > best[0]:
                best = score, first
            sentence = max(one for one in sentences if one <= start)
            if len(units) > count and sentence != start:
                score = points(sentence)[0] + (100 if sentence else 120)
                if score > best[0]:
                    best = score, sentence
        return best


def word_end(units, i):
    """A word of the index is a pair where two characters touch each other."""
    return units[i + 1].end if units[i].touches else units[i].end


# --- Statements ---

# The judge knows the texts as they are before the statement. So a query inside UPDATE must not ask for a row that was changed already.
# `[left | right]` is a MATCH that counts for rank, and `[left ! right]` is one that does not. HOW is a word about the index.
#   <rank p>  <bm25 p>             the fit of the row p, the second one with random weights
#   <mark p title>                 highlight
#   <snip p title 5>  <snip p 5>   snippet, the second one of the best column
#   <tie p>                        for sqlite3, what decides between two rows with the same rank
STATEMENTS = """
SELECT p.id, <rank p>, <bm25 p>, <mark p title>, <snip p body 5> FROM posts AS p HOW WHERE [p | Q] ORDER BY p.id
SELECT p.id, <snip p 7> FROM posts AS p HOW WHERE [p | Q] ORDER BY <rank p><tie p> LIMIT 4
SELECT p.id FROM posts AS p HOW WHERE [p | Q] ORDER BY <rank p><tie p>
SELECT p.id, <rank p>, p.title FROM posts AS p HOW WHERE [p | Q] ORDER BY <rank p><tie p> LIMIT 3 OFFSET 2
SELECT p.id, <bm25 p> FROM posts AS p HOW WHERE [p | Q] ORDER BY <bm25 p><tie p> LIMIT 5
SELECT p.id, <rank p> AS fit FROM posts AS p HOW WHERE [p | Q] ORDER BY fit DESC<tie p>
SELECT p.id, <rank p> FROM posts AS p HOW WHERE [p | Q] AND p.id > 9 ORDER BY <rank p><tie p> LIMIT 3
SELECT p.id, p.n FROM posts AS p HOW WHERE [p | Q] AND p.n > 1 ORDER BY <rank p><tie p> LIMIT 3
SELECT p.id, <rank p>, <mark p title>, <mark p body> FROM posts AS p HOW WHERE [p.title | Q] ORDER BY <rank p><tie p>
SELECT p.id, <rank p>, <mark p title>, <mark p body>, <snip p 3> FROM posts AS p HOW WHERE [p | Q] AND [p.body | R] ORDER BY <rank p><tie p> LIMIT 6
SELECT p.id, <rank p>, <mark p title> FROM posts AS p HOW WHERE [p | Q] AND [p.word ! R] IS NOT 5 AND ([p ! R] OR p.id > 0) ORDER BY p.id
SELECT p.id, <snip p title 1>, <snip p body 64>, <snip p body 2>, <mark p word> FROM posts AS p HOW WHERE [p | Q] ORDER BY p.id DESC
SELECT p.id, <rank p> FROM posts AS p HOW WHERE [p | Q] AND <rank p> < -0.3 AND length(<mark p title>) > 4 ORDER BY p.id
SELECT p.id, CASE WHEN <rank p> < -1 THEN <mark p title> ELSE <snip p body 4> END FROM posts AS p HOW WHERE [p | Q] ORDER BY upper(<mark p title>), p.id
SELECT count(*), sum(<rank p>), min(<rank p>), max(<mark p title>) FROM posts AS p HOW WHERE [p | Q]
SELECT p.n, count(*), min(<rank p>) FROM posts AS p HOW WHERE [p | Q] GROUP BY p.n ORDER BY min(<rank p>), p.n
SELECT round(<rank p>, 1), count(*) FROM posts AS p HOW WHERE [p | Q] GROUP BY round(<rank p>, 1) HAVING min(<rank p>) < -0.05 ORDER BY 1
SELECT DISTINCT p.n, round(<rank p>, 2) FROM posts AS p HOW WHERE [p | Q] ORDER BY 1, 2
SELECT p.id, <rank p> FROM posts AS p HOW WHERE [p | Q] UNION ALL SELECT -p.id, <rank p> FROM posts AS p WHERE [p.body | R] ORDER BY 1
SELECT q.id, p.id, <rank p>, <mark p title> FROM queries AS q JOIN posts AS p HOW ON [p | q.text] ORDER BY q.id, p.id
SELECT q.id, p.id, <rank p>, <snip p 5> FROM queries AS q LEFT JOIN posts AS p HOW ON [p | q.text] AND p.n > 1 ORDER BY q.id, p.id
SELECT p.id, q.id, <rank p>, <mark p title> FROM posts AS p LEFT JOIN queries AS q ON q.id = p.n AND [p | Q] ORDER BY p.id, q.id
SELECT p.id, q.id, <rank p> FROM posts AS p HOW LEFT JOIN queries AS q ON q.id = p.n WHERE [p | Q] ORDER BY <rank p><tie p> LIMIT 5
SELECT p.id, q.id, <rank p>, <mark p body> FROM posts AS p HOW RIGHT JOIN queries AS q ON p.n = q.id AND [p | Q] ORDER BY q.id, p.id
SELECT p.id, r.id, <rank p>, <rank r>, <mark r title> FROM posts AS p HOW JOIN posts AS r ON p.n = r.id WHERE [p | Q] AND [r | R] ORDER BY p.id, r.id
SELECT p.id, r.id FROM posts AS p HOW JOIN posts AS r ON p.n = r.n WHERE [p | Q] ORDER BY <rank p>, p.id, r.id
SELECT p.id, r.id, <rank p> FROM posts AS p JOIN posts AS r ON r.id < 9 AND p.n = r.n AND [p | Q] ORDER BY r.id, p.id
SELECT p.id, (SELECT <rank p>), (SELECT count(*) FROM queries WHERE id < 0 - <rank p>), (SELECT <mark p title> || text FROM queries WHERE id = 2) FROM posts AS p HOW WHERE [p | Q] ORDER BY p.id
SELECT q.id, (SELECT group_concat(id) FROM (SELECT p.id FROM posts AS p WHERE [p | q.text] ORDER BY <rank p><tie p> LIMIT 3)) FROM queries AS q ORDER BY q.id
SELECT q.id, (SELECT <mark p title> FROM posts AS p WHERE [p | q.text] ORDER BY <rank p><tie p> LIMIT 1) FROM queries AS q ORDER BY q.id
SELECT id, fit, shown FROM (SELECT p.id, <rank p> AS fit, <mark p title> AS shown FROM posts AS p HOW WHERE [p | Q]) WHERE id > 3 ORDER BY id
SELECT id FROM (SELECT p.id, p.title FROM posts AS p HOW WHERE [p | Q] ORDER BY <rank p><tie p>) LIMIT 4
WITH best AS (SELECT p.id, <rank p> AS fit, <snip p 6> AS shown FROM posts AS p HOW WHERE [p | Q] ORDER BY <rank p><tie p> LIMIT 5) SELECT a.id, a.shown, b.fit FROM best AS a JOIN best AS b ON a.id = b.id ORDER BY a.id
SELECT id, fit, shown, piece FROM found ORDER BY id
SELECT id FROM found ORDER BY fit, id LIMIT 3
SELECT f.id, p.id, <rank p> FROM found AS f JOIN posts AS p ON f.id = p.id AND [p.title | R] WHERE f.fit < 0 ORDER BY f.id
SELECT p.id, <rank p> FROM posts AS p HOW WHERE [p | (SELECT text FROM queries WHERE id = 2)] ORDER BY <rank p><tie p> LIMIT 7
UPDATE posts AS p HOW SET n = <rank p>, title = <mark p title> WHERE [p | Q]
UPDATE posts AS p HOW SET word = (SELECT <snip p 4>), body = coalesce(body, '') || (SELECT <rank p> < -0.4) WHERE [p | Q] AND p.id > 2
UPDATE posts SET body = 'x ' || (SELECT <mark p body> FROM posts AS p WHERE [p | Q] AND p.id = posts.n) WHERE n IN (SELECT id FROM (SELECT p.id FROM posts AS p WHERE [p | Q] ORDER BY <rank p><tie p> LIMIT 3)) AND n >= id
DELETE FROM posts AS p HOW WHERE [p | Q] AND <rank p> < -0.2
INSERT INTO posts(title, body, word) SELECT <mark p title>, <snip p 3>, 'x' FROM posts AS p HOW WHERE [p | Q] ORDER BY p.id
""".strip().splitlines()

CALL = re.compile(r"<(rank|bm25|mark|snip|tie) ([^>]*)>")
QUIET = re.compile(r"\[([^\]]*?) ! ")


class RankCase(Case):
    def __init__(self, folder, seed):
        super().__init__(folder, seed)
        self.rng = random.Random(f"rank {seed}")
        self.posts = [(id, *(self.rng.choice([one] * 12 + ["", 7, 1.5]) for one in (title, body)), *rest) for id, title, body, *rest in self.posts]
        if self.rng.random() < 0.5:
            # Points and colons, so that there are sentences.
            self.posts = [(id, *(re.sub(r" (?=\w)", lambda _: self.rng.choice([" "] * 5 + [". ", ": ", "."]), one) if isinstance(one, str) else one for one in (title, body)), *rest) for id, title, body, *rest in self.posts]
        self.judge = Judge({row[0]: dict(zip(("id", "title", "body", "n", "word"), row)) for row in self.posts}, self.columns)
        for name in ("rank", "highlight", "snippet"):
            self.memory.create_function(f"judge_{name}", -1, getattr(self.judge, name))

    def searches(self, sql, alias):
        """The searches of the table with this alias."""
        return [(left, right) for left, right in MATCH.findall(sql) if left.partition(".")[0] == alias]

    def for_sqlite3(self, sql):
        def call(found):
            what, alias, *rest = found[1], *found[2].split()
            if what == "tie":
                return f", {alias}.id"
            # In a UNION, each part has its own searches.
            part = next(part for part in sql.split(" UNION ALL ") if sql.find(part) <= found.start() < sql.find(part) + len(part))
            searches = "".join(f", '{left.partition('.')[2] or 'table'}', {right}" for left, right in self.searches(part, alias))
            if what in ("rank", "bm25"):
                return f"judge_rank({alias}.id, '{self.weights if what == 'bm25' else ''}'{searches})"
            if what == "mark":
                return f"judge_highlight({alias}.id, '{rest[0]}'{searches})"
            return f"judge_snippet({alias}.id, '{rest[0] if len(rest) > 1 else ''}', {rest[-1]}{searches})"

        return super().for_sqlite3(QUIET.sub(r"[\1 | ", CALL.sub(call, sql)).replace(" HOW", ""))

    def for_bqlite(self, sql):
        rng = self.rng

        def call(found):
            what, alias, *rest = found[1], *found[2].split()
            if what == "tie":
                return ""
            if what == "rank":
                return rng.choice([f"{alias}.rank", f"bm25({alias})", f"{alias}.RANK"] + ["rank"] * (2 * ("<rank r>" not in sql and "found" not in sql)))
            if what == "bm25":
                return f"bm25({', '.join([alias, *self.weights.split()])})"
            name, marks = rest[0] if what == "mark" or len(rest) > 1 else "", "'«', '»'" + (f", '...', {rest[-1]}" if what == "snip" else "")
            word = "highlight" if what == "mark" else "snippet"
            if not name:
                return f"{word}({alias}, -1, {marks})"
            by_number = name in self.columns and rng.random() < 0.6 and self.has_index
            return f"{word}({f'{alias}, {self.columns.index(name)}' if by_number else f'{alias}.{name}'}, {marks})"

        return for_bqlite(QUIET.sub(r"[\1 | ", CALL.sub(call, sql)))

    def run(self):
        rng, self.has_index = self.rng, True
        self.weights = ""
        start = ["CREATE TABLE posts(id INTEGER PRIMARY KEY, title, body, n INT, word)", "CREATE TABLE queries(id INTEGER PRIMARY KEY, text)", "CREATE INDEX by_n ON posts(n)"]
        literal = lambda v: quoted(v) if v is None or isinstance(v, str) else str(v)
        start += [f"INSERT INTO posts VALUES ({', '.join(map(literal, row))})" for row in self.posts]
        start += [f"INSERT INTO queries VALUES ({i}, {quoted(self.valid() if i != 3 else None)})" for i in range(1, 6)]
        for sql in start:
            self.memory.execute(sql)
        view = f"CREATE VIEW found AS SELECT p.id, <rank p> AS fit, <mark p title> AS shown, <snip p 6> AS piece FROM posts AS p WHERE [p | {quoted(self.valid())}]"
        self.memory.execute(self.for_sqlite3(view))
        statements = [*start, f"CREATE FULLTEXT INDEX s ON posts({', '.join(self.columns)})", self.for_bqlite(view)]
        if rng.random() < 0.3:
            statements = [*statements[:3], *statements[-2:], *statements[3:-2]]
        chosen, wanted, unsure = [], [], 0
        rows = lambda sql: self.memory.execute(sql).fetchall()
        for query in [self.valid() for _ in range(4)]:
            other = self.valid_everywhere()
            self.weights = " ".join(rng.choice(["1.0", "10.0", "0.5", "2", "0"]) for _ in range(rng.randint(0, 4)))
            for sql in rng.sample(STATEMENTS, 18):
                one = sql.replace("| Q]", f"| {quoted(query)}]").replace("| R]", f"| {quoted(other)}]").replace("! R]", f"! {quoted(other)}]")
                if ("[p.title | Q]" in sql or "[p.word ! " in sql) and ":" in query + other:
                    continue
                if rng.random() < 0.1:
                    # Not a constant.
                    one = re.sub(r"(?<!\|)\| ('(?:[^']|'')*')\]", lambda found: f"| (SELECT {found[1]})]", one)
                self.judge.is_unsure = False
                if one.startswith(("UPDATE", "DELETE", "INSERT")):
                    self.memory.execute("BEGIN")
                    self.memory.execute(self.for_sqlite3(one))
                    right = rows("SELECT * FROM posts ORDER BY id")
                    self.memory.execute("ROLLBACK")
                else:
                    right = rows(self.for_sqlite3(one))
                if self.judge.is_unsure:
                    unsure += 1
                    continue
                chosen.append((one, self.weights))
                wanted.append(right)
        ways = [("with the index", ["", "NOT INDEXED", "INDEXED BY s"])]
        if self.seed % 3 == 0:
            ways += [("with an old index", ["", "NOT INDEXED"]), ("after REINDEX", ["", "INDEXED BY s"])]
        for what, hints in ways:
            if what == "with an old index":
                programs.sqlite(self.db, "UPDATE posts SET title = title;")
            elif what == "after REINDEX":
                statements = ["REINDEX s"]
            asked = []
            for one, self.weights in chosen:
                sql = self.for_bqlite(one).replace("HOW", rng.choice(hints if " JOIN " not in one else hints[:1])).replace("  ", " ")
                asked.append(sql)
                statements += ["BEGIN", sql, "SELECT * FROM posts ORDER BY id", "ROLLBACK"] if sql.startswith(("UPDATE", "DELETE", "INSERT")) else [sql]
                statements.append("SELECT '-----'")
            self.compare(what, statements, asked, wanted)
            statements = []
        self.memory.close()
        return collections.Counter(statements=len(chosen) * len(ways), rows=sum(map(len, wanted)), unsure=unsure)

    def compare(self, what, statements, asked, wanted):
        env = programs.settings(str(self.seed), joins=self.rng.choice(["", "", "loops", "hashes", str(self.seed), str(self.seed)]))
        done = subprocess.run([programs.bqlite, "shell", str(self.db)], input="".join(f"{sql};\n" for sql in statements).encode(), capture_output=True, env=env)
        where = [f"seed {self.seed}, {what}, index on {self.columns}, joins {env['BQLITE_TEST_JOINS']!r}", f"file: {self.db}"]
        check(done.returncode == 0 and not done.stderr, "bqlite refused a good statement", done.stderr.decode()[:900], *where)
        answers = done.stdout.decode().split("-----\n")[:-1]
        check(len(answers) == len(wanted), "a statement gave no answer", *where)
        for sql, answer, right in zip(asked, answers, wanted):
            found = [line.split("|") for line in answer.splitlines()]
            check(len(found) == len(right) and all(len(a) == len(b) and all(map(same, a, b)) for a, b in zip(found, right)), "bqlite is not like the judge", sql, *next(([f"bqlite: {a}", f"wanted: {b}"] for a, b in zip(found, right) if not all(map(same, a, b))), [f"bqlite: {len(found)} rows", f"wanted: {len(right)} rows"]), *where)


def same(found, wanted):
    """Whether bqlite printed this value. A number can differ in its last digits, because the logarithm of Python can."""
    if isinstance(wanted, float):
        try:
            return abs(float(found) - wanted) <= 1e-12 * max(1, abs(wanted))
        except ValueError:
            return False
    return found == ("" if wanted is None else str(wanted))


# --- FTS5 ---


class Sentences(Maker):
    def __init__(self, rng):
        super().__init__(rng, True)
        self.signs = [" ", " ", " ", ", ", "-", ". ", ": ", ".", "\n", ".\t", " . "]


def like_fts5(folder, seed):
    """The same numbers, the same order, and the same marks as FTS5."""
    rng = random.Random(f"fts5 rank {seed}")
    maker, db = Sentences(rng), folder / f"fts5-{seed}.db"
    programs.create(db)
    value = lambda: rng.choice([maker.text()] * 8 + [None, "", rng.randint(0, 30), 1.5])
    rows = [(id, value(), value()) for id in sorted(rng.sample(range(1, 90), rng.choice([1, 3, 20, 50])))]
    memory = sqlite3.connect(":memory:")
    memory.execute("CREATE TABLE posts(id INTEGER PRIMARY KEY, title, body)")
    memory.executemany("INSERT INTO posts VALUES (?, ?, ?)", rows)
    memory.execute("CREATE VIRTUAL TABLE s USING fts5(title, body, content='posts', content_rowid='id', tokenize='unicode61')")
    memory.execute("INSERT INTO s(s) VALUES ('rebuild')")
    literal = lambda v: quoted(v) if v is None or isinstance(v, str) else str(v)
    programs.run_bqlite(db, f"CREATE TABLE posts(id INTEGER PRIMARY KEY, title, body); INSERT INTO posts VALUES {', '.join(f'({id}, {literal(a)}, {literal(b)})' for id, a, b in rows)}; CREATE FULLTEXT INDEX s ON posts(title, body);")
    asked = []
    while len(asked) < 60:
        query = maker.query()
        try:
            Reader(query, ["title", "body"])
        except Wrong:
            continue
        # As in FTS5, a weight that is NULL is 0, and there can be too many of them.
        fit = f"bm25({', '.join(['posts', *rng.choices(['1.0', '2', '0.1', '10.0', '0', 'NULL', chr(39) + '3' + chr(39)], k=rng.randint(0, 3))])})"
        order = rng.choice(["rank", "rank", fit, "rank DESC", "id"])
        asked.append((order, f"SELECT id, rank, {fit}, hex(highlight(posts, {rng.choice([0, 1])}, '[', {rng.choice([chr(39) + ']' + chr(39), 'NULL'])})), hex(snippet(posts, {rng.choice([0, 1, -1])}, '<', '>', {rng.choice([chr(39) + '...' + chr(39), 'NULL'])}, {rng.choice([1, 2, 3, 4, 5, 8, 13, 64])})) FROM posts HOW WHERE posts MATCH {quoted(query)} ORDER BY {order} {rng.choice(['', 'LIMIT 5', 'LIMIT 3 OFFSET 2'])}"))
    ways = ["", "NOT INDEXED"]
    out = programs.run_bqlite(db, "".join(f"SELECT '-----';{sql.replace('HOW', how)};\n" for _, sql in asked for how in ways))
    answers = "\n".join(out).split("-----")[1:]
    for i, (order, sql) in enumerate(asked):
        check(answers[2 * i].strip() == answers[2 * i + 1].strip(), "NOT INDEXED changes a value", sql, answers[2 * i], answers[2 * i + 1])
        found = [line.split("|") for line in answers[2 * i].splitlines() if line]
        wanted = memory.execute(re.sub(r"\bposts\b", "s", sql).replace(" HOW", "").replace("SELECT id", "SELECT rowid").replace("BY id", "BY rowid")).fetchall()
        check(len(found) == len(wanted), "another number of rows than in FTS5", sql, len(found), len(wanted))
        # Two rows whose ranks differ only in the last digit can change places.
        key = {"rank": 1, "rank DESC": 1, "id": 0}.get(order, 2)
        for row, right in zip(found, wanted):
            if row[0] != str(right[0]):
                check(key > 0 and close(row[key], right[key]) and row[key] != "", "another order than in FTS5", f"seed {seed}: {sql}", row, right)
                continue
            check(close(row[1], right[1]) and close(row[2], right[2]), "another rank than in FTS5", f"seed {seed}: {sql}", row[:3], right[:3])
            check(tuple(row[3:]) == right[3:], "other marks than in FTS5", f"seed {seed}: {sql}", *(repr(bytes.fromhex(one).decode()) for one in (*row[3:], *right[3:])))
    memory.close()
    return collections.Counter(queries=len(asked), found=sum(1 for one in answers[::2] if one.strip()))


def close(found, wanted):
    """Compilers round `a * b + c` once or twice, so FTS5 itself has other last digits on another computer."""
    return abs(float(found) - wanted) <= 1e-12 * max(1, abs(wanted))


def main():
    count, first = (int(sys.argv[1]) if len(sys.argv) > 1 else SEEDS), (int(sys.argv[2]) if len(sys.argv) > 2 else 0)
    with tempfile.TemporaryDirectory() as folder:
        folder = pathlib.Path(folder)
        programs.build(folder, syncs=False)
        jobs = [(job, folder, seed) for seed in range(first, first + count) for job in (like_fts5, lambda folder, seed: RankCase(folder, seed).run())]
        counts = sum(programs.run_together(jobs), collections.Counter())
    check(counts["found"] > counts["queries"] / 4 and counts["rows"] > counts["statements"], "the random queries find too little", counts)
    print(f"rank: {programs.checks} checks passed: {counts['queries']} queries as in FTS5, and {counts['statements']} statements as the judge says, {counts['unsure']} left out")


if __name__ == "__main__":
    main()
