"""Compares tables with enums and domains in bqlite with plain tables in sqlite3. Exits with 1 at the first difference.

The table of sqlite3 has an integer for each enum, and for each domain the base type with a CHECK. So `s > 'small'` in bqlite
is `s > 1` in sqlite3, and this script puts the labels into the rows that sqlite3 prints. Each file runs without indexes,
with indexes, and with statistics and every way to join. Then sqlite3 opens the files of bqlite, checks them, and changes them,
and must find the same rules in them. The cases at the end are about wrong values, transactions, and sessions.

Run from the repository root: python3 -I tests/compare_types.py [--full]
"""

import collections
import pathlib
import random
import re
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from compare_sql import run
from programs import SQLITE, bqlite_session, check, run_bqlite, shell, sqlite

ROUNDS = 1500 if "--full" in sys.argv else 12
STATEMENTS = 140
SQLITE_SHELL = [part for part in SQLITE if part != "-bail"]
KEEP_KEYS = "PRAGMA foreign_keys = ON"
WORDS = ["", "", "", "", " OR IGNORE", " OR REPLACE", " OR ABORT", " OR FAIL", " OR ROLLBACK"]
# In the order of the alphabet, or as numbers, these labels come in another order.
LABELS = ["small", "medium", "large", "it's", "10", "9", "", "Small", "2", "a b", "null", "größer"]
DOMAINS = {
    "email": ("TEXT", "DEFAULT 'a@b'", "NOT NULL", "VALUE LIKE '%_@_%'"),
    "pos": ("INTEGER", "", "", "VALUE > 0 AND VALUE < 100"),
}


class Pair:
    """The same SQL for bqlite and for sqlite3. If `wrong`, bqlite must refuse it."""

    def __init__(self, ours, theirs=None, wrong=False):
        self.ours, self.theirs, self.wrong = ours, ours if theirs is None else theirs, wrong


def sql(text, /, **parts):
    """Puts texts and pairs into the places in braces."""
    parts = {name: part if isinstance(part, Pair) else Pair(str(part)) for name, part in parts.items()}
    return Pair(text.format(**{n: p.ours for n, p in parts.items()}), text.format(**{n: p.theirs for n, p in parts.items()}), any(p.wrong for p in parts.values()))


def join(parts, mark=", "):
    return Pair(mark.join(p.ours for p in parts), mark.join(p.theirs for p in parts), any(p.wrong for p in parts))


def quoted(text):
    return "'" + text.replace("'", "''") + "'"


class Writer:
    """Writes the tables of one file and random statements for them. A statement comes with the enum of each result column."""

    def __init__(self, seed):
        self.rng = random.Random(f"types {seed}")
        self.types = {name: self.rng.sample(LABELS, self.rng.randint(2, 5)) for name in ["size", "color"]}
        self.columns = {}
        self.indexes = []

    def maybe(self, chance, text):
        return text if self.rng.random() < chance else ""

    # --- Tables ---

    def definitions(self):
        """Pairs without results. Table t1 can refer to a unique enum of t0."""
        rng = self.rng
        for name, labels in self.types.items():
            yield Pair(f"CREATE TYPE {name} AS ENUM ({', '.join(map(quoted, labels))})", "SELECT 1 WHERE 0")
        for name, (base, default, not_null, rule) in DOMAINS.items():
            yield Pair(f"CREATE DOMAIN {name} AS {base} {default} {not_null} CHECK ({rule})", "SELECT 1 WHERE 0")
        for table in ["t0", "t1", "t2"]:
            self.columns[table] = columns = {"s": "size", **{c: rng.choice(["size", "color", "email", "pos", "INTEGER", "TEXT"]) for c in "abc"[: rng.randint(1, 3)]}}
            parts = [Pair("id INTEGER PRIMARY KEY")]
            for column, kind in columns.items():
                part = Pair(f"{column} {kind}{self.maybe(0.3, ' INTEGER') if kind in self.types else ''}", f"{column} INTEGER" if kind in self.types else self.plain_domain(column, kind))
                if kind in self.types:
                    if rng.random() < 0.4:
                        part = sql("{part} DEFAULT {open}{value}{close}", part=part, value=self.label(kind), **rng.choice([{"open": "", "close": ""}, {"open": "(", "close": ")"}]))
                    if rng.random() < 0.3:
                        part = sql("{part} CHECK ({rule})", part=part, rule=self.rule(column, kind))
                    if table == "t1" and column == "s" and rng.random() < 0.6:
                        actions = ["CASCADE", "SET NULL", "SET DEFAULT", "NO ACTION", "RESTRICT"]
                        part = sql("{part} REFERENCES t0(s) ON DELETE {a} ON UPDATE {b}{c}", part=part, a=rng.choice(actions), b=rng.choice(actions), c=self.maybe(0.3, " DEFERRABLE INITIALLY DEFERRED"))
                word = f" ON CONFLICT {rng.choice(['IGNORE', 'REPLACE', 'FAIL', 'ABORT'])}"
                part = sql("{part}{a}{b}", part=part, a=self.maybe(0.15, f" NOT NULL{self.maybe(0.4, word)}"), b=self.maybe(1 if table == "t0" and column == "s" else 0.1, f" UNIQUE{self.maybe(0.3, word)}"))
                parts.append(part)
            if rng.random() < 0.3:
                parts.append(sql("CHECK (id < 30 OR {rule})", rule=self.rule("s", "size")))
            yield sql("CREATE TABLE {table}({parts})", table=table, parts=join(parts))
        for i in range(rng.randint(3, 6)):
            table = rng.choice(list(self.columns))
            columns = rng.sample(list(self.columns[table]), rng.randint(1, 2))
            where = sql(" WHERE {rule}", rule=self.rule("s", "size")) if rng.random() < 0.4 else ""
            self.indexes.append(sql("CREATE INDEX i{i} ON {table}({columns}){where}", i=i, table=table, columns=", ".join(c + self.maybe(0.3, " DESC") for c in columns), where=where))

    def plain_domain(self, column, kind):
        """The rules of a domain as rules of one column. Its values must have exactly the base type."""
        if kind not in DOMAINS:
            return f"{column} {kind}"
        base, default, not_null, rule = DOMAINS[kind]
        checks = [f"typeof({column}) IN ('{base.lower()}', 'null')", rule.replace("VALUE", column)] + [f"{column} IS NOT NULL"] * bool(not_null)
        return f"{column} {base} {default} {' '.join(f'CHECK ({check})' for check in checks)}"

    def rule(self, column, kind):
        """A condition that sqlite3 can check too."""
        text = self.rng.choice(["{c} <> {x}", "{c} IN ({x}, {y})", "{c} IS NOT {x}", "{c} > {x} OR {c} = {y}", "NOT {c} BETWEEN {x} AND {y}", "coalesce({c}, {x}) <> {y}", "CASE {c} WHEN {x} THEN 0 ELSE 1 END"])
        return sql(text, c=column, x=self.label(kind), y=self.label(kind))

    # --- Expressions ---

    def label(self, kind, wrong=0.0):
        if self.rng.random() < wrong:
            return Pair(self.rng.choice(["'no label'", "1", "'1'", "id", "CAST('small' AS color)" if kind == "size" else "CAST(s AS TEXT)"]), wrong=True)
        i = self.rng.randrange(len(self.types[kind]))
        return Pair(quoted(self.types[kind][i]), str(i + 1))

    def text_of(self, value, kind):
        """The label as a text. sqlite3 needs the list of the labels for that."""
        return Pair(f"CAST({value.ours} AS TEXT)", f"CASE {value.theirs} {' '.join(f'WHEN {i + 1} THEN {quoted(label)}' for i, label in enumerate(self.types[kind]))} END", value.wrong)

    def enum(self, tables, depth=1):
        """A value of an enum, and its type. `tables` has the prefix of each table, and its name."""
        rng = self.rng
        prefix, table = rng.choice(tables)
        column = rng.choice([c for c, kind in self.columns[table].items() if kind in self.types])
        kind, plain = self.columns[table][column], Pair(prefix + column)
        choice = rng.randrange(9) if depth else 0
        x, y = self.label(kind, 0.01), self.label(kind)
        if choice == 5:
            return sql("coalesce({v}, {x})", v=plain, x=x), kind
        if choice == 6:
            return sql("CASE WHEN {c} THEN {v} ELSE {x} END", c=self.condition(tables, depth - 1), v=plain, x=x), kind
        if choice == 7:
            return sql("{f}({v}, {x})", f=rng.choice(["max", "min", "nullif", "ifnull"]), v=plain, x=x), kind
        if choice == 8:
            other = rng.choice(list(self.columns))
            return (sql("(SELECT {f}(s) FROM {t} WHERE id > {n})", f=rng.choice(["max", "min"]), t=other, n=rng.randrange(20)) if kind == "size" else sql("CASE {v} WHEN {x} THEN {y} ELSE {v} END", v=plain, x=x, y=y)), kind
        return plain, kind

    def condition(self, tables, depth=1):
        rng = self.rng
        value, kind = self.enum(tables, depth)
        x, y = self.label(kind, 0.015), self.label(kind, 0.01)
        op = rng.choice(["=", "=", "<", ">", "<=", ">=", "<>", "IS", "IS NOT"])
        choice = rng.randrange(9)
        if choice <= 3:
            return sql("{v} {op} {x}", v=value, op=op, x=x)
        if choice == 4:
            return sql("{v} BETWEEN {x} AND {y}", v=value, x=x, y=y)
        if choice == 5:
            return sql("{v} {no}IN ({x}, {y})", v=value, no=self.maybe(0.2, "NOT "), x=x, y=y)
        if choice == 6 and kind == "size":
            return sql("{v} IN (SELECT s FROM {t} WHERE s <> {x})", v=value, t=rng.choice(list(self.columns)), x=x)
        if choice == 7 and depth:
            return sql("({a} {op} {b})", a=self.condition(tables, 0), op=rng.choice(["AND", "AND", "OR"]), b=self.condition(tables, 0))
        if choice == 8:
            return sql("{x} {op} {v}", v=value, op=op, x=x)
        return sql("{p}id {op} {n}", p=rng.choice(tables)[0], op=rng.choice(["<", ">"]), n=rng.randrange(40))

    # --- Statements ---

    def query(self):
        rng = self.rng
        table, other = rng.choice(list(self.columns)), rng.choice(list(self.columns))
        one, two = [("", table)], [("a.", table), ("b.", other)]
        choice = rng.randrange(10)
        where = lambda tables: sql(" WHERE {c}", c=self.condition(tables)) if rng.random() < 0.7 else ""
        if choice <= 2:
            values = [self.enum(one) for _ in range(rng.randint(1, 3))]
            order = ", ".join(f"{i + 1}{self.maybe(0.4, ' DESC')}" for i in range(len(values) + 1))
            return sql("SELECT {d}{v}, id FROM {t}{w} ORDER BY {o}", d=self.maybe(0.2, "DISTINCT "), v=join([v for v, _ in values]), t=table, w=where(one), o=order), [kind for _, kind in values] + [None]
        if choice == 3:
            value, kind = self.enum(one)
            return sql("SELECT {text}, {text} || '!' FROM {t}{w}", text=self.text_of(value, kind), t=table, w=where(one)), [None, None]
        if choice == 4:
            value, kind = self.enum(one)
            return sql("SELECT {v}, count(*), min(s), max(s), count(DISTINCT s) FROM {t}{w} GROUP BY 1 HAVING max(s) >= {x}", v=value, t=table, w=where(one), x=self.label("size")), [kind, None, "size", "size", None]
        if choice <= 6:
            on = sql("{x}", x="a.s = b.s") if rng.random() < 0.7 else self.condition(two)
            return sql("SELECT a.id, b.id, a.s, b.s FROM {t} a {join} {u} b ON {on}{w}", t=table, u=other, join=rng.choice(["JOIN", "JOIN", "LEFT JOIN", "FULL JOIN"]), on=on, w=where(two)), [None, None, "size", "size"]
        if choice == 7:
            (left, kind), right = self.enum(one), self.enum([("", other)])
            right = right[0] if right[1] == kind else self.label(kind)
            return sql("SELECT {a} FROM {t}{w} {op} SELECT {b} FROM {u}", a=left, t=table, w=where(one), op=rng.choice(["UNION", "UNION ALL", "INTERSECT", "EXCEPT"]), b=right, u=other), [kind]
        if choice == 8:
            value, kind = self.enum(one)
            return sql("SELECT k, n FROM (SELECT {v} AS k, count(*) AS n FROM {t}{w} GROUP BY 1) WHERE k {op} {x}", v=value, t=table, w=where(one), op=rng.choice(["<", ">", "=", "<>"]), x=self.label(kind, 0.02)), [kind, None]
        return sql("SELECT {f}(s) FROM {t}{w}", f=rng.choice(["min", "max"]), t=table, w=where(one)), ["size"]

    def value(self, kind, good=False):
        rng = self.rng
        if kind in self.types:
            return Pair("NULL") if rng.random() < 0.1 else self.label(kind, 0 if good else 0.02)
        choices = {"email": ["'x@y'", "'a@b'", "'q@q'"], "pos": ["1", "5", "99", "'7'"], "INTEGER": ["1", "2", "NULL"], "TEXT": ["'x'", "'small'", "NULL"]}[kind]
        wrong = {"email": ["'none'", "NULL"], "pos": ["0", "100", "'x'", "2.5"]}.get(kind)
        return Pair(rng.choice(wrong if wrong and not good and rng.random() < 0.15 else choices))

    def change(self, good=False):
        """INSERT, UPDATE, or DELETE. If `good`, every value fits its type, and every column with a domain gets one."""
        rng = self.rng
        table = rng.choice(list(self.columns))
        kinds = self.columns[table]
        word = rng.choice(WORDS)
        choice = rng.random()
        if choice < 0.6:
            names = [c for c, kind in kinds.items() if rng.random() < 0.8 or good and kind in DOMAINS]
            rows = [join([Pair(str(rng.randint(1, 40)) if rng.random() < 0.7 else "NULL")] + [self.value(kinds[c], good) for c in names]) for _ in range(rng.randint(1, 3))]
            return sql("INSERT{word} INTO {t}({names}) VALUES {rows}", word=word, t=table, names=", ".join(["id", *names]), rows=join([sql("({row})", row=row) for row in rows]))
        if choice < 0.9:
            column = rng.choice(list(kinds))
            kind = kinds[column]
            value = self.value(kind, good)
            if kind in self.types and rng.random() < 0.3:
                other = self.enum([("", table)], 0)
                value = other[0] if other[1] == kind or not good else value
                value = Pair(value.ours, value.theirs, value.wrong or other[1] != kind and value is other[0])
            return sql("UPDATE{word} {t} NOT INDEXED SET {c} = {v} WHERE {w}", word=word, t=table, c=column, v=value, w=self.condition([("", table)], 0))
        return sql("DELETE FROM {t} WHERE {w}", t=table, w=self.condition([("", table)], 0))

    def dump(self, table):
        return Pair(f"SELECT * FROM {table} ORDER BY id"), [None, *[kind if kind in self.types else None for kind in self.columns[table].values()]]

    def statements(self):
        """Pairs, each with the enum of its result columns, or None if it is a change."""
        # Most changes are in a transaction, because each commit waits for the disk.
        yield Pair("COMMIT", "SELECT 1 WHERE 0"), None
        yield Pair("BEGIN"), None
        for _ in range(25):
            yield self.change(), None
        for _ in range(STATEMENTS):
            choice = self.rng.random()
            if choice < 0.65:
                yield self.query()
            elif choice < 0.98:
                change = self.change()
                yield change, None
                if "OR ROLLBACK" in change.ours:
                    yield Pair("BEGIN"), None
                yield self.dump(self.rng.choice(list(self.columns)))
            else:
                yield Pair(self.rng.choice(["COMMIT", "COMMIT", "ROLLBACK"])), None
                yield Pair("ROLLBACK"), None
                kind = self.rng.choice(list(self.types))
                left = [label for label in LABELS if label not in self.types[kind]]
                if left:
                    # Outside of a transaction, so this list is always the one in the file.
                    self.types[kind].append(left[0])
                    yield Pair(f"ALTER TYPE {kind} ADD VALUE {quoted(left[0])}", "SELECT 1 WHERE 0"), None
                yield Pair("BEGIN"), None
        yield Pair("COMMIT"), None


def with_labels(printed, shown, types):
    """The rows of sqlite3 with labels for the numbers."""
    rows = printed.decode().splitlines()
    if not shown or not any(shown):
        return rows
    label = lambda value, kind: value if kind is None or value == "NULL" else types[kind][int(value) - 1]
    return ["|".join(label(value, kind) for value, kind in zip(row.split("|"), shown, strict=True)) for row in rows]


def compare_random(folder, seed):
    writer = Writer(seed)
    definitions, statements = [*writer.definitions()], [*writer.statements()]
    check(not any(pair.wrong for pair in definitions), "a definition is wrong", seed)
    # A statement that bqlite must refuse becomes one that sqlite3 refuses too.
    theirs = [KEEP_KEYS] + [pair.theirs for pair in definitions] + ["SELECT nothing" if pair.wrong else pair.theirs for pair, _ in statements]
    shown = [None] * (1 + len(definitions)) + [kinds for _, kinds in statements]
    model = folder / f"{seed}-model.db"
    rows, refused = run([*SQLITE_SHELL, str(model)], theirs)
    wanted = [with_labels(printed, kinds, writer.types) for printed, kinds in zip(rows, shown)]
    counts = collections.Counter({"statements": len(statements), "refused by both": len(refused)})

    ours = ["BEGIN"] + [pair.ours for pair in definitions] + [pair.ours for pair, _ in statements]
    with_indexes = [*ours]
    with_indexes[len(definitions)] = "; ".join([ours[len(definitions)], *[pair.ours for pair in writer.indexes]])
    ways = [("plain", ours, ""), ("indexes", with_indexes, "")] + [(way, programs.with_statistics(seed, with_indexes), way) for way in ["loops", "hashes", str(seed)]]
    files = []
    for name, texts, joins in ways:
        db = folder / f"{seed}-{name}.db"
        files.append(db)
        programs.create(db)
        programs.use_wal(db, always=seed % 2 == 0)
        found, errors = run([programs.bqlite, "shell", str(db)], texts, seed % 4 == 0, joins)
        for i, text in enumerate(texts):
            a, b = found[i].decode().splitlines(), wanted[i]
            if "ORDER BY" not in text:
                a, b = sorted(a), sorted(b)
            check(a == b and (i in errors) == (i in refused), f"seed {seed}, {name}, statement {i}", *texts[1 : 2 + len(definitions)], text, f"bqlite:  {a} {errors.get(i)}", f"sqlite3: {b} {refused.get(i)}", theirs[i])
        counts["queries with an index"] += sum("with the index" in line.decode() for line in run([programs.bqlite, "shell", str(db)], [f"EXPLAIN {text}" for text in ours if text.startswith("SELECT") and "FROM" in text], joins=joins)[0]) if name == "indexes" else 0

    compare_files(writer, model, files, counts)
    return counts


def compare_files(writer, model, files, counts):
    """sqlite3 changes the files of bqlite and the model, and must find the same rules in both. bqlite then shows the labels."""
    changes = [KEEP_KEYS, "BEGIN"] + [writer.change(good=True).theirs for _ in range(30)] + ["COMMIT", "ROLLBACK"]
    dumps = [writer.dump(table) for table in writer.columns]
    numbers = [pair.theirs for pair, _ in dumps]
    before = run([*SQLITE_SHELL, str(model)], numbers)[0]
    _, refused = run([*SQLITE_SHELL, str(model)], changes)
    after = run([*SQLITE_SHELL, str(model)], numbers)[0]
    labels = [with_labels(printed, kinds, writer.types) for printed, (_, kinds) in zip(after, dumps)]
    for db in files:
        look = ["PRAGMA integrity_check", *numbers]
        found = run([*SQLITE_SHELL, str(db)], look)[0]
        check(found == [b"ok\n", *before], f"sqlite3 reads something else in {db}", found, before)
        _, errors = run([*SQLITE_SHELL, str(db)], changes)
        check(errors.keys() == refused.keys(), f"sqlite3 finds other rules in {db}", *[f"{changes[i]}: {errors.get(i)} / {refused.get(i)}" for i in errors.keys() ^ refused.keys()])
        found = run([*SQLITE_SHELL, str(db)], look)[0]
        check(found == [b"ok\n", *after], f"sqlite3 wrote something else into {db}", found, after)
        shown = [part.decode().splitlines() for part in run([programs.bqlite, "shell", str(db)], numbers)[0][: len(numbers)]]
        check(shown == labels, f"bqlite does not show what sqlite3 wrote into {db}", shown, labels)
    counts["changes by sqlite3"] += len(changes)
    counts["refused by sqlite3 in both"] += len(refused)


# --- Cases ---

SHIRTS = """CREATE TYPE size AS ENUM ('small', 'medium', 'large');
CREATE DOMAIN email AS TEXT CHECK (VALUE LIKE '%_@_%');
CREATE TABLE shirts(id INTEGER PRIMARY KEY, s size, contact email);
"""


def new_file(folder, name, text=SHIRTS, log=False):
    db = folder / f"{name}.db"
    programs.create(db)
    if log:
        programs.use_wal(db, always=True)
    if text:
        run_bqlite(db, text)
    return db


def is_whole(db):
    check(sqlite(db, "PRAGMA integrity_check") == ["ok"], f"sqlite3 finds damage in {db}")


def refuses(db, text, reason):
    out, errors = shell(db, text)
    check(reason in errors and out == b"", f"expected a refusal: {text}", f"wanted: {reason}", out, errors)
    return errors


def compare_stored_text(folder):
    """What the file says about a table, for people and for sqlite3."""
    db = new_file(folder, "stored")
    run_bqlite(db, """CREATE TABLE t(s size DEFAULT 'small' CHECK (s <> 'large'), e size INTEGER CONSTRAINT mine CHECK (e IN('small','medium')), CHECK(s<'large'AND e>'small'));
CREATE INDEX part ON t(e) WHERE s = 'small'; INSERT INTO t(e) VALUES ('medium');""")
    check(sqlite(db, "SELECT sql FROM sqlite_master WHERE tbl_name = 't'") == [
        """CREATE TABLE t(s size INTEGER DEFAULT 1 CONSTRAINT "s <> 'large'" CHECK (s <> 3), e size INTEGER CONSTRAINT mine CHECK (e IN(1,2)), CONSTRAINT "s<'large'AND e>'small'" CHECK(s<3 AND e>1))""",
        "CREATE INDEX part ON t(e) WHERE s = 1",
    ], "the stored text is another one")
    check(sqlite(db, "SELECT * FROM t") == ["1|2"], "the numbers in the file are wrong")
    check(sqlite(db, "SELECT type, number, text FROM bqlite_types ORDER BY number DESC") == ["size|3|large", "size|2|medium", "size|1|small", "email||CREATE DOMAIN email AS TEXT CHECK (VALUE LIKE '%_@_%')"], "sqlite3 reads other types")
    check(sqlite(db, "SELECT text FROM t JOIN bqlite_types ON type = 'size' AND number = s") == ["small"], "sqlite3 cannot join the labels")
    refuses(db, "INSERT INTO t(e) VALUES ('small');", "CHECK constraint failed: s<'large'AND e>'small'")
    is_whole(db)


def compare_names(folder):
    """A type may have a name only if sqlite3 finds the same affinity with it. sqlite3 itself is the judge."""
    names = ["size", "point", "tint", "printer", "chart", "charly", "blobby", "clobber", "textile", "really", "floating", "doubled", "nothing2", "email", "context", "a_real_b", "uuid"]
    values = "VALUES (1.0), ('1'), ('1.5'), ('x'), (2.5), (x'41')"
    accepted = 0
    for base in ["INTEGER", "INT", "REAL", "TEXT", "BLOB", "NUMERIC"]:
        lines = sqlite(pathlib.Path(":memory:"), "".join(f"CREATE TABLE {name}(a {name} {base}, b {base}); INSERT INTO {name} SELECT column1, column1 FROM ({values}); SELECT count(*) FROM {name} WHERE typeof(a) <> typeof(b);\n" for name in names))
        db = new_file(folder, f"names-{base}", "")
        errors = run([programs.bqlite, "shell", str(db)], ["BEGIN", *[f"CREATE DOMAIN {name} AS {base}" for name in names], "COMMIT"])[1]
        for i, (name, different) in enumerate(zip(names, lines, strict=True)):
            # The other way is allowed: a name can be refused although these values show no difference.
            check(i + 1 in errors or different == "0", f"sqlite3 finds another affinity for a column with the type {name} {base}")
        accepted += len(names) - len(errors)
        is_whole(db)
    check(accepted > 60, "too many names are refused", accepted)
    # A name can also be a word of SQL. Then sqlite3 must still read the type and what comes after it.
    words = "ABORT CHECK CURRENT_DATE DESC GENERATED IF KEY NOT REPLACE SELECT STRICT TRUE VALUE WITH WITHOUT".split()
    db = new_file(folder, "words", "")
    for word in words:
        shell(db, f"""BEGIN; CREATE TYPE "{word}" AS ENUM ('a', 'b'); CREATE TABLE "t{word}"(x "{word}" DEFAULT 'b'); COMMIT;""")
    found = sqlite(db, "SELECT m.name, c.type, c.dflt_value FROM sqlite_master m JOIN pragma_table_info(m.name) c WHERE m.name LIKE 't%'")
    check(len(found) > 8 and all(row == f"{row.split('|')[0]}|{row.split('|')[0][1:]} INTEGER|2" for row in found), "sqlite3 reads another type", found)
    is_whole(db)


def compare_wrong_values(folder):
    """sqlite3 writes numbers without a label and texts. bqlite never shows them, says where they are, and can repair them."""
    db = new_file(folder, "wrong")
    run_bqlite(db, "INSERT INTO shirts VALUES (1, 'small', 'a@b'), (2, 'large', 'a@b'), (3, NULL, 'a@b'); CREATE INDEX by_s ON shirts(s);")
    for value, shown in [("4", "4"), ("0", "0"), ("-1", "-1"), ("1.5", "1.5"), ("'small'", "'small'"), ("x'01'", "X'01'")]:
        sqlite(db, f"UPDATE shirts SET s = {value} WHERE id = 2;")
        errors = refuses(db, "SELECT s FROM shirts WHERE id = 2;", f"row 2 of shirts has {shown} in the column s, but the type size has only the numbers 1 to 3")
        for query in ["SELECT max(s) FROM shirts WHERE id = 2", "SELECT CAST(s AS TEXT) FROM shirts WHERE id = 2", "SELECT s || '' FROM shirts WHERE id = 2", "SELECT k FROM (SELECT s AS k FROM shirts UNION SELECT 'small') WHERE k <> 'small'"]:
            refuses(db, f"{query};", f"row 2 of shirts has {shown}")
        # A copy of the wrong value, in this table or in another one.
        refuses(db, "INSERT INTO shirts(s) SELECT s FROM shirts WHERE id = 2;", f"shirts.s: {shown} is not the number of a label")
        check(run_bqlite(db, "SELECT id FROM shirts ORDER BY id; SELECT count(s) FROM shirts;") == ["1", "2", "3", "2"], "the other columns are lost")
        run_bqlite(db, re.search(r"run: (UPDATE .*;)", errors)[1])
        check(run_bqlite(db, "SELECT s FROM shirts ORDER BY id;") == ["small", "small", ""], "the message does not repair the row")
        is_whole(db)
    # A column that sqlite3 adds is one of the type, and its short rows get the default.
    sqlite(db, "ALTER TABLE shirts ADD COLUMN t size INTEGER DEFAULT 2;")
    check(run_bqlite(db, "SELECT DISTINCT t FROM shirts; SELECT count(*) FROM shirts WHERE t = 'medium';") == ["medium", "3"], "a new column of sqlite3 has another meaning")
    # Rows of bqlite_types that make no sense.
    sqlite(db, "UPDATE bqlite_types SET number = 7 WHERE text = 'large';")
    refuses(db, "SELECT s FROM shirts;", "the rows of the type size in bqlite_types are wrong")
    sqlite(db, "UPDATE bqlite_types SET number = 3 WHERE text = 'large';")
    run_bqlite(db, "SELECT s FROM shirts;")


def compare_transactions(folder):
    """Types and rows go back together, also when a statement fails in the middle."""
    db = new_file(folder, "back", "")
    empty = db.read_bytes()
    run_bqlite(db, f"BEGIN; {SHIRTS} INSERT INTO shirts(s) VALUES ('large'); SELECT s FROM shirts; ROLLBACK;")
    check(db.read_bytes() == empty, "a rollback left something of a type")
    run_bqlite(db, SHIRTS + "INSERT INTO shirts VALUES (1, 'small', 'a@b'), (2, 'medium', 'c@d');")
    for text, left in [
        ("BEGIN; ALTER TYPE size ADD VALUE 'huge'; UPDATE shirts SET s = 'huge'; ROLLBACK;", ["1|small|a@b", "2|medium|c@d"]),
        ("BEGIN; ALTER TYPE size ADD VALUE 'huge'; INSERT OR ROLLBACK INTO shirts VALUES (3, 'huge', 'none');", ["1|small|a@b", "2|medium|c@d"]),
        ("INSERT INTO shirts VALUES (3, 'large', 'a@b'), (4, 'large', 'none');", ["1|small|a@b", "2|medium|c@d"]),
        ("INSERT OR IGNORE INTO shirts VALUES (3, 'large', 'a@b'), (4, 'large', 'none'), (5, NULL, NULL);", ["1|small|a@b", "2|medium|c@d", "3|large|a@b", "5||"]),
        ("INSERT OR FAIL INTO shirts VALUES (6, 'large', 'a@b'), (7, 'large', 'none'), (8, 'small', 'a@b');", ["1|small|a@b", "2|medium|c@d", "3|large|a@b", "5||", "6|large|a@b"]),
        ("INSERT OR REPLACE INTO shirts VALUES (6, 'small', 'none');", ["1|small|a@b", "2|medium|c@d", "3|large|a@b", "5||", "6|large|a@b"]),
        ("INSERT OR REPLACE INTO shirts VALUES (6, 'small', 'f@g');", ["1|small|a@b", "2|medium|c@d", "3|large|a@b", "5||", "6|small|f@g"]),
        ("UPDATE shirts SET contact = CASE WHEN id < 5 THEN 'x@y' ELSE 'none' END;", ["1|small|a@b", "2|medium|c@d", "3|large|a@b", "5||", "6|small|f@g"]),
        ("DELETE FROM shirts WHERE s > 'small' OR s IS NULL;", ["1|small|a@b", "6|small|f@g"]),
    ]:
        shell(db, text)
        check(run_bqlite(db, "SELECT * FROM shirts;") == left, f"other rows are left after: {text}", run_bqlite(db, "SELECT * FROM shirts;"))
        refuses(db, "SELECT CAST('huge' AS size);", "'huge' is not a label of size")
        is_whole(db)


def compare_sessions(folder):
    """A transaction that used a type fails if another session changed the types in between."""
    begin = "BEGIN CONCURRENT;"
    for number, (first, second, winner, refused, rows) in enumerate([
        # What the transaction does, what the other session does before its COMMIT, and a query with its rows afterwards.
        ("INSERT INTO shirts(s) VALUES ('small');", "ALTER TYPE size ADD VALUE 'huge'; INSERT INTO shirts(s) VALUES ('huge');", "SELECT s FROM shirts;", True, ["huge"]),
        ("ALTER TYPE size ADD VALUE 'huge';", "ALTER TYPE size ADD VALUE 'tiny';", "SELECT number, text FROM bqlite_types WHERE number > 3;", True, ["4|tiny"]),
        ("CREATE TYPE color AS ENUM ('red');", "CREATE TYPE color AS ENUM ('blue');", "SELECT text FROM bqlite_types WHERE type = 'color';", True, ["blue"]),
        ("DROP TABLE shirts; DROP TYPE size;", "CREATE TABLE more(s size); INSERT INTO more VALUES ('large');", "SELECT s FROM more;", True, ["large"]),
        ("SELECT max(s) FROM shirts;", "ALTER TYPE size ADD VALUE 'huge';", "SELECT count(*) FROM bqlite_types;", False, ["5"]),
        ("INSERT INTO shirts(s) VALUES ('small');", "INSERT INTO shirts(id, s) VALUES (7, 'large');", "SELECT s FROM shirts WHERE id = 7;", None, ["large"]),
    ]):
        db = new_file(folder, f"sessions-{number}", log=True)
        a, b = bqlite_session(db), bqlite_session(db)
        a.run(f"{begin} {first}")
        check("error" not in b.run(second), f"the other session must not wait: {second}")
        check("nothing" in a.run("SELECT nothing;"), "the first session is still there")
        answer = a.run("COMMIT;")
        if refused is not None:
            check(("error" in answer) == refused, f"after {second}, the transaction must {'fail' if refused else 'work'}: {first}", answer)
        check(run_bqlite(db, winner) == rows, "the other session lost its change", first, second, run_bqlite(db, winner))
        if refused:
            again = a.run(f"{begin} {first} COMMIT;")
            check(("error" in again) == ("color" in first or "DROP" in first), f"the transaction cannot run again: {first}", again)
        a.leave()
        b.leave()
        is_whole(db)

    # Several threads fill one table while two of them add labels. Many transactions fail, and those that did not must fit together:
    # the label `l1_5` belongs to the row `1@5`.
    db = new_file(folder, "threads", log=True)
    files = []
    for i in range(6):
        files.append(folder / f"thread{i}.sql")
        lines = []
        for j in range(20):
            lines.append(f"{begin} INSERT INTO shirts VALUES ({100 * i + j}, '{['small', 'medium', 'large'][j % 3]}', '{i}@{j}'); COMMIT;")
            if i < 2:
                lines.append(f"{begin} ALTER TYPE size ADD VALUE 'l{i}_{j}'; UPDATE shirts SET s = 'l{i}_{j}' WHERE id = {100 * i + j}; COMMIT;")
        files[-1].write_text("\n".join([*lines, "ROLLBACK;", f"SELECT 'rows', count(*) FROM shirts WHERE contact LIKE '{i}@%';\n"]))
    done = programs.subprocess.run([programs.bqlite, "parallel", str(db), *map(str, files)], capture_output=True, text=True, timeout=120)
    counts = [int(count) for count in re.findall(r"^rows\|(\d+)$", done.stdout, re.MULTILINE)]
    rows = [row.split("|") for row in run_bqlite(db, "SELECT s, contact FROM shirts;")]
    check(len(counts) == 6 and sum(counts) == len(rows) >= 20, "the threads and the file have other rows", counts, len(rows), done.stdout[-2000:])
    added = [(label, contact) for label, contact in rows if label.startswith("l") and label != "large"]
    check(added and all(label[1:] == contact.replace("@", "_") for label, contact in added), "a label belongs to another row", rows)
    is_whole(db)

def main():
    started = time.monotonic()
    with tempfile.TemporaryDirectory() as name:
        folder = pathlib.Path(name)
        programs.build(folder, syncs=False)
        cases = [compare_stored_text, compare_names, compare_wrong_values, compare_transactions, compare_sessions]
        counts = programs.run_together([(case, folder) for case in cases] + [(compare_random, folder, seed) for seed in range(ROUNDS)])
        counts = sum([count for count in counts if count], collections.Counter())
    check(counts["queries with an index"] > ROUNDS * 5 and counts["refused by both"] > ROUNDS * 5 and counts["refused by sqlite3 in both"] > ROUNDS, "the random statements test too little", counts)
    print("  " + ", ".join(f"{what}: {count:,}" for what, count in counts.items()))
    print(f"compare_types: enums and domains give the rows of plain columns in sqlite3 ({time.monotonic() - started:.0f} s)")


if __name__ == "__main__":
    main()
