"""Changes random tables with ALTER TABLE in bqlite and in sqlite3. Exits with 1 at the first difference.

sqlite3 makes each database: tables, indexes, views, and triggers with odd names, comments, and spaces. They use the names of the
tables and columns in many ways. Then both programs run the same ALTER statements on their own copy. Some are wrong on purpose. After each
one, the list of tables, all rows, and the reason of an error must be the same, and SQLite finds no damage. Now and then the two
programs take the file of the other one.

Run from the repository root: python3 -I tests/compare_alter.py [--full]
"""

import collections
import pathlib
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import compare_search
import programs
from programs import SQLITE, check

FULL = "--full" in sys.argv
STEPS = 8

# Without the first PRAGMA, sqlite3 refuses to change anything if a view inside a view has MATCH.
# sqlite3 on a Mac leaves the old name in views and triggers, unless the second PRAGMA says no. bqlite always checks foreign keys.
SETTINGS = "PRAGMA trusted_schema = ON; PRAGMA legacy_alter_table = OFF; PRAGMA foreign_keys = ON;\n"

# How an error begins in sqlite3 and in bqlite, or what it contains.
REASONS = [
    # The text after the change makes no sense. bqlite checks some of it in another order, so its error can be another one.
    (r"^error in (table|index|view|trigger) ", "^error in |PRIMARY KEY or a UNIQUE|duplicate column name|there is no column|unknown column|no column named|query inside"),
    (r"there is already another table or index", "exists already"), (r"object name reserved", "belong to SQLite"), (r"may not be altered$", "may not be altered|is a view"),
    (r"^no such table", "there is no table"), (r"^no such column", "there is no column"), (r"^cannot (rename|drop|edit) .*view|column to a view", "is a view"),
    (r"duplicate column name", "duplicate column name|appears twice"), (r"PRIMARY KEY column$", "PRIMARY KEY"), (r"UNIQUE column$", "UNIQUE"),
    (r"cannot drop (PRIMARY KEY|UNIQUE) column", "PRIMARY KEY or a UNIQUE"), (r"no other columns exist", "no other columns exist"), (r"NOT NULL column with default value NULL", "NOT NULL column with default value NULL"),
    (r"non-constant default", "not constant"), (r"REFERENCES column with non-NULL", "REFERENCES column with another default"), (r"constraint failed", "constraint failed"),
    (r"constraint .* already exists", "constraint .* exists already"), (r"no such constraint", "there is no constraint"), (r"may not be dropped", "cannot be dropped"),
    (r"type mismatch on DEFAULT", "cannot store"), (r"(missing|unknown) datatype", "(missing|unknown) datatype"), (r"default value of column .* is not constant", ""),
    (r"syntax error|incomplete input", r"expected|does not support"), (r"misuse of aggregate", "misuse of aggregate"),
]

TABLE_NAMES = ["t", "u", "people", "T3", '"my table"', "[odd-one]", "`tick`", '"select"', "é"]
COLUMN_NAMES = ["a", "b", "c", "d", "Name", '"x y"', "[key]", '"from"', "`q``r`", "ünder", "a1", "value"]


def plain(name):
    """The name without its quotes."""
    if name[0] not in "\"[`'":
        return name
    end = {"[": "]"}.get(name[0], name[0])
    return name[1:-1].replace(end * 2, end) if end != "]" else name[1:-1]


def upper(name):
    """The name in capitals. For SQLite, only the letters of ASCII have two forms."""
    return "".join(letter.upper() if letter.isascii() else letter for letter in name)


class Writer:
    def __init__(self, seed):
        self.r = random.Random(seed)
        # The columns of each table, and those of each view.
        self.tables, self.views, self.kinds = {}, {}, collections.Counter()
        self.number = 0

    # --- Text ---

    def chance(self, part):
        return self.r.random() < part

    def name(self, name):
        """A name in one of its spellings."""
        text = plain(name)
        ways = [name, name, name]
        if re.fullmatch(r"\w+", name):
            ways += [upper(name), f'"{text}"', f"[{text}]", f"`{text}`"]
        return self.r.choice(ways)

    def space(self):
        return self.r.choice([" "] * 12 + ["  ", "\n", "\t", " /* a */ ", " -- b\n", "/**/", " /* \"t\" 'b' */\n "])

    def loose(self, sql):
        """The same SQL with other spaces. No text in quotes of these statements has a space, except in names."""
        parts = re.split(r"""("[^"]*"|'[^']*'|\[[^\]]*\]|`[^`]*`|/\*.*?\*/|\s+)""", sql)
        return "".join(self.space() if part and part.isspace() and self.chance(0.3) else part for part in parts)

    # --- Expressions and queries. A scope is a list of (name before the dot, columns, whether the name is needed). ---

    def column(self, scope):
        if not scope:
            return self.literal()
        prefix, columns, needed = self.r.choice(scope)
        if not needed and self.chance(0.05) and prefix:
            return f"{self.name(prefix)}.rowid"
        column = self.name(self.r.choice(columns))
        same = sum(plain(column).lower() in [plain(c).lower() for c in other] for _, other, need in scope if not need)
        return f"{self.name(prefix)}.{column}" if prefix and (needed or same != 1 or self.chance(0.3)) else column

    def literal(self):
        # The third kind is a text in the quotes of names.
        return self.r.choice(["1", "2.5", "NULL", "'a'", "'b'", "'it''s'", '"no name"', '"zz"', "x'00'", "-3"])

    def value(self, scope, depth=2):
        r = self.r
        if depth <= 0 or self.chance(0.4):
            return self.column(scope) if self.chance(0.8) else self.literal()
        a, b = self.value(scope, depth - 1), self.value(scope, depth - 1)
        return r.choice([
            lambda: f"{a} + {b}", lambda: f"({a} || {b})", lambda: f"coalesce({a}, {b})", lambda: f"abs({a})", lambda: f"CAST({a} AS a)", lambda: f"{a} COLLATE nocase",
            lambda: f"CASE WHEN {a} THEN {b} END", lambda: f"CASE {a} WHEN {b} THEN 1 ELSE {a} END", lambda: f"no_such_function({a})", lambda: f"(SELECT max({self.column(scope)}))",
            lambda: f"({self.query(scope, 1, depth - 1)})", lambda: f"-{a}", lambda: f"iif({a}, {b}, {a})",
        ])()

    def condition(self, scope, depth=2, queries=True):
        a, b = self.value(scope, depth - 1 if queries else 0), self.value(scope, 0)
        found = [f"{a} = {b}", f"{a} > 5", f"{a} IS NOT {b}", f"{a} IN ({b}, 1)", f"{a} BETWEEN {b} AND 9", f"{a} LIKE 'a%'", f"{a} IS NULL", f"NOT {a} < {b}", f"{a} NOTNULL"]
        if queries and depth > 0:
            found += [f"EXISTS ({self.query(scope, 1, depth - 1)})", f"{a} IN ({self.query(scope, 1, depth - 1)})", f"{a} MATCH 'a OR b'", f"{a} NOT MATCH {b} || 'c'"]
        one = self.r.choice(found)
        return f"{one} {self.r.choice(['AND', 'OR'])} {self.condition(scope, depth - 1, queries)}" if depth > 0 and self.chance(0.3) else one

    def source(self, depth, hidden, scope):
        """Something after FROM, and its part of the scope."""
        self.number += 1
        alias = self.r.choice([f"x{self.number}", f"x{self.number}", "a", "t", plain(self.r.choice(["b", "u"]))])
        if any(alias.lower() == plain(prefix or "").lower() for prefix, _, _ in scope):
            alias = f"x{self.number}"
        if depth > 0 and self.chance(0.2):
            columns = self.r.sample(["a", "b", "k", "m"], 2)
            inner = self.query([], 2, depth - 1, names=columns if self.chance(0.7) else None)
            return f"({inner}) AS {alias}", (alias, columns, False)
        places = {**self.tables, **self.views, **{name: columns for name, columns in hidden.items()}}
        name = self.r.choice([*places])
        columns = places[name]
        taken = any(plain(name).lower() == plain(prefix or "").lower() for prefix, _, _ in scope)
        if taken or self.chance(0.4):
            return f"{self.name(name)} {self.r.choice(['AS ', ''])}{alias}", (alias, columns, False)
        return self.name(name), (name, columns, False)

    def query(self, outer, width, depth, names=None, hidden=None):
        r, hidden = self.r, dict(hidden or {})
        with_ = ""
        if depth > 0 and self.chance(0.15):
            # The name can hide a table.
            name = r.choice(["q", r.choice([*self.tables])])
            columns = ["a", "m"]
            uses = "" if self.chance(0.5) else "(a, m)"
            with_ = f"WITH {self.name(name)}{uses} AS ({self.query([], 2, depth - 1, names=columns)}) "
            hidden = {**hidden, name: columns}
            hidden = {key: value for key, value in hidden.items()}
        parts = [self.select(outer, width, depth, names, hidden)]
        if self.chance(0.1):
            parts.append(self.select(outer, width, depth, None, hidden)[0:1] + (parts[0][1],))
        text = f" {r.choice(['UNION', 'UNION ALL', 'EXCEPT'])} ".join(part[0] for part in parts)
        order = ""
        if self.chance(0.2):
            terms = parts[0][1]
            order = f" ORDER BY {r.choice(terms + ['1'])}{r.choice(['', ' DESC'])}"
        return f"{with_}{text}{order}{r.choice(['', '', '', ' LIMIT 5'])}"

    def select(self, outer, width, depth, names, hidden):
        """One SELECT, and what ORDER BY can use."""
        r = self.r
        first, one = self.source(depth, hidden, [])
        scope, text = [one], first
        if self.chance(0.3):
            second, other = self.source(depth, hidden, scope)
            scope.append(other)
            join = r.choice([", ", " JOIN ", " LEFT JOIN ", " CROSS JOIN "])
            text += f"{join}{second}"
            shared = [c for c in one[1] if plain(c).lower() in [plain(o).lower() for o in other[1]]]
            if join != ", " and shared and self.chance(0.1):
                text += f" USING ({self.name(r.choice(shared))})"
            elif join != ", " and self.chance(0.7):
                text += f" ON {self.condition(scope, 1, False)}"
        inside = scope + outer
        items = []
        for i in range(width):
            value = self.value(inside, min(depth, 1))
            alias = names[i] if names else r.choice([None, None, "a", "k", "b"])
            items.append((value, alias))
        # Without a space, a name before the quotes needs one when it gets quotes itself.
        columns = ", ".join(value + (r.choice([f" AS {alias}", f" {alias}", f'"{alias}"' if value[-1] != '"' else f" {alias}"]) if alias else "") for value, alias in items)
        usable = [alias for _, alias in items if alias] + [value for value, _ in items if re.fullmatch(r"\w+", value)]
        if width == 2 and names is None and self.chance(0.2):
            columns = r.choice(["*", f"{self.name(one[0])}.*", f"{columns}, *"])
            usable = [self.name(one[1][0])] if len(scope) == 1 else []
        where = f" WHERE {self.condition(inside, min(depth, 1))}" if self.chance(0.5) else ""
        group = ""
        if self.chance(0.15) and "*" not in columns:
            group = f" GROUP BY {self.column(scope)}" + (f" HAVING max({self.column(scope)}) > {self.literal()}" if self.chance(0.5) else "")
        return f"SELECT {r.choice(['', '', 'DISTINCT '])}{columns} FROM {text}{where}{group}", usable

    # --- The database ---

    def table(self, name, parents):
        r = self.r
        columns = r.sample(COLUMN_NAMES, r.randint(2, 5))
        self.tables[name] = columns
        scope = [(name, columns, False)]
        parts, keys, primary = [], [], r.choice(["", "", "integer", "auto", "column", "table"])
        for i, column in enumerate(columns):
            kind = r.choice(["", " INT", " TEXT", " VARCHAR(10)", " REAL", " a", " b c"])
            rules = []
            if i == 0 and primary in ("integer", "auto"):
                kind, rules = " INTEGER", ["PRIMARY KEY" + (" AUTOINCREMENT" if primary == "auto" else "")]
            elif i == 0 and primary == "column":
                rules.append(r.choice(["PRIMARY KEY", "CONSTRAINT p PRIMARY KEY DESC"]))
            else:
                rules += [rule for rule in [
                    r.choice(["", "", "", "UNIQUE"]), r.choice(["", "", "", "NOT NULL", "CONSTRAINT nn NOT NULL ON CONFLICT ABORT", "NULL"]),
                    r.choice(["", "", "DEFAULT 5", "DEFAULT 'a'", "DEFAULT (-(2))", "CONSTRAINT d DEFAULT b", "DEFAULT \"b\""]), r.choice(["", "", "COLLATE nocase", "CONSTRAINT co COLLATE rtrim"]),
                    f"{r.choice(['', 'CONSTRAINT k' + str(i) + ' '])}CHECK ({self.condition(scope, 1, False)} OR 1)" if self.chance(0.2) else "",
                    self.reference(parents, 1) if parents and self.chance(0.2) else "",
                ] if rule]
                r.shuffle(rules)
            parts.append(" ".join([column + kind, *rules]))
        if primary == "table":
            keys.append(f"PRIMARY KEY ({', '.join(map(self.name, r.sample(columns, 2)))})")
        if self.chance(0.2):
            keys.append(f"CONSTRAINT \"u q\" UNIQUE ({self.name(columns[-1])} COLLATE nocase, {self.name(columns[0])} DESC)")
        for i in range(r.choice([0, 0, 1, 2])):
            keys.append(f"{r.choice(['', f'CONSTRAINT c{i} '])}CHECK ({self.condition(scope, 1, False)} OR 1){r.choice(['', ' ON CONFLICT FAIL'])}")
        if parents and self.chance(0.3):
            two = r.sample(columns, 2)
            keys.append(f"{r.choice(['', 'CONSTRAINT f '])}FOREIGN KEY ({', '.join(map(self.name, two))}) {self.reference(parents, 2)}")
        r.shuffle(keys)
        rules = keys[0] if keys else ""
        for key in keys[1:]:
            rules += f"{r.choice([', ', ', ', ' '])}{key}"
        end = r.choice(["", "", " ", "/* end */"])
        tail = " WITHOUT ROWID" if primary in ("column", "table") and self.chance(0.1) else ""
        return self.loose(f"CREATE TABLE {name}{r.choice(['', ' '])}({', '.join(parts + ([rules] if rules else []))}{end})") + tail

    def reference(self, parents, count):
        parent = self.r.choice(parents)
        columns = self.tables[parent]
        names = f"({', '.join(map(self.name, self.r.sample(columns, count)))})" if self.chance(0.7) else ""
        return f"REFERENCES {self.name(parent)}{names}{self.r.choice(['', ' ON DELETE CASCADE', ' DEFERRABLE INITIALLY DEFERRED'])}"

    def index(self, i):
        table = self.r.choice([*self.tables])
        columns = self.tables[table]
        parts = [self.name(column) + self.r.choice(["", " DESC", " COLLATE nocase"]) for column in self.r.sample(columns, self.r.randint(1, 2))]
        where = f" WHERE {self.condition([(table, columns, False)], 1, False)}" if self.chance(0.4) else ""
        return self.loose(f"CREATE INDEX {self.r.choice(['i', 'a', 'odd'])}{i} ON {self.name(table)}({', '.join(parts)}){where}")

    def view(self, i):
        width = self.r.randint(1, 2)
        names = self.r.choice([None, ["a", "k"][:width]])
        outside = self.r.choice([None, ["b", "a"][:width]])
        text = self.query([], width, 2, names)
        if self.chance(0.08):
            # sqlite3 can read it, but bqlite cannot.
            table = self.r.choice([*self.tables])
            text = f"SELECT row_number() OVER (ORDER BY {self.name(self.tables[table][0])}) AS a, 1 AS k FROM {self.name(table)}"
            outside, names = None, ["a", "k"]
        name = f"v{i}"
        if (outside or names) and "*" not in text:
            self.views[name] = outside or names
        return self.loose(f"CREATE VIEW {name}{'(' + ', '.join(outside) + ')' if outside else ''} AS {text}")

    def trigger(self, i):
        r = self.r
        on_view = bool(self.views) and self.chance(0.2)
        places = self.views if on_view else self.tables
        table = r.choice([*places])
        columns = places[table]
        event = r.choice(["INSERT", "DELETE", "UPDATE", f"UPDATE OF {', '.join(map(self.name, r.sample(columns, 1)))}"])
        rows = [(name, columns, True) for name in ("new", "OLD") if not (name == "new" and event == "DELETE" or name == "OLD" and event == "INSERT")]
        when = f" WHEN {self.condition(rows, 1)}" if self.chance(0.4) else ""
        steps = "".join(f" {self.step(rows)};" for _ in range(r.randint(1, 3)))
        return self.loose(f"CREATE TRIGGER g{i} {'INSTEAD OF' if on_view else r.choice(['BEFORE', 'AFTER', ''])} {event} ON {self.name(table)}{r.choice(['', ' FOR EACH ROW'])}{when} BEGIN{steps} END")

    def step(self, rows):
        r = self.r
        table = r.choice([*self.tables])
        columns = self.tables[table]
        scope = [(table, columns, False)] + rows
        kind = r.choice(["insert", "insert", "update", "delete", "select", "upsert", "raise"])
        if kind == "update":
            sets = ", ".join(f"{self.name(column)} = {self.value(scope, 1)}" for column in r.sample(columns, r.randint(1, 2)))
            return f"UPDATE {r.choice(['', 'OR IGNORE '])}{self.name(table)} SET {sets} WHERE {self.condition(scope, 1)}"
        if kind == "delete":
            return f"DELETE FROM {self.name(table)} WHERE {self.condition(scope, 1)}"
        if kind == "select":
            return self.query(rows, 1, 1)
        if kind == "raise":
            return f"SELECT RAISE({r.choice(['IGNORE', chr(65) + 'BORT, ' + chr(39) + 'a' + chr(39)])}) WHERE {self.condition(rows, 0)}"
        names = r.sample(columns, 2)
        values = r.choice([f"VALUES ({self.value(rows, 1)}, {self.value(rows, 1)})", self.query(rows, 2, 1)])
        text = f"{r.choice(['INSERT', 'REPLACE', 'INSERT OR IGNORE'])} INTO {self.name(table)}({', '.join(map(self.name, names))}) "
        if kind == "insert":
            return text + values
        update = f"{self.name(names[0])} = excluded.{self.name(names[1])}, {self.name(names[1])} = {self.value(scope, 1)}"
        return f"INSERT INTO {self.name(table)}({', '.join(map(self.name, names))}) VALUES (1, {self.value(rows, 1)}) ON CONFLICT ({self.name(names[0])}) DO UPDATE SET {update} WHERE {self.condition(scope, 1)}"

    def create(self):
        r = self.r
        names = r.sample(TABLE_NAMES, r.randint(1, 3))
        statements = []
        for i, name in enumerate(names):
            statements.append(self.table(name, names[: i + 1] if self.chance(0.5) else names[:i]))
        statements += [self.index(i) for i in range(r.randint(0, 3))] + [self.view(i) for i in range(r.randint(0, 3))] + [self.trigger(i) for i in range(r.choice([0, 0, 1, 2]))]
        return statements

    # --- ALTER TABLE ---

    def alter(self, tables):
        """One statement, and its kind. `tables` has the columns of all tables as they are now."""
        r = self.r
        table = r.choice([*tables])
        columns = tables[table]
        shown = quoted(table) if self.chance(0.5) or not re.fullmatch(r"\w+", table) or table == "select" else table
        column = quoted(r.choice(columns)) if self.chance(0.97) else "missing"
        scope = [(shown, [quoted(c) for c in columns], False)]
        new = r.choice([*COLUMN_NAMES, "zz", '"no name"', "'in quotes'", "fresh", "Fresh", upper(quoted(r.choice(columns)))])
        kind = r.choice(["RENAME TO", "RENAME COLUMN", "RENAME COLUMN", "RENAME COLUMN", "ADD COLUMN", "ADD COLUMN", "DROP COLUMN", "DROP COLUMN", "SET NOT NULL", "DROP NOT NULL", "ADD CHECK", "DROP CONSTRAINT", "DROP CONSTRAINT", "wrong", "wrong"])
        word = r.choice(["COLUMN ", ""])
        if kind == "RENAME TO":
            rest = f"RENAME TO {r.choice([*TABLE_NAMES, 'fresh', 'Fresh', chr(39) + 'in quotes' + chr(39), 'x1', 'q', 'i0', 'v0', 'sqlite_a'])}"
        elif kind == "RENAME COLUMN":
            rest = f"RENAME {word}{column} TO {new}"
        elif kind == "ADD COLUMN":
            default = r.choice(["DEFAULT 5", "DEFAULT -2.5", "DEFAULT 'a'", "DEFAULT (- -3)", "DEFAULT (CAST('7' AS INT))", "DEFAULT a", "DEFAULT \"b\"", "DEFAULT (true)", "DEFAULT NULL", "DEFAULT x'0102'", "DEFAULT (+'8')",
                                "DEFAULT CURRENT_DATE", "DEFAULT (1 + 1)", "DEFAULT (abs(1))"][: 11 if self.chance(0.6) else None])
            check_ = f"{r.choice(['', 'CONSTRAINT added '])}CHECK ({self.condition(scope + [('', [new], False)], 1, False)}{r.choice(['', ' OR 1'])})"
            rules = [default if self.chance(0.6) else "", "NOT NULL" if self.chance(0.3) else "", check_ if self.chance(0.3) else "", r.choice(["", "", "", "", "UNIQUE", "PRIMARY KEY", "COLLATE nocase"]), f"REFERENCES {shown}" if self.chance(0.1) else ""]
            r.shuffle(rules)
            rest = f"ADD {word}{new}{r.choice(['', ' INT', ' TEXT', ' REAL', ' b c(5, 2)'])} {' '.join(rule for rule in rules if rule)}{r.choice(['', ' ', ' /* new */'])}"
        elif kind == "DROP COLUMN":
            # The last column is often a new one that nothing uses yet.
            rest = f"DROP {word}{quoted(columns[-1]) if self.chance(0.6) else column}"
        elif kind == "SET NOT NULL":
            rest = f"ALTER {word}{column} SET NOT NULL{r.choice(['', '', ' ON CONFLICT IGNORE', ' /* now */', ' -- now'])}"
        elif kind == "DROP NOT NULL":
            rest = f"ALTER {word}{column} DROP NOT NULL"
        elif kind == "ADD CHECK":
            rest = f"ADD {r.choice(['', '', 'CONSTRAINT c0 ', 'CONSTRAINT ' + chr(34) + 'new one' + chr(34) + ' '])}CHECK ({self.condition(scope, 1, False)}{r.choice(['', ' OR 1', ' OR 1', ' OR 1'])}){r.choice(['', '', ' ON CONFLICT ABORT', ' /* rule */', ' -- rule'])}"
        elif kind == "DROP CONSTRAINT":
            rest = f"DROP CONSTRAINT {r.choice(['nn', 'NN', 'c0', 'c1', 'k1', 'k2', 'd', 'co', 'p', 'p', 'f', 'f', chr(34) + 'u q' + chr(34), 'added', chr(34) + 'new one' + chr(34)])}"
        else:
            place, rest = r.choice([
                (shown, "ADD CHECK ((SELECT 1))"), (shown, "ADD CHECK (max(rowid) > 1)"), (shown, "ADD UNIQUE (a)"), (shown, "DROP"), (shown, "ALTER a SET DEFAULT 5"), (shown, "RENAME a"), ("missing", "RENAME TO b"), ("missing", "DROP a"),
                ("missing", "ADD z"), ("missing", "RENAME a TO b"), ("missing", "ALTER a SET NOT NULL"), ("missing", "ADD CHECK (1)"), ("sqlite_master", "RENAME TO b"), ("sqlite_master", "ADD z"), ("sqlite_master", "DROP sql"), ("sqlite_master", "RENAME name TO b"),
                ("v0", "RENAME TO b"), ("v0", "ADD z"), ("v0", "DROP a"), ("v0", "RENAME a TO b"), ("v0", "ALTER a DROP NOT NULL"), ("v0", "ADD CHECK (1)"), (shown, "ADD z CHECK (missing > 1)"), (shown, "ADD CHECK (missing > 1)"), (shown, "ADD a a a UNIQUE"),
            ])
            return f"ALTER TABLE {place} {rest}", kind
        return f"ALTER TABLE {shown} {rest}", kind


def quoted(name):
    return '"' + name.replace('"', '""') + '"'


# --- The two programs ---


def open_file(db):
    file = sqlite3.connect(db, isolation_level=None)
    file.text_factory = bytes
    return file


def state(db):
    """The list of tables, and all rows of all tables."""
    file = open_file(db)
    listed = file.execute("SELECT rowid, * FROM sqlite_master").fetchall()
    rows = {}
    for _, kind, name, _, _, sql in listed:
        if kind == b"table":
            rowid = "" if b"WITHOUT ROWID" in sql else "_rowid_, "
            try:
                rows[name] = file.execute(f"SELECT {rowid}* FROM {quoted(name.decode())}").fetchall()
            except sqlite3.Error as error:
                rows[name] = str(error)
    damage = file.execute("PRAGMA integrity_check").fetchall()
    file.close()
    return listed, rows, damage


def table_columns(db):
    file = sqlite3.connect(db, isolation_level=None)
    tables = [name for name, in file.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
    found = {name: [row[1] for row in file.execute(f"PRAGMA table_info({quoted(name)})")] for name in tables}
    file.close()
    return found


def alter_sqlite(db, sql):
    done = subprocess.run([*SQLITE, str(db)], input=f"{SETTINGS}{sql}\n;".encode(), capture_output=True)
    programs.use_wal(db)
    return re.sub(r"^(Runtime|Parse)? ?[Ee]rror near line \d+: ", "", done.stderr.decode().split("\n")[0]).strip()


def alter_bqlite(db, sql):
    out, errors = programs.shell(db, f"{sql}\n;")
    check(out == b"", "ALTER TABLE printed something", sql, out[:200])
    return re.sub(r"^error near line \d+: ", "", errors).strip()


def fill(db, writer, tables):
    """Some rows, as far as the rules let them in."""
    file = sqlite3.connect(db, isolation_level=None)
    for name, columns in tables.items():
        for _ in range(writer.r.choice([0, 1, 5, 40])):
            values = ", ".join(writer.r.choice(["NULL", "1", "2.5", "'a'", "'text'", "x'0001'", "7000", "-1", f"'{'long ' * 300}'", str(writer.r.randint(1, 10**9))]) for _ in columns)
            try:
                file.execute(f"INSERT INTO {quoted(name)} VALUES ({values})")
            except sqlite3.Error:
                pass  # A rule, or a trigger, does not like it.
    if writer.chance(0.3):
        file.execute("ANALYZE")
    file.close()


def compare(folder, seed):
    writer, kinds = Writer(seed), collections.Counter()
    ours, theirs, copy = (folder / f"{seed}-{who}.db" for who in ("bqlite", "sqlite3", "newer"))
    statements = writer.create()
    # sqlite3 refuses some of the statements, because they are random. The others make the database.
    subprocess.run([*(part for part in SQLITE if part != "-bail"), str(ours)], input="\n;\n".join([*statements, ""]).encode(), capture_output=True)
    programs.use_wal(ours)
    tables = table_columns(ours) if ours.exists() else {}
    if not tables:
        return kinds
    fill(ours, writer, tables)
    shutil.copy(ours, theirs)
    history = [*statements]
    for step in range(STEPS):
        tables = table_columns(ours)
        sql, kind = writer.alter(tables)
        history.append(sql)
        before = state(ours)
        shutil.copy(theirs, copy)
        reason, wanted = alter_bqlite(ours, sql), alter_sqlite(theirs, sql)
        (listed, rows, damage), (right_list, right_rows, _) = state(ours), state(theirs)
        story = [f"seed {seed}", *(f"{line}\n  ;" for line in history), f"bqlite:  {reason or 'ok'}", f"sqlite3: {wanted or 'ok'}"]
        check(damage == [(b"ok",)], "SQLite finds damage after ALTER TABLE", *story, damage)
        if reason:
            check((listed, rows) == before[:2], "an ALTER TABLE that failed changed something", *story)
        if (known := known_difference(sql, reason, wanted, before[0], listed == right_list)) is not None:
            kinds[known] += 1
            if known in FIXED and not (known.endswith("RENAME COLUMN") and any(re.search(r"\b(rowid|oid|_rowid_)\b", row[5].decode(), re.I) for row in before[0] if row[5])):
                newer = alter_newer(copy, sql)
                check(newer in (None, listed), "the list of tables is not that of a newer SQLite", *story, *(b for a, b in zip(newer or [], listed) if a != b))
            shutil.copy(ours, theirs) if reason else shutil.copy(theirs, ours)
            continue
        check(bool(reason) == bool(wanted), "only one program refuses it", *story)
        if reason:
            words = next((right for left, right in REASONS if re.search(left, wanted)), None)
            check(words is not None and re.search(words, reason), "they refuse it for another reason", *story)
            kinds[f"refused: {next(left for left, _ in REASONS if re.search(left, wanted))}"] += 1
        else:
            different = next(((a, b) for a, b in zip(listed, right_list) if a != b), None)
            check(listed == right_list, "the list of tables is another one", *story, *(different or ()))
            check(rows == right_rows, "the rows are other ones", *story, *(name for name in rows if rows[name] != right_rows.get(name)))
            kinds[kind] += 1
            changed = [old[1].decode() for old, new in zip(before[0], listed) if old != new]
            for one in changed:
                kinds[f"{kind} changes {one}"] += 1
            kinds["a change of old rows"] += kind == "DROP COLUMN" and any(rows.values())
            count_kinds(kinds, sql, before[0], listed)
        # bqlite reads its own file, and that of the other program.
        if writer.chance(0.5):
            ours, theirs = theirs, ours
            kinds["the file of the other program"] += 1
    readable = [name for name in table_columns(ours) if "WITHOUT ROWID" not in dict((n.decode(), s.decode()) for _, k, n, _, _, s in state(ours)[0] if k == b"table")[name]]
    programs.both(ours, "".join(f"SELECT rowid, * FROM {quoted(name)};" for name in readable))
    return kinds


def compare_short_rows(folder):
    """The rows of a table with one column lose this column after others came. SQLite calls a row without any value damage."""
    kinds = collections.Counter()
    defaults = ["", "DEFAULT 5", "DEFAULT 'a'", "REAL DEFAULT 3", "REAL DEFAULT 2.5", "TEXT DEFAULT 7", "NOT NULL DEFAULT x'00'"]
    for i, default in enumerate(defaults):
        ours, theirs = (folder / f"short-{i}-{who}.db" for who in ("bqlite", "sqlite3"))
        programs.sqlite(ours, "CREATE TABLE t(a); INSERT INTO t VALUES (1), (NULL), ('text');")
        programs.use_wal(ours)
        shutil.copy(ours, theirs)
        for sql in [f"ALTER TABLE t ADD b {default}", "ALTER TABLE t ADD c DEFAULT 'c'", "ALTER TABLE t DROP a", "INSERT INTO t VALUES (8, 9)", "ALTER TABLE t DROP b"]:
            check((alter_bqlite(ours, sql), alter_sqlite(theirs, sql)) == ("", ""), "a program refuses it", default, sql)
            (listed, rows, damage), (right_list, right_rows, _) = state(ours), state(theirs)
            check(damage == [(b"ok",)], "SQLite finds damage in short rows", default, sql, damage)
            check((listed, rows) == (right_list, right_rows), "short rows are other ones", default, sql, rows, right_rows)
            programs.both(ours, "SELECT rowid, * FROM t;")
        kinds["rows with one value"] += 1
    return kinds


# What the random databases reach too seldom: a database, and the changes that follow each other in it.
CASES = {
    "only the second row breaks the new rule": ("CREATE TABLE t(a INT); INSERT INTO t VALUES (1), (9)", ["ALTER TABLE t ADD b INT DEFAULT 5 CHECK (b > a)", "ALTER TABLE t ADD CHECK (a < 5)", "ALTER TABLE t ADD b INT DEFAULT 5 CHECK (b < a OR a = 1)"]),
    "rules with a taken name and without a name": ("CREATE TABLE t(a CONSTRAINT x CHECK (a), CHECK (a > 0), CONSTRAINT 'a > 2' CHECK (a > 5))", ["ALTER TABLE t ADD CONSTRAINT X CHECK (a > 1)", "ALTER TABLE t ADD CHECK (a > 2)", 'ALTER TABLE t ADD CONSTRAINT "" CHECK (a > 3)', "ALTER TABLE t ADD CHECK (a > 4)"]),
    "ORDER BY means the column of another table": ("CREATE TABLE t(a, b); CREATE TABLE u(a, c); CREATE VIEW v AS SELECT b FROM t UNION SELECT a FROM u ORDER BY a", ["ALTER TABLE t RENAME a TO z", "ALTER TABLE u RENAME a TO y"]),
    "the first part of a UNION says what ORDER BY means": ("CREATE TABLE t(a); CREATE TABLE u(a); CREATE VIEW v AS SELECT a FROM t UNION SELECT a FROM u ORDER BY a", ["ALTER TABLE u RENAME a TO y", "ALTER TABLE t RENAME a TO z"]),
    "a default of another type in a STRICT table": ("CREATE TABLE t(a INT) STRICT; INSERT INTO t VALUES (1)", ["ALTER TABLE t ADD b INT DEFAULT 'x'", "ALTER TABLE t ADD b INT DEFAULT '5'", "ALTER TABLE t ADD c BLOB DEFAULT 'x'", "ALTER TABLE t ADD d ANY DEFAULT 'x'"]),
    "an index that a view needs is gone": ("CREATE TABLE t(a, b); CREATE INDEX i ON t(a); CREATE VIEW v AS SELECT a FROM t INDEXED BY i; DROP INDEX i", ["ALTER TABLE t RENAME b TO c", "ALTER TABLE t RENAME TO u", "ALTER TABLE t DROP b"]),
    "a column with the name rowid": ("CREATE TABLE t(id INTEGER PRIMARY KEY, rowid TEXT); CREATE VIEW v AS SELECT rowid, oid, id FROM t; INSERT INTO t VALUES (1, 'a')", ["ALTER TABLE t RENAME id TO key", "ALTER TABLE t RENAME rowid TO text"]),
}


def compare_cases(folder):
    for i, (what, (sql, changes)) in enumerate(CASES.items()):
        ours, theirs = (folder / f"case-{i}-{who}.db" for who in ("bqlite", "sqlite3"))
        programs.sqlite(ours, sql + ";")
        programs.use_wal(ours)
        shutil.copy(ours, theirs)
        for change in changes:
            reason, wanted = alter_bqlite(ours, change), alter_sqlite(theirs, change)
            story = [change, f"bqlite:  {reason or 'ok'}", f"sqlite3: {wanted or 'ok'}", state(ours), state(theirs)]
            check(bool(reason) == bool(wanted), f"only one program refuses it: {what}", *story)
            check(state(ours) == state(theirs), f"the databases differ: {what}", *story)
    return collections.Counter({"a case of its own": len(CASES)})


def compare_fulltext(folder):
    """The names in the triggers and tables of a full-text index follow as in sqlite3. bqlite refuses what would break the index."""
    ours, theirs = (folder / f"fulltext-{who}.db" for who in ("bqlite", "sqlite3"))
    programs.create(ours)
    programs.run_bqlite(ours, """CREATE TABLE posts(id INTEGER PRIMARY KEY, title, body TEXT, n INT); INSERT INTO posts VALUES (1, 'Rain', 'and snow', 5), (2, NULL, 'sun', 6);
        CREATE FULLTEXT INDEX s ON posts(title, body); CREATE FULLTEXT INDEX "the other" ON posts(body);""")
    programs.use_wal(ours)
    shutil.copy(ours, theirs)
    changes = [
        "ALTER TABLE posts RENAME title TO headline", 'ALTER TABLE posts RENAME id TO "the key"', 'ALTER TABLE posts RENAME TO "all posts"', 'ALTER TABLE "all posts" RENAME body TO "select"', 'ALTER TABLE "all posts" ADD COLUMN more DEFAULT 5',
        'ALTER TABLE "all posts" DROP COLUMN n', 'ALTER TABLE "all posts" RENAME nobody TO n', 'ALTER TABLE "all posts" ALTER "select" SET NOT NULL', 'ALTER TABLE "all posts" RENAME TO posts', "ALTER TABLE posts DROP COLUMN more",
    ]  # fmt: skip
    for change in changes:
        reason, wanted = alter_bqlite(ours, change), alter_sqlite(theirs, change)
        story = [change, f"bqlite:  {reason or 'ok'}", f"sqlite3: {wanted or 'ok'}", state(ours), state(theirs)]
        check(bool(reason) == bool(wanted) == ("nobody" in change), "only one program refuses it, although a full-text index does not care", *story)
        check(state(ours) == state(theirs), "the full-text index follows in another way", *story)
        (table, columns), = ((name, columns) for name, columns in table_columns(ours).items() if name.endswith("posts"))
        key, title, body, *_ = map(quoted, columns)
        with compare_search.connect(ours) as file:
            compare_search.check_index(file, "s", quoted(table), key, [title, body], change)
            compare_search.check_index(file, "the other", quoted(table), key, [body], change)
    # The triggers have the new names: bqlite still knows the index, and keeps it right.
    programs.run_bqlite(ours, "INSERT INTO posts VALUES (3, 'more rain', 'more snow'); UPDATE posts SET headline = 'sun' WHERE \"the key\" = 1;")
    with compare_search.connect(ours) as file:
        compare_search.check_index(file, "s", "posts", '"the key"', ["headline", '"select"'])
    before = state(ours)
    for change, words in {
        "ALTER TABLE posts DROP COLUMN headline": "cannot drop the column headline, because the full-text index s has it", 'ALTER TABLE posts DROP COLUMN "select"': "because the full-text index s has it", "ALTER TABLE s_words RENAME TO b": "belongs to the full-text index s",
        "ALTER TABLE S_DOCS ADD x": "belongs to the full-text index s", 'ALTER TABLE "the other_state" DROP old': "belongs to the full-text index the other", "ALTER TABLE posts RENAME TO s": "the index s exists already", "ALTER TABLE posts RENAME TO s_docs": "the table s_docs exists already",
    }.items():  # fmt: skip
        reason = alter_bqlite(ours, change)
        check(words in reason and state(ours) == before, "bqlite must refuse this", change, reason)
    return collections.Counter({"a full-text index follows": len(changes)})


def compare_match_views(folder):
    """MATCH, rank, bm25, highlight, and snippet in views. There, the name of a table changes too where a column could stand. sqlite3 cannot do
    that, because for it `posts` is a column there."""
    db = folder / "match-views.db"
    programs.create(db)
    before = """SELECT id FROM posts WHERE posts MATCH 'rain' AND NOT "posts" /* here */ MATCH 'snow';
        SELECT id FROM posts AS p WHERE p MATCH 'rain' AND p.title MATCH 'rain OR snow';
        SELECT (SELECT count(*) FROM other AS o WHERE "posts" MATCH 'rain'), (SELECT count(*) FROM other WHERE posts MATCH 'a') FROM posts AS q WHERE EXISTS (SELECT 1 FROM posts WHERE posts MATCH 'rain');
        SELECT id FROM posts WHERE posts MATCH title || ' : rain';
        SELECT id, posts.rank < 0, rank = bm25(posts), bm25 ( "posts" , 2.0, n) < 0 FROM posts WHERE posts MATCH 'rain' ORDER BY bm25(posts, 1, 1)/* here */, posts.rank;
        SELECT highlight(posts, 0, title, 'title'), snippet(posts, -1, '[', ']', '', 5), highlight(title, 'posts', "title"), snippet(posts.title, '[', ']', '', n) FROM posts WHERE posts MATCH 'rain OR sun';
        SELECT p.rank < 0, bm25(p) < 0, highlight(p, 0, '[', ']'), highlight(p.title, '[', ']') FROM posts AS p WHERE p MATCH 'rain' AND highlight(title, '', '') = title;
        SELECT (SELECT count(*) FROM other WHERE bm25(posts) < 0 AND posts.rank < 0 AND highlight(posts, 1, 'a', 'b') > '') FROM posts WHERE posts MATCH 'rain';
        SELECT rank, highlight(posts, '[', ']') FROM (SELECT posts, 7 AS rank FROM other) WHERE posts MATCH 'rain';
        SELECT o.posts, highlight(o.posts, '[', ']'), rank < 0, highlight(posts, '<', '>') FROM other AS o WHERE posts MATCH 'rain'"""
    after = """SELECT id FROM "all posts" WHERE "all posts" MATCH 'rain' AND NOT "all posts" /* here */ MATCH 'snow';
        SELECT id FROM "all posts" AS p WHERE p MATCH 'rain' AND p.headline MATCH 'rain OR snow';
        SELECT (SELECT count(*) FROM other AS o WHERE "posts" MATCH 'rain'), (SELECT count(*) FROM other WHERE posts MATCH 'a') FROM "all posts" AS q WHERE EXISTS (SELECT 1 FROM "all posts" WHERE "all posts" MATCH 'rain');
        SELECT id FROM "all posts" WHERE "all posts" MATCH headline || ' : rain';
        SELECT id, "all posts".rank < 0, rank = bm25("all posts"), bm25 ( "all posts" , 2.0, n) < 0 FROM "all posts" WHERE "all posts" MATCH 'rain' ORDER BY bm25("all posts", 1, 1)/* here */, "all posts".rank;
        SELECT highlight("all posts", 0, headline, 'title'), snippet("all posts", -1, '[', ']', '', 5), highlight(headline, 'posts', "headline"), snippet("all posts".headline, '[', ']', '', n) FROM "all posts" WHERE "all posts" MATCH 'rain OR sun';
        SELECT p.rank < 0, bm25(p) < 0, highlight(p, 0, '[', ']'), highlight(p.headline, '[', ']') FROM "all posts" AS p WHERE p MATCH 'rain' AND highlight(headline, '', '') = headline;
        SELECT (SELECT count(*) FROM other WHERE bm25("all posts") < 0 AND "all posts".rank < 0 AND highlight("all posts", 1, 'a', 'b') > '') FROM "all posts" WHERE "all posts" MATCH 'rain';
        SELECT rank, highlight(posts, '[', ']') FROM (SELECT posts, 7 AS rank FROM other) WHERE posts MATCH 'rain';
        SELECT o.posts, highlight(o.posts, '[', ']'), rank < 0, highlight(posts, '<', '>') FROM other AS o WHERE posts MATCH 'rain'"""
    before, after = ([one.strip() for one in text.split(";")] for text in (before, after))
    programs.run_bqlite(db, """CREATE TABLE posts(id INTEGER PRIMARY KEY, title TEXT, body TEXT, n INT); CREATE TABLE other(posts TEXT); INSERT INTO other VALUES ('a rain');
        INSERT INTO posts VALUES (1, 'body', 'rain', 1), (2, 'snow', 'rain', 2), (3, 'sun', 'title', 3); CREATE FULLTEXT INDEX s ON posts(title, body);""" + "".join(f"CREATE VIEW v{i} AS {sql};" for i, sql in enumerate(before)))
    # In v3, the title of each row must be the name of a column.
    look = lambda: programs.run_bqlite(db, "".join(f"SELECT '--'; SELECT * FROM v{i};" for i in range(len(before)) if i != 3))
    rows = look()
    wanted = ["--", "1", "--", "2", "--", "1|1", "1|1", "1|1", "--", "1|1|1|1", "2|1|1|1", "--", "body|[rain]|body|body", "snow|[rain]|snow|snow", "sunsuntitle|[sun]|postssunsun|[sun]", "--",
              "1|1|body|body", "1|1|snow|snow", "--", "1", "1", "--", "7|a [rain]", "--", "a rain|a [rain]|1|a <rain>"]  # fmt: skip
    check(rows == wanted, "the views have other rows", rows)
    programs.run_bqlite(db, 'ALTER TABLE posts RENAME TO "all posts"; ALTER TABLE "all posts" RENAME title TO headline;')
    texts = programs.run_bqlite(db, "SELECT sql FROM sqlite_master WHERE type = 'view' ORDER BY name;")
    check(texts == [f"CREATE VIEW v{i} AS {sql}" for i, sql in enumerate(after)], "the names in a view with MATCH", *texts)
    check(look() == rows, "a view with MATCH has other rows after ALTER TABLE", look())
    # A filter in the text of a query names a column too. Nobody can change it there, so the view would stop working.
    programs.run_bqlite(db, "CREATE VIEW w AS SELECT id FROM \"all posts\" WHERE \"all posts\" MATCH 'headline : rain';")
    reason = "in view w after rename: the search query is wrong at character 1, `headline : rain`: there is no column headline to search in"
    programs.refused(db, 'ALTER TABLE "all posts" RENAME headline TO title;', reason)
    return collections.Counter({"a view with MATCH": len(before)})


def known_difference(sql, reason, wanted, listed, is_same):
    """What bqlite does in another way than sqlite3 3.54, and tells so. `None` if there is nothing special."""
    texts = [row[5].decode() for row in listed if row[5]]
    if "bqlite cannot read the " in reason:
        return "bqlite cannot read a statement with the name"
    if "does not support" in reason and not re.search(r"syntax error|incomplete input", wanted):
        return "bqlite does not support something of it"
    # For the columns of a view inside a view, SQLite needs to know the function. If only a table of WITH that nobody reads has such a
    # view, it says nothing, but it leaves the old name there.
    unread = not wanted and not is_same and any("no_such_function" in text for text in texts) and any(re.search(r"\bWITH\b", text) for text in texts)
    if not reason and ("no such function" in wanted or unread):
        return "a function that nobody has"
    # bqlite cannot read this view, and it does not have the name. So bqlite does not see that something else in it is wrong.
    if not reason and (view := re.match(r"error in view (\w+): ", wanted)) and any(re.search(rf"VIEW\s.*\b{view[1]}\b.*\bOVER\b", text, re.S) for text in texts):
        return "an error in a view that bqlite cannot read"
    # In a query inside a query, `SELECT a ... UNION ... ORDER BY a` is fine for bqlite, also if `a` is a column of the query outside. SQLite
    # does not look outside for ORDER BY, so it cannot run this view at all.
    if not reason and (view := re.match(r"error in view (\w+): \d+\w+ ORDER BY term does not match", wanted)) and any(re.search(rf"VIEW\s.*\b{view[1]}\b.*\(\s*SELECT\b.*\b(UNION|INTERSECT|EXCEPT)\b.*\bORDER\b", text, re.S) for text in texts):
        return "ORDER BY after UNION has a column of the query outside"
    if not reason and " RENAME TO " in sql and not wanted and not is_same and any(re.search(r"\bexcluded\b", text) for text in texts):
        return "excluded after RENAME TO"
    if not reason and " RENAME " in sql and (re.search(r"after rename: (no such column|\d+\w+ ORDER BY term)", wanted) or not wanted and not is_same) and any(re.search(r"\*.*\bORDER\b", text, re.S) for text in texts):
        return "SELECT * with ORDER BY after RENAME COLUMN"
    # Nobody reads this table of WITH, so SQLite does not care that a name in it means nothing.
    wrong = re.match(r"error in \w+ (.*?)(?: after |: )", reason)
    if wrong and not wanted and any(row[2].decode() == wrong[1] and re.search(r"\bWITH\b", row[5].decode()) for row in listed if row[5]):
        return "an error in a table of WITH that nobody reads"
    return None


# Mistakes of sqlite3 3.54 that 3.55 does not make. There the text of bqlite must be that of the SQLite in Python, if this one is new enough.
# For the INTEGER PRIMARY KEY, 3.54 and bqlite also put the new name of the column where a text says `rowid`. 3.55 does not, so it cannot judge such texts.
FIXED = ["excluded after RENAME TO", "SELECT * with ORDER BY after RENAME COLUMN"]


def alter_newer(db, sql):
    """The list of tables after the statement in the SQLite of Python. `None` if this is an older one."""
    if sqlite3.sqlite_version_info < (3, 55):
        return None
    file = open_file(db)
    file.execute(sql)
    listed = file.execute("SELECT rowid, * FROM sqlite_master").fetchall()
    file.close()
    return listed


def count_kinds(kinds, sql, before, after):
    """What was special about the texts that changed."""
    for old, new in zip(before, after):
        if old == new or not old[5]:
            continue
        text = old[5].decode()
        for kind, pattern in KINDS.items():
            kinds[kind] += bool(re.search(pattern, text, re.S))


KINDS = {
    "a comment": r"/\*|--", "WHERE in an index": r"^CREATE INDEX.*WHERE", "a foreign key": r"REFERENCES", "a CHECK": r"^CREATE TABLE.*CHECK", "NEW and OLD": r"(?i)\b(new|old)\.", "WITH": r"\bWITH\b(?! ?OUT)", "UNION": r"UNION", "ORDER BY": r"ORDER\s+BY",
    "GROUP BY": r"GROUP BY", "a query inside": r"\(SELECT", "a text in double quotes": r'"(no name|zz)"', "excluded": r"excluded", "UPDATE OF": r"UPDATE\s+OF", "INSTEAD OF": r"INSTEAD\s+OF", "a join": r"JOIN", "MATCH": r"MATCH", "an alias": r"\bx\d+\b",
}
WANTED = [
    *KINDS, "RENAME TO", "RENAME COLUMN", "ADD COLUMN", "DROP COLUMN", "SET NOT NULL", "DROP NOT NULL", "ADD CHECK", "DROP CONSTRAINT", *(f"{kind} changes {what}" for kind in ("RENAME TO", "RENAME COLUMN") for what in ("table", "index", "view", "trigger")),
    "DROP COLUMN changes view", "a change of old rows", "the file of the other program", "bqlite cannot read a statement with the name", *(f"refused: {left}" for left, _ in REASONS if not re.search("datatype|type mismatch|default value of|no other columns", left)),
]


def main():
    started = time.monotonic()
    rounds = 3000 if FULL else 150
    with tempfile.TemporaryDirectory() as name:
        folder = pathlib.Path(name)
        programs.build(folder, syncs=False)
        kinds = sum(programs.run_together([(compare_short_rows, folder), (compare_cases, folder), (compare_fulltext, folder), (compare_match_views, folder), *((compare, folder, seed) for seed in range(rounds))]), collections.Counter())
    missing = [kind for kind in WANTED if not kinds[kind]]
    check(not missing, "some kinds never happened", *missing, kinds)
    print("  " + ", ".join(f"{what}: {count:,}" for what, count in sorted(kinds.items())))
    print(f"compare_alter: bqlite and sqlite3 change {rounds} random databases in the same way with ALTER TABLE ({time.monotonic() - started:.0f} s)")


if __name__ == "__main__":
    main()
