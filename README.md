# bqlite

bqlite is a small SQL database that keeps everything in one file, which the real `sqlite3` can read and write too. It has a shell to type SQL, needs no server, and is written in [Blood](https://blood-lang.org/).

**It was made to learn how a database works. Do not keep data in it that you need.** It runs on macOS on Apple silicon, and was tested nowhere else.

## Build it

```sh
tools/fetch-blood              # once: download the pinned Blood release into .toolchain/
tools/blood build -o bqlite    # make the program ./bqlite
```

## The first five minutes

```text
$ echo "2,Bob" > new.csv
$ ./bqlite school.db
bqlite 0.1.0. school.db does not exist yet. The first statement that writes makes it.
For help, type .help
bqlite> CREATE TABLE people(id INTEGER PRIMARY KEY, name TEXT);
bqlite> INSERT INTO people VALUES (1, 'Ann');
bqlite> .mode box
bqlite> SELECT * FROM people;
╭────┬──────╮
│ id │ name │
╞════╪══════╡
│  1 │ Ann  │
╰────┴──────╯
bqlite> .import new.csv people
bqlite> .dump
PRAGMA foreign_keys=OFF;
BEGIN TRANSACTION;
CREATE TABLE people(id INTEGER PRIMARY KEY, name TEXT);
INSERT INTO people VALUES(1,'Ann');
INSERT INTO people VALUES(2,'Bob');
COMMIT;
bqlite> .exit
$ ./bqlite school.db "SELECT count(*) FROM people"
2
```

A line that starts with a dot is a command of the shell. `.help` lists them all, and `.help .mode` explains one. A person gets a table with names, as above, so `.mode box` only says it again. If a statement is wrong, a mark shows the place:

```text
$ ./bqlite school.db
bqlite 0.1.0. The file is school.db.
For help, type .help
bqlite> SELECT name FORM people;
error: line 1, column 18: expected the end of the statement, but found people
  SELECT name FORM people;
                   ^--- error here
bqlite> .tables
people
bqlite> .exit
```

The arrow keys and a history come with `rlwrap ./bqlite school.db`, if you have [rlwrap](https://github.com/hanslub42/rlwrap).

### In scripts

With SQL or dot commands behind the name of the file, or with a file as its input, bqlite prints plain lines, no greeting, and no names of columns. These are the lines of `sqlite3`. An error gives the exit status 1.

```text
$ ./bqlite school.db .dump > school.sql
$ ./bqlite copy.db < school.sql
$ ./bqlite copy.db ".headers on" ".mode csv" ".once people.csv" "SELECT * FROM people"
$ cat people.csv
id,name
1,Ann
2,Bob
$ ./bqlite copy.db ".import --csv people.csv again" ".mode json" "SELECT * FROM again"
[{"id":1,"name":"Ann"},
{"id":2,"name":"Bob"}]
```

- **`.mode`** prints rows as `box`, `table`, `column`, `markdown`, `list`, `csv`, `tabs`, `line`, `json`, `quote`, or `insert TABLE`. The first four keep all rows in memory to find the widths.
- **`.backup FILE`** copies the database into a new file and checks it. See [below](#backups).
- **`.dump`** writes SQL that makes the same database again, in `sqlite3` too. With an enum or a domain, only bqlite can run it. bqlite has no triggers and no `AUTOINCREMENT`, so only `sqlite3` can run a dump with one of them.
- **`.import FILE TABLE`** adds the lines of a CSV file. If there is no such table, the first line has the names of the columns. A line that breaks a rule of the table is reported and left out.
- **`.read FILE`** runs a file, and says in which line an error is.

### Backups

```text
$ ./bqlite school.db ".backup monday.db"
monday.db is a backup of school.db with 2 pages, 8192 bytes. The check found no problem.
$ ./bqlite school.db ".backup monday.db"
error: monday.db exists already, and it was not changed. Choose another name for the backup, or move that file away first.
```

`cp` can copy one half of a file before a commit and the other half after it, and it misses what is only in the log. `.backup` copies the last commit, while other sessions and programs go on writing. With a [write-ahead log](#what-it-can-do), nobody waits, but the log grows until all pages are copied. With a journal, commits wait for that.

The copy is one file. It gets its name only after a sync and a [check](#checking-a-file), so there is a complete `monday.db` or none, also if the power fails. If the database is damaged, there is no backup, and the error says what is wrong. If a table has something that bqlite cannot check, the backup is made and the answer says so. A backup that is killed can leave a file such as `monday.db-unfinished-1`, which you can delete.

To use a backup, open it, or copy it to a new name with `cp`. There is no `.restore`, because bqlite never writes over a database. This line for `crontab -e` makes one each night at 3:00, with the date in its name. It waits up to a minute for others, and the exit status is 1 if there is no backup.

```sh
0 3 * * * cd "$HOME/school" && ./bqlite school.db "PRAGMA busy_timeout = 60000" ".backup school-$(date +\%F).db"
```

### Every commit in a folder

A backup from the night does not help against a wrong `DELETE` at 15:00. `bqlite archive` follows a database and keeps each commit in a folder, and `bqlite restore` makes a new database from any of them:

```sh
./bqlite shop.db "PRAGMA journal_mode = WAL" "CREATE TABLE orders(id INTEGER PRIMARY KEY, item)"
./bqlite archive shop.db archive --keep 7d > archiver.txt &
sleep 1
./bqlite shop.db "INSERT INTO orders(item) VALUES ('tea'), ('cake')"
./bqlite shop.db "DELETE FROM orders"      # the mistake: there is no WHERE
sleep 1
./bqlite history archive --from 2000-01-01
./bqlite restore archive saved.db --commit 2
./bqlite saved.db "SELECT * FROM orders"
kill %1
```

As a script, this prints:

```text
wal
1  2026-12-30 05:59:01.029Z  2 pages, a complete copy
2  2026-12-30 05:59:02.133Z  1 page
3  2026-12-30 05:59:02.133Z  1 page
saved.db is the database after commit 2, from 2026-12-30 05:59:02.133Z
the next commit in the archive is 3, from 2026-12-30 05:59:02.133Z
The times are UTC, and Z says so. The clock of this computer shows UTC+09:00.
1|tea
2|cake
```

- **`archive FILE FOLDER`** runs until Ctrl-C. The database needs a [write-ahead log](#what-it-can-do), and any program can write to it. If the archiver is killed, start it again. It goes on if it is certain that no commit is missing. If not, it makes a new complete copy and says why. For example, the log is deleted when the last program closes the database, and then nobody can tell. So let the archiver run all the time. With `--once`, it only adds what is there now.
- **`--keep 7d`** keeps every state of the last 7 days, and `--keep 36h` those of the last 36 hours. Older files go. When the new commits take more room than the database, and at least 16 MB, the archiver makes another complete copy. No commit is missing there, and a restore can start from it. At its start and after each such copy, it removes what is in front of the last copy that the 7 days need. The newest two copies and all commits after them always stay. Without `--keep`, nothing is ever removed. Do not remove old files by hand: then `history` calls the archive damaged.
- **`history FOLDER`** shows from when to when the archive has every commit, and where some can be missing. It reads every byte of all files, and the exit status is 1 if one is wrong. Each complete copy also passed `PRAGMA integrity_check` before it got its name. So there is no other command to verify an archive. With `--from TIME` or `--to TIME`, it shows each commit.
- **`restore FOLDER NEW_FILE`** takes the newest commit, the one of `--commit NUMBER`, or the last one up to `--time TIME`. Like `.backup`, it never writes over a file, and checks the new one. If a file of the archive is damaged, the error names it and says which commits can still be restored.

A time is when the archiver saw the commit, about 0.1 seconds late. Without an offset, `--time` means UTC, as in the date functions. For a clock that is 9 hours ahead, write `--time '2026-12-30 14:59:02+09:00'`.

This does not protect from everything:

- A folder on the same disk is lost with the disk. Put it on another one, or copy it there. The files never change, only the newest one grows. With `--keep`, remove files there too, or that folder keeps all of them.
- A commit from the last 0.1 seconds can be missing, if the disk with the database breaks.
- If somebody removes the newest `.log`, or cuts off its end, nobody can tell that commits were there. Damage in any other place is found.
- `--keep` believes the clock. If it jumps ahead by a year, everything before the newest two complete copies goes, also if it is only an hour old.
- While the archiver makes a complete copy, it archives nothing, and the log of the database grows. Writers go on. If there can be no copy, for example because the database is damaged, the archiver says so and goes on without it. Then older files stay longer.
- While the archiver starts the log again, writers wait for a few syncs. A program that does not wait for locks can get `database is locked` then.

### See each change

`bqlite watch` shows which rows each commit changed, at once, and whoever made the commit. It needs no trigger, and writers do nothing extra.

```sh
./bqlite shop.db "PRAGMA journal_mode = WAL" "CREATE TABLE orders(id INTEGER PRIMARY KEY, item, n)"
./bqlite watch shop.db orders &
sleep 1
./bqlite shop.db "INSERT INTO orders(item, n) VALUES ('tea', 2), ('cake', 1)"
sqlite3 shop.db "BEGIN; UPDATE orders SET n = 5 WHERE id = 1; DELETE FROM orders WHERE id = 2; COMMIT"
sleep 1
kill %1
```

As a script, with an empty folder, this prints:

```text
wal
watching orders in shop.db. Ctrl-C ends this
01:20:34.839Z  #1   orders  insert 1  item='tea', n=2
01:20:34.839Z  #1   orders  insert 2  item='cake', n=1
01:20:34.839Z  #2   orders  update 1  n=2 -> 5
01:20:34.839Z  #2   orders  delete 2  item='cake', n=1
```

The number behind `#` counts the commits since the start, and the one behind `insert` is the rowid. Without names, it watches every table, also new ones. `CREATE TABLE`, `ALTER TABLE`, and `DROP TABLE` have a line too. The database needs a [write-ahead log](#what-it-can-do).

- **`--json`** prints one JSON object for each change, with all columns before and after it. The line `watching ...` goes to the standard error, so a program that reads the output sees only changes. A BLOB looks as in `.mode json`.
- **`--once`** ends with status 0 after the first commit that changed one of the tables. So a script can wait: `./bqlite watch shop.db orders --once && ./send-mail`.

What it does not do:

- It does not report what happened before it started, or while it did not run. So first start it, wait for the line `watching ...`, and then read the table.
- It reports what a commit changed in the end, not each step. A row that comes and goes in one transaction has no line, and `REPLACE` is an update of the row with that rowid. If `ALTER TABLE` writes all rows again, its line says so, and they have no lines.
- A line comes about 0.1 seconds after the commit, and its time (UTC) is when the watcher saw the commit.
- Views, virtual tables, and tables `WITHOUT ROWID` cannot be watched.
- The log of the database cannot start again while the watcher still needs it. Next to busy sessions of bqlite, it can grow by the commits of a few seconds. Next to a `sqlite3` that writes without any pause, it grows until the next pause. If nobody reads the output, as in `| less`, it grows until somebody does.
- `sqlite3` can change the end of a long value without writing its row. When that happens for the first time in a table, the watcher reads all rows of this table once.

### Work for later

`bqlite jobs` keeps work that must happen later, such as sending a mail, in a table next to its data. A job is saved together with the order that it belongs to, or not at all. It needs no server, only a program of yours.

```sh
./bqlite shop.db "PRAGMA journal_mode = WAL" "CREATE TABLE sales(item, n)" "CREATE TABLE totals(item PRIMARY KEY, n)"
./bqlite jobs add shop.db mail ann@example.com
sqlite3 shop.db "BEGIN; INSERT INTO sales VALUES ('tea', 2); INSERT INTO jobs(queue, body) VALUES ('mail', 'bob@example.com'), ('totals', 'tea'); COMMIT"
./bqlite jobs list shop.db

cat > send-mail <<'END'
#!/bin/sh
read address
echo "to $address: thank you"
END
cat > new-totals <<'END'
#!/bin/sh
item=$(sed "s/'/''/g")    # in SQL, a quote inside a text is written twice
echo "INSERT OR REPLACE INTO totals SELECT item, sum(n) FROM sales WHERE item = '$item';"
END
chmod +x send-mail new-totals
./bqlite jobs work shop.db mail --once ./send-mail
./bqlite jobs work shop.db totals --once --sql ./new-totals
./bqlite shop.db "SELECT * FROM totals"
```

As a script, with an empty folder, this prints:

```text
wal
job 1 waits in mail
queue   waiting  running  dead
------  -------  -------  ----
mail          2        0     0
totals        1        0     0
working on mail in shop.db. This ends when no job is due
to ann@example.com: thank you
to bob@example.com: thank you
2 jobs done, 0 failed tries
working on totals in shop.db. This ends when no job is due
1 job done, 0 failed tries
tea|2
```

The worker starts the program for each job, without a shell. The program reads the body of the job from its input, and finds the queue, the number of the job, and the number of the try in `BQLITE_QUEUE`, `BQLITE_JOB`, and `BQLITE_TRY`. Status 0 means that the job is done, and then its row is deleted. Without `--once`, the worker goes on until Ctrl-C, and starts a new job about 0.1 seconds after its commit. `--jobs 4` runs four programs at the same time, and you can start more workers whenever you want.

- **How often a job runs:** at least once. If the worker is killed or the power fails, nobody knows whether the mail was sent, so after 30 seconds another worker runs the job again. The same happens if a worker stands still for so long, for example because the computer sleeps. So the program must be able to do the same job twice.
- **`--sql`** is for work inside the database, and this counts exactly once. The output of the program is SQL, and it commits together with the end of the job. The program itself can still run twice, but the SQL of only one run counts. The SQL cannot have `BEGIN`, `COMMIT`, or `ROLLBACK`.
- **If the program fails,** the job waits for 1 second, then for 16, 81, 256, and so on, up to a day. After 20 tries, in about a week, it is dead: it stays in the table with the last error, until `./bqlite jobs retry shop.db mail ID` gives it new tries. This shows them all: `SELECT * FROM jobs WHERE state = 'dead'`.
- **`add --delay 10m`** waits before the first try. In SQL, set `due` to a time in seconds, such as `unixepoch() + 600`.
- **`add --key ann`** adds nothing if this queue has a job with this key that is not done and not dead. In SQL, use `INSERT OR IGNORE`.
- **Ctrl-C** lets the running programs finish for up to 8 seconds. Then it ends them, and their jobs wait for the next worker. A second Ctrl-C does that at once.

What it does not do:

- It does not end a program that hangs. The worker holds its job for as long as the program runs. If you need a limit, build it into the program.
- If only the worker is killed, its program goes on, also while another worker runs the job again.
- The oldest job starts first, but with several workers, or after a failed try, a later one can be done before it.
- The number of a job can be used again after the job is done. If you need a name that stays, put it into the body.

## More SQL

Each example from here on starts with an empty file, as in `./bqlite more.db`.

```sql
CREATE TABLE people(id INTEGER PRIMARY KEY, name TEXT, age INTEGER);
INSERT INTO people(name, age) VALUES ('Ann', 30), ('Bob', 25);
SELECT name FROM people WHERE age > 26 ORDER BY name;
CREATE INDEX by_age ON people(age);
EXPLAIN SELECT name FROM people WHERE age = 30;  -- the steps of the query, with the index
ANALYZE;                                          -- count the rows and values
EXPLAIN ANALYZE SELECT name FROM people WHERE age = 30;  -- run it, and compare the estimate with the real rows
```

## What it can do

- **File format:** SQLite's. The real `sqlite3` reads bqlite's files, and the tests use it as the judge.
- **Power loss:** a change is done completely or not at all, and a finished change survives. Tests cut the power on a simulated disk to check this.
- **Write-ahead log:** after `PRAGMA journal_mode = WAL`, a commit adds the new pages to a second file, `school.db-wal`, with one sync instead of five. `PRAGMA wal_checkpoint` copies them into the database. bqlite also does that when the log is long, and when it closes the file. Then the log starts again from its beginning, so it stays below about 10 MB, also when many sessions write without a pause. Only a long read or a very large transaction can make it longer, until it is over. Several programs, `sqlite3` too, can read such a file while one of them writes. Each transaction sees one state of the data until it ends.
- **Concurrent transactions:** with such a log, `BEGIN CONCURRENT` starts a transaction that waits for nobody and that nobody waits for. At `COMMIT`, bqlite checks whether another commit changed something that the transaction read. If not, both count, even if they changed the same page. If so, the transaction fails, and the message says what happened. Then run it again. The result is always as if the transactions ran one after another.
- **Threads:** each session can run in its own thread. With a write-ahead log, one sync saves the commits of all sessions that write at the same time, with `BEGIN CONCURRENT` or with a single `INSERT`, `UPDATE`, or `DELETE`. So 8 writers make about 4 times as many commits per second as one. No session gets an answer before its commit is saved, and before everything that it saw is saved.
- **Waiting:** only one transaction can write at a time. While the disk saves a single statement, the next one can already run. If the disk then cannot save the first one, both are taken back, and both sessions get an error. With `PRAGMA busy_timeout = 5000`, a statement that needs the lock of another session or program waits for up to 5 seconds, and then gives the usual error. The sessions of one process stand in line, and the next one is woken at once. For other programs, bqlite asks again and again, as `sqlite3` does. A statement that waited sees the newest rows. In the shell the time is 0, as in `sqlite3`, and in `parallel` it is 5,000 ms. As in `sqlite3`, a transaction that already read something and then wants to write is refused at once if somebody else writes. `BEGIN IMMEDIATE` avoids that.
- **Indexes:** `CREATE INDEX`, `UNIQUE`, and `PRIMARY KEY` on any columns, with `DESC`, `COLLATE`, and `WHERE`. Each change keeps them right. Queries use them to find rows, to skip a sort, and for `min` and `max`. `NOT INDEXED` after a table forbids them, and `INDEXED BY name` forces one.
- **Full-text indexes:** `CREATE FULLTEXT INDEX s ON posts(title, body)` stores every word of these columns, also of Chinese and Japanese texts, and each change of a row changes its words in the same transaction. `WHERE posts MATCH 'rain'` then finds the rows without reading the others. The table needs an `INTEGER PRIMARY KEY`. See [below](#searching-texts).
- **Plans by cost:** for each table, bqlite estimates how many pages and rows the scan and each index would read, and takes the cheapest way. `ANALYZE` counts the rows and values, into the same table `sqlite_stat1` as `sqlite3`. `EXPLAIN` shows the steps with the estimated rows. `EXPLAIN ANALYZE` also runs the query, and shows the real rows next to them. Wrong or old numbers make a query slower, but never wrong.
- **Joins:** bqlite chooses the order of the tables, up to 64 of them, and how to join each one: it searches an index for each row, or it reads both inputs once and keeps the smaller one in memory as a hash table. This table must fit in memory. A million rows with two values take about 390 MB. Nothing moves over an outer join, and `CROSS JOIN` keeps the order that you wrote, as in `sqlite3`.
- **Your own types:** `CREATE TYPE ... AS ENUM` makes a type from a list of labels, and `CREATE DOMAIN` one from a base type and rules. See [below](#your-own-types).
- **Changes that answer:** `RETURNING` after an `INSERT`, `UPDATE`, or `DELETE` shows the changed rows, for example the new `id`. Without `BEGIN`, nobody sees them before the commit is saved. With `ON CONFLICT (word) DO UPDATE SET n = n + excluded.n`, an `INSERT` changes the row that has this key already, and with `DO NOTHING` it leaves it alone.
- **Names for queries:** `WITH young AS (SELECT ...)` gives a query a name for one statement, and `CREATE VIEW` for as long as you want. The file stores a view as `sqlite3` does, so both programs can use it. A view or a name that only picks rows and columns costs nothing: a condition outside of it uses the indexes of the tables inside. If a statement reads a name of `WITH` more than once, the query runs once and its rows stay in memory. See [below](#queries-with-a-name).
- **Tables that change:** `ALTER TABLE` gives a table or a column another name, adds and drops columns, and adds and drops `NOT NULL` and `CHECK` rules. See [below](#changing-a-table).
- **Functions:** dates (`date`, `strftime`, `julianday`, `timediff`, ...), `printf`, mathematics, `iif`, `random`, `changes()`, and the functions for texts, with the answers of SQLite 3.55. The time stands still during a statement. See [below](#functions).
- **Checking a file:** `PRAGMA integrity_check` says whether a file is as it should be, and if not, where. See [below](#checking-a-file).
- **Foreign keys:** checked, until `PRAGMA foreign_keys = OFF`. `sqlite3` checks them only after `PRAGMA foreign_keys = ON`.

[docs/design.md](docs/design.md) lists the blocks in which this project is built, and their limits.

### Several sessions

Two transactions at the same time need two sessions, and `.session 2` goes on as another one. `.sessions` shows them all. This uses the table from [More SQL](#more-sql).

```sql
PRAGMA journal_mode = WAL;
BEGIN CONCURRENT;
UPDATE people SET age = 31 WHERE name = 'Ann';
.session 2
BEGIN CONCURRENT;
INSERT INTO people(name, age) VALUES ('Cid', 40);
COMMIT;
.session 1
COMMIT;  -- fails: to find Ann, this transaction read all rows, and session 2 inserted one
```

`parallel school.db a.sql b.sql` runs several files at the same time, each one in its own session and thread. When all are done, it prints a line `--- a.sql` and what this file printed, then the same for the next file. Errors are between the rows, where they happened. The sessions wait for each other, so statements that need no `BEGIN` all succeed. bqlite does not run a failed transaction again. To see answers at once, let a file write them into another one with `.output FILE`. In a session without a transaction, `.sessions` says which commit the last transaction saw, which one it made, and how many commits its sync saved.

### Your own types

```sql
CREATE TYPE size AS ENUM ('small', 'medium', 'large');
CREATE DOMAIN email AS TEXT CHECK (VALUE LIKE '%_@_%');
CREATE TABLE shirts (id INTEGER PRIMARY KEY, s size, contact email);
INSERT INTO shirts(s, contact) VALUES ('large', 'ann@home'), ('medium', 'bob@home'), ('small', NULL);
SELECT * FROM shirts WHERE s > 'small' ORDER BY s;      -- 2|medium|bob@home, 1|large|ann@home: medium comes before large
INSERT INTO shirts(s) VALUES ('big');                   -- error: this is not a label of size
INSERT INTO shirts(contact) VALUES ('nobody');          -- error: this breaks the rule of email
ALTER TYPE size ADD VALUE 'huge';                       -- always the last label
```

The file has the number of the label, so an index on `s` has the order of the labels. `sqlite3` opens the file and shows these numbers, and the table `bqlite_types` says what they mean. It does not check the rules of a domain, and it can write a number without a label. Then bqlite says which row is wrong, and how to repair it. A value of an enum goes only with the same enum or a label in quotes. `CAST(s AS TEXT)` gives the label as a text.

### Queries with a name

```sql
CREATE TABLE staff(id INTEGER PRIMARY KEY, name TEXT, boss INTEGER);
INSERT INTO staff VALUES (1, 'Ann', NULL), (2, 'Bob', 1), (3, 'Cid', 1), (4, 'Dora', 2);
CREATE VIEW pairs AS SELECT a.id, a.name, b.name AS boss FROM staff a LEFT JOIN staff b ON a.boss = b.id;
SELECT * FROM pairs WHERE id = 4;                       -- 4|Dora|Bob
EXPLAIN SELECT * FROM pairs WHERE id = 4;               -- it searches for row 4 and does not read all rows

WITH RECURSIVE below(id, name, depth) AS (
  SELECT id, name, 0 FROM staff WHERE name = 'Ann'      -- the first row
  UNION ALL
  SELECT staff.id, staff.name, depth + 1 FROM staff JOIN below ON staff.boss = below.id  -- more rows from each row
) SELECT depth, name FROM below;                        -- 0|Ann, 1|Bob, 1|Cid, 2|Dora
```

A query that reads its own name works through a queue of rows. `UNION ALL` needs memory only for the rows that wait. `UNION` remembers all rows, so it also ends if the rows lead back to each other in a circle. With `ORDER BY depth DESC` before the last parenthesis, it goes down each branch first.

A view cannot change, so `INSERT`, `UPDATE`, and `DELETE` refuse it. A condition does not go into a query with `DISTINCT`, `GROUP BY`, an aggregate function, `LIMIT`, or `UNION`. Such a query finds all its rows first. `sqlite3` moves some conditions into these too. bqlite takes at most 64 queries and views inside each other, and it does not support `CREATE TEMP VIEW`.

### Searching texts

```sql
CREATE TABLE posts(id INTEGER PRIMARY KEY, title TEXT, body TEXT);
INSERT INTO posts VALUES (1, 'Weather', 'Heavy rain, then snow'), (2, '北京天气', '明天下雨'), (3, 'My iPhone手机壳', 'rainy days');
CREATE FULLTEXT INDEX posts_text ON posts(title, body);
SELECT id FROM posts WHERE posts MATCH 'rain snow';            -- 1: both words, anywhere in the row
SELECT id FROM posts WHERE posts MATCH '"heavy rain" OR days'; -- 1, 3: words side by side, or another word
SELECT id FROM posts WHERE posts MATCH 'rain* NOT snow';       -- 3: words that start with rain
SELECT id FROM posts WHERE posts MATCH 'title : weather';      -- 1: only in this column. The same as title MATCH 'weather'
SELECT id FROM posts WHERE posts MATCH '天气';                 -- 2
SELECT id FROM posts WHERE posts MATCH 'iphone 手机';          -- 3
SELECT id FROM posts WHERE posts MATCH search_words('"rain, snow'); -- 1: no text that a person types can be a mistake
EXPLAIN SELECT id FROM posts WHERE posts MATCH 'rain' ORDER BY id DESC LIMIT 10;

-- A search page: the ten best rows, with the found words marked, and a short piece of the body.
SELECT id, highlight(title, '<b>', '</b>'), snippet(body, '<b>', '</b>', '...', 3)
  FROM posts WHERE posts MATCH 'weather OR rain OR 天气' ORDER BY rank LIMIT 10;
SELECT id FROM posts WHERE posts MATCH 'rai* OR 天气' ORDER BY bm25(posts, 10.0, 1.0); -- 2, 1, 3: a word in the title counts ten times
```

The language after `MATCH` is that of FTS5 in SQLite, without `NEAR` and `^`. Large and small letters and accents make no difference. In Chinese, Japanese, and other scripts without spaces, a search finds the characters wherever they stand together. A column can be searched without an index too, but then each row is read. `sqlite3` can change the table, and that makes the index old. Then queries read the table until `REINDEX posts_text`, and `EXPLAIN` says so. `sqlite3` cannot run `MATCH` itself, so `CHECK`, `DEFAULT`, and the condition of an index refuse it. They refuse `rank`, `bm25`, `highlight`, and `snippet` too.

`rank` says how well a row fits all searches of its table in `WHERE`: the smallest number is the best. It is the BM25 of FTS5, so a row counts more if it has the words more often, if few rows have them, and if it is short. After a search in one column, such as `title MATCH 'rain'`, only the length of this column counts, and not that of the whole row as in FTS5. `highlight` and `snippet` take a column, or the table and the number of a column in the index, as in FTS5: `highlight(posts, 0, '<b>', '</b>')`. They do not change the text between the marks, so a page must still escape it. The first `rank` of a session reads the length of every row in the index, and later ones do that again only after a change of the table, or of the file by somebody else.

### Changing a table

```sql
CREATE TABLE people(id INTEGER PRIMARY KEY, name TEXT);
INSERT INTO people(name) VALUES ('Ann'), ('Bob');
ALTER TABLE people RENAME TO persons;
ALTER TABLE persons RENAME COLUMN name TO full_name;      -- also in indexes, views, triggers, CHECK, and foreign keys
ALTER TABLE persons ADD COLUMN age INT DEFAULT 18 CHECK (age > 0);
ALTER TABLE persons ALTER COLUMN full_name SET NOT NULL;  -- or DROP NOT NULL
ALTER TABLE persons ADD CONSTRAINT adult CHECK (age > 17);
ALTER TABLE persons DROP CONSTRAINT adult;
ALTER TABLE persons DROP COLUMN age;
SELECT sql FROM sqlite_master WHERE name = 'persons';     -- CREATE TABLE "persons"(id INTEGER PRIMARY KEY, full_name TEXT NOT NULL)
```

Only `DROP COLUMN` writes the rows again. The other forms change the texts in the list of tables, and a new rule reads the rows once. The texts are those of `sqlite3`, with every space and comment. A change that would break something is refused, such as dropping a column that an index or a view uses. If a view or a trigger of `sqlite3` has something that bqlite cannot read, such as a window function, and also the name that would change, bqlite refuses too and says so. Then use `sqlite3`.

### Checking a file

```sql
CREATE TABLE people(id INTEGER PRIMARY KEY, name TEXT, age INTEGER);
CREATE INDEX by_age ON people(age);
PRAGMA integrity_check;          -- ok, or up to 100 rows with one problem each
PRAGMA integrity_check(5);       -- at most 5 problems
PRAGMA integrity_check(people);  -- only this table and its indexes
PRAGMA quick_check;              -- faster, because it does not compare the indexes with their tables
```

If a disk or another program damaged the file, each row names the page, the table, the row, or the index, such as `index by_age: an entry for row 5 of table people is missing`. The check finds:

- pages that two things use or that nobody uses, and a wrong list of free pages
- pages whose parts overlap or lie outside, and trees that are not in order
- rows that cannot be read, or whose overflow pages are too few or too many
- index entries without a row, rows without an entry, and equal values in a `UNIQUE` index
- values that break `NOT NULL`, `CHECK`, or the type of their column
- full-text indexes that do not have exactly the words of their rows. `sqlite3` cannot check this

It reads the file as it is at one moment, with the changes of its own transaction, and nobody waits for it. Some things are no problem, as in `sqlite3`: a text that is not UTF-8, a value that breaks a rule of a domain or an enum, and a broken foreign key. An old full-text index is no problem either, because `REINDEX` makes it new. If a table has something that bqlite does not understand, such as a generated column or `WITHOUT ROWID`, the check looks only at its pages. Then it ends with an error that names the table, and does not say `ok`.

### Functions

```sql
CREATE TABLE lessons(id INTEGER PRIMARY KEY, day TEXT, minutes INTEGER);
INSERT INTO lessons(day, minutes) VALUES ('2026-01-31', 45), ('2026-02-14', 90), ('2026-02-15', 30);
SELECT strftime('%Y-%m', day) AS month, sum(minutes) FROM lessons GROUP BY month;   -- 2026-01|45, 2026-02|120
SELECT date(day, 'start of month', '+1 month', '-1 day') FROM lessons WHERE id = 2; -- 2026-02-28, the last day of the month
SELECT printf('%05d %.1f h', id, minutes / 60.0) FROM lessons WHERE id = 2;         -- 00002 1.5 h
SELECT iif(minutes > 60, 'long', 'short') FROM lessons WHERE id = 2;                -- long
CREATE INDEX by_month ON lessons(day) WHERE strftime('%d', day) = '01';
CREATE INDEX new_ones ON lessons(day) WHERE day > date('now');                      -- error: tomorrow, other rows would fulfil this
```

In a statement, `date('now')` is the same for each row, and `random()` is another number in each call. The condition of an index can use neither of them, and a `CHECK` cannot use the time, because the answer for a row would change later. Both can be a `DEFAULT`. `likely(x)` and `unlikely(x)` give `x`, and an index still works for the condition inside.

The last digit of a number can differ for functions such as `sin` and `log`, because they come from another library. A text or blob of more than 100,000,000 bytes is an error, and also a text that is not UTF-8. Functions for JSON and window functions do not exist yet.

## Test it

```sh
tools/test-all    # everything below, in about three minutes
```

Most scripts answer the syncs of bqlite at once, because a sync matters only if the power fails, and the unit tests try that. This needs the C compiler `cc`. Without it, the scripts wait for the disk, and take about twice as long.

`tests/compare_parser.py` and `tests/compare_slt.py` need the public sqllogictest files, which are not in this repository. Without them they stop and say where to get them.

It runs `tools/blood check`, `lint`, and `test` (unit tests and simulated power losses). Then it runs the scripts that compare bqlite with the real `sqlite3`:

| Script | Compares |
|---|---|
| `tests/compare_sqlite.py` | Both programs read and write the same rows |
| `tests/compare_sql.py` | Random statements on random tables, most with random indexes and some with random wrong statistics, print the same and leave the same rows, also with `RETURNING` and `ON CONFLICT`. It fails if too few queries use an index |
| `tests/compare_constraints.py` | Both accept and refuse the same random changes to tables with rules and unique indexes, name the same rule, show the same rows with `RETURNING`, and keep the same rows. It fails if a kind of `ON CONFLICT` never happens |
| `tests/compare_queries.py` | Random joins, groups, subqueries, and UNIONs, inside each other, give the same rows, with and without indexes, with wrong statistics, and with every kind of join |
| `tests/compare_names.py` | The same random queries with `WITH`, recursive `WITH`, and views, inside each other, also before `INSERT`, `UPDATE`, and `DELETE`. Both refuse the same wrong ones. Each program reads the views that the other one made. Counting to a million takes no more memory than counting to ten |
| `tests/compare_joins.py` | Random joins of up to 5 tables, whose columns have almost equal values such as `1`, `'1'`, and 2^53 + 1, give the same rows with the chosen plan, with hash joins, with loops, and in random orders. On larger tables, the script prints how often the chosen plan needs at most twice the pages and the time of the best one, and the worst case |
| `tests/compare_slt.py` | bqlite's answers to the public queries. All of them must be right |
| `tests/compare_tree.py` | The same for tables of many pages, up to 200,000 rows. It also prints how many pages a search and a scan read |
| `tests/compare_indexes.py` | The same for indexes, each checked after every kind of change. It also prints how long a large index takes |
| `tests/compare_statistics.py` | `ANALYZE` of both programs writes the same numbers, and each one uses those of the other. Random queries on 100,000 rows give the same rows with every index that can be forced. The plan that bqlite chooses seldom reads more than twice the pages of the best one, and the script prints the worst case |
| `tests/compare_types.py` | Random statements on tables with enums and domains give the rows that `sqlite3` gives for plain numbers and texts, with and without indexes and with every kind of join. `sqlite3` finds the same rules in the files of bqlite, and changes them in the same way |
| `tests/compare_alter.py` | Random `ALTER TABLE` statements, some of them wrong, on random tables with indexes, foreign keys, views, and triggers, with odd names, comments, and spaces. After each one, the list of tables, all rows, and the reason of an error are the same, and `sqlite3` finds no damage. The programs go on with the file of the other one. Fixed cases cover what random tables reach too seldom |
| `tests/compare_functions.py` | Each function gives the same value of the same type, for fixed corners in several time zones and for random arguments. The script runs a second judge, the SQLite of Python, because old and new versions differ. It also tries the functions in indexes, `CHECK`, `DEFAULT`, views, and `ALTER TABLE`, compares `changes()` and its relatives after random changes, and checks that the time stands still in a statement. `--full` tries more |
| `tests/compare_search.py` | After random changes, `ALTER TABLE`, and `REINDEX`, a full-text index has exactly the words that a second program finds in the rows. ASCII and accented letters give the words of FTS5 |
| `tests/compare_match.py` | Random queries after `MATCH`, a third of them wrong, find the rows that FTS5 finds, and both refuse the same ones. For all scripts, a second reader looks at single characters. Each query runs with the index, without it, and inside conditions, joins, subqueries, views, `UPDATE`, and `DELETE` |
| `tests/compare_match_cases.py` | The same with fixed cases: one for each rule, message, and line of `EXPLAIN`, an index that is old or not whole, and 450 damaged ones |
| `tests/compare_rank.py` | Random queries give the `rank`, `bm25`, `highlight`, `snippet`, and order of FTS5. For all scripts, and inside joins, groups, subqueries, views, and `UPDATE`, a second program computes them from the words. The values are the same with an index, without one, with an old one, and after `REINDEX` |
| `tests/compare_rank_cases.py` | The same with fixed cases: one for each rule, message, and line of `EXPLAIN`, sessions that keep numbers about the texts while others change them, and 300 damaged indexes |
| `tests/compare_check.py` | For 1,000 damaged files, `PRAGMA integrity_check` and `quick_check` of both programs say `ok`, or both do not. The script counts the files where they may disagree, with the reason. One damage for each rule must be found at the right place. While four sessions write, both always say `ok` |
| `tests/compare_backup.py` | A copy has the bytes that `sqlite3` gives for the same commit, for every page size and also for tables that bqlite cannot read. While eight sessions and `sqlite3` write, each copy is the state after the first N commits, and has all that were answered before it began. After 30 kills, there is no backup or a right one. A damaged database or a name that exists gives an error, and changes no file |
| `tests/compare_archive.py` | While both programs write, with `VACUUM`, checkpoints of all kinds, and long readers, no commit is missing in the archive, and each one comes back with the bytes that `sqlite3` gave for it. After 15 kills of the archiver and the writers, `history` says where commits can be missing. With `--keep`, each state that must stay comes back while old files go, also after kills. What happens to the database while no archiver runs is never taken for a log that goes on. For more than 400 damaged archives, there is the right file or an error |
| `tests/compare_watch.py` | Random commits of both programs, with `VACUUM`, `ALTER TABLE`, and checkpoints. The lines of `watch --json` turn a copy of the first rows into the rows after each commit. Next to busy sessions, and together with an archiver, the log starts again |
| `tests/compare_jobs.py` | While `sqlite3` adds jobs, 20 workers of `bqlite jobs` are killed. No job is lost, no two workers have one at the same time, and with `--sql` each one counts exactly once, with a log and with a journal. Fixed cases cover the time until a worker wakes, programs that fail, hang, or take longer than a hold, a worker that stands still, and Ctrl-C |
| `tests/compare_long_rows.py` | The same for rows longer than a page, and for pages used again |
| `tests/compare_parser.py` | Both read the same SQL the same way: 154,705 public queries, random expressions, and broken texts |
| `tests/compare_recovery.py` | Both programs repair and share files alike |
| `tests/compare_wal.py` | Each program continues with the log that the other one left after a kill, a power loss, or damage |
| `tests/compare_shared.py` | Several programs of both kinds use one file with a log at the same time, and some are killed. No reader sees half of a commit, and no commit is lost |
| `tests/compare_transactions.py` | Random transactions run at the same time in several sessions, and `sqlite3` writes in between. Then `sqlite3` runs those that were committed one after another, and must give the same answers and the same rows. In some histories the sessions take turns, and in the others they are threads of `parallel`. There, a transaction may be refused only for something that it read. In three quarters of the histories, the way to join is fixed or random. The script also counts how many failures were not needed, and how many syncs saved more than one commit, also of statements without `BEGIN` |
| `tests/compare_known.py` | A session keeps the list of tables and plans between its statements. In between, another session, `sqlite3`, or the session itself changes tables, views, indexes, types, or many rows, some with `ROLLBACK`. The next statements must do what `sqlite3` does in the new state |
| `tests/compare_parallel.py` | `parallel` prints the same as `shell`. When it is killed, all answered commits are left, with `BEGIN CONCURRENT` and without `BEGIN`, and `sqlite3` finds the file in order. `sqlite3` gets its turn next to 8 busy sessions, whatever kind of transaction they use, and the script prints its longest wait |
| `tests/compare_shell.py` | Rows with odd names and values look the same in every mode and with every setting, byte for byte. `.dump` writes the same text, each program makes the same database from the text of the other one, and a dump of a damaged file does not look complete. `.import` and `.read` do the same as in `sqlite3`. A pseudo terminal plays a person, and the examples of this file run as they stand |
| `tests/compare_waiting.py` | bqlite and `sqlite3` wait for the same locks, in every combination of the two programs, and refuse the same statements at once. When many sessions of `parallel` write at the same time, nobody is refused and nothing is lost |

`tests/compare_transactions.py 5000` plays 5,000 random histories of each kind instead of 150 and 40. A second number is the first seed, and a history that fails is written to a file. `tests/compare_check.py 60000` damages 60,000 files, and takes a second number too. `tests/compare_parallel.py 500` kills 500 times instead of 20, and `tests/compare_shell.py 2000` plays 2,000 random sessions instead of 120.

`python3 -I tests/postgres_types.py` compares enums and domains with PostgreSQL 18: about 14,000 random statements must give the same rows and the same refusals. It also has the list of all differences on purpose, with their reasons. It needs Docker, so `tools/test-all` does not run it, and it takes about 15 seconds.

`python3 -I tests/damage_pages.py` damages a small file in thousands of ways. This version must answer each one like the version at the tag `block-11`, with the same rows or the same refusal. The only difference allowed is a new refusal where the old version made the damage worse. It takes about 20 seconds, and with `--all`, for every value of every byte, about 7 minutes. `tools/test-all` has a smaller unit test for it.

`python3 -I tests/same_tokens.py` shows all public queries and 200,000 broken texts to this version and to the one at the tag `block-12a`. Both must split them into the same tokens and read the same statements in them. It takes about 20 seconds, and `tools/test-all` has a smaller unit test for it.

`python3 -I tests/measure_indexes.py` is not a check. It shows on a million rows how many pages and how much time an index saves, and when it is slower than reading the whole table. It takes about a minute.

`python3 -I tests/measure_wal.py` is not a check either. It counts the commits per second and the syncs per commit, with a journal and with a log, next to SQLite. It needs the C compiler `cc`.

`python3 -I tests/measure_readers.py` shows how often a reader or a writer is refused while another program works, with a journal and with a log, and how long the log gets while one reader stays open. It takes about 70 seconds.

`python3 -I tests/measure_writers.py` counts the commits and syncs per second of 1 to 16 sessions that write at the same time, with `BEGIN CONCURRENT`, with single statements, and with `BEGIN IMMEDIATE`, next to SQLite. It also shows how long one commit takes with its wait: the median, the 99th percentile, and the longest. Then it shows how fast 1 to 8 sessions read. It needs `cc` too, and takes about a minute and a half. With `--archive`, it shows instead what `bqlite archive` costs the writers.

`python3 -I tests/measure_search.py` shows how long full-text indexes take next to FTS5, with 100,000 rows: to build them, to change rows, and to answer 27 kinds of queries. It checks that both find the same rows. `--only often,count` picks some of them. It takes about two and a half minutes.

`python3 -I tests/measure_joins.py` shows the pages and the time of large and small joins, next to SQLite. With `BQLITE_BEFORE=PATH`, it also runs another build of bqlite. It takes a few seconds.

`python3 -I tests/measure_speed.py` shows how long inserts, changes, and queries take next to SQLite, and checks that they did the work. `python3 -I tests/measure_speed.py old=PATH new=PATH` compares builds of bqlite, and `--only A,update` picks workloads. It takes about a minute.

With the variable `BQLITE_TEST_JOINS=hashes` or `loops`, bqlite joins only in this way wherever it can. With a number, it takes random orders and ways, and the same number gives the same ones. The rows must never change.

New entries of an index first wait in memory, and go into its pages many at once. With `BQLITE_TEST_WAITING=1`, `2`, or any other number, only so many entries may wait. The answers must never change. Alone, the scripts choose 1, 2, or 7 for about half of the runs, and always the same number for the same run.

With a log, bqlite starts it again when it has 1,000 pages. With `BQLITE_TEST_LOG=1`, `4`, or any other number, it does so after that many. The answers must never change. `compare_transactions.py` chooses such a number for three quarters of its histories.

With the variable `BQLITE_TEST_WAL=1`, the scripts give every database a write-ahead log. Alone, `compare_sql.py` and `compare_constraints.py` do that for about half of their files.

With `BQLITE_TEST_CONCURRENT=1`, they also use `BEGIN CONCURRENT` for each `BEGIN`. With one session, nothing may change. Alone, the same two scripts do that for a quarter of their files.

## License

[MIT](LICENSE)
