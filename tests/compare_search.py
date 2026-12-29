"""Checks the full-text indexes of bqlite against a second, simple cutter of texts, which is written from the rules and not from the
code of bqlite.

For random histories of a table with such indexes, sqlite3 reads the texts and the tables of the index, and this script compares every
word, row, and place. In between, sqlite3 changes the file too: then the index must say that it is old, and bqlite must leave it alone.
A database in memory runs the same statements, so that a statement which bqlite refuses by mistake is noticed too.

For texts with only ASCII and accented letters, the words must also be those of FTS5.

  python3 -I tests/compare_search.py [NUMBER OF HISTORIES [FIRST SEED]]
"""

import collections
import contextlib
import functools
import pathlib
import random
import re
import sqlite3
import sys
import tempfile
import unicodedata

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from programs import check

HISTORIES = 100

# --- The rules for cutting ---

NO_SPACES = re.compile("CJK |IDEOGRAPHIC |HANGZHOU |MASU|VERTICAL (KANA|IDEO)|(HALFWIDTH )?(HIRAGANA|KATAKANA|HANGUL)|HENTAIGANA|THAI |LAO |KHMER |MYANMAR ")
# The names do not say whether these marks beside a character are a part of it.
UNSURE = re.compile("TONE MARK|ANNOTATION|TALLY")


@functools.cache
def kind(c):
    """The four kinds of characters: a letter of a word, a character of a script without spaces, an accent, or a sign that parts words."""
    name, category, joins = unicodedata.name(c, ""), unicodedata.category(c), unicodedata.combining(c)
    if 0x20000 <= ord(c) < 0x3FFFE:
        return "pair"  # Also those that Unicode does not have yet: these planes are only for Chinese characters.
    if category[0] not in "LNM":
        return "sign"
    if joins == 8:
        return "accent"  # The voice marks of Kana.
    if NO_SPACES.match(name):
        return "pair"
    if category == "Me" or "VARIATION SELECTOR" in name or "GRAPHEME JOINER" in name or category == "Mn" and (joins == 1 or 10 <= joins <= 36 or joins >= 200):
        return "accent"
    return "letter"


@functools.cache
def folded(c):
    """Small, without accents, and without another width."""
    first = c
    if unicodedata.decomposition(c).startswith(("<wide>", "<narrow>")):
        c = chr(int(unicodedata.decomposition(c).split()[1], 16))
    if kind(c) == "letter":
        base = "".join(part for part in unicodedata.normalize("NFD", c) if kind(part) != "accent")
        c = base if len(base) == 1 else c
        c = c.casefold() if len(c.casefold()) == 1 else c.lower() if len(c.lower()) == 1 else c
    return c if c == first else folded(c)


def cut(text):
    """The words of a text, in their order."""
    words, letters, run = [], "", []

    def end():
        nonlocal letters, run
        if letters:
            words.append(letters)
        words.extend(run[i] + (run[i + 1] if i + 1 < len(run) else "") for i in range(len(run)))
        letters, run = "", []

    for c in text:
        c, what = folded(c), kind(folded(c)) if kind(c) != "accent" else "accent"
        if run and len(whole := unicodedata.normalize("NFC", run[-1] + c)) == 1 and kind(whole) == "pair" and (what == "accent" or "\u1160" < c < "\u11c3"):
            run[-1] = whole
        elif what == "letter":
            if run:
                end()
            letters += c
        elif what == "pair":
            if letters:
                end()
            run.append(c)
        elif what == "sign":
            end()
    end()
    return words


# --- What the file has ---


def connect(db):
    """Python's own sqlite3 for a file. A text of bqlite can have bytes that are no UTF-8, so it comes as bytes."""
    connection = sqlite3.connect(db, isolation_level=None)
    connection.text_factory = bytes
    return contextlib.closing(connection)


def numbers_in(blob):
    """The numbers in a blob of varints."""
    found, n = [], 0
    for byte in blob:
        n = n << 7 | byte & 0x7F
        if byte < 0x80:
            found.append(n)
            n = 0
    return found


def index_in(file, name):
    """Every word of an index with its row, column, and place; the number of words in each column of each row; and what `s_state` says."""
    words = set()
    for word, doc, blob in file.execute(f'SELECT word, doc, places FROM "{name}_words"'):
        places, column = numbers_in(blob), 0
        while places:
            count, place = places.pop(0), 0
            if not count and not places:
                raise ValueError(f"the places of {word} in row {doc} end with an empty column")
            for _ in range(count):
                place += places.pop(0)
                words.add((word.decode(), doc, column, place))
            column += 1
    sizes = {doc: numbers_in(blob) for doc, blob in file.execute(f'SELECT doc, sizes FROM "{name}_docs"')}
    return words, sizes, file.execute(f'SELECT * FROM "{name}_state"').fetchall()


def index_of(file, table, key, columns):
    """The same, as it should be."""
    words, sizes = set(), {}
    for doc, *texts in file.execute(f"SELECT {key}, {', '.join(f'CAST({column} AS TEXT)' for column in columns)} FROM {table}"):
        found = [cut(text.decode(errors="replace")) if text is not None else [] for text in texts]
        sizes[doc] = [len(some) for some in found]
        words.update((word, doc, column, place) for column, some in enumerate(found) for place, word in enumerate(some))
    return words, sizes, [(b"pairs1", 0)]


def check_index(file, name, table, key, columns, *details):
    is_right(index_in(file, name), index_of(file, table, key, columns), f"the index {name}", *details)


def is_right(found, wanted, what, *details):
    for part, one, other in zip(("words", "sizes", "state"), found, wanted):
        if one != other:
            one, other = (set(some.items()) if isinstance(some, dict) else set(some) for some in ({k: tuple(v) for k, v in one.items()} if part == "sizes" else one, {k: tuple(v) for k, v in other.items()} if part == "sizes" else other))
            check(False, f"{what} has wrong {part}", f"too many: {sorted(one - other)[:5]}", f"missing:  {sorted(other - one)[:5]}", *details)
    check(True, what)


def check_file(file, *details):
    answer = file.execute("PRAGMA integrity_check").fetchall()
    check(answer == [(b"ok",)], "sqlite3 finds the file damaged", answer[:5], *details)


# --- Random histories ---

COMMON = "the rain Rain in Spain it IT was cafe Café CAFÉ 2024 7 明天 天气 我们明天去北京 東京タワー ﾀﾜｰ 한국어 ไป x".split()
SIGNS = [" ", " ", " ", ", ", "-", "。", "🙂", "  ", ""]
RARE = ["naïve", "ＡＢＣ", "e\u0301te\u0301", "か\u3099", "𠮷野", "\u0301", "'", '"', "\n", "ß", "İ", "क्षि", "العربية", "Ω", "ﬁ", "a\u200db"]


def some_text(rng):
    words = rng.choices(COMMON, k=rng.choice([0, 1, 2, 4, 8, 8, 30])) + rng.choices(RARE, k=rng.choice([0, 0, 1, 2])) + [f"w{rng.randint(1, 500)}" for _ in range(rng.choice([0, 1, 3]))]
    rng.shuffle(words)
    text = "".join(word + rng.choice(SIGNS) for word in words)
    return text * 200 if rng.random() < 0.02 else text


def value(rng):
    how = rng.random()
    if how < 0.8:
        return "'" + some_text(rng).replace("'", "''") + "'"
    return rng.choice(["NULL", "NULL", "5", "-3.25", "1e20", "9223372036854775807", "''", "x'7261696E2D7261'", "x''", "'rain'"])


class History:
    """Statements for the table `posts`, which has the indexes `s` and `more`, and for `notes`, whose rows follow those of posts."""

    def __init__(self, rng):
        self.rng, self.table, self.title, self.added = rng, "posts", "title", 0
        self.indexes, self.old = {}, set()

    def start(self):
        delete = self.rng.choice(["CASCADE", "SET NULL", "NO ACTION"])
        return [
            "CREATE TABLE posts(id INTEGER PRIMARY KEY, slug UNIQUE, title, body TEXT, n REAL, CHECK (length(title) <> 3))",
            f"CREATE TABLE notes(id INTEGER PRIMARY KEY, post INT REFERENCES posts ON DELETE {delete} ON UPDATE CASCADE, slug TEXT DEFAULT 'no slug' REFERENCES posts(slug) ON UPDATE CASCADE ON DELETE SET DEFAULT, text)",
            "CREATE INDEX by_title ON posts(title)",
            *(self.insert() for _ in range(self.rng.choice([0, 3, 10]))),
        ]

    def create(self):
        """REINDEX for an old index, or CREATE for one that is not there."""
        columns = {"s": (self.table, [self.title, "body"]), "more words": (self.table, ["body", "n", "slug"]), "of_notes": ("notes", ["slug", "text"])}
        if self.old and self.rng.random() < 0.7:
            return f'REINDEX "{self.rng.choice(sorted(self.old))}"'
        for name, (table, names) in columns.items():
            if name not in self.indexes:
                self.indexes[name] = table, names
                return f'CREATE FULLTEXT INDEX {self.rng.choice(["", "IF NOT EXISTS "])}"{name}" ON {table}({", ".join(names)})'
        return f'REINDEX "{self.rng.choice([*self.indexes])}"'

    def id(self):
        return self.rng.choice([*range(1, 13), "NULL"])

    def slug(self):
        return self.rng.choice(["NULL", "NULL", *(f"'slug {n}'" for n in range(8))])

    def row(self, id=None):
        return f"({id or self.id()}, {self.slug()}, {value(self.rng)}, {value(self.rng)}, {self.rng.choice(['NULL', '1', '2.5', '-7'])})"

    def insert(self):
        word = self.rng.choice(["", "", "", " OR IGNORE", " OR REPLACE", " OR REPLACE", " OR FAIL", " OR ABORT", " OR ROLLBACK"])
        rows = ", ".join(self.row() for _ in range(self.rng.choice([1, 1, 2, 5])))
        clause = self.rng.choice(["", "", "", f" ON CONFLICT DO UPDATE SET {self.title} = excluded.{self.title}, body = body || ' again'", " ON CONFLICT DO NOTHING"]) if not word else ""
        return f"INSERT{word} INTO {self.table}(id, slug, {self.title}, body, n) VALUES {rows}{clause}"

    def where(self, column="id"):
        return self.rng.choice([f"{column} = {self.rng.randint(1, 12)}", f"{column} % 3 = {self.rng.randint(0, 2)}", f"{column} > {self.rng.randint(3, 12)}"])

    def change(self):
        """One statement that both programs understand."""
        rng, table = self.rng, self.table
        word = rng.choice(["", "", "", " OR IGNORE", " OR REPLACE", " OR FAIL", " OR ROLLBACK"])
        return rng.choice([
            self.insert, self.insert, self.insert,
            lambda: f"UPDATE{word} {table} NOT INDEXED SET {self.title} = {value(rng)} WHERE {self.where()}",
            lambda: f"UPDATE{word} {table} NOT INDEXED SET body = {rng.choice([value(rng), 'body', "'snow ' || body", "replace(body, 'rain', 'snow')", self.title])}, n = n + 1 WHERE {self.where()}",
            lambda: f"UPDATE{word} {table} NOT INDEXED SET {rng.choice(['id', 'rowid', 'oid', '_rowid_'])} = {rng.choice(['id + 1', 'id - 1', 'id + 20', str(rng.randint(1, 12))])} WHERE {self.where()}",
            lambda: f"UPDATE{word} {table} NOT INDEXED SET slug = {self.slug()} WHERE {self.where()}",
            lambda: f"UPDATE {table} NOT INDEXED SET n = {rng.randint(0, 5)}",
            lambda: f"DELETE FROM {table} NOT INDEXED WHERE {self.where()}",
            lambda: f"INSERT{rng.choice(['', ' OR REPLACE'])} INTO notes(id, post, slug, text) VALUES ({self.id()}, {rng.choice(['NULL', rng.randint(1, 12)])}, {self.slug()}, {value(rng)})",
            lambda: f"UPDATE notes NOT INDEXED SET text = {value(rng)}, id = id + {rng.choice([0, 0, 1, 30])} WHERE {self.where()}",
            lambda: f"DELETE FROM notes NOT INDEXED WHERE {self.where()}",
        ])()

    def alter(self):
        """Changes the names. Every index must follow."""
        what = self.rng.choice(["table", "column", "add"])
        if what == "add":
            self.added += 1
            return f"ALTER TABLE {self.table} ADD COLUMN extra{self.added} DEFAULT 'some rain'"
        old_table, old_title = self.table, self.title
        if what == "table":
            self.table = "posts" if self.table != "posts" else '"all posts"'
            sql = f"ALTER TABLE {old_table} RENAME TO {self.table}"
        else:
            self.title = "title" if self.title != "title" else "headline"
            sql = f"ALTER TABLE {self.table} RENAME {old_title} TO {self.title}"
        self.indexes = {name: (self.table if table == old_table else table, [self.title if column == old_title else column for column in columns]) for name, (table, columns) in self.indexes.items()}
        return sql

    def statements(self):
        """A few statements for bqlite: single ones, or a transaction with a good or a bad end."""
        rng = self.rng
        some = [self.change() for _ in range(rng.randint(1, 6))]
        if rng.random() < 0.5:
            end = rng.choice(["COMMIT", "COMMIT", "ROLLBACK"])
            # After an OR ROLLBACK in the middle, nobody would know what stays.
            if rng.random() < 0.5 and "ROLLBACK" not in " ".join(some):
                new = [self.create()] if end == "COMMIT" else [f"CREATE FULLTEXT INDEX gone ON {self.table}(body, n)", *(f'REINDEX "{name}"' for name in self.indexes)]
                at = rng.randint(0, len(some))
                some[at:at] = new
            some = ["BEGIN", *some, end]
        return some


def for_sqlite3(sql):
    return None if "FULLTEXT" in sql or sql.startswith(("REINDEX", "DROP INDEX")) else sql


def history(folder, seed):
    rng = random.Random(f"search {seed}")
    db = folder / f"{seed}.db"
    programs.create(db)
    if rng.random() < 0.5:
        programs.use_wal(db, always=True)
    h, done = History(rng), []
    memory = sqlite3.connect(":memory:", isolation_level=None)
    memory.text_factory = bytes
    memory.execute("PRAGMA foreign_keys = ON")
    old, before = h.old, {}
    counts = collections.Counter()

    def in_memory(statements):
        """Returns the numbers of the lines with an error."""
        wrong = set()
        for line, sql in enumerate(statements, 1):
            if sql := for_sqlite3(sql):
                try:
                    memory.execute(sql)
                except sqlite3.Error:
                    wrong.add(line)
        return wrong

    def look(step):
        history = (f"seed {seed}, after:", *(sql[:300] for sql in done[-14:]))
        with connect(db) as file:
            for table in (h.table, "notes"):
                rows = [some.execute(f"SELECT * FROM {table} ORDER BY id").fetchall() for some in (file, memory)]
                check(rows[0] == rows[1], f"the table {table} has other rows than in sqlite3", *history)
            for name, (table, columns) in h.indexes.items():
                if name in old:
                    check(index_in(file, name) == before[name], f"bqlite changed the old index {name}", *history)
                else:
                    check_index(file, name, table, "id", columns, *history)
            if step % 4 == 0:
                check_file(file, *history)

    def by_bqlite(statements):
        done.extend(statements)
        # Everything that has a line break inside of a text would move the numbers of the lines.
        statements = [sql.replace("\n", " ") for sql in statements]
        errors = programs.shell(db, "".join(f"{sql};\n" for sql in ["PRAGMA foreign_keys = ON", *statements]))[1]
        wrong = {int(line) - 1 for line in re.findall(r"^error near line (\d+): ", errors, re.M)}
        wanted = in_memory(statements)
        check(wrong == wanted, f"other statements fail than in sqlite3: {sorted(wrong)} and not {sorted(wanted)}", f"seed {seed}", *statements, errors[:1000])
        counts["errors"] += len(wrong)
        for sql in statements:
            counts["words" if "FULLTEXT" in sql else "changes"] += 1
            if sql.startswith("REINDEX") and statements[-1] != "ROLLBACK":
                old.discard(sql[9:-1])
                counts["REINDEX"] += 1

    def by_sqlite3(statements):
        """Only this makes an index old, and only if it changes a row of its table, or a column that it has."""
        with connect(db) as file:
            file.execute("PRAGMA foreign_keys = ON")
            for sql in statements:
                done.append(f"in sqlite3: {sql}")
                sql, states = sql.replace("\n", " "), {name: index_in(file, name)[2] for name in h.indexes}
                rows = {name: file.execute(f"SELECT id, {', '.join(columns)} FROM {table}").fetchall() for name, (table, columns) in h.indexes.items()}
                changed = file.total_changes
                wrong = in_memory([sql])
                with contextlib.suppress(sqlite3.Error):
                    file.execute(sql)
                    check(not wrong, "sqlite3 is not of one mind", sql)
                for name, (table, columns) in h.indexes.items():
                    now, state = file.execute(f"SELECT id, {', '.join(columns)} FROM {table}").fetchall(), index_in(file, name)[2]
                    if now != rows[name]:
                        check(state[0][1] == 1, f"sqlite3 changed {table}, and {name} is not old", sql)
                    if state != states[name] or state[0][1] == 1:
                        old.add(name)
                        before[name] = index_in(file, name)
                        counts["old"] += 1

    by_bqlite([*h.start(), h.create()])
    look(0)
    for step in range(1, 9):
        how = rng.random()
        if how < 0.15 and h.indexes and step > 2:
            # If REPLACE deletes a row for another one, sqlite3 starts no trigger for it. So an index can be wrong then without a sign.
            by_sqlite3([sql for sql in (h.change() for _ in range(2)) if "REPLACE" not in sql])
        elif how < 0.3:
            alter = h.alter()
            if rng.random() < 0.4:
                # This changes no row, so the index stays right, and sqlite3 changes the names in the triggers.
                done.append(f"in sqlite3: {alter}")
                in_memory([alter])
                with connect(db) as file:
                    file.execute(alter)
            else:
                by_bqlite([alter])
        elif how < 0.42:
            by_bqlite([h.create()])
        elif how < 0.47 and h.indexes:
            name = rng.choice([*h.indexes])
            del h.indexes[name]
            old.discard(name)
            # The same session must not write to the index any more.
            by_bqlite([f'DROP INDEX "{name}"', f"UPDATE {h.table} SET {h.title} = 'after the index', body = NULL WHERE id < 5", h.change()])
            with connect(db) as file:
                check(not file.execute("SELECT name FROM sqlite_master WHERE name LIKE ? || '\\_%' ESCAPE '\\'", (name,)).fetchall(), f"DROP INDEX {name} left something")
        else:
            by_bqlite(h.statements())
        look(step)
    memory.close()
    return counts


# --- Fixed texts ---

# Each text with its words. These say what the rules mean, also where the cutter above would make the same mistake as the one of bqlite.
TEXTS = [
    ("", ""),
    (" .,;!?-_'\"\n\t", ""),
    ("a", "a"),
    ("京", "京"),
    ("我们明天去北京。", "我们 们明 明天 天去 去北 北京 京"),
    ("It rains, it RAINS.", "it rains it rains"),
    ("snake_case x2 3.5", "snake case x2 3 5"),
    ("Résumé re\u0301sume\u0301 ÅNGSTRÖM", "resume resume angstrom"),
    ("ＡＢＣ１２３　ﾃﾚﾋﾞ", "abc123 テレ レビ ビ"),
    ("テレヒ\u3099", "テレ レビ ビ"),
    ("iPhone手机2台", "iphone 手机 机 2 台"),
    ("👍🏽 ok🙂ok", "ok ok"),
    ("𠮷野家 𝒳", "𠮷野 野家 家 𝒳"),
    ("한국어 \u1112\u1161\u11ab", "한국 국어 어 한"),
    ("\ud558\u11a7", "하\u11a7 \u11a7"),  # This vowel stands just before the consonants that end a syllable.
    ("ภาษาไทย", "ภา าษ ษา าไ ไท ทย ย"),
    ("Ёлка ΣΊΣΥΦΟΣ", "елка σισυφοσ"),
    ("\u0301", ""),
    ("don’t", "don t"),
    ("a\u0000b", "a b"),
]


def fixed_texts(folder):
    db = folder / "texts.db"
    programs.create(db)
    long, large = "Ab" * 60000, "rain 天气 snow, " * 60000
    rows = [text for text, _ in TEXTS] + [long, large, "x" * 5000 + "京" * 3000]
    quoted = lambda text: "CAST(x'" + text.encode().hex() + "' AS TEXT)" if "\0" in text or "\n" in text else "'" + text.replace("'", "''") + "'"
    values = ",".join(f"({i}, {quoted(text)})" for i, text in enumerate(rows))
    # One index sees the rows come, and the other one finds them.
    programs.run_bqlite(db, f"CREATE TABLE t(id INTEGER PRIMARY KEY, a); CREATE FULLTEXT INDEX one ON t(a); INSERT INTO t VALUES {values}; CREATE FULLTEXT INDEX two ON t(a);")
    with connect(db) as file:
        for name in ("one", "two"):
            check_index(file, name, "t", "id", ["a"])
            found = collections.defaultdict(dict)
            for word, doc, _, place in index_in(file, name)[0]:
                found[doc][place] = word
            for i, (text, wanted) in enumerate(TEXTS):
                words = [found[i][place] for place in sorted(found[i])]
                check(words == wanted.split(), f"the text {text!r} has other words", f"found:  {words}", f"wanted: {wanted.split()}")
            check(found[len(TEXTS)] == {0: long.lower()}, "a long word was cut")
        check_file(file)


def corners(folder):
    """What the random histories meet too seldom."""
    db = folder / "corners.db"
    programs.create(db)
    programs.run_bqlite(db, "CREATE TABLE t(id INTEGER PRIMARY KEY, a, b); CREATE FULLTEXT INDEX s ON t(a, b); INSERT INTO t VALUES (1, 'one two', 'three'), (2, 'four', 'five')")
    # The row has as many words as before, but not in the same columns.
    programs.run_bqlite(db, "UPDATE t SET a = 'one', b = 'two three' WHERE id = 1")
    with connect(db) as file:
        check_index(file, "s", "t", "id", ["a", "b"])
    # SQLite has three more names for the key.
    for key in ("id", "rowid", "oid", "_rowid_"):
        with connect(db) as file:
            file.execute(f"UPDATE t SET {key} = {key} + 10 WHERE id > 1")
            check(index_in(file, "s")[2] == [(b"pairs1", 1)], f"sqlite3 changed {key}, and the index is not old")
        programs.run_bqlite(db, "REINDEX s")
        with connect(db) as file:
            check_index(file, "s", "t", "id", ["a", "b"], key)
    # An ANALYZE of sqlite3 counts the tables of the index too.
    with connect(db) as file:
        file.execute("ANALYZE")
        check(len(file.execute("SELECT * FROM sqlite_stat1 WHERE tbl LIKE 's\\_%' ESCAPE '\\'").fetchall()) > 1, "ANALYZE counted nothing")
    programs.run_bqlite(db, "DROP INDEX s")
    with connect(db) as file:
        check(file.execute("SELECT tbl FROM sqlite_stat1").fetchall() == [(b"t",)], "DROP INDEX left the numbers of ANALYZE")
    # DROP TABLE takes an old index with it.
    programs.run_bqlite(db, "CREATE FULLTEXT INDEX s ON t(b)")
    with connect(db) as file:
        file.execute("DELETE FROM t WHERE id = 1")
    programs.run_bqlite(db, "DROP TABLE t")
    with connect(db) as file:
        check(file.execute("SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_stat_'").fetchall() == [], "DROP TABLE left something of the index")
        check_file(file)


def every_character(folder):
    """Each character that Unicode has, alone, in a word, and between two Kana."""
    db = folder / "characters.db"
    programs.create(db)
    known = [c for c in map(chr, range(1, 0x110000)) if unicodedata.category(c) not in ("Cn", "Cs", "Co") and not UNSURE.search(unicodedata.name(c, "")) and c not in "\r\n"]
    rows = ["".join(f"{c} a{c}b か{c}き " for c in known[i : i + 1000]) for i in range(0, len(known), 1000)]
    programs.run_bqlite(db, "CREATE TABLE t(id INTEGER PRIMARY KEY, a); CREATE FULLTEXT INDEX s ON t(a); BEGIN;" + "".join(f"INSERT INTO t VALUES ({i}, CAST(x'{text.encode().hex()}' AS TEXT));\n" for i, text in enumerate(rows)) + "COMMIT;")
    with connect(db) as file:
        check_index(file, "s", "t", "id", ["a"])


def like_fts5(folder):
    """ASCII and accented letters must give the words of FTS5, also in numbers and blobs."""
    db = folder / "fts5.db"
    programs.create(db)
    rng = random.Random(5)
    ascii = [chr(c) for c in range(1, 128)]
    # FTS5 keeps a second accent, and the one of a letter that is not ASCII, as in ǽ. bqlite removes all of them.
    accented = [c for c in map(chr, range(0xC0, 0x250)) if unicodedata.category(c)[0] == "L" and re.fullmatch("[a-zA-Z].|.", unicodedata.normalize("NFD", c))] + ["e\u0301", "o\u0308", "n\u0303"]
    texts = ["".join(rng.choices(ascii, k=rng.randint(0, 80))) for _ in range(400)]
    texts += ["".join(rng.choices(ascii + accented + list("aeiou   "), k=rng.randint(0, 80))) for _ in range(400)]
    texts += ["".join(ascii), " ".join(accented), "".join(f"x{c}y " for c in accented)]
    values = [f"CAST(x'{text.encode().hex()}' AS TEXT)" for text in texts] + ["NULL", "5", "-17", "3.5", "1e20", "1e-5", "-1e999", "x'6162632064'", "x'ff41ff42'", "x'00'", "x''", "0.1", "9223372036854775807"]
    values = [(value, rng.choice(values)) for value in values]
    rows = ",".join(f"({i}, {a}, {b})" for i, (a, b) in enumerate(values, 1))
    programs.run_bqlite(db, f"CREATE TABLE t(id INTEGER PRIMARY KEY, a, b); CREATE FULLTEXT INDEX s ON t(a, b); INSERT INTO t VALUES {rows};")
    with connect(db) as file:
        words = index_in(file, "s")[0]
        # The words of FTS5 come from the values in the file of bqlite.
        file.execute("CREATE VIRTUAL TABLE temp.f USING fts5(a, b, tokenize='unicode61')")
        file.execute("INSERT INTO temp.f(rowid, a, b) SELECT id, a, b FROM t")
        file.execute("CREATE VIRTUAL TABLE temp.v USING fts5vocab(temp, f, instance)")
        wanted = {(term.decode(), doc, "ab".index(column.decode()), place) for term, doc, column, place in file.execute("SELECT term, doc, col, offset FROM v")}
        check(len(wanted) > 5000 and words == wanted, "FTS5 finds other words", f"too many: {sorted(words - wanted)[:5]}", f"missing:  {sorted(wanted - words)[:5]}")


def main():
    count, first = (int(sys.argv[1]) if len(sys.argv) > 1 else HISTORIES), (int(sys.argv[2]) if len(sys.argv) > 2 else 0)
    with tempfile.TemporaryDirectory() as folder:
        folder = pathlib.Path(folder)
        programs.build(folder, syncs=False)
        results = programs.run_together([(fixed_texts, folder), (corners, folder), (every_character, folder), (like_fts5, folder), *((history, folder, seed) for seed in range(first, first + count))])
    counts = sum(results[4:], collections.Counter())
    for what in ("errors", "changes", "words", "REINDEX", "old"):
        check(counts[what] > count / 8, f"too few of the histories have: {what}", counts)
    print(f"search: {programs.checks} checks passed: {count} histories with {counts['changes']} changes, {counts['errors']} of them refused, {counts['words']} new indexes, {counts['REINDEX']} REINDEX, and {counts['old']} changes of sqlite3 that made an index old")


if __name__ == "__main__":
    main()
