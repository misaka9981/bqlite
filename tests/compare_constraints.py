"""Gives statements that often break a rule to bqlite and sqlite3. Exits with 1 at the first difference.

Each file has a few random tables with NOT NULL, DEFAULT, CHECK, STRICT, and foreign keys between them. After each
statement, both programs must have accepted it or must name the same rule, and all tables must have the same rows.
At the end, sqlite3 must find no damage and no broken key in the file of bqlite. Half of the files start in sqlite3.

Run from the repository root: python3 -I tests/compare_constraints.py [--full]
"""

import collections
import pathlib
import random
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from compare_sql import run
from programs import SQLITE, check

FULL = "--full" in sys.argv
STATEMENTS = 150
ACTIONS = ["ABORT", "FAIL", "IGNORE", "REPLACE", "ROLLBACK"]
KEEP_KEYS = "PRAGMA foreign_keys = ON"
# After one of these in a transaction, sqlite3 sometimes keeps the rows before the wrong one: if no rule of the table can
# end in ABORT, it does not prepare to take the statement back. bqlite always does.
WRONG_VALUES = ("cannot store", "datatype mismatch")
# If sqlite3 names one of these, bqlite must start its message with the same words.
RULES = ("NOT NULL constraint", "CHECK constraint", "UNIQUE constraint", "FOREIGN KEY constraint", "cannot store", "datatype mismatch")


class Writer:
    """Writes a few tables, and random statements that change them."""

    def __init__(self, seed):
        self.rng = random.Random(f"constraints {seed}")
        self.circles = self.rng.random() < 0.5
        self.deferred = [f"t{i}" for i in range(4) if self.rng.random() < 0.35]
        self.tables = {f"t{i}": ["id", "a", "b", "c"][: self.rng.randint(2, 4)] for i in range(self.rng.randint(1, 4))}

    def maybe(self, chance, text):
        return text if self.rng.random() < chance else ""

    def on_conflict(self):
        return self.maybe(0.3, f" ON CONFLICT {self.rng.choice(ACTIONS)}")

    def references(self, table):
        """A foreign key of this table, without two cases where sqlite3 3.54 is wrong. The unit tests have both.

        INSERT OR REPLACE does not check a key with SET NULL if the keys go in a circle, such as from a table to itself. And
        if a row breaks a deferred key and then an immediate one, it is refused, but its deferred key still counts, and no
        later COMMIT works."""
        parents = [name for name in self.tables if self.circles or name < table]
        if not parents:
            return ""
        parent = self.rng.choice(parents)
        actions = ["CASCADE", "CASCADE", "SET DEFAULT", "RESTRICT", "NO ACTION"] + ([] if self.circles else ["SET NULL", "SET NULL"])
        return (
            f" REFERENCES {parent}{self.maybe(0.5, '(id)')}"
            + self.maybe(0.7, f" ON DELETE {self.rng.choice(actions)}")
            + self.maybe(0.7, f" ON UPDATE {self.rng.choice(actions)}")
            + (" DEFERRABLE INITIALLY DEFERRED" if table in self.deferred else "")
        )

    def condition(self, columns):
        a, b = self.rng.choice(columns), self.rng.choice(columns)
        return self.rng.choice([f"{a} <> 3", f"{a} < 7", f"{a} IS NOT {b} OR {a} IS NULL", f"typeof({a}) <> 'text'", f"{a} + {b} < 12", f"{a} IN (1, 2, 4, 5, 6, NULL)", f"length({a}) < 4", f"{a} = 'x' OR {b} > 0"])

    def create(self, name, columns):
        strict = self.rng.random() < 0.3
        parts, after = [], []
        in_table = self.rng.random() < 0.3
        for column in columns:
            if column == "id":
                key = f"PRIMARY KEY{self.on_conflict()}"
                if in_table:
                    after.append(key.replace("KEY", "KEY (id)"))
                text = "id INTEGER" + ("" if in_table else f" {key}") + self.maybe(0.1, " NOT NULL") + self.maybe(0.15, self.references(name)) + self.maybe(0.1, " DEFAULT 2")
            else:
                text = f"{column} {self.rng.choice(['INT', 'INTEGER', 'REAL', 'TEXT', 'BLOB', 'ANY'] if strict else ['INT', 'INTEGER', 'REAL', 'TEXT', '', 'NUMERIC', 'INT'])}"
                text += self.maybe(0.3, f" NOT NULL{self.on_conflict()}")
                text += self.maybe(0.4, " DEFAULT " + self.rng.choice(["1", "2", "'5'", "NULL", "(1 + 1)", "(abs(-4) || '')", "-1", "x", "(typeof(CURRENT_TIMESTAMP))", "(length(CURRENT_DATE))"]))
                text += self.maybe(0.2, self.maybe(0.5, f" CONSTRAINT rule_{column}") + f" CHECK ({self.condition(columns)})")
                text += self.maybe(0.2, f" COLLATE {self.rng.choice(['NOCASE', 'RTRIM'])}")
                text += self.maybe(0.45, self.references(name))
            parts.append(text)
        if self.rng.random() < 0.3:
            # sqlite3 gives the name of a rule in the last column to the first rule after the columns too, if that one has no name.
            after.append(("CONSTRAINT whole " if "CONSTRAINT" in parts[-1] else self.maybe(0.5, "CONSTRAINT whole ")) + f"CHECK ({self.condition(columns)})")
        if self.rng.random() < 0.2 and (references := self.references(name)):
            after.append(f"FOREIGN KEY ({self.rng.choice(columns)}){references}")
        return f"CREATE TABLE {name}({', '.join(parts + after)}){' STRICT' if strict else ''}"

    def value(self, column):
        if self.rng.random() < (0.97 if column == "id" else self.chance_of_number):
            return self.rng.choice(["NULL", *map(str, range(1, 9)), *map(str, range(1, 9))])
        return self.rng.choice(["'5'", "2.0", "2.5", "'x'", "'12abc'", "X'31'", "''", "0", "-1", "' 3 '", "'X'"])

    def or_action(self):
        return self.maybe(0.5, f" OR {self.rng.choice(ACTIONS)}")

    def where(self, columns):
        column = self.rng.choice(columns)
        return self.rng.choice(["", f" WHERE {column} = {self.value(column)}", f" WHERE id = {self.rng.randint(1, 8)}", f" WHERE id > {self.rng.randint(1, 8)}", f" WHERE {column} IS NULL"])

    def change(self):
        name = self.rng.choice(list(self.tables))
        columns = self.tables[name]
        kind = self.rng.random()
        action = self.or_action()
        # See `WRONG_VALUES`.
        self.chance_of_number = 0.99 if action else 0.8
        if kind < 0.6:
            some = self.rng.sample(columns, self.rng.randint(1, len(columns))) if self.rng.random() < 0.5 else columns
            rows = [f"({', '.join(map(self.value, some))})" for _ in range(self.rng.choice([1, 1, 2, 4, 6]))]
            return f"INSERT{action} INTO {name}({', '.join(some)}) VALUES {', '.join(rows)}"
        if kind < 0.85:
            changes = [f"{column} = {self.rng.choice([self.value(column), self.value(column), f'{column} + 1', self.rng.choice(columns)])}" for column in self.rng.sample(columns, self.rng.randint(1, min(2, len(columns))))]
            return f"UPDATE{action} {name} SET {', '.join(changes)}{self.where(columns)}"
        return f"DELETE FROM {name}{self.where(columns)}"

    def statements(self):
        yield from [self.create(name, columns) for name, columns in self.tables.items()]
        # Without a transaction, a deferred key counts at the end of each statement.
        yield from [self.change() for _ in range(4)]
        yield "BEGIN"
        for _ in range(STATEMENTS):
            yield self.change()
            # After OR ROLLBACK, BEGIN works. Otherwise, both programs refuse it.
            yield from [self.rng.choice(["COMMIT", "ROLLBACK", "COMMIT"])] if self.rng.random() < 0.06 else []
            yield from ["BEGIN"] if self.rng.random() < 0.7 else []
        yield from ["COMMIT", "ROLLBACK", "BEGIN"]
        for name in self.rng.sample(list(self.tables), len(self.tables)):
            yield f"DROP TABLE {name}"
        yield from ["COMMIT", "ROLLBACK"]

    def dump(self):
        """One query for all tables. A table that was dropped makes it fail in both programs."""
        return [f"SELECT '{name}', rowid, {', '.join(f'quote({column})' for column in columns)} FROM {name}" for name, columns in self.tables.items()]


def compare(folder, name, statements, dump, start_in_sqlite=0):
    """Runs the statements in both programs, each one followed by the dump. The first ones can run only in sqlite3."""
    ours, theirs = folder / f"{name}.db", folder / f"{name}-sqlite.db"
    sqlite_shell = [part for part in SQLITE if part != "-bail"]
    if start_in_sqlite:
        run([*sqlite_shell, str(theirs)], [KEEP_KEYS, *statements[:start_in_sqlite]])
        shutil.copyfile(theirs, ours)
    else:
        subprocess.run([programs.bqlite, "create", str(folder), ours.name], check=True, capture_output=True)
    script = [sql for statement in statements[start_in_sqlite:] for sql in (statement, *dump)]
    one, our_errors = run([programs.bqlite, "shell", str(ours)], ["SELECT 1", *script])
    other, their_errors = run([*sqlite_shell, str(theirs)], [KEEP_KEYS, *script])
    counts = collections.Counter(files=1)
    created = [sql for sql in statements if sql.startswith("CREATE")]
    for number, sql in enumerate(script, 1):
        reason, wanted = our_errors.get(number), their_errors.get(number)
        same = one[number] == other[number] and (reason is None) == (wanted is None)
        if wanted and wanted.startswith(RULES):
            same = same and reason.startswith(wanted)
            counts[" ".join(wanted.split()[:2])] += 1
        if sql.startswith("DROP") and reason is None and wanted and wanted.startswith("no such table"):
            # sqlite3 cannot drop a table with a key to a table that is gone, if it also has a key with an action to itself.
            break
        last = script[(number - 1) // (len(dump) + 1) * (len(dump) + 1)]
        check(same, f"{name}, statement {number}", *created, last, sql, f"bqlite:  {one[number].decode()} {reason}", f"sqlite3: {other[number].decode()} {wanted}")
        counts["statements"] += sql == last
        after = slice(number + 1, number + 1 + len(dump))
        if wanted and wanted.startswith(WRONG_VALUES) and one[after] != other[after]:
            check(one[after] == one[number - len(dump) : number], f"{name}: a statement failed, but it changed a row", *created, sql)
            counts["files not compared to the end"] += 1
            break
    check(programs.sqlite(ours, "PRAGMA integrity_check; PRAGMA foreign_key_check;") == ["ok"], f"{name}: sqlite3 finds damage or a broken key", *created)
    return counts


def compare_random(folder, seed):
    writer = Writer(seed)
    statements = list(writer.statements())
    return compare(folder, f"random {seed}", statements, writer.dump(), start_in_sqlite=len(writer.tables) + 4 if seed % 2 else 0)


def compare_wrong_row(folder):
    """A statement with 10 rows where row 5 is wrong, for each rule and each action, in the statement or in the rule."""
    rules = {
        "NOT NULL": ("a NOT NULL{}, b", "(i, nullif(i, 5), i)"),
        "NOT NULL with a default": ("a NOT NULL{} DEFAULT 70, b", "(i, nullif(i, 5), i)"),
        "PRIMARY KEY": ("a, b", "(CASE i WHEN 5 THEN 1 ELSE i END, i, i)"),
        "CHECK": ("a CHECK (a <> 5), b", "(i, i, i)"),
        "REFERENCES": ("a REFERENCES p, b", "(i, nullif(i * (i = 5), 0), i)"),
    }
    total = collections.Counter()
    for number, (rule, (columns, row)) in enumerate(rules.items()):
        for in_rule in (False, True):
            if in_rule and "{}" not in columns and rule != "PRIMARY KEY":
                continue
            statements = ["CREATE TABLE p(id INTEGER PRIMARY KEY)"]
            tables = []
            for action in ACTIONS:
                word = f" ON CONFLICT {action}" if in_rule else ""
                name = f"{action.lower()}_rows"
                tables.append(name)
                statements.append(f"CREATE TABLE {name}(id INTEGER PRIMARY KEY{word if rule == 'PRIMARY KEY' else ''}, {columns.format(word)})")
                rows = ", ".join(row[1:-1].join("()").replace("i", str(i)).replace(f"null{i}f", "nullif") for i in range(1, 11))
                insert = f"INSERT{'' if in_rule else f' OR {action}'} INTO {name} VALUES {rows}"
                update = f"UPDATE{'' if in_rule else f' OR {action}'} {name} SET id = CASE id WHEN 25 THEN 21 ELSE id END, a = nullif(nullif(a, 25), 15) WHERE id > 20"
                more = f"INSERT INTO {name} SELECT id + 20, 30, b FROM {name} WHERE id <> 5" if rule != "REFERENCES" else "SELECT 1"
                statements += [insert, f"DELETE FROM {name}", "BEGIN", f"INSERT INTO {name}(id, a) VALUES (100, {'NULL' if rule == 'REFERENCES' else 100})", insert, more, update, "COMMIT"]
            total += compare(folder, f"wrong row {number} {in_rule}", statements, [f"SELECT '{name}', * FROM {name}" for name in tables])
    return total


# What random statements meet too rarely. Each case is a list of statements.
CASES = {
    "a chain of actions": [
        "CREATE TABLE a(id INTEGER PRIMARY KEY)", "CREATE TABLE b(id INTEGER PRIMARY KEY REFERENCES a ON DELETE CASCADE ON UPDATE CASCADE)",
        "CREATE TABLE c(id INTEGER PRIMARY KEY REFERENCES b ON DELETE CASCADE ON UPDATE CASCADE)", "CREATE TABLE d(x REFERENCES c ON DELETE SET NULL ON UPDATE CASCADE)",
        "INSERT INTO a VALUES (1), (2), (3)", "INSERT INTO b VALUES (1), (2), (3)", "INSERT INTO c VALUES (1), (2), (3)", "INSERT INTO d VALUES (1), (1), (2), (3)",
        "UPDATE a SET id = id + 10", "DELETE FROM a WHERE id = 11", "REPLACE INTO a VALUES (12)", "DROP TABLE a",
    ],
    "a table that refers to itself": [
        "CREATE TABLE a(id INTEGER PRIMARY KEY, x REFERENCES a ON DELETE CASCADE ON UPDATE CASCADE)", "INSERT INTO a VALUES (1, 1)", "INSERT INTO a VALUES (3, 2), (2, 1)", "UPDATE a SET id = 9 WHERE id = 1",
        "INSERT INTO a VALUES (4, 5)", "UPDATE a SET id = 3 WHERE id = 2", "UPDATE OR REPLACE a SET id = 3 WHERE id = 2", "UPDATE OR REPLACE a SET id = 9 WHERE id = 3", "DELETE FROM a WHERE id = 9",
    ],
    "1000 actions inside each other": [
        "CREATE TABLE a(id INTEGER PRIMARY KEY, x REFERENCES a ON DELETE CASCADE)", "BEGIN", *[f"INSERT INTO a VALUES ({i}, {'NULL' if i == 1 else i - 1})" for i in range(1, 1001)], "COMMIT",
        "DELETE FROM a WHERE id = 1", "BEGIN", *[f"INSERT INTO a VALUES ({i}, {'NULL' if i == 1 else i - 1})" for i in range(1, 1002)], "COMMIT", "DELETE FROM a WHERE id = 1",
    ],
    "the order of the keys": [
        "CREATE TABLE a(id INTEGER PRIMARY KEY)", "CREATE TABLE b(x NOT NULL REFERENCES a ON DELETE SET NULL, y REFERENCES a ON DELETE CASCADE)", "INSERT INTO a VALUES (1), (2)", "INSERT INTO b VALUES (1, 1)", "DELETE FROM a WHERE id = 1",
        "DROP TABLE b", "CREATE TABLE b(y REFERENCES a ON DELETE CASCADE, x NOT NULL REFERENCES a ON DELETE SET NULL)", "INSERT INTO b VALUES (2, 2)", "DELETE FROM a",
    ],
    "a deferred key": [
        "CREATE TABLE a(id INTEGER PRIMARY KEY)", "CREATE TABLE b(x REFERENCES a DEFERRABLE INITIALLY DEFERRED)", "INSERT INTO b VALUES (1)", "BEGIN", "INSERT INTO b VALUES (1), (2)", "COMMIT", "INSERT INTO a VALUES (1)", "COMMIT",
        "INSERT INTO a VALUES (2)", "COMMIT", "BEGIN", "DELETE FROM a", "INSERT INTO a VALUES (1), (1)", "COMMIT", "DROP TABLE a", "COMMIT", "DROP TABLE b", "COMMIT",
        "CREATE TABLE a(id INTEGER PRIMARY KEY)", "CREATE TABLE b(x REFERENCES a DEFERRABLE INITIALLY DEFERRED)", "BEGIN", "INSERT INTO b VALUES (5)", "ROLLBACK", "BEGIN", "INSERT INTO b VALUES (NULL)", "COMMIT",
    ],
    "a parent that does not exist": [
        "CREATE TABLE b(x REFERENCES a)", "INSERT INTO b VALUES (NULL)", "DELETE FROM b", "CREATE TABLE a(id INTEGER PRIMARY KEY)", "INSERT INTO b VALUES (NULL)", "DROP TABLE a", "INSERT INTO b VALUES (NULL)", "DROP TABLE b",
    ],
    "a wrong CREATE TABLE": [
        "CREATE TABLE a(x) STRICT", "CREATE TABLE a(x VARCHAR(5)) STRICT", "CREATE TABLE a(x CHECK (y > 1))", "CREATE TABLE a(x CHECK (count(x) > 1))", "CREATE TABLE a(x CHECK (x IN (SELECT 1)))", "CREATE TABLE a(x DEFAULT (x))",
        "CREATE TABLE a(x INTEGER PRIMARY KEY, y INTEGER PRIMARY KEY)", "CREATE TABLE a(x INTEGER PRIMARY KEY, PRIMARY KEY (x))", "CREATE TABLE a(x, FOREIGN KEY (y) REFERENCES a)", "CREATE TABLE a(x REFERENCES b(c, d))",
        "CREATE TABLE a(x CHECK (a.x > 1 AND rowid < 9), y DEFAULT (1 + 2) CHECK (y <> 'z'))", "INSERT INTO a(x) VALUES (2)", "INSERT INTO a(x) VALUES (1)", "INSERT INTO a(rowid, x) VALUES (9, 2)", "INSERT INTO a VALUES (2, 'z')",
    ],
    "an UPDATE that breaks two rules": [
        "CREATE TABLE a(id INTEGER PRIMARY KEY, i INT, c INT CHECK (c < 5), r ANY CHECK (r < 9)) STRICT", "INSERT INTO a VALUES (1, 1, 1, 0), (2, 2, 2, 0)",
        *[f"UPDATE OR IGNORE a SET id = 1, i = 'x'{more} WHERE id = 2" for more in ("", ", c = 3")], "UPDATE OR IGNORE a SET id = 100 WHERE id = 1", "UPDATE a SET c = 7, i = 'x'", "UPDATE a SET i = 'x', c = NULL",
    ],
    "text for an integer in a STRICT table": [
        "CREATE TABLE a(i INTEGER, r REAL, t TEXT, b BLOB, x ANY) STRICT",
        *[f"INSERT{word} INTO a({column}) VALUES ({value})" for word in ("", " OR IGNORE") for column in "irtbx" for value in ("'12'", "'12abc'", "5.0", "5.5", "7", "X'31'", "' 3 '", "NULL")],
    ],
}


def compare_case(folder, name):
    statements = CASES[name]
    tables = sorted({sql.split("(")[0].split()[2] for sql in statements if sql.startswith("CREATE")})
    if len(statements) > 1000:
        # Thousands of dumps of 1000 rows would take long.
        return compare(folder, name, [*statements, "SELECT count(*), sum(id), sum(x) FROM a"], [])
    return compare(folder, name, statements, [f"SELECT '{table}', * FROM {table}" for table in tables])


def compare_times(folder):
    """CURRENT_TIMESTAMP and its relatives, as a default and in a query. Both programs run in the same few seconds."""
    db = folder / "times.db"
    subprocess.run([programs.bqlite, "create", str(folder), db.name], check=True, capture_output=True)
    programs.run_bqlite(db, "CREATE TABLE t(a, b DEFAULT CURRENT_TIMESTAMP, c DEFAULT CURRENT_DATE, d DEFAULT CURRENT_TIME); INSERT INTO t(a) VALUES (CURRENT_TIMESTAMP);")
    away = "abs(strftime('%s', {}) - strftime('%s', 'now')) < 60"
    rows = programs.sqlite(db, f"SELECT {away.format('a')}, a = b, b = c || ' ' || d FROM t;")
    check(rows == ["1|1|1"], "a time is wrong", rows, programs.sqlite(db, "SELECT * FROM t;"))
    return collections.Counter(files=1)


def compare_files(folder):
    """Tables of sqlite3 that bqlite must not change, because it could break a rule."""
    parent = "CREATE TABLE a(id INTEGER PRIMARY KEY, x UNIQUE, y); INSERT INTO a VALUES (1, 1, 1); CREATE TABLE p(id INTEGER PRIMARY KEY, x); INSERT INTO p VALUES (1, 1);"
    for number, (sql, table, reason) in enumerate([
        ("CREATE TABLE b(x REFERENCES a(x));", "b", "REFERENCES a(x)"),
        ("CREATE TABLE b(x, y, FOREIGN KEY (x, y) REFERENCES p(id, x));", "b", "several columns"),
        ("CREATE TABLE b(x, y, FOREIGN KEY (x, y) REFERENCES p(id, x));", "p", "several columns"),
        ("CREATE TABLE b(x REFERENCES p ON DELETE CASCADE, y UNIQUE);", "p", "it would have to change b too"),
        ("CREATE TABLE b(x PRIMARY KEY REFERENCES p) WITHOUT ROWID;", "p", "WITHOUT ROWID"),
        ("CREATE TABLE b(x REFERENCES nobody);", "b", "nobody, which does not exist"),
        ("CREATE TABLE b(x CHECK (json_valid(x)));", "b", "json_valid"),
        ("CREATE TABLE b(x DEFAULT (random()));", "b", "random"),
        ("CREATE TABLE b(x REFERENCES p, y UNIQUE);", "p", None),
    ]):
        db = folder / f"file {number}.db"
        programs.sqlite(db, parent + sql)
        for change in (f"INSERT INTO {table}(x) VALUES (NULL);", f"DELETE FROM {table};"):
            if reason:
                programs.refused(db, change, reason)
                programs.refused(db, change, f"{table} is only for reading")
            else:
                programs.run_bqlite(db, change)
        check(programs.sqlite(db, "PRAGMA integrity_check;") == ["ok"], "bqlite damaged a file", sql)
    return collections.Counter(files=1)


def main():
    started = time.monotonic()
    rounds = 5000 if FULL else 40
    with tempfile.TemporaryDirectory() as name:
        folder = pathlib.Path(name)
        programs.build(folder)
        jobs = [(compare_files, folder), (compare_times, folder), (compare_wrong_row, folder)] + [(compare_case, folder, name) for name in CASES]
        counts = sum(programs.run_together(jobs + [(compare_random, folder, seed) for seed in range(rounds)]), collections.Counter())
    for rule in RULES:
        check(counts[" ".join(rule.split()[:2])] > rounds / 4, f"the statements hardly ever break the rule {rule}", counts)
    print("  " + ", ".join(f"{what}: {count:,}" for what, count in counts.items()))
    print(f"compare_constraints: bqlite and sqlite3 keep the same rules ({time.monotonic() - started:.0f} s)")


if __name__ == "__main__":
    main()
