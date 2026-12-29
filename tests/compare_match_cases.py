"""Checks what the random queries of compare_match.py meet too seldom: each rule with a case of its own, each message, what EXPLAIN says,
an index that must not be used, changes that could meet themselves, and full-text indexes with damage.

  python3 -I tests/compare_match_cases.py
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

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from programs import check

POSTS = """CREATE TABLE posts(id INTEGER PRIMARY KEY, title TEXT, body TEXT, author INT);
INSERT INTO posts VALUES (1, '北京天气', 'heavy rain and snow', 1), (2, 'iPhone手机壳', 'Rain, again', 2), (3, '我爱你', NULL, 1), (4, '我爱 iPhone', 'rainy café', 2),
  (5, NULL, 'snow. Rain', 1), (6, '天', 'C++ x', 1), (7, '我爱 my iPhone', 'the rain and NOT the snow', 3), (8, '', 'title', 1), (9, 'near rain', 'a"b', 1), (10, '東京タワー', '1980''s', 1);
"""
INDEX = "CREATE FULLTEXT INDEX s ON posts(title, body);\n"

# The left side, the query, and the rows that it finds.
FINDS = """
posts | rain | 1 2 5 7 9
posts | RAIN snow | 1 5 7
posts | rain AND snow | 1 5 7
posts | "heavy rain" | 1
posts | "rain heavy" | 
posts | "rain snow" | 
posts | rain+and+snow | 1
posts | snow + rain | 5
posts | rain* | 1 2 4 5 7 9
posts | "heavy rai"* | 1
posts | rai * + and | 1 7
posts | rain OR title | 1 2 5 7 8 9
posts | rain NOT snow | 2 9
posts | rain NOT snow NOT near | 2
posts | rain NOT snow OR heavy | 1 2 9
posts | rain OR heavy AND nobody | 1 2 5 7 9
posts | heavy AND rain NOT snow | 
posts | rain NOT (snow NOT heavy) | 1 2 9
posts | rain NOT snow again | 1 2 5 7 9
posts | heavy OR near title | 1
posts | title : rain | 9
posts | body : rain | 1 2 5 7
posts | - title : rain | 1 2 5 7
posts | {title body} : rain | 1 2 5 7 9
posts | -{title body} : rain | 
posts | title : rain OR heavy | 1 9
posts | title : (rain OR snow) | 9
posts | title : (body : rain) | 
posts | title : near rain | 9
posts | body : near rain | 
posts | "title" : near | 9
posts | TITLE : near | 9
posts | title | 8
posts | not | 7
posts | "NOT" | 7
posts | near | 9
posts | cafe | 4
posts | CAFÉ | 4
posts | 天气 | 1
posts | 京天 | 1
posts | 北京天气 | 1
posts | 北京气天 | 
posts | 我爱 | 3 4 7
posts | 我爱你 | 3
posts | 爱我 | 
posts | 天 | 1 6
posts | 气 | 1
posts | 京 | 1 10
posts | "天" | 1 6
posts | 天* | 1 6
posts | タワ | 10
posts | ﾀﾜｰ | 10
posts | "iphone 手机" | 2
posts | "手机 iphone" | 
posts | iphone手机 | 2
posts | "我爱 iphone" | 4
posts | 我爱 + iphone | 4
posts | 我爱 iphone | 4 7
posts | "我爱 my iphone" | 7
posts | "机壳" | 2
posts | iphone + 机 | 
posts | "" | 
posts | "." | 
posts | "" rain | 1 2 5 7 9
posts | "" AND rain | 
posts | rain NOT "" | 1 2 5 7 9
posts | "" OR heavy | 1
posts | "" + heavy + "" | 1
posts | "1980's" | 10
posts | "a""b" | 9
posts | title : 天气 | 1
posts | body : 天气 | 
title | rain | 9
title | title : rain | 9
title | body : rain | 
body | body : rain | 1 2 5 7
body | -author : rain | 1 2 5 7
p | rain | 1 2 5 7 9
p.title | rain | 9
"""

# A statement and what it prints. The rows and the index are those above.
PRINTS = '''
SELECT 'rain' MATCH NULL IS NULL, NULL MATCH 'rain', NULL MATCH NULL IS NULL, 'rain' MATCH 'rain', 'rain' NOT MATCH 'rain', NOT 'rain' MATCH 'snow' || 'x' | 1|0|1|1|0|1
SELECT 5 MATCH 5, 1.5 MATCH '"1 5"', x'7261696e' MATCH 'rain', 'a' || ' b' MATCH 'b', 'x = 1' MATCH 'x' = 1 | 1|1|1|1|1
SELECT count(*) FROM posts WHERE posts NOT MATCH 'rain' | 5
SELECT count(*) FROM posts WHERE posts MATCH NULL | 0
SELECT count(*) FROM posts WHERE posts MATCH CAST(x'7261696e0028' AS TEXT) | 5
SELECT count(*) FROM posts WHERE posts MATCH NULL IS NULL | 10
SELECT search_words('C++ "x'), search_words('+'), quote(search_words(NULL)), search_words(''), search_words(5), search_words(' a	天气 '), search_words(x'6100ff62') | "C++" """x"|"+"|NULL|""|"5"|"a" "天气"|"a" "b"
SELECT count(*) FROM posts WHERE posts MATCH search_words('+ - .') | 0
SELECT count(*) FROM posts WHERE posts MATCH search_words(' ') | 0
SELECT id FROM posts WHERE posts MATCH search_words('C++ "x') | 6
SELECT id FROM posts WHERE posts MATCH search_words('snow, NOT rain OR^ (') | 
SELECT id FROM posts WHERE posts MATCH search_words('rain ( NOT') | 7
SELECT group_concat(x.id) FROM (SELECT id FROM posts WHERE posts MATCH 'rain' ORDER BY id DESC LIMIT 2) AS x | 9,7
SELECT p.id FROM posts AS p JOIN posts AS q ON q MATCH 'heavy' AND p MATCH 'near' | 9
SELECT title FROM (SELECT 'rain' AS title) WHERE title MATCH 'title : rain' | rain
SELECT title FROM (SELECT 'rain' AS title, 'x' AS y) WHERE title MATCH 'y : rain' | 
SELECT (SELECT count(*) FROM (SELECT 1) WHERE posts MATCH 'rain') FROM posts WHERE id < 4 | 1/1/0
SELECT (SELECT count(*) FROM (SELECT 5 AS title) AS posts JOIN (SELECT 1 WHERE posts MATCH 'rain') ON 1) FROM posts WHERE id < 4 | 1/1/0
SELECT (SELECT 7 AS posts WHERE posts MATCH '7') FROM posts WHERE id < 3 | 7/7
SELECT 'near rain' MATCH max(title), 'title' MATCH max(body), count(*) FROM posts WHERE id = 9 OR id = 8 | 1|1|2
SELECT count(*) FROM (SELECT id AS posts FROM posts) WHERE posts MATCH '7' | 1
SELECT count(*) FROM posts WHERE 'a b c d e f g h i j' MATCH substr('abcdefghij', id, 1) | 10
SELECT count(*) FROM posts WHERE posts MATCH (SELECT 'rain') AND title MATCH (SELECT 'near') AND 'a' MATCH (SELECT 'a') AND 'b' MATCH (SELECT 'b') AND 'c' MATCH (SELECT 'c') AND 'd' MATCH (SELECT 'd') AND 'e' MATCH (SELECT 'e') AND 'f' MATCH (SELECT 'f') AND 'g' MATCH (SELECT 'g') AND 'h' MATCH (SELECT 'h') | 1
SELECT a.x MATCH (SELECT 'x : b'), b.x MATCH (SELECT 'x : b') FROM (SELECT 'b' AS x, 1 AS y) AS a, (SELECT 1 AS y, 'b' AS x) AS b | 1|1
SELECT count(*) FROM posts WHERE posts MATCH (SELECT 'rain' || author FROM posts WHERE id = 99) | 0
SELECT id FROM posts WHERE title MATCH 'near' AND author MATCH '9' | 
SELECT id FROM posts WHERE title MATCH 'near' AND author MATCH '1' | 9
SELECT id FROM posts WHERE posts MATCH 'rain' AND id > 2 AND id <= 7 ORDER BY id DESC | 7/5
SELECT id FROM posts WHERE posts MATCH 'rain' AND id > 9223372036854775807 | 
SELECT id FROM posts INDEXED BY S WHERE posts MATCH 'near' AND id > 0 | 9
'''

QUERY = "To search for a text as somebody typed it, use search_words(text)"
# A statement and a part of the reason why bqlite refuses it.
REFUSES = [
    *((f"SELECT id FROM posts WHERE posts MATCH '{query}'", reason) for query, reason in [
        ("", "the search query is empty. Write at least one word after MATCH. It is the query in (posts MATCH '')"),
        ("  ", "the search query is empty"),
        ("rain AND", f"the search query is wrong at its end: a word or a phrase in quotes must stand here. {QUERY}. It is the query in (posts MATCH 'rain AND')"),
        ("rain OR OR snow", "wrong at character 9, `OR snow`: a word or a phrase in quotes must stand here"),
        ("天气 AND ) x", "wrong at character 8, `) x`: a word"),
        ("NOT rain", "wrong at character 1, `NOT rain`: a word"),
        ("*", "wrong at character 1, `*`: a word"),
        ("rain + *", "wrong at character 8, `*`: a word or a phrase in quotes must follow +"),
        ('rain "snow', "wrong at character 6, `\"snow`: the quote \" has no end. Write \"\" for a quote inside a phrase"),
        ("(rain", "wrong at its end: a closing parenthesis is missing"),
        ("rain)", "wrong at character 5, `)`: AND, OR, or NOT must stand between"),
        ("rain (snow)", "wrong at character 6, `(snow)`: AND, OR, or NOT must stand between"),
        ("(rain) snow", "wrong at character 8, `snow`: AND, OR, or NOT must stand between"),
        ("C++", "wrong at character 3, `+`: a word or a phrase in quotes must follow +"),
        ("rain, snow", "wrong at character 5, `, snow`: this sign means nothing in a query, so it must stand in quotes"),
        ("author : rain", "wrong at character 1, `author : rain`: there is no column author to search in. The columns are title, body"),
        ("{title nobody} : rain", "wrong at character 8, `nobody} : rain`: there is no column nobody"),
        ("- : rain", "wrong at character 3, `: rain`: the name of a column must stand here"),
        ("- title rain", "wrong at character 9, `rain`: a colon must follow the columns, as in title : rain"),
        ("{} : rain", "the name of a column must stand here"),
        ("title : body : rain", "AND, OR, or NOT must stand between"),
        ("^rain", "wrong at character 1, `^rain`: bqlite cannot search with ^ for the start of a column yet"),
        ("title : ^rain", "wrong at character 9, `^rain`: bqlite cannot search with ^"),
        ("NEAR(rain snow)", "wrong at character 1, `NEAR(rain snow)`: bqlite does not know NEAR yet. Use AND, or quotes for words side by side"),
        ("(" * 98 + "rain" + ")" * 98, "more than 97 parentheses are inside each other"),
    ]),
    ("SELECT 1 FROM posts WHERE posts MATCH 'rain AND' AND 1 = 0", "wrong at its end"),
    ("SELECT id FROM posts WHERE posts MATCH 'rain ' || 'AND'", "wrong at its end"),
    ("SELECT id FROM posts NOT INDEXED WHERE posts MATCH (SELECT '(')", "wrong at its end"),
    ("SELECT id FROM posts WHERE posts MATCH (SELECT '(')", "wrong at its end"),
    ("SELECT x FROM (SELECT 'a' AS x, 'b' AS y) WHERE x MATCH 'z : a'", "The columns are x, y"),
    ("SELECT 1 FROM posts JOIN (SELECT 1 WHERE posts MATCH 'rain')", "there is no column posts"),
    ("SELECT x FROM (SELECT 'a' AS x) AS q WHERE q MATCH 'a'", "q is a query and has no full-text index. Search one of its columns, as in q.x MATCH ..."),
    ("SELECT id FROM posts AS p WHERE posts MATCH 'rain'", "there is no column posts"),
    ("SELECT id FROM found WHERE found MATCH 'rain'", "found is a query and has no full-text index. Search one of its columns, as in found.id MATCH ..."),
    ("SELECT a FROM plain WHERE plain MATCH 'x'", "plain has no full-text index, so nobody knows which columns plain MATCH should search. Make one, as in CREATE FULLTEXT INDEX plain_text ON plain(a), or search one column"),
    ("SELECT a FROM two WHERE two MATCH 'x'", "two has 2 full-text indexes: two_a, two_b. So two MATCH could mean each of them. Search a column instead, as in a MATCH ..."),
    ("CREATE TABLE no(a CHECK (a MATCH 'x'))", "a CHECK cannot use MATCH, because sqlite3 could not compute it and would refuse every change of the table"),
    ("CREATE TABLE no(a, CHECK (a > 1 OR NOT a MATCH 'x'))", "a CHECK cannot use MATCH"),
    ("ALTER TABLE plain ADD CHECK (a MATCH 'x')", "a CHECK cannot use MATCH"),
    ("CREATE TABLE no(a DEFAULT ('a' MATCH 'x'))", "a DEFAULT cannot use MATCH"),
    ("ALTER TABLE plain ADD b DEFAULT (1 + ('a' MATCH 'x'))", "a DEFAULT cannot use MATCH"),
    ("CREATE DOMAIN no AS TEXT CHECK (value MATCH 'x')", "a CHECK cannot use MATCH"),
    ("CREATE DOMAIN no AS TEXT DEFAULT ('a' MATCH 'x')", "a DEFAULT cannot use MATCH"),
    ("CREATE INDEX no ON plain(a) WHERE a MATCH 'x'", "the WHERE of an index cannot use MATCH"),
    ("SELECT id FROM posts INDEXED BY s WHERE author = 1", "the full-text index s finds only words, so this query needs a MATCH that it can answer, between the ANDs of WHERE or ON"),
    ("SELECT id FROM posts INDEXED BY s WHERE posts MATCH 'rain' OR id = 1", "the full-text index s finds only words"),
    ("SELECT search_words()", "search_words"),
]  # fmt: skip

SCAN = "with the full-text index s, looking for "
WITHOUT = ", without reading the table"
# A query, and a part of a line of EXPLAIN. Without a full-text index in the line, the table is read.
EXPLAINS = [
    ("SELECT id FROM posts WHERE posts MATCH 'rain'", f"scan posts: {SCAN}rain{WITHOUT} --"),
    ("SELECT id, title FROM posts WHERE posts MATCH 'Rain snow'", f"scan posts: {SCAN}rain AND snow --"),
    ("SELECT id FROM posts WHERE posts MATCH 'rain' AND author = 1", "only where (author = 1)"),
    ("SELECT id FROM posts WHERE posts MATCH 'rain' AND author <> 1", f"scan posts: {SCAN}rain --"),
    ("SELECT count(*) FROM posts WHERE title MATCH '\"heavy rain\" OR sno*'", f"{SCAN}\"heavy rain\" OR sno* in title{WITHOUT} --"),
    ("SELECT id FROM posts WHERE posts MATCH '北京天气'", f"{SCAN}\"北京 京天 天气\"{WITHOUT}"),
    ("SELECT id FROM posts WHERE posts MATCH '我爱 + iphone'", f"{SCAN}\"我爱 ? iphone\"{WITHOUT}"),
    ("SELECT id FROM posts WHERE posts MATCH '天'", f"{SCAN}天*{WITHOUT}"),
    ("SELECT id FROM posts WHERE posts MATCH 'title : a OR (b NOT -title : c)'", f"{SCAN}title : a OR (b NOT body : c){WITHOUT}"),
    ("SELECT id FROM posts WHERE posts MATCH '\"\"'", f"{SCAN}nothing{WITHOUT}"),
    ("SELECT id FROM posts WHERE posts MATCH NULL", f"{SCAN}nothing{WITHOUT}"),
    ("SELECT id FROM posts WHERE title MATCH 'rain' AND body MATCH 'snow'", f"{SCAN}rain in title, and for snow in body{WITHOUT}"),
    ("SELECT id FROM posts WHERE posts MATCH 'rain' AND body MATCH 'snow'", f"{SCAN}rain, and for snow in body{WITHOUT}"),
    ("SELECT id FROM keyed WHERE id MATCH '2'", "scan keyed: with the full-text index keyed_s, looking for 2 in id, without reading the table --"),
    ("SELECT id FROM posts WHERE posts MATCH search_words('C++ \"x')", f"{SCAN}c AND x{WITHOUT}"),
    ("SELECT id FROM posts WHERE posts MATCH (SELECT 'a')", f"{SCAN}a query that comes from another row or query{WITHOUT}"),
    ("SELECT p.id FROM plain JOIN posts AS p ON p MATCH plain.a", f"scan posts AS p: {SCAN}a query that comes from another row or query{WITHOUT}"),
    ("SELECT p.id FROM plain LEFT JOIN posts AS p ON p.body MATCH plain.a", f"scan posts AS p: {SCAN}a query that comes from another row or query in body{WITHOUT}"),
    ("SELECT p.id FROM posts AS q JOIN posts AS p ON p MATCH search_words(q.title)", f"scan posts AS p: {SCAN}a query that comes from another row"),
    ("SELECT id FROM posts WHERE posts MATCH 'rain' AND id = 5", "scan posts: only rowid 5"),
    ("SELECT id FROM posts NOT INDEXED WHERE posts MATCH 'rain'", "scan posts: all rows"),
    ("SELECT id FROM posts WHERE NOT posts MATCH 'rain'", "scan posts: all rows"),
    ("SELECT id FROM posts WHERE posts MATCH 'rain' OR id = 1", "scan posts: all rows"),
    ("SELECT id FROM posts WHERE title || body MATCH 'rain'", "scan posts: all rows"),
    ("SELECT id FROM posts WHERE title MATCH body", "scan posts: all rows"),
    ("SELECT a.id FROM posts AS a JOIN posts AS b ON a.title MATCH b.title", f"scan posts AS a: {SCAN}a query"),
    ("UPDATE posts SET title = title || ' rain' WHERE posts MATCH 'rain'", f"{SCAN}rain"),
    ("DELETE FROM posts WHERE posts MATCH 'rain'", f"{SCAN}rain"),
    ("EXPLAIN ANALYZE SELECT id, title FROM posts WHERE posts MATCH 'rain'", f"scan posts: {SCAN}rain -- about 10000 rows, really 5"),
]  # fmt: skip


def quoted(text):
    return "'" + text.replace("'", "''") + "'"


def lines_of(text):
    """The parts of each line between ` | `. The last part can be empty."""
    return [line.split(" | ") for line in text.strip("\n").split("\n")]


def rules(folder):
    db, plain = folder / "rules.db", folder / "plain.db"
    programs.create(db)
    more = "CREATE TABLE plain(a); CREATE TABLE two(id INTEGER PRIMARY KEY, a, b); CREATE FULLTEXT INDEX two_a ON two(a); CREATE FULLTEXT INDEX two_b ON two(b); CREATE TABLE keyed(id INTEGER PRIMARY KEY, a); CREATE FULLTEXT INDEX keyed_s ON keyed(id, a); CREATE VIEW found AS SELECT id FROM posts; CREATE INDEX by_author ON posts(author);"
    programs.run_bqlite(db, POSTS + INDEX + more)
    # A column needs no index.
    programs.create(plain)
    programs.run_bqlite(plain, POSTS)
    for left, query, *ids in lines_of(FINDS):
        ids, one = " ".join(ids).split(), quoted(query)
        table = "posts AS p" if left.startswith("p") and left != "posts" else "posts"
        for file, how, end in [(db, "", ""), (db, "NOT INDEXED", ""), (db, "INDEXED BY s", "DESC"), (db, "", "DESC"), *([(plain, "", "")] if left in ("title", "body", "p.title") else [])]:
            found = programs.run_bqlite(file, f"SELECT id FROM {table} {how} WHERE {left} MATCH {one} ORDER BY id {end};")
            check(found == ids[:: -1 if end else 1], "a rule of MATCH", f"{left} MATCH {one} {how} {end}", f"found:  {found}", f"wanted: {ids}")
    for sql, *lines in lines_of(PRINTS):
        found, wanted = programs.run_bqlite(db, sql + ";"), " | ".join(lines).split("/") if lines[0] else []
        check(found == wanted, "a statement with MATCH", sql, f"found:  {found}", f"wanted: {wanted}")
    for sql, reason in REFUSES:
        programs.refused(db, sql + ";", reason)
    deep = "(" * 97 + "rain" + ")" * 97
    check(len(programs.run_bqlite(db, f"SELECT id FROM posts WHERE posts MATCH '{deep}';")) == 5, "97 parentheses must work")
    side_by_side = " AND ".join(["(rain)"] * 200)
    check(len(programs.run_bqlite(db, f"SELECT id FROM posts WHERE posts MATCH '{side_by_side}';")) == 5, "many parentheses side by side must work")
    for word, count in (("NOT", 1), ("AND", 5), ("OR", 5)):
        check(len(programs.run_bqlite(db, f"SELECT id FROM posts WHERE posts MATCH 'rain{f' {word} rain' * 20000}' OR id = 3;")) == count + (word != "NOT"), "a long chain must work", word)
    for sql, line in EXPLAINS:
        text = "\n".join(programs.run_bqlite(db, f"{'' if sql.startswith('EXPLAIN') else 'EXPLAIN '}{sql};"))
        check(line in text and ("full-text" in line or "full-text" not in text), "EXPLAIN shows another plan", sql, f"wanted: {line}", text)
        check(not ("full-text" in line and ("filter" in text) != ("author <> 1" in sql)) and "sort" not in text, "a condition is checked twice, or sorted without need", sql, text)
    for end in ("", " DESC"):
        text = "\n".join(programs.run_bqlite(db, f"EXPLAIN SELECT id FROM posts WHERE posts MATCH 'rain' ORDER BY id{end};"))
        check("sort" not in text and SCAN in text, "the rows of a full-text index need no sort", text)
    return collections.Counter(rules=len(lines_of(FINDS)) + len(lines_of(PRINTS)) + len(REFUSES) + len(EXPLAINS))


def ends(folder):
    """The smallest and the largest rowid, and those next to them."""
    db = folder / "ends.db"
    programs.create(db)
    ids = [-(2**63), -(2**63) + 1, 0, 2**63 - 2, 2**63 - 1]
    programs.run_bqlite(db, f"CREATE TABLE posts(id INTEGER PRIMARY KEY, title); {INDEX.replace(', body', '')} INSERT INTO posts VALUES {', '.join(f'({i}, {quoted(text)})' for i, text in zip(ids, ('rain a', 'rain b', 'rain a', 'rain b', 'rain a')))};")
    for query, wanted in (("rain", ids), ("rai*", ids), ('"rain a"', ids[::2]), ("rain NOT b", ids[::2]), ("rain NOT a", ids[1::2]), ("rain AND a", ids[::2]), ("a OR b", ids)):
        for end in ("", "DESC"):
            found = programs.run_bqlite(db, f"SELECT id FROM posts WHERE posts MATCH {quoted(query)} ORDER BY id {end};")
            check(found == [str(i) for i in wanted[:: -1 if end else 1]], "the first and the last rowid", query, end, found)
    return collections.Counter(rules=7)


def unused(folder):
    """An index that is old, not whole, or made with other rules gives no answers. The query is slow and right, and EXPLAIN says why."""
    db = folder / "unused.db"
    programs.create(db)
    programs.run_bqlite(db, POSTS + INDEX)
    plan = lambda: "\n".join(programs.run_bqlite(db, "EXPLAIN SELECT id FROM posts WHERE posts MATCH 'rain';"))
    column_plan = lambda: "\n".join(programs.run_bqlite(db, "EXPLAIN SELECT id FROM posts WHERE title MATCH 'rain';"))
    found = lambda: programs.run_bqlite(db, "SELECT id FROM posts WHERE posts MATCH 'rain' ORDER BY id;")
    programs.sqlite(db, "UPDATE posts SET body = 'sun' WHERE id = 1; INSERT INTO posts VALUES (11, 'rain', 'x', 1); DELETE FROM posts WHERE id = 9;")
    check(found() == ["2", "5", "7", "11"], "an old index gives the answer", found())
    check("The full-text index s is not used, because sqlite3 changed the table, and that makes it old. REINDEX s makes it right again" in plan(), "EXPLAIN must say that the index is old", plan())
    check("REINDEX s" in column_plan(), "EXPLAIN must say it for a column too", column_plan())
    programs.refused(db, "SELECT id FROM posts INDEXED BY s WHERE posts MATCH 'rain';", "REINDEX s")
    check("REINDEX" not in "\n".join(programs.run_bqlite(db, "EXPLAIN SELECT id FROM posts WHERE author = 1; EXPLAIN SELECT id FROM posts NOT INDEXED WHERE posts MATCH 'rain';")), "EXPLAIN speaks of an index that nobody asked for")
    programs.run_bqlite(db, "REINDEX s;")
    check(SCAN in plan() and "REINDEX" not in plan() and found() == ["2", "5", "7", "11"], "REINDEX must make the index useful again", plan(), found())
    with sqlite3.connect(db) as file:
        check(file.execute("UPDATE s_state SET cut = 'other'").rowcount == 1, "the state of the index has another form")
    check("The full-text index s is not used, because its words come from another version of bqlite. REINDEX s makes it new" in plan() and found() == ["2", "5", "7", "11"], "an index with other rules", plan(), found())
    programs.run_bqlite(db, "REINDEX s;")
    with sqlite3.connect(db) as file:
        name, = next(file.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' ORDER BY name"))
        file.execute(f"DROP TRIGGER {name}")
    programs.refused(db, "SELECT id FROM posts WHERE posts MATCH 'rain';", "the full-text index s is not whole, because ")
    check(programs.run_bqlite(db, "SELECT id FROM posts WHERE title MATCH 'rain';") == ["11"], "a column needs no index")
    check("The full-text index s is not used, because it is not whole: " in column_plan() and "DROP INDEX s" in column_plan(), "EXPLAIN must say that the index is not whole", column_plan())
    return collections.Counter(rules=8)


def own_changes(folder):
    """A statement must not meet the rows that it changes, and the next one must see them."""
    for waiting in ("", "1"):
        db = folder / f"changes{waiting}.db"
        programs.create(db)
        rows = ", ".join(f"({i}, 'rain {i}', 'x')" for i in range(1, 400))
        sql = f"""CREATE TABLE posts(id INTEGER PRIMARY KEY, title, body); {INDEX} INSERT INTO posts VALUES {rows};
            UPDATE posts SET id = id + 1000, title = title || ' rain snow' WHERE posts MATCH 'rain'; SELECT count(*), min(id), max(id), max(length(title)) FROM posts WHERE posts MATCH 'rain';
            INSERT INTO posts(title, body) SELECT title, 'new' FROM posts WHERE posts MATCH 'snow'; SELECT count(*) FROM posts WHERE posts MATCH 'snow'; SELECT count(*) FROM posts WHERE body MATCH 'new';
            BEGIN; INSERT INTO posts VALUES (5, 'hail', ''); SELECT id FROM posts WHERE posts MATCH 'hail'; UPDATE posts SET title = 'sleet' WHERE posts MATCH 'hail';
            SELECT count(*) FROM posts WHERE posts MATCH 'hail'; SELECT id FROM posts WHERE posts MATCH 'sleet'; DELETE FROM posts WHERE posts MATCH 'sleet OR rain'; SELECT count(*) FROM posts WHERE posts MATCH 'sleet OR rain';
            ROLLBACK; SELECT count(*) FROM posts WHERE posts MATCH 'sleet OR rain';"""
        done = subprocess.run([programs.bqlite, "shell", str(db)], input=programs.for_bqlite(sql).encode(), capture_output=True, env={**programs.settings(""), "BQLITE_TEST_WAITING": waiting})
        found, wanted = done.stdout.decode().split(), ["399|1001|1399|18", "798", "399", "5", "0", "5", "0", "798"]
        check(found == wanted and not done.stderr, "a statement meets its own changes, or the next one does not see them", f"found:  {found}", f"wanted: {wanted}", done.stderr.decode())
        # Now the sizes of the tables are known.
        text = "\n".join(programs.run_bqlite(db, "ANALYZE; EXPLAIN SELECT a.id FROM posts AS a JOIN posts AS b ON b MATCH search_words(a.body);"))
        check(text.count(SCAN) == 1, "a join on MATCH must search in the index", text)
    return collections.Counter()


# --- Damage ---


# What somebody could write into the table with the words, and a part of the reason that a query gives. The query must read this place.
WRONG = {
    "places that end too early": ("UPDATE s_words SET places = x'05' WHERE word = 'rain' AND doc = 5", "a number is cut short"),
    "a place twice": ("UPDATE s_words SET places = x'00020100' WHERE word = 'rain' AND doc = 5", "a full-text index has wrong places for a word"),
    "a place that is too large": ("UPDATE s_words SET places = x'0001ffffffffffffffffff' WHERE word = 'rain' AND doc = 5", "a full-text index has wrong places for a word"),
    "places whose sum is too large": ("UPDATE s_words SET places = x'0002bfffffffff7fbfffffffff7f' WHERE word = 'rain' AND doc = 5", "a full-text index has wrong places for a word"),
    "no places": ("UPDATE s_words SET places = x'' WHERE word = 'rain' AND doc = 5", "a full-text index has wrong places for a word"),
    "a last column without the word": ("UPDATE s_words SET places = x'010100' WHERE word = 'rain' AND doc = 5", "a full-text index has wrong places for a word"),
    "places that are a text": ("UPDATE s_words SET places = 'text' WHERE word = 'rain' AND doc = 5", "damaged"),
    "a row that does not exist": ("INSERT INTO s_words VALUES ('rain', 7777, x'0100'), ('x', 7777, x'0101')", "the index s has an entry for row 7777, which does not exist"),
}


def with_damage(folder, data, changes, asks, healthy):
    """Runs the queries `asks` in copies of a file with other bytes at some places. Each one has an answer or an error."""

    def damaged(number, change):
        db, bytes_ = folder / f"damaged{number}.db", bytearray(data)
        for at, byte in change.items():
            bytes_[at] = byte
        db.write_bytes(bytes_)
        try:
            done = subprocess.run([programs.bqlite, "shell", str(db)], input=asks.encode(), capture_output=True, timeout=30, env=programs.settings(str(number)))
        except subprocess.TimeoutExpired:
            check(False, "a damaged index makes a query endless", change)
        errors = done.stderr.decode().splitlines()
        check(done.returncode in (0, 1) and all(re.match(r"error near line \d+: .*(damaged|is not in|does not)", line) for line in errors), "a damaged index gives another error, or a crash", change, done.returncode, *errors[:3])
        db.unlink()
        return collections.Counter(damaged=1, refused=bool(errors), other=not errors and done.stdout != healthy)

    counts = sum(programs.run_together([(damaged, i, change) for i, change in enumerate(changes)]), collections.Counter())
    check(counts["refused"] > counts["damaged"] / 5, "the damage does not test much", counts)
    return counts


def damage(folder):
    """Damage gives an error, and never a crash or an endless loop."""
    good = folder / "good.db"
    programs.create(good)
    rng = random.Random("damage")
    rows = ", ".join(f"({i}, {quoted('rain ' * rng.randint(1, 3) + 'x' * (1500 if i % 100 == 0 else 1) + f' w{i % 50}')}, 'heavy rain')" for i in range(1, 1500))
    programs.run_bqlite(good, f"CREATE TABLE posts(id INTEGER PRIMARY KEY, title, body); {INDEX} INSERT INTO posts VALUES {rows};")
    ask = lambda query, end="": f"SELECT id, title FROM posts WHERE posts MATCH {quoted(query)}{end};\n"
    for what, (sql, reason) in WRONG.items():
        db = folder / f"{what}.db"
        shutil.copy(good, db)
        with sqlite3.connect(db) as file:
            check(file.execute(sql).rowcount > 0, "the damage changed nothing", sql)
        for query in ("title : rain", "title : rai*", '"rain x"') if "7777" in sql else ('"heavy rain"', "title : rain", "body : rai*"):
            out, errors = programs.shell(db, ask(query))
            check(reason in errors, f"wrong entries must give an error: {what}", query, f"wanted: {reason}", errors or out[-200:])
    # The entry of row 1000 says that it is of row 900. No SQL can write that.
    db, data = folder / "order.db", good.read_bytes()
    check(data.count(b"rain\x03\xe8") == 1, "the entry of row 1000 has another form")
    db.write_bytes(data.replace(b"rain\x03\xe8", b"rain\x03\x84"))
    for query in ("rain", "rai*"):
        for end in ("", " ORDER BY id DESC"):
            out, errors = programs.shell(db, ask(query, end))
            check("the entries of an index are not in order" in errors, "entries that are not in order must give an error", query + end, errors or out[-200:])
    # The places of this entry are said to be longer than the entry, so their end is in another one.
    at = data.index(b"rain\x03\xe8") - 1
    db.write_bytes(data[:at] + bytes([data[at] + 2]) + data[at + 1 :])
    for query in ("rain", "title : rain", "rai*"):
        out, errors = programs.shell(db, ask(query))
        check("damaged" in errors, "an entry that ends too late must give an error", query, errors or out[-200:])
    # Now the bytes of the pages. Half of the damage is where a page tells its cells and children, and the start of a record.
    with sqlite3.connect(good) as file:
        size, = next(file.execute("PRAGMA page_size"))
        root, = next(file.execute("SELECT rootpage FROM sqlite_master WHERE name = 's_words'"))
    page = lambda number: data[(number - 1) * size : number * size]
    children = [int.from_bytes(page(root)[at : at + 4], "big") for at in (int.from_bytes(page(root)[12 + 2 * i : 14 + 2 * i], "big") for i in range(int.from_bytes(page(root)[3:5], "big")))]
    check(page(root)[0] == 2 and len(children) > 5, "the words must have an interior page", page(root)[0], children)
    asks = "".join(ask(query, end) for query in ("rain", "rai*", '"heavy rain"', "rain NOT w5", "w7 AND rain", "w* AND title : rain") for end in ("", " ORDER BY id DESC"))
    healthy, _ = programs.shell(good, asks)
    # A child that is the page itself, or its sister.
    changes = [{(root - 1) * size + int.from_bytes(page(root)[12:14], "big") + i: byte for i, byte in enumerate(number.to_bytes(4, "big"))} for number in (root, children[1], 0, 1, 10**6)]
    changes += [{(root - 1) * size + 8 + i: byte for i, byte in enumerate(number.to_bytes(4, "big"))} for number in (root, children[0])]
    for _ in range(450):
        start = (rng.choice([root, *children]) - 1) * size
        changes.append({start + (rng.randrange(60) if rng.random() < 0.5 else rng.randrange(size)): rng.choice([0, 1, 2, 4, 5, 10, 127, 128, 255, rng.randrange(256)]) for _ in range(rng.choice([1, 1, 2]))})

    return with_damage(folder, data, changes, asks, healthy)


def main():
    with tempfile.TemporaryDirectory() as folder:
        folder = pathlib.Path(folder)
        programs.build(folder, syncs=False)
        counts = sum((job(folder) for job in (rules, ends, unused, own_changes, damage)), collections.Counter())
    print(f"match cases: {programs.checks} checks passed: {counts['rules']} fixed cases, and {counts['damaged']} damaged indexes, {counts['refused']} of them refused")


if __name__ == "__main__":
    main()
