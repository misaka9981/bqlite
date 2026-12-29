"""Checks what the random queries of compare_rank.py meet too seldom: each rule of rank, bm25, highlight, and snippet with a case of its
own, each message, what EXPLAIN says, the numbers that a session keeps, and full-text indexes with damage.

  python3 -I tests/compare_rank_cases.py
"""

import collections
import math
import pathlib
import random
import shutil
import sqlite3
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from compare_match_cases import INDEX, POSTS, SCAN, lines_of, quoted, with_damage
from programs import check

MORE = """CREATE TABLE named(id INTEGER PRIMARY KEY, a TEXT, rank TEXT); INSERT INTO named VALUES (1, 'rain', 'mine'), (2, 'rain rain', 'yours'); CREATE FULLTEXT INDEX named_s ON named(a);
CREATE TABLE plain(a, b); INSERT INTO plain VALUES ('rain', 1), ('snow rain', 2), (NULL, 3);
CREATE TABLE keyed(id INTEGER PRIMARY KEY, a TEXT); INSERT INTO keyed VALUES (7, 'seven 7'), (8, '7 7 7'), (9, 'x'); CREATE FULLTEXT INDEX keyed_s ON keyed(a, id);
CREATE TABLE two(id INTEGER PRIMARY KEY, a TEXT, b TEXT); INSERT INTO two VALUES (1, 'rain', 'a long text with rain'), (2, 'rain rain x', 'sun'), (3, 'sun', 'x y z'); CREATE FULLTEXT INDEX two_a ON two(a); CREATE FULLTEXT INDEX two_ab ON two(b, a);
CREATE TABLE long(id INTEGER PRIMARY KEY, t TEXT); INSERT INTO long VALUES (1, 'a b c d e f g h i j k l m n'), (2, 'One two. Three four five: six seven eight'), (3, '  a, (b) c!  ');
CREATE VIEW found AS SELECT id, title, body FROM posts; CREATE VIEW ranked AS SELECT id, rank AS fit, highlight(title, '[', ']') AS shown FROM posts WHERE posts MATCH 'rain OR iphone';
CREATE TABLE lone(id INTEGER PRIMARY KEY, a TEXT); CREATE FULLTEXT INDEX lone_s ON lone(a);
CREATE TYPE mood AS ENUM ('sad', 'ok'); CREATE TABLE felt(id INTEGER PRIMARY KEY, a TEXT, m mood); INSERT INTO felt VALUES (1, 'rain', 'ok'); CREATE FULLTEXT INDEX felt_s ON felt(a);
CREATE TABLE lines(t TEXT); INSERT INTO lines SELECT 'a b c d.' || char(code) || 'e f g h i j k' FROM (SELECT 9 AS code UNION ALL SELECT 10 UNION ALL SELECT 13 UNION ALL SELECT 32 UNION ALL SELECT 45);
CREATE TABLE many(id INTEGER PRIMARY KEY, a TEXT); CREATE FULLTEXT INDEX many_s ON many(a);
WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 300) INSERT INTO many SELECT i, CASE i % 90 WHEN 7 THEN 'rare' WHEN 8 THEN 'rare often' ELSE 'often' END FROM n;
CREATE TABLE both(id INTEGER PRIMARY KEY, a TEXT); CREATE FULLTEXT INDEX both_s ON both(a); INSERT INTO both VALUES (1, 'x y'), (2, 'z');
"""

# A statement and what it prints: `|` between the values, `/` between the rows. The rows and the indexes are those above.
PRINTS = """
SELECT highlight(posts, 0, '[', ']') FROM posts WHERE posts MATCH '京天 天气' | 北[京天气]
SELECT highlight(title, '[', ']') FROM posts WHERE posts MATCH '天' ORDER BY id | 北京[天]气/[天]
SELECT highlight(title, '[', ']') FROM posts WHERE posts MATCH '北京 天气' | [北京][天气]
SELECT highlight(title, '[', ']') FROM posts WHERE posts MATCH '北 京 天 气' | [北][京][天][气]
SELECT highlight(title, '[', ']') FROM posts WHERE posts MATCH '北京 京 京天' | [北京天]气
SELECT highlight(title, '[', ']') FROM posts WHERE posts MATCH '我爱 + iphone' | [我爱 iPhone]
SELECT highlight(title, '[', ']') FROM posts WHERE posts MATCH 'iphone手机' | [iPhone手机]壳
SELECT highlight(title, '[', ']') FROM posts WHERE posts MATCH 'iphone 手' | [iPhone][手]机壳
SELECT highlight(title, '[', ']') FROM posts WHERE posts MATCH 'タワ' | 東京[タワ]ー
SELECT highlight(body, '[', ']') FROM posts WHERE posts MATCH 'heavy rain' | [heavy] [rain] and snow
SELECT highlight(body, '[', ']') FROM posts WHERE posts MATCH '"heavy rain"' | [heavy rain] and snow
SELECT highlight(body, '[', ']') FROM posts WHERE posts MATCH '"heavy rain" "rain and"' | [heavy rain and] snow
SELECT highlight(body, '[', ']') FROM posts WHERE posts MATCH 'rai*' ORDER BY id | heavy [rain] and snow/[Rain], again/[rainy] café/snow. [Rain]/the [rain] and NOT the snow/a"b
SELECT highlight(body, '[', ']') FROM posts WHERE posts MATCH 'cafe' | rainy [café]
SELECT highlight(body, '[', ']') FROM posts WHERE posts MATCH '"C++"' | [C]++ x
SELECT highlight(title, '[', ']'), highlight(body, '[', ']') FROM posts WHERE posts MATCH 'title : rain' | near [rain]|a"b
SELECT highlight(posts, 0, '[', ']'), highlight(posts, 1, '[', ']') FROM posts WHERE posts MATCH 'body : rain AND title : 北京' | [北京]天气|heavy [rain] and snow
SELECT highlight(body, '[', ']') FROM posts WHERE title MATCH '北京' | heavy rain and snow
SELECT highlight(body, '[', ']') FROM posts WHERE posts MATCH 'heavy OR (rain AND nobody)' | [heavy] rain and snow
SELECT highlight(body, '[', ']') FROM posts WHERE posts MATCH '北京 OR (snow NOT heavy)' ORDER BY id | heavy rain and snow/[snow]. Rain/the rain and NOT the [snow]
SELECT highlight(body, '[', ']') FROM posts WHERE posts MATCH 'heavy' AND body MATCH 'snow' | [heavy] rain and [snow]
SELECT highlight(body, '[', ']') FROM posts WHERE posts MATCH 'heavy' AND NOT body MATCH 'near' AND (body MATCH 'snow' OR id = 1) | [heavy] rain and snow
SELECT quote(highlight(title, '[', ']')), quote(highlight(posts, 0, '[', ']')), quote(snippet(title, '[', ']', '...', 5)) FROM posts WHERE id = 5 AND posts MATCH 'rain' | NULL|NULL|NULL
SELECT highlight(title, NULL, ']'), highlight(title, '[', NULL), highlight(title, 1, 2.5) FROM posts WHERE title MATCH 'near' | near] rain|[near rain|1near2.5 rain
SELECT quote(highlight(title, '[', ']')) FROM posts WHERE posts MATCH 'title' | ''
SELECT highlight(title, '[' || id, author || ']') FROM posts WHERE title MATCH 'near' | [9near1] rain
SELECT highlight(posts, author - 1, '[', ']') FROM posts WHERE posts MATCH 'near OR again' ORDER BY id | Rain, [again]/[near] rain
SELECT highlight(a, '[', ']') FROM plain WHERE a MATCH 'rain' ORDER BY rowid | [rain]/snow [rain]
SELECT highlight(keyed, 1, '[', ']'), highlight(id, '[', ']'), highlight(keyed, 0, '[', ']') FROM keyed WHERE keyed MATCH '7' ORDER BY id | [7]|[7]|seven [7]/8|8|[7] [7] [7]
SELECT highlight(t, '[', ']') FROM (SELECT 'rain and snow' AS t) WHERE t MATCH 'snow' | rain and [snow]
SELECT highlight(f.title, '[', ']') FROM found AS f WHERE f.title MATCH 'near' | [near] rain
SELECT upper(highlight(title, '[', ']')) || '!' FROM posts WHERE title MATCH 'near' | [NEAR] RAIN!
SELECT title AS t FROM posts WHERE t MATCH 'near' AND highlight(t, '[', ']') = '[near] rain' | near rain
SELECT count(*), min(highlight(title, '[', ']')) FROM posts WHERE posts MATCH 'near OR again' GROUP BY highlight(title, '', '') ORDER BY 2 | 1|[near] rain/1|iPhone手机壳
SELECT shown FROM ranked WHERE id = 9 | near [rain]
SELECT p.id, highlight(q.title, '[', ']'), quote(q.rank < 0), quote(snippet(q, 0, '[', ']', '', 3)) FROM posts AS p LEFT JOIN posts AS q ON q.id = p.id AND q MATCH 'near' WHERE p.id > 8 ORDER BY 1 | 9|[near] rain|1|'[near] rain'/10||NULL|NULL
SELECT snippet(t, '[', ']', '..', 4) FROM long WHERE t MATCH 'g' | ..f [g] h i..
SELECT snippet(t, '[', ']', '..', 1) FROM long WHERE t MATCH 'g' | ..[g]..
SELECT snippet(t, '[', ']', '..', 3) FROM long WHERE t MATCH 'b AND m' | a [b] c..
SELECT snippet(t, '[', ']', '..', 64) FROM long WHERE t MATCH 'g' | a b c d e f [g] h i j k l m n
SELECT snippet(t, '[', ']', '..', 3) FROM long WHERE t MATCH 'four' | ..Three [four] five..
SELECT snippet(t, '[', ']', '..', 2) FROM long WHERE t MATCH '"b c"' ORDER BY id | a [b]../  a, ([b]..
SELECT snippet(t, '[', ']', '..', 3) FROM long WHERE t MATCH 'n' | ..l m [n]
SELECT snippet(t, '[', ']', '..', 2) FROM long WHERE t MATCH 'six' | ..[six] seven..
SELECT snippet(t, '[', ']', '..', 3) FROM long WHERE t MATCH 'seven' | ..six [seven] eight
SELECT snippet(t, '[', ']', '..', 2) FROM long WHERE t MATCH 'six AND seven' | ..[six] [seven]..
SELECT snippet(title, '[', ']', '..', 2), snippet(title, '[', ']', '..', 1) FROM posts WHERE title MATCH '天气' | ..[天气]|..[天气]
SELECT snippet(posts, -1, '[', ']', '..', 3), snippet(posts, 0, '[', ']', '..', 3), snippet(posts, 1, '[', ']', '..', 2) FROM posts WHERE posts MATCH 'near OR heavy' ORDER BY id | [heavy] rain and..|北京天气|[heavy] rain../[near] rain|[near] rain|a"b
SELECT snippet(title, '[', ']', '..', 3), snippet(title, '[', ']', '..', 2) FROM posts WHERE title MATCH '京天' | 北[京天]气|北[京天]..
SELECT snippet(title, NULL, NULL, NULL, 2) FROM posts WHERE title MATCH 'my' | my iPhone
SELECT a, rank FROM named WHERE named MATCH 'rain' ORDER BY id | rain|mine/rain rain|yours
SELECT id FROM named WHERE named MATCH 'rain' ORDER BY rank DESC | 2/1
SELECT id FROM named WHERE named MATCH 'rain' ORDER BY bm25(named) | 2/1
SELECT id, named.rank FROM named WHERE named MATCH 'rain' ORDER BY id | 1|mine/2|yours
SELECT id AS rank FROM posts WHERE posts MATCH 'rain' ORDER BY rank | 1/2/5/7/9
SELECT 5 AS rank FROM posts WHERE posts MATCH 'near' AND rank = 5 | 5
SELECT id FROM posts WHERE posts MATCH 'near' AND posts.rank < 0 AND rank = bm25(posts) AND RANK = bm25(POSTS, 1, 1.0) AND rank = bm25(posts, 1, 1, 7, 8) | 9
SELECT "rank" < 0, [rank] < 0 FROM posts WHERE posts MATCH 'near' | 1|1
SELECT "rank" FROM posts WHERE id = 1 | rank
SELECT title AS t, rank < 0, highlight(title, '[', ']') FROM posts WHERE t MATCH 'near' | near rain|1|[near] rain
SELECT (SELECT bm25(p) = p.rank AND highlight(p, 0, '[', ']') = '[near] rain' FROM (SELECT 'x' AS title, 'y' AS body, 'z' AS p)) FROM posts AS p WHERE title MATCH 'near' | 1
SELECT count(*), max(rank) < 0, sum(bm25(posts)) < min(rank) FROM posts WHERE posts MATCH 'rain' | 5|1|1
SELECT p.id FROM posts AS p WHERE p MATCH 'rain' AND p.rank = (SELECT min(posts.rank) FROM posts WHERE posts MATCH 'rain') | 5
SELECT (SELECT p.rank = rank FROM posts WHERE posts MATCH 'near') FROM posts AS p WHERE p MATCH 'near' | 1
SELECT (SELECT bm25(p) = p.rank) FROM posts AS p WHERE p MATCH 'near' | 1
SELECT (SELECT highlight(title, '[', ']')) FROM posts WHERE posts MATCH 'near' | [near] rain
SELECT (SELECT highlight(title, '[', ']') FROM (SELECT 1 AS x)) FROM posts WHERE posts MATCH 'near' | [near] rain
SELECT a.rank = b.rank, a.id, b.id FROM posts AS a JOIN posts AS b ON a MATCH 'near' AND b MATCH 'near' | 1|9|9
SELECT rank = (SELECT rank FROM posts WHERE posts MATCH 'near') FROM plain JOIN posts ON posts MATCH 'near' AND b = 1 | 1
SELECT id FROM posts WHERE posts MATCH 'rain' AND title MATCH 'near' AND rank = (SELECT rank FROM posts WHERE posts MATCH 'rain' AND id = 9) + (SELECT rank FROM posts WHERE title MATCH 'near') | 9
SELECT rowid FROM plain WHERE a MATCH 'rain' ORDER BY rank | 1/2
SELECT id FROM posts WHERE posts MATCH 'rain AND 京' ORDER BY rank | 1
SELECT id FROM posts WHERE posts MATCH (SELECT NULL) ORDER BY rank | 
SELECT id FROM posts WHERE posts MATCH '""' ORDER BY rank | 
SELECT rank FROM lone WHERE lone MATCH 'rain' | 
SELECT quote(rank) FROM (SELECT 1) LEFT JOIN lone ON lone MATCH 'rain' | NULL
SELECT id FROM posts WHERE posts MATCH 'rain' ORDER BY rank LIMIT 1 OFFSET 1 | 9
SELECT id FROM posts WHERE posts MATCH 'rain' ORDER BY rank, id DESC LIMIT 3 | 5/9/2
SELECT id FROM posts WHERE posts MATCH 'rain' AND author = 1 ORDER BY rank | 5/9/1
SELECT id FROM posts WHERE posts MATCH 'rain' AND id BETWEEN 2 AND 7 ORDER BY rank | 5/2/7
SELECT id FROM posts WHERE posts MATCH 'rain' ORDER BY rank DESC | 7/1/2/9/5
SELECT id FROM posts WHERE posts MATCH 'rain' ORDER BY bm25(posts, 10.0, 1.0) | 9/5/2/1/7
SELECT id FROM posts WHERE posts MATCH 'rain' ORDER BY bm25(posts, 0, -1.0) | 5/9/7/1/2
SELECT count(*) FROM (SELECT rank FROM posts WHERE posts MATCH 'rain' GROUP BY rank) | 5
SELECT id FROM posts WHERE posts MATCH 'rain' AND author MATCH '1 OR 2' ORDER BY rank | 2/5/9/1
SELECT id FROM (SELECT id, title, rank FROM posts WHERE posts MATCH 'rain' ORDER BY rank) WHERE title MATCH 'near' | 9
SELECT p.id, b FROM posts AS p JOIN plain ON p MATCH 'rain' AND p MATCH plain.a AND b < 3 ORDER BY p.rank, b | 5|2/1|2/7|2/5|1/9|1/2|1/1|1/7|1
SELECT id FROM posts WHERE posts MATCH 'rain' AND id > 4 + rank ORDER BY id | 5/7/9
SELECT p.id FROM posts AS p LEFT JOIN posts AS q ON q.id = 1 AND p MATCH 'heavy AND rain' WHERE p.id < 3 AND p.rank < 0 | 1
SELECT id FROM posts WHERE posts MATCH 'rain' ORDER BY bm25(posts, 9e999, 1.0) | 9/5/2/1/7
SELECT max(id), rank = (SELECT rank FROM posts WHERE posts MATCH 'rain' AND id = 9), highlight(title, '[', ']') FROM posts WHERE posts MATCH 'rain' | 9|1|near [rain]
SELECT bm25(posts, max(id), 0) < -0.000001, bm25(posts, 9, 0) = bm25(posts, max(id), 0), snippet(title, '[', ']', max(title), count(*)) FROM posts WHERE posts MATCH 'near' | 1|1|[near]near rain
SELECT author, count(*), max(highlight(title, '[', ']')) FROM posts WHERE posts MATCH 'rain' GROUP BY author HAVING min(rank) < 0 ORDER BY author | 1|3|北京天气/2|1|iPhone手机壳/3|1|我爱 my iPhone
SELECT group_concat(highlight(title, '[', ']'), ',') FROM posts WHERE posts MATCH 'near OR my' | 我爱 [my] iPhone,[near] rain
SELECT near.id FROM posts AS near WHERE near MATCH 'near' AND bm25(near) < 0 | 9
SELECT title AS posts FROM posts WHERE posts MATCH 'near' AND bm25(posts) < 0 AND highlight(posts, 0, '[', ']') = '[near] rain' | near rain
SELECT 'x' AS title FROM posts WHERE title MATCH 'near' AND highlight(title, '[', ']') = '[near] rain' | x
SELECT id FROM posts WHERE likely(posts MATCH 'near') AND rank < 0 | 9
WITH best AS (SELECT id, rank AS r FROM posts WHERE posts MATCH 'rain' ORDER BY rank LIMIT 2) SELECT best.id FROM best JOIN posts USING (id) ORDER BY r | 5/9
SELECT id FROM two INDEXED BY two_a WHERE a MATCH 'rain' ORDER BY rank | 1/2
SELECT id, rank = (SELECT rank FROM two WHERE a MATCH 'rain' AND b MATCH 'rain') FROM two NOT INDEXED WHERE a MATCH 'rain' AND b MATCH 'rain' | 1|1
SELECT id, rank = (SELECT rank FROM keyed WHERE keyed MATCH '7' AND id = 7) FROM keyed NOT INDEXED WHERE keyed MATCH '7' AND id = 7 | 7|1
SELECT id FROM many INDEXED BY many_s WHERE many MATCH 'rare NOT often' ORDER BY rank | 7/97/187/277
SELECT id FROM many INDEXED BY many_s WHERE many MATCH 'rare AND often' ORDER BY rank | 8/98/188/278
SELECT id FROM many INDEXED BY many_s WHERE many MATCH 'often' AND id < (SELECT 290) ORDER BY rank LIMIT 3 OFFSET 280 | 289/8/98
SELECT b, (SELECT id FROM both WHERE both MATCH 'x NOT y' AND b > 0 ORDER BY rank LIMIT 1) FROM plain | 1|/2|/3|
SELECT p.id, b FROM posts AS p JOIN plain ON p MATCH plain.a AND (p.rank < 0) = plain.b ORDER BY p.id | 1|1/2|1/5|1/7|1/9|1
SELECT p.id, b FROM posts AS p JOIN plain ON p MATCH 'near' AND highlight(p, plain.b % 2, '[', ']') = 'a"b' || substr(plain.a, 9) | 9|1
SELECT rank < 0 FROM posts AS p JOIN posts AS q USING (title) WHERE title MATCH 'near' | 1
SELECT snippet(t, '[', ']', '..', 2) FROM (SELECT 'a a x x x a b x x' AS t) WHERE t MATCH 'a' AND t MATCH 'b' | ..[a] [b]..
SELECT group_concat(hex(snippet(t, '[', ']', '', 4)) = hex('e f g [h]'), '') FROM lines WHERE t MATCH 'h' | 11110
"""


NEEDS = "Write one into WHERE of the same query, as in "
COUNTS = "a wrong number of words for row"
CANNOT = "because sqlite3 could not compute it and would refuse every change of the table"
# A statement and a part of the reason why bqlite refuses it.
REFUSES = [
    ("SELECT rank FROM posts", f"there is no column rank, and rank as the fit of a row needs a search. {NEEDS}posts MATCH 'rain', alone or between ANDs"),
    ("SELECT p.rank FROM posts AS p", f"there is no column p.rank, and rank as the fit of a row needs a search. {NEEDS}p MATCH 'rain'"),
    ("SELECT id FROM posts ORDER BY rank", "there is no column rank, and"),
    ("SELECT rank FROM posts WHERE posts MATCH 'rain' OR id = 1", "there is no column rank, and"),
    ("SELECT rank FROM posts WHERE NOT posts MATCH 'rain'", "there is no column rank, and"),
    ("SELECT rank FROM posts WHERE posts NOT MATCH 'rain'", "there is no column rank, and"),
    ("SELECT rank FROM posts WHERE (posts MATCH 'rain') = 1", "there is no column rank, and"),
    ("SELECT rank FROM posts WHERE title || body MATCH 'rain'", "there is no column rank, and"),
    ("SELECT rank FROM posts GROUP BY id HAVING posts MATCH 'rain'", "there is no column rank, and"),
    ("SELECT rank FROM posts WHERE id IN (SELECT id FROM posts WHERE posts MATCH 'rain')", "there is no column rank, and"),
    ("SELECT posts.rank FROM posts AS p WHERE p MATCH 'rain'", "there is no column posts.rank"),
    ("SELECT plain.rank FROM plain JOIN posts ON posts MATCH 'rain'", "there is no column plain.rank"),
    ("SELECT rank FROM posts AS a JOIN posts AS b ON a MATCH 'rain' AND b MATCH 'snow'", "ambiguous column name: rank. 2 tables have a search here, so write a.rank"),
    ("SELECT bm25(posts) FROM posts", f"bm25(posts) needs a search. {NEEDS}posts MATCH 'rain'"),
    ("SELECT bm25(q) FROM posts AS q JOIN posts AS r ON r MATCH 'rain'", f"bm25(q) needs a search. {NEEDS}q MATCH 'rain'"),
    ("SELECT highlight(title, 'a', 'b') FROM posts", f"highlight(title, 'a', 'b') needs a search. {NEEDS}posts MATCH 'rain'"),
    ("SELECT highlight(q.title, 'a', 'b') FROM posts AS q JOIN posts AS r ON r MATCH 'rain'", f"needs a search. {NEEDS}q MATCH 'rain'"),
    ("SELECT snippet(posts, 0, 'a', 'b', 'c', 5) FROM posts", "needs a search"),
    ("SELECT bm25() FROM posts WHERE posts MATCH 'rain'", "the function bm25 does not take 0 arguments. Write bm25(posts), or bm25(posts, 10.0, 1.0) with a weight for each column"),
    ("SELECT bm25('posts') FROM posts WHERE posts MATCH 'rain'", "the first argument of bm25('posts') must be the name of a table"),
    ("SELECT bm25(posts.title) FROM posts WHERE posts MATCH 'rain'", "the first argument of bm25(posts.title) must be the name of a table"),
    ("SELECT bm25(title) FROM posts WHERE posts MATCH 'rain'", "there is no table title in this query, but bm25(title) needs one with a search"),
    ("SELECT bm25(posts) FROM posts AS p WHERE p MATCH 'rain'", "there is no table posts in this query"),
    ("SELECT bm25(DISTINCT posts) FROM posts WHERE posts MATCH 'rain'", "DISTINCT is only for aggregate functions, and bm25 is not one"),
    ("SELECT bm25(posts, 1.0) FROM posts WHERE title MATCH 'rain'", "the weights of bm25 are for the columns of the full-text index, so every search must be for the whole table, as in posts MATCH ..., and not only for title"),
    ("SELECT bm25(posts, 1.0) FROM posts WHERE posts MATCH 'rain' AND body MATCH 'rain'", "and not only for body"),
    ("SELECT rank FROM posts AS p FULL JOIN posts AS q USING (title) WHERE title MATCH 'near'", "rank cannot use a search in a column that several tables share. Write the table before the column"),
    ("SELECT id AS x, rank, x FROM posts WHERE posts MATCH 'rain'", "there is no column x"),
    ("SELECT id AS x, highlight(title, 'a', 'b'), x FROM posts WHERE posts MATCH 'rain'", "there is no column x"),
    ("SELECT bm25(felt, m) FROM felt WHERE felt MATCH 'rain'", "this does not work with a value of the enum mood"),
    ("SELECT highlight(a, m, 'b') FROM felt WHERE a MATCH 'rain'", "this does not work with a value of the enum mood"),
    ("SELECT highlight(title, 'a') FROM posts WHERE posts MATCH 'rain'", "the function highlight does not take 2 arguments. Write highlight(title, '<b>', '</b>'), or highlight(posts, 0, '<b>', '</b>') with the number of a column"),
    ("SELECT snippet(body, 'a', 'b') FROM posts WHERE posts MATCH 'rain'", "the function snippet does not take 3 arguments. Write snippet(body, '<b>', '</b>', '...', 10), or snippet(posts, 1, '<b>', '</b>', '...', 10)"),
    ("SELECT highlight(posts, 0, 'a') FROM posts WHERE posts MATCH 'rain'", "posts in highlight(posts, 0, 'a') is a table, so the number of a column must come next"),
    ("SELECT highlight(title, 0, 'a', 'b') FROM posts WHERE posts MATCH 'rain'", "there is no table title in this query"),
    ("SELECT highlight(nobody, 'a', 'b') FROM posts WHERE posts MATCH 'rain'", "there is no column nobody"),
    ("SELECT highlight(title || 'x', 'a', 'b') FROM posts WHERE posts MATCH 'rain'", "must be the name of a column"),
    ("SELECT highlight(posts, 2, 'a', 'b') FROM posts WHERE posts MATCH 'nobody'", "the full-text index has no column 2. Its columns are 0 to 1"),
    ("SELECT highlight(posts, -1, 'a', 'b') FROM posts WHERE posts MATCH 'rain'", "the full-text index has no column -1. Its columns are 0 to 1"),
    ("SELECT highlight(lone, 1, 'a', 'b') FROM lone WHERE lone MATCH 'rain'", "the full-text index has no column 1. Its only column is 0"),
    ("SELECT highlight(posts, id - 3, 'a', 'b') FROM posts WHERE posts MATCH 'heavy'", "the full-text index has no column -2"),
    ("SELECT snippet(posts, 2, 'a', 'b', 'c', 5) FROM posts WHERE posts MATCH 'rain'", "the full-text index has no column 2"),
    ("SELECT snippet(body, 'a', 'b', 'c', 0) FROM posts WHERE posts MATCH 'nobody'", "snippet can show 1 to 64 words, and not 0"),
    ("SELECT snippet(body, 'a', 'b', 'c', 65) FROM posts WHERE posts MATCH 'rain'", "snippet can show 1 to 64 words, and not 65"),
    ("SELECT snippet(body, 'a', 'b', 'c', -id) FROM posts WHERE posts MATCH 'heavy'", "snippet can show 1 to 64 words, and not -1"),
    ("SELECT highlight(plain, 0, 'a', 'b') FROM plain WHERE a MATCH 'rain'", "plain has no full-text index"),
    ("SELECT highlight(two, 0, 'a', 'b') FROM two WHERE a MATCH 'rain'", "two has 2 full-text indexes: "),
    ("SELECT rank FROM (SELECT title FROM posts) WHERE title MATCH 'rain'", "this table is a query, and rank needs a table, because it counts the words of all rows. Use rank inside the query"),
    ("SELECT f.rank FROM found AS f WHERE title MATCH 'rain'", "f is a query, and rank needs a table"),
    ("SELECT bm25(found) FROM found WHERE title MATCH 'rain'", "found is a query, and bm25 needs a table"),
    ("DELETE FROM posts WHERE posts MATCH 'rain' RETURNING rank", "RETURNING has none, because the row is there without a search"),
    ("UPDATE posts SET title = 'x' WHERE posts MATCH 'rain' RETURNING bm25(posts)", "bm25(posts) needs a search. RETURNING has none"),
    ("DELETE FROM posts WHERE posts MATCH 'rain' RETURNING highlight(title, 'a', 'b')", "needs a search. RETURNING has none"),
    ("DELETE FROM posts WHERE posts MATCH 'rain' RETURNING snippet(title, 'a', 'b', 'c', 5)", "needs a search. RETURNING has none"),
    ("INSERT INTO posts(id, title) VALUES (1, 'x') ON CONFLICT DO UPDATE SET title = rank", "there is no column rank"),
    ("CREATE TABLE no(a CHECK (rank < 1))", f"a CHECK cannot use rank, {CANNOT}"),
    ("CREATE TABLE no(a CHECK (bm25(no) < 1))", f"a CHECK cannot use bm25(), {CANNOT}"),
    ("ALTER TABLE plain ADD CHECK (highlight(a, 'b', 'c') = 'x')", "a CHECK cannot use highlight()"),
    ("CREATE DOMAIN no AS TEXT CHECK (snippet(value, 'a', 'b', 'c', 5) = 'x')", "a CHECK cannot use snippet()"),
    ("CREATE TABLE no(a DEFAULT (rank))", f"a DEFAULT cannot use rank, {CANNOT}"),
    ("CREATE TABLE no(a DEFAULT (bm25(no)))", "a DEFAULT cannot use bm25()"),
    ("ALTER TABLE plain ADD c DEFAULT (1 + rank)", "a DEFAULT cannot use rank"),
    ("CREATE DOMAIN no AS TEXT DEFAULT (highlight(value, 'a', 'b'))", "a DEFAULT cannot use highlight()"),
    ("CREATE INDEX no ON posts(title) WHERE rank < 1", f"the WHERE of an index cannot use rank, {CANNOT}"),
    ("CREATE INDEX no ON posts(title) WHERE snippet(title, 'a', 'b', 'c', 5) = 'x'", "the WHERE of an index cannot use snippet()"),
]  # fmt: skip

BEST = "looking for rain, the best rows first"
WITHOUT = ", without reading the table"
# A query, a part of a line of EXPLAIN, and whether the rows must be sorted.
EXPLAINS = [
    ("SELECT id FROM posts WHERE posts MATCH 'rain' ORDER BY rank LIMIT 10", BEST + WITHOUT, False),
    ("SELECT id, title, rank FROM posts WHERE posts MATCH 'rain' ORDER BY rank", BEST + " --", False),
    ("SELECT id AS i, rank AS fit FROM posts WHERE posts MATCH 'rain' ORDER BY fit, i", BEST, False),
    ("SELECT id FROM posts AS p WHERE p MATCH 'rain' ORDER BY p.rank, p.rowid", BEST, False),
    ("SELECT id FROM posts WHERE posts MATCH 'rain' ORDER BY bm25(posts, 2.0) LIMIT 1", BEST, False),
    ("SELECT id FROM posts WHERE posts MATCH 'rain' AND author <> 1 ORDER BY rank LIMIT 2", BEST, False),
    ("SELECT id FROM many INDEXED BY many_s WHERE many MATCH 'often' AND id < (SELECT 290) ORDER BY rank", "looking for often, the best rows first, without reading the table, only where (id < (SELECT 290))", False),
    ("SELECT id FROM posts WHERE posts MATCH 'rain' AND body MATCH 'snow' ORDER BY rank", "looking for rain, and for snow in body, the best rows first", False),
    ("SELECT id FROM posts WHERE posts MATCH 'rain' AND author MATCH '1 OR 2' ORDER BY rank", SCAN, True),
    ("SELECT p.id FROM posts AS p JOIN plain ON p MATCH 'rain' AND p MATCH plain.a ORDER BY p.rank", SCAN, True),
    ("SELECT id FROM (SELECT id, title, rank FROM posts WHERE posts MATCH 'rain' ORDER BY rank) WHERE title MATCH 'near'", "looking for rain, and for near in title", True),
    ("SELECT id FROM posts WHERE posts MATCH 'rain' ORDER BY rank DESC", SCAN, True),
    ("SELECT id FROM posts WHERE posts MATCH 'rain' ORDER BY rank NULLS LAST", SCAN, True),
    ("SELECT id FROM posts WHERE posts MATCH 'rain' ORDER BY rank, title", SCAN, True),
    ("SELECT id FROM posts WHERE posts MATCH 'rain' ORDER BY rank, id DESC", SCAN, True),
    ("SELECT id FROM posts WHERE posts MATCH 'rain' ORDER BY -rank", SCAN, True),
    ("SELECT id FROM posts WHERE posts MATCH 'rain' ORDER BY bm25(posts, author)", SCAN, True),
    ("SELECT id FROM posts NOT INDEXED WHERE posts MATCH 'rain' ORDER BY rank", "scan posts: all rows", True),
    ("SELECT id FROM posts WHERE posts MATCH 'rain' AND id = 5 ORDER BY rank", "scan posts: only rowid 5", True),
    ("EXPLAIN ANALYZE SELECT id, title FROM posts WHERE posts MATCH 'rain' ORDER BY rank LIMIT 2", BEST + " -- about 2 rows, really 2", False),
]


def rules(folder):
    db = folder / "rules.db"
    programs.create(db)
    programs.run_bqlite(db, POSTS + INDEX + MORE)
    for sql, *lines in lines_of(PRINTS):
        found, wanted = programs.run_bqlite(db, sql + ";"), " | ".join(lines).split("/") if lines[0] else []
        check(found == wanted, "a statement with rank, highlight, or snippet", sql, f"found:  {found}", f"wanted: {wanted}")
    # One session keeps numbers, and must not take those of another table, index, or column.
    out = "\n".join(programs.run_bqlite(db, "".join(f"{sql};SELECT '-----';\n" for sql, *_ in lines_of(PRINTS)))).split("-----")[:-1]
    for (sql, *lines), answer in zip(lines_of(PRINTS), out):
        check("/".join(answer.strip("\n").split("\n")) == " | ".join(lines), "a statement gives something else after others", sql, answer)
    for sql, reason in REFUSES:
        programs.refused(db, sql + ";", reason)
    for sql, line, is_sorted in EXPLAINS:
        text = "\n".join(programs.run_bqlite(db, f"{'' if sql.startswith('EXPLAIN') else 'EXPLAIN '}{sql};"))
        check(line in text and ("the best rows first" in text) == ("best" in line) and ("sort by" in text) == is_sorted, "EXPLAIN shows another plan", sql, f"wanted: {line}", text)
    found = programs.run_bqlite(db, ".headers on\nSELECT RANK, p.rank FROM posts AS p WHERE p MATCH 'near';")
    check(found[0] == "rank|rank", "the name of the result column", found)
    # SET sees the ranks of all rows before the first change, also if the statement changes the words.
    wanted = programs.run_bqlite(db, "SELECT id, title || rank FROM posts WHERE posts MATCH 'rain' ORDER BY id;")
    for way in ("", "NOT INDEXED "):
        found = programs.run_bqlite(db, f"BEGIN; UPDATE posts {way}SET title = title || rank, body = 'rain rain rain' WHERE posts MATCH 'rain' AND title IS NOT NULL; SELECT id, title FROM posts WHERE id IN (1, 2, 7, 9) ORDER BY id; ROLLBACK;")
        check(found == [line for line in wanted if not line.startswith("5|")], "UPDATE with rank", found, wanted)
        found = programs.run_bqlite(db, f"BEGIN; UPDATE posts {way}SET title = title || (SELECT posts.rank), body = 'rain rain rain' WHERE posts MATCH 'rain' AND title IS NOT NULL; SELECT id, title FROM posts WHERE id IN (1, 2, 7, 9) ORDER BY id; ROLLBACK;")
        check(found == [line for line in wanted if not line.startswith("5|")], "UPDATE with rank in a query inside", found, wanted)
    # A query inside runs again for each row, and sees the rows that have changed so far. They still have as many words as before.
    inside = "(SELECT CAST(sum(q.rank) * 1000000000 AS INT) + 0 * posts.id FROM posts AS q {} WHERE q MATCH 'rain')"
    first, second = (programs.run_bqlite(db, f"BEGIN; UPDATE posts SET author = {inside.format(way)}, title = replace(title, 'rain', 'snow'), body = replace(body, 'ain', 'uin'); SELECT id, author FROM posts ORDER BY id; ROLLBACK;") for way in ("", "NOT INDEXED"))
    check(first == second and len({line.split("|")[1] for line in first}) > 4, "a query inside must see the changes", first, second)
    return collections.Counter(rules=len(lines_of(PRINTS)) + len(REFUSES) + len(EXPLAINS) + 4)


def formula(folder):
    """The numbers themselves, from the formula: k1 = 1.2, b = 0.75, and a phrase that half of all rows have counts almost nothing."""
    db = folder / "formula.db"
    programs.create(db)
    #               words in a, b, and how often each has `x`
    rows = {1: (3, 0, 1, 0), 2: (1, 4, 1, 2), 3: (5, 5, 0, 0), 4: (0, 0, 0, 0), 5: (2, 9, 0, 1), 6: (1, 1, 0, 0), 7: (40, 30, 0, 0), 8: (2, 0, 0, 0)}
    text = lambda words, often: " ".join(["x"] * often + ["y"] * (words - often))
    programs.run_bqlite(db, f"CREATE TABLE t(id INTEGER PRIMARY KEY, a, b); CREATE FULLTEXT INDEX s ON t(a, b); INSERT INTO t VALUES {', '.join(f'({id}, {quoted(text(a, i))}, {quoted(text(b, j))})' for id, (a, b, i, j) in rows.items())};")

    def score(often, words, all_words, found):
        idf = math.log((len(rows) - found + 0.5) / (found + 0.5))
        return -(idf if idf > 0 else 1e-6) * often * 2.2 / (often + 1.2 * (0.25 + 0.75 * words / (all_words / len(rows))))

    both, only_b = sum(a + b for a, b, _, _ in rows.values()), sum(b for _, b, _, _ in rows.values())
    cases = {
        "rank, bm25(t, 3), bm25(t, 3, 0.5), bm25(t, 0, 0) FROM t HOW WHERE t MATCH 'x'": lambda a, b, i, j: [score(i * v + j * w, a + b, both, 3) for v, w in ((1, 1), (3, 1), (3, 0.5), (0, 0))] if i + j else None,
        # A column alone has its own length and its own average, so that it needs no index. FTS5 takes those of the whole row.
        "rank FROM t HOW WHERE b MATCH 'x'": lambda a, b, i, j: [score(j, b, only_b, 2)] if j else None,
        "rank FROM t HOW WHERE t MATCH 'b : x'": lambda a, b, i, j: [score(j, a + b, both, 2)] if j else None,
        "rank FROM t HOW WHERE t MATCH 'y'": lambda a, b, i, j: [score(a + b - i - j, a + b, both, 7)] if a + b > i + j else None,
        # The rank of two searches is the sum. A phrase behind NOT is in none of the rows.
        "rank FROM t HOW WHERE t MATCH 'x' AND b MATCH 'x'": lambda a, b, i, j: [score(i + j, a + b, both, 3) + score(j, b, only_b, 2)] if j else None,
        "rank FROM t HOW WHERE t MATCH 'y NOT x'": lambda a, b, i, j: [score(a + b, a + b, both, 7)] if a + b and not i + j else None,
        "rank FROM t HOW WHERE t MATCH 'y OR (x NOT y)'": lambda a, b, i, j: [score(a + b - i - j, a + b, both, 7)] if a + b > i + j else None,
    }
    for sql, value in cases.items():
        wanted = [(id, *found) for id, row in rows.items() if (found := value(*row))]
        for how in ("", "NOT INDEXED"):
            found = [tuple(map(float, line.split("|"))) for line in programs.run_bqlite(db, f"SELECT id, {sql.replace('HOW', how)} ORDER BY id;")]
            check(len(found) == len(wanted) and all(abs(x - y) <= 1e-12 * max(1, abs(y)) for one, other in zip(found, wanted) for x, y in zip(one, other)), "the formula gives another number", sql, how, found, wanted)
    return collections.Counter(rules=len(cases))


def ends(folder):
    """The smallest and the largest rowid, those next to them, and rows with the same rank."""
    db = folder / "ends.db"
    programs.create(db)
    ids = [-(2**63), -(2**63) + 1, -1, 0, 2**63 - 2, 2**63 - 1]
    programs.run_bqlite(db, f"CREATE TABLE posts(id INTEGER PRIMARY KEY, title); {INDEX.replace(', body', '')} INSERT INTO posts VALUES {', '.join(f'({i}, {quoted(text)})' for i, text in zip(ids, ('rain a', 'rain rain', 'x', 'rain a', 'rain rain', 'rain a')))};")
    twice, once = [ids[1], ids[4]], [ids[0], ids[3], ids[5]]
    for how in ("", "NOT INDEXED"):
        for end, wanted in (("", twice + once), (f"AND id > {ids[0]}", twice + once[1:]), (f"AND id < {ids[5]}", twice + once[:2]), (f"AND id BETWEEN {ids[2]} AND {ids[4]}", [ids[4], 0])):
            found = programs.run_bqlite(db, f"SELECT id FROM posts {how} WHERE posts MATCH 'rain' {end} ORDER BY rank;")
            check(found == [str(i) for i in wanted], "the order of the first and the last rowid, and of the same rank", how, end, found)
        found = programs.run_bqlite(db, f"SELECT id, count(*) FROM posts {how} WHERE posts MATCH 'rain' GROUP BY rank ORDER BY rank;")
        check(found == [f"{ids[1]}|2", f"{ids[0]}|3"], "rows with the same words must have the same rank", how, found)
    return collections.Counter(rules=5)


# --- The numbers that a session keeps ---


def kept(folder, seed):
    """One shell stays open, so its numbers can be old. After each change of it, of its other session, of another bqlite, and of sqlite3, the
    index and the table must give the same ranks."""
    rng, db = random.Random(f"kept {seed}"), folder / f"kept-{seed}.db"
    programs.create(db)
    has_log = seed % 3 != 0
    if has_log:
        programs.use_wal(db)
    text = lambda: rng.choice(["NULL", "''", *(quoted(" ".join(rng.choices(["rain", "snow", "sun", "wind", "天气"], k=rng.choice([1, 2, 5, 30])))) for _ in range(6))])
    row = lambda id: f"({id}, {text()}, {text()})"
    programs.run_bqlite(db, f"CREATE TABLE posts(id INTEGER PRIMARY KEY, title, body); {INDEX} INSERT INTO posts VALUES {', '.join(row(i) for i in range(1, 40))};")
    shell, log, seen = programs.bqlite_session(db), [], collections.Counter()

    def say(sql):
        log.append(sql)
        return shell.run(sql).splitlines()

    def look():
        query = quoted(rng.choice(["rain", "snow OR sun", "rai*", "天气", '"rain snow"', "rain NOT snow", "wind"]))
        number = rng.randint(1, 45)
        asks = [f"SELECT id, rank, bm25(posts, 5) FROM posts HOW WHERE posts MATCH {query} ORDER BY rank", f"SELECT id, rank, highlight(title, '[', ']') FROM posts HOW WHERE id = {number} AND posts MATCH {query}"]
        for ask in asks:
            found, wanted = (say(ask.replace("HOW", how) + ";") for how in ("", "NOT INDEXED"))
            check(found == wanted and not any("error" in line for line in found), "the numbers of the session are wrong", f"seed {seed}", *log[-14:], found[:5], wanted[:5])
            seen["rows"] += len(found)

    is_open = False
    change = lambda: rng.choice([f"INSERT OR REPLACE INTO posts VALUES {row(rng.randint(1, 45))}", f"DELETE FROM posts WHERE id = {rng.randint(1, 45)}", f"UPDATE posts SET title = {text()} WHERE id > {rng.randint(1, 45)}", f"UPDATE posts SET id = id + 100 WHERE id = {rng.randint(1, 45)}",
                                 "DELETE FROM posts", "REINDEX s", f"DROP INDEX s; CREATE FULLTEXT INDEX s ON posts({rng.choice(['title, body', 'body, title', 'title'])})", f"INSERT INTO posts(title) VALUES ({text()})"])  # fmt: skip
    look()
    for _ in range(40):
        kind = rng.random()
        if kind < 0.35:
            what, answer = "own change", say(change() + ";")
        elif kind < 0.5:
            what = "COMMIT" if is_open and rng.random() < 0.4 else "ROLLBACK" if is_open else "BEGIN"
            answer, is_open = say(what + ";"), not is_open
        elif kind < 0.65 and is_open:
            # The first two rows are there for a moment.
            what, answer = "a statement that fails", say(f"INSERT INTO posts VALUES {row(200)}, {row(201)}, {row(200)};")
            check(len(answer) == 1 and "UNIQUE" in answer[0], "the statement must fail", answer)
            answer = []
        elif is_open:
            continue
        elif kind < 0.75:
            what, answer = "another session", say(f".session 2\n{change()};\n.session 1")
        elif kind < 0.9:
            what, answer = "another bqlite", programs.run_bqlite(db, change() + ";")
        else:
            # The index is old then, until somebody makes it right.
            what, answer = "sqlite3", programs.sqlite(db, f"INSERT OR REPLACE INTO posts VALUES {row(rng.randint(1, 45))};")
            look()
            log.append("another bqlite: REINDEX")
            programs.run_bqlite(db, "REINDEX s;")
        log.append(f"-- {what}")
        check(not any("error" in line for line in answer), "a change was refused", f"seed {seed}", *log[-5:], answer)
        seen[what] += 1
        look()
    shell.leave()
    return seen


def conflicts(folder):
    """The rank depends on all rows, so a concurrent transaction with it cannot commit after somebody changed one of them. The marks do not."""
    db = folder / "conflicts.db"
    programs.create(db)
    programs.use_wal(db, always=True)
    filler = ", ".join(f"({i}, 'sun {i} {'y ' * 100}', 'x')" for i in range(100, 1000))
    programs.run_bqlite(db, f"CREATE TABLE posts(id INTEGER PRIMARY KEY, title, body); CREATE TABLE other(a); {INDEX} INSERT INTO posts VALUES (1, 'rain', 'a'), (2, 'rain rain', 'b'), {filler};")
    shell, number = programs.bqlite_session(db), 5000
    ways = {"rank": True, "bm25(posts, 2)": True, "highlight(title, '[', ']')": False, "snippet(posts, 0, '[', ']', '', 5)": False, "id": False}
    for value, is_refused in ways.items():
        # The second time, the session knows the numbers from before the transaction.
        for before in ("", f"SELECT {value} FROM posts WHERE posts MATCH 'rain';"):
            for end in ("", " ORDER BY 1"):
                number += 1
                shell.run(f"{before} BEGIN CONCURRENT; SELECT {value} FROM posts WHERE posts MATCH 'rain'{end}; INSERT INTO other VALUES (1);")
                answer = shell.run(f".session 2\nINSERT INTO posts VALUES ({number}, 'sun', '');\n.session 1")
                check("error" not in answer, "the other session must succeed", answer)
                answer = shell.run("COMMIT;")
                check(("Please try again" in answer) == is_refused, "a commit is refused without need, or not refused", value, before, end, answer)
                if "error" in answer:
                    shell.run("ROLLBACK;")
    # The other row gets another word and has as many as before. So only the list of a word changes, and the rank needs the length of the list.
    shell.run("INSERT INTO posts VALUES (3, 'rain sun', 'c'); BEGIN CONCURRENT; SELECT rank FROM posts WHERE posts MATCH 'rain sun'; INSERT INTO other VALUES (1);")
    shell.run(".session 2\nUPDATE posts SET title = replace(title, 'sun', 'x') WHERE id = 500;\n.session 1")
    answer = shell.run("COMMIT;")
    check("Please try again" in answer, "the rank depends on how many rows have a word", answer)
    # Here a row gets the word, and the rank is the only one that reads the list of the word.
    shell.run("BEGIN CONCURRENT; SELECT id FROM posts WHERE posts MATCH 'rain' ORDER BY rank; INSERT INTO other VALUES (1);")
    shell.run(".session 2\nUPDATE posts SET title = replace(title, 'sun', 'rain') WHERE id = 501;\n.session 1")
    answer = shell.run("COMMIT;")
    check("Please try again" in answer, "the best rows depend on which rows have a word", answer)
    shell.leave()
    return collections.Counter(rules=len(ways) + 2)


def unused(folder):
    """The numbers of an index with words of another version are not those of the texts."""
    db = folder / "unused.db"
    programs.create(db)
    programs.run_bqlite(db, POSTS + INDEX)
    ask = "SELECT id, rank FROM posts WHERE posts MATCH 'rain' ORDER BY rank;"
    wanted = programs.run_bqlite(db, ask)
    with sqlite3.connect(db) as file:
        file.execute("UPDATE s_docs SET sizes = x'0909'")
    check(programs.run_bqlite(db, ask) != wanted, "the index must be used")
    check(programs.run_bqlite(db, ask.replace("WHERE", "NOT INDEXED WHERE")) == wanted, "NOT INDEXED must not read the index")
    with sqlite3.connect(db) as file:
        file.execute("UPDATE s_state SET cut = 'other'")
    check(programs.run_bqlite(db, ask) == wanted, "an index with other rules gives the numbers")
    return collections.Counter(rules=2)


# --- Damage ---

# What somebody could write into the table with the number of words, and a query that must notice it.
WRONG = {
    "a missing row": "DELETE FROM s_docs WHERE doc = 5",
    "one column": "UPDATE s_docs SET sizes = x'05' WHERE doc = 5",
    "three columns": "UPDATE s_docs SET sizes = x'050101' WHERE doc = 5",
    "no columns": "UPDATE s_docs SET sizes = x'' WHERE doc = 5",
    "NULL": "UPDATE s_docs SET sizes = NULL WHERE doc = 5",
    "a text": "UPDATE s_docs SET sizes = 'ab' WHERE doc = 5",
    "a number": "UPDATE s_docs SET sizes = 5 WHERE doc = 5",
    "a number that ends too early": "UPDATE s_docs SET sizes = x'0581' WHERE doc = 5",
    "fewer words than places": "UPDATE s_docs SET sizes = x'0101' WHERE doc = 5",
    "no words": "UPDATE s_docs SET sizes = x'0000' WHERE doc = 5",
    "more words than a text can have": "UPDATE s_docs SET sizes = x'9080808000' || x'01' WHERE doc = 5",
    "the largest number": "UPDATE s_docs SET sizes = x'ffffffffffffffffff01' WHERE doc = 5",
    "a wrong rowid": "UPDATE s_docs SET doc = 7777 WHERE doc = 5",
}


def damage(folder):
    """Damage gives an error, and never a crash or an endless loop. The marks need no numbers, so they still work."""
    good = folder / "good.db"
    programs.create(good)
    rng = random.Random("damaged numbers")
    rows = ", ".join(f"({i}, {quoted('rain ' * (3 if i == 5 else rng.randint(1, 3)) + 'x')}, 'heavy rain')" for i in range(1, 1500))
    programs.run_bqlite(good, f"CREATE TABLE posts(id INTEGER PRIMARY KEY, title, body); {INDEX} INSERT INTO posts VALUES {rows};")
    ask = lambda query, end: f"SELECT id, rank FROM posts WHERE posts MATCH {quoted(query)}{end};\n"
    ends = ("", " ORDER BY rank", " ORDER BY rank LIMIT 1", " AND id = 5")
    for what, sql in WRONG.items():
        db = folder / f"{what}.db"
        shutil.copy(good, db)
        with sqlite3.connect(db) as file:
            check(file.execute(sql).rowcount > 0, "the damage changed nothing", sql)
        # The phrase stands there once, and one word is enough for that.
        for query in ("rain", "title : rai*", *(['"rain x"'] if what != "fewer words than places" else [])):
            for end in ends:
                out, errors = programs.shell(db, ask(query, end))
                check(COUNTS in errors or "a number is cut short" in errors and "ends too early" in what, f"a wrong s_docs must give an error: {what}", query + end, errors or out[-200:])
        out, errors = programs.shell(db, "SELECT highlight(title, '[', ']') FROM posts WHERE posts MATCH 'rain' AND id = 5;")
        check(out.startswith(b"[rain] [rain] [rain]") and not errors, "the marks must not need the numbers", what, out, errors)
    # Now the bytes of the pages.
    data = good.read_bytes()
    with sqlite3.connect(good) as file:
        size, = next(file.execute("PRAGMA page_size"))
        root, = next(file.execute("SELECT rootpage FROM sqlite_master WHERE name = 's_docs'"))
    page = lambda number: data[(number - 1) * size : number * size]
    check(page(root)[0] == 5, "s_docs must have an interior page", page(root)[0])
    children = [int.from_bytes(page(root)[at : at + 4], "big") for at in (int.from_bytes(page(root)[12 + 2 * i : 14 + 2 * i], "big") for i in range(int.from_bytes(page(root)[3:5], "big")))]
    asks = "".join(ask(query, end) for query in ("rain", "rai* NOT nobody", '"heavy rain"') for end in ends)
    healthy, _ = programs.shell(good, asks)
    changes = []
    for _ in range(300):
        start = (rng.choice([root, *children]) - 1) * size
        changes.append({start + (rng.randrange(60) if rng.random() < 0.5 else rng.randrange(size)): rng.choice([0, 1, 2, 4, 5, 10, 127, 128, 255, rng.randrange(256)]) for _ in range(rng.choice([1, 1, 2]))})
    return with_damage(folder, data, changes, asks, healthy)


def main():
    with tempfile.TemporaryDirectory() as folder:
        folder = pathlib.Path(folder)
        programs.build(folder, syncs=False)
        jobs = [(job, folder) for job in (rules, formula, ends, conflicts, unused, damage)] + [(kept, folder, seed) for seed in range(24)]
        counts = sum(programs.run_together(jobs), collections.Counter())
    for what in ("own change", "ROLLBACK", "a statement that fails", "COMMIT", "another session", "another bqlite", "sqlite3"):
        check(counts[what] > 10, "the sessions do too little", what, counts)
    print(f"rank cases: {programs.checks} checks passed: {counts['rules']} fixed cases, 24 sessions that keep their numbers, and {counts['damaged']} damaged indexes, {counts['refused']} of them refused")


if __name__ == "__main__":
    main()
