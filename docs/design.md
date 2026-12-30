# bqlite design

An embedded SQL database in Blood, built one block at a time so that its owner can learn how databases work.
These choices were tested with experiments before block 1. The research notes and the lesson pages stay on the owner's machine.

## Rules for every block

- **File format:** SQLite's. The real `sqlite3` program judges every file, in both directions: it reads ours, and we read its files.
- **Power loss:** "not damaged" and "not lost" are two claims, and each needs its own test on the simulated disk. A test counts only if it fails when one `sync` is removed.
- **File access:** engine code uses `std.sys.Fs` as a service, so that tests can replace the disk. Only `main` and tests provide a real or simulated one.
- **Reading tables:** the executor (block 5 and later) reads rows only through one "next visible row" function. Row versions arrive behind it in block 9.
- **Scope:** a block builds what its question needs. It lists what it skips and the first symptom of missing it.
- **Blood:** pinned at v0.0.24. Run it with `tools/blood`.

## Source layout

| Folder | Owns |
|---|---|
| `src/storage/` | The file: header, pages, reading and writing them. The journal, the page cache, the B-tree |
| `src/record/` | Values and rows as bytes |
| `src/catalog/` | Which tables exist, and the operations on them |
| `src/sql/`, `src/exec/` | Block 5: SQL text into a syntax tree, and the operators that run a query |
| `src/txn/` | Block 9: transactions that write at the same time |
| `src/search/` | Block 15: cutting a text into words, reading a search, finding its rows, and the formulas for the best rows and the marks |
| `src/shell/` | Block 14e: the shell, how rows look, `.dump`, and `.import`. `src/main.blood` reads the arguments |
| `tests/` | Checks against real databases. Unit tests are next to the code, in `*_tests.blood` |
| `tools/` | The pinned Blood release, and `test-all`, which runs every check |

## Blocks

Done: blocks 1 to 17.

1. One-page file. 2. One table. 3. Atomic commit. 4. B-tree. 5. SQL and executor. 6. Types and constraints.
7. Secondary indexes. 8. WAL. 9. MVCC. 10. Statistics and hash joins. 11. User-defined types.
12. Speed. 13. Many writers without errors. 14. Everyday SQL. 15. Full-text search. 16. Backup and restore. 17. Change notices and a job queue.

## Block 1: one-page file

Question: what is in a database file, and does it survive a power loss after the program said "done"?

| File | Owns |
|---|---|
| `src/storage/header.blood` | The 100-byte file header: a `Header` value, `encode`, and `decode` |
| `src/storage/database.blood` | `create(dir, name)` and `read_header(path)` |
| `src/main.blood` | The command line: `create FOLDER NAME` and `info PATH` |

- `Header` holds only the fields that later blocks change or need: page size, reserved bytes per page, change counter, page count. `encode` writes the constant fields itself.
- `decode` accepts every valid SQLite header, not only ours: page sizes 512 to 65536 (65536 is stored as 1), and reserved bytes. It refuses anything else with a reason that a person can read.
- `decode` also refuses pages with under 480 usable bytes, unknown read versions, and wrong fixed bytes, because `sqlite3` refuses them.
- `create` returns only after the bytes and the name are both durable. It refuses to replace a file that exists.
- Not covered: a power loss while `create` is still running can leave a partial file. Block 3 fixes this.

## Block 2: one table

Question: how does one row turn into bytes, and how does a page hold many rows?

```text
file:  | page 1: file header + the list of tables | page 2: rows of table 1 | page 3: rows of table 2 |
page:  | page header | cell positions, growing right | free space | cells, growing left | reserved |
cell:  | payload size (varint) | rowid (varint) | record |
record:| header size (varint) | one type code per column (varints) | the values, one after another |
```

| File | Owns |
|---|---|
| `src/record/value.blood` | `Value`: null, integer, real, text, blob. How a value is printed |
| `src/record/record.blood` | Varints, and turning a list of values into a record and back |
| `src/storage/leaf.blood` | One table leaf page: insert a cell in rowid order, read cells, delete a cell. No file access |
| `src/catalog/table.blood` | Tables in a file: create a table, insert a row, scan the rows, delete a row |
| `src/main.blood` | Adds `shell PATH`, which reads one command per line |
| `tests/compare_sqlite.py` | Compares bqlite with the real `sqlite3`, in both directions |

- **Shell commands** were not SQL yet, for example `insert people 'Ann' 30`. Block 5 replaced them with SQL.
- **Every table owns one page.** A new table's page is added at the end of the file. A full page, or a row too long for a page, is refused with a clear message, and nothing is written. Block 4 removes this limit.
- **Page 1 is a leaf page too.** It starts at byte 100, and its rows are `type, name, tbl_name, rootpage, sql`. Creating a table inserts one such row. So the list of tables uses the same code as every table.
- **The stored SQL quotes every name:** `CREATE TABLE "people"("name", "age")`, so that a keyword is safe as a name. Names that start with `sqlite_`, duplicate tables, and duplicate columns are refused, ignoring case.
- **Any SQLite file can be read** if the table is one leaf page and has no overflow. Page size and reserved bytes come from the file header. Everything else is refused with a reason: a page with children (until block 4), an overflowing row (until block 4), a WAL file, text that is not UTF-8.
- **Writing is allowed only into tables that bqlite could have made:** the stored SQL has the exact form above, and no index or trigger belongs to the table. Otherwise bqlite could break rules that it does not know yet.
- **Every change** updates the header in place: change counter, the matching number at byte 92, the page count, and the schema cookie when a table is created. Other header bytes keep their values.
- **Delete** rebuilds the page without the row. It uses no free-block list. `insert` rebuilds the page when free space is scattered. A page made by `sqlite3` can have free blocks, so the reader and the rebuild must accept them.
- **Rowids** are the largest one plus 1. The first is 1.
- **Durability:** a command answers only after a sync, so a finished change cannot be lost. A power loss during a command can still leave some pages old and some new. Block 3 fixes this.
- **Not covered:** two programs on one file at the same time. Symptom: lost rows. A column declared `INTEGER PRIMARY KEY` by `sqlite3` reads as null, because its value is the rowid. For the same reason a `REAL` column that holds 3.0 reads as 3, and defaults from `ALTER TABLE ADD COLUMN` read as null. Block 5 reads the declaration.
- **Not covered:** a `-journal` file that a crashed `sqlite3` left behind is ignored. Block 3 reads it.

## Block 3: atomic commit

Question: what happens if the power fails halfway through a change that touches several pages?

```text
commit:  1 save the OLD pages in school.db-journal     sync it, write its first 12 bytes, sync it again,
                                                        sync the folder
         2 write the NEW pages into school.db          sync the database
         3 delete the journal, sync the folder         <- this is the moment of commit
recover: a journal is there, and no program is writing: copy the old pages back, then delete it
```

| File | Owns |
|---|---|
| `src/storage/journal.blood` | The rollback journal's bytes, in SQLite's format: write one, read one, know a complete one from a torn one |
| `src/storage/lock.blood` | SQLite's locks on the database file: shared, reserved, pending, exclusive, on SQLite's byte positions |
| `src/storage/pager.blood` | `Pager`: one open database file. Reads pages, keeps changed pages in memory, commits or rolls back, recovers when it opens a file or starts to read |
| `src/storage/database.blood` | Only what is left of `create` and `read_header` |
| `src/catalog/table.blood` | The same operations, on a `Pager` instead of a path. They no longer write or sync anything themselves |

- **One owner for writes.** Only the pager writes, extends, truncates, or syncs the database file. It also updates the header's change counter, page count, and the number at byte 92, once per commit.
- **Changed pages stay in memory until commit.** So `rollback` before a commit only forgets them, and the file was never touched.
- **All five syncs are required.** For each one there is a test that fails without it. The journal needs two, as in SQLite: its checksum reads only every 200th byte, so a torn journal can look complete. Its first 12 bytes stay zero until the rest is safe, and until then the journal does not count. "Old or new, never a mixture" and "a finished commit is not lost" are separate tests.
- **Recovery can be interrupted too.** Running it again gives the same file.
- **A failed commit** (disk full, I/O error) puts the old pages back and reports the failure. If that also fails, the journal stays for the next open.
- **Journals from sqlite3 are recovered as well:** several segments, a page count of -1, another sector size or page size. A journal that is empty or starts with zeros is finished and is ignored. A journal that names a super-journal belongs to a change across several files: refuse it, and change nothing.
- **Locks follow SQLite's protocol,** so that bqlite and sqlite3 can use one file at the same time, and so that nobody rolls back the journal of a change that is still running. A lock that is taken gives an immediate refusal that says another program is using the file.
- **`create` uses the same path:** a power loss inside it leaves no file, an empty file, or a complete database. `create` accepts an existing file of 0 bytes, because that is an unfinished create.
- **The page at 1 GiB** holds SQLite's lock bytes and is never used for data. The pager skips it when it adds a page.
- **Shell:** `begin`, `commit`, and `rollback`. Without `begin`, each command is its own transaction. A refused command inside a transaction undoes only itself. Leaving the shell rolls back an open transaction and says so.
- **If only the last folder sync fails,** the change is in the file, and the message says that a power loss could still undo it.
- **Not covered:** a journal from a sqlite3 run with `synchronous=off` is not synced before it is used. A super-journal is refused even if sqlite3 would discard it. Several transactions at once (block 9), and readers during a commit (block 8). Symptom: "another program is using the file".

## Block 4: rows and tables of any size

Question: how does a table find one row among a million without reading them all?

### 4a: long rows and free pages

```text
long row:   leaf cell: | size | rowid | first part of the record | next page |
            overflow page: | next page | more of the record |   ... the last one has next page 0
free pages: header bytes 32 to 39 -> trunk page: | next trunk | how many | free page | free page | ... |
```

| File | Owns |
|---|---|
| `src/storage/free_list.blood` | Which pages are free, in SQLite's format: take a page, give a page back |
| `src/storage/overflow.blood` | The part of a record that does not fit in its page: write a chain, read it, free it |

- **`Pager.allocate_page`** takes a free page first, and otherwise adds one at the end. `Pager.free_page` gives one back. The file never shrinks.
- **How much of a long record stays in the page** follows SQLite's formula exactly, because sqlite3 computes it instead of storing it.
- **Damaged chains** end in a refusal, never in an endless loop: a chain that is too short, too long, or that points outside the file.
- **A damaged list of free pages** is refused before its first use in a transaction, because it could give one page to two rows.
- **`Pager.start_writing` begins one operation, and `Pager.undo` takes it back.** An operation can now fail after it took pages, so "check everything first" is no longer enough.
- **The longest record** is 100,000,000 bytes. SQLite allows ten times more, but bqlite keeps several copies of a row in memory.
- **Not covered:** a page that is in use and also in the list of free pages is not noticed. Files with auto-vacuum can be read, but no page can be added or freed. Deleting a long row reads its whole chain.

### 4b: the B-tree

```text
                 | rows up to 50 | rows up to 90 | the rest |        interior page: only rowids and page numbers
                  /               |               \
        | 1 ... 50 |       | 51 ... 90 |       | 91 ... 120 |        leaf pages: the rows
```

| File | Owns |
|---|---|
| `src/storage/page.blood` | One page, leaf or interior, as bytes: replaces `leaf.blood`. No file access |
| `src/storage/tree.blood` | A table as a tree of pages, known by its root page number: find a row, insert, delete, and a cursor that walks the rows in order |
| `src/storage/cache.blood` | Clean pages in memory, with a fixed limit |

- **The root keeps its page number,** because the list of tables stores it. A full root moves its content into a new child and becomes the parent.
- **Page 1 is the root of the list of tables,** and its header starts at byte 100. It can split like any other root.
- **Splits and merges** rebalance a page with its neighbors, so that no page stays empty and the tree stays balanced. sqlite3 rejects a page without cells below the root.
- **Adding rows at the end** must fill pages almost completely, because most tables grow that way.
- **The cache** keeps clean pages between transactions while the change counter stays the same. Changed pages stay in memory until commit, as before.
- **The cursor** gives one row at a time, so that a scan does not load the whole table. Block 5 reads rows only through it.
- **Damaged trees** end in a refusal: a page that is its own ancestor, a wrong kind of page, rowids out of order.
- **Measured** with `tests/compare_tree.py`: in a table of 1,000,000 rows, one row costs 4 pages (page 1, and one for each of 3 levels). A scan reads all 30,367 pages in 5.5 MiB of memory. 100,000 rows added at the end fill leaf pages to 99.5%, the same as sqlite3.
- **Not covered:** a table must not change while a cursor is open on it. The cursor would still see old pages. A huge transaction keeps all its changed pages in memory.

## Block 5: SQL and the executor

Question: how does a line of SQL turn into work on pages?

```text
"SELECT name FROM people WHERE age > 30 ORDER BY name"
   | 5a  tokens:     SELECT  name  FROM  people  WHERE  age  >  30 ...
   | 5a  syntax:     Select { columns, from, where, order_by }          what the text says
   v 5b  plan:       Project <- Sort <- Filter <- Scan(people)          how to do it
run      next row:   Project asks Sort, Sort asks Filter, Filter asks Scan, Scan asks the cursor
```

Built in three parts: 5a reads SQL, 5b runs it on one table, 5c adds joins, aggregates, and subqueries.

### Rules for all of block 5

- **SQLite's meaning.** The same text must give the same rows in `sqlite3`: types, comparisons, `NULL`, integer division, overflow to real, how a real is printed. sqlite3 is the judge, with the public sqllogictest files as the source of questions.
- **A tree of operators.** Each one gives its next row when the one above asks. State that changes lives in a struct. A plan can be printed as a tree with `EXPLAIN`.
- **Tables are read only through `Rows.next`,** as before.
- **Nothing is guessed.** SQL that bqlite does not support is refused, and the message names the part. It never gives rows for a query that it understood only in part.

### 5a: from text to a syntax tree

| File | Owns |
|---|---|
| `src/sql/token.blood` | Text into tokens, with their positions |
| `src/sql/syntax.blood` | The types of the syntax tree, and a tree back into SQL text |
| `src/sql/parser.blood` | Tokens into a syntax tree |

- **Parsed now, even if a later part runs it:** the `SELECT` of the public test files (joins, subqueries, aggregates, `CASE`, `CAST`, `UNION` and the like, `ORDER BY`, `LIMIT`), `INSERT`, `UPDATE`, `DELETE`, `CREATE TABLE` with constraints, `DROP TABLE`, `BEGIN`, `COMMIT`, `ROLLBACK`, `EXPLAIN`.
- **Operator precedence** follows SQLite's table. The proof: bqlite prints each query with every parenthesis written out, and sqlite3 gives the same rows for both texts.
- **Errors** say what was found, what was expected, and where.
- **Depth is limited,** as in SQLite, so that a deep expression is refused and does not overflow the stack.
- **Known differences from SQLite:** window functions, row values, and others are refused by name. `RETURNING`, upsert, `WITH`, and views came in block 14. `tests/compare_parser.py` lists what it accepts as a difference. At most 250 parentheses can be open at once.

### 5b: queries on one table

| File | Owns |
|---|---|
| `src/catalog/schema.blood` | What a stored `CREATE TABLE` means: columns, their affinity, the column that is the rowid |
| `src/record/compare.blood`, `number.blood` | How two values compare, and how text and numbers turn into each other |
| `src/exec/bind.blood` | An expression into a formula: each name becomes a position in the row, and each comparison gets its rule |
| `src/exec/expr.blood`, `function.blood` | The value of a formula for one row |
| `src/exec/plan.blood` | A syntax tree into a tree of operators |
| `src/exec/operator.blood` | The operators: scan, filter, project, sort, distinct, limit |
| `src/exec/change.blood` | `INSERT`, `UPDATE`, `DELETE`, `CREATE TABLE`, `DROP TABLE` |
| `tests/compare_slt.py` | Runs sqllogictest files, and counts what passes, what is refused, and why |

- **The shell takes SQL.** The commands of blocks 2 to 4 go away. What is not SQL starts with a dot, as in sqlite3: `.tables`, `.schema`, `.stats`, `.help`. Rows print as `value|value`, like sqlite3, so that a test can give one text to both programs.
- **`INTEGER PRIMARY KEY`** is the rowid under another name. Its value in the record is null.
- **Affinity** is applied when a value is stored and when values are compared, by SQLite's rules. A `REAL` column stores 3.0 as the integer 3 and gives it back as 3.0.
- **`UPDATE` and `DELETE` first collect the rowids,** then change the rows. Otherwise a changed row could move in front of the cursor and be changed twice.
- **Rowid conditions** (`rowid = 5`, `BETWEEN`) go to the scan as a range, so that finding one row stays at one page per level. Other choices between plans wait for blocks 7 and 10.
- **A table whose rules bqlite cannot keep is read-only,** as before: constraints (block 6), indexes (block 7), triggers.
- **A failed statement** changes nothing, even after many rows.
- **Measured:** 119,309 of the 154,705 public queries are right, none is wrong, and the rest is refused by name. A scan of 1,000,000 rows with a `WHERE` takes 0.3 seconds, against 0.07 in sqlite3.
- **Not covered:** functions for JSON. Those for dates, mathematics, and `printf` came with block 14d. `ORDER BY` on the rowid still sorts, although the scan already gives that order.

### 5c: joins, aggregates, and subqueries

| File | Owns |
|---|---|
| `src/exec/from.blood` | The tables of `FROM`, and where each condition runs. `join_steps` is the place where a plan for a join is chosen |
| `src/exec/join.blood` | Nested loops |
| `src/exec/group.blood` | Groups and aggregate functions |
| `src/exec/subquery.blood` | Queries inside an expression |
| `src/exec/scope.blood`, `range.blood`, `build.blood` | What a name means, rowid ranges, and the operators with their `EXPLAIN` texts |
| `tests/compare_queries.py` | Random queries with all of this |

- **Joins** are nested loops: for each row on the left, all rows on the right. Inner, cross, and left joins. Block 10 adds hash joins and chooses the order.
- **Aggregates:** `count`, `sum`, `total`, `avg`, `min`, `max`, `group_concat`, with `DISTINCT`, `GROUP BY`, and `HAVING`. Groups come from sorted input, as in SQLite.
- **Subqueries** as a value, in `IN`, in `EXISTS`, and in `FROM`. One that uses columns of the outer query runs again for each outer row. One that does not runs once.
- **`UNION`, `UNION ALL`, `INTERSECT`, `EXCEPT`.**
- **A condition runs as early as it can:** at the first table where all its values are there. After an outer join it must wait, because it would only remove the partner of a row and not the row.
- **The right side of a join** stayed in memory if nothing on it depended on the left row. Without that, `select4.test` took 116 seconds instead of 26. The hash join of block 10 replaced this.
- **Measured:** 152,553 of the 154,705 public queries are right and none is wrong. 1,576 need views, triggers, or a later block. 576 joined more than 16 tables and did not run, because in the written order they would need about 10^22 rows. Since block 10 chooses the order, they run in milliseconds.
- **Not covered:** window functions, `FILTER`, an aggregate over the rows of an outer query. A sort and a group keep all rows in memory. Without `ORDER BY`, the rows of a `UNION` come in another order than in sqlite3.

## Block 6: types and constraints

Question: how does a database keep wrong data out?

| File | Owns |
|---|---|
| `src/catalog/schema.blood` | Also: defaults, strict types, checks, and foreign keys of a table |
| `src/exec/constraint.blood` | Whether one new row is allowed, and what happens if it is not |
| `src/exec/foreign_key.blood` | Rules between two tables |
| `src/exec/writer.blood` | `Writer.change_row`: the only place that inserts, updates, or deletes a row. Checks, foreign keys, and later the index entries hang on it |

- **`NOT NULL`, `DEFAULT`, `CHECK`, `STRICT`, `INTEGER PRIMARY KEY`, and foreign keys.** `UNIQUE` and other primary keys need an index to be checked fast, so they come in block 7. Until then a table that has them stays read-only.
- **`STRICT` tables** accept only values of the declared type, by SQLite's rules. A normal table keeps SQLite's loose rules.
- **When a row is not allowed,** the statement ends as `ABORT`, `FAIL`, `IGNORE`, `REPLACE`, or `ROLLBACK` say. Without a word it is `ABORT`: the statement changes nothing, and the transaction stays open.
- **Foreign keys are checked unless somebody turns them off.** sqlite3 checks them only after `PRAGMA foreign_keys = ON`, to protect old programs. bqlite has no old programs. A dump turns them off, because its rows come in the order of the tables.
- **A foreign key** may point to an `INTEGER PRIMARY KEY` now, and to unique columns after block 7. The actions `CASCADE`, `SET NULL`, `SET DEFAULT`, `RESTRICT`, and `NO ACTION` follow SQLite. A `DEFERRED` key is checked at the commit, and a commit that breaks one is refused while the transaction stays open.
- **Without an index on the child column,** each change of a parent scans the child table. Symptom: deletes get slow. Block 7 uses an index if there is one.
- **Broken references are counted, not refused at once.** `UPDATE people SET id = id + 10` breaks references for a moment. The count must be 0 at the end of the statement, or at the commit for a deferred key.
- **bqlite is stricter than sqlite3 3.54 in one place:** a statement that fails with a type error changes nothing. In a transaction, sqlite3 can keep the rows that the statement added before the error.
- **Not covered:** `AUTOINCREMENT` and generated columns. They are refused by name. `ALTER TABLE` came with block 14c.

## Block 7: secondary indexes

Question: can a search be fast without the primary key?

```text
index on people(age):   ... | 29, rowid 7 | 30, rowid 2 | 30, rowid 9 | 31, rowid 4 | ...    sorted by age
                                              |
                                              v  then find rowid 2 in the table
```

### 7a: an index that is always right

| File | Owns |
|---|---|
| `src/storage/balance.blood` | Splits and merges, shared by the trees of tables and of indexes |
| `src/storage/index_tree.blood` | The entries of an index as a tree, and a cursor in both directions |
| `src/catalog/index.blood` | What an index means, and creating and dropping it |
| `src/exec/unique.blood` | Which rules a new row must not break, in SQLite's order |
| `tests/compare_indexes.py` | Runs `integrity_check` after each change, in both directions |

- **An index is a B-tree too,** with SQLite's index pages (kinds 2 and 10). Its key is a record: the indexed values and then the rowid. Unlike a table, its interior pages hold keys that are not repeated in a leaf.
- **Every change of a row changes all indexes of its table** in the same transaction. `integrity_check` of sqlite3 compares tables and indexes, so it is the judge.
- **`CREATE INDEX` and `CREATE UNIQUE INDEX`,** with `DESC`, collations, and a `WHERE` condition. `DROP INDEX`. `UNIQUE` and `PRIMARY KEY` make an index by themselves, with SQLite's names, such as `sqlite_autoindex_people_1`.
- **A unique index allows many NULLs.** Foreign keys may now point to unique columns.
- **Measured:** an index on 1,000,000 rows takes 0.75 seconds, against 0.24 in sqlite3. 100,000 inserts into a table with two indexes take 2.2 seconds, against 0.23. bqlite checks each page again on every visit, which is one possible reason. It was not profiled.
- **Not covered:** `CREATE INDEX` sorts in memory, about 400 MiB for a million rows.

### 7b: queries that use an index

| File | Owns |
|---|---|
| `src/exec/access.blood` | All ways to read one table. `cost.blood` of block 10 picks one |
| `src/exec/scan.blood`, `range.blood` | Reading a table or an index in the chosen way |
| `tests/measure_indexes.py` | When an index is faster than a scan, and when it is slower |

- **The scan gets its rows from an index** if a condition compares its first columns: `=`, `IS`, `IN`, `<`, `BETWEEN`. A join uses an index of the inner table in the same way.
- **An index gives an order,** so a sort can go away. If the index has all the columns that a query needs, the table is not read.
- **The choice was a fixed rule** in this block: the rowid first, then a unique index with all columns equal, then the most equal columns. A query that found half of the table got slower with an index. Block 10 replaced the rule by costs.
- **A query gives the same rows with and without an index.** The tests run both.
- **`UPDATE` and `DELETE` change rows in rowid order,** whatever index found them. Otherwise `UPDATE t SET id = id - 1` could fail or not, depending on the index.
- **Measured** on 1,000,000 rows: one row costs 8 pages with an index, and 10,055 without. An index that finds 1% of the rows is 4 times faster than a scan. At 5% it is slower, and at 50% 10 times slower, because each row costs a search in the table.
- **Not covered:** `WITHOUT ROWID` tables, indexes on expressions, `REINDEX`, `OR` over several indexes, `LIKE` with an index, a sort of only the last columns.

## Block 8: write-ahead log

Question: can others read while someone writes?

```text
rollback journal:  save the old pages, then change the database file      a writer stops all readers
WAL:               school.db      | page 1 | page 2 | page 3 |            stays as it is for a while
                   school.db-wal  | page 2, new | page 3, new, commit 1 | page 2, newer, commit 2 |
                                                               ^ a reader that began here never looks further
```

### 8a: the log

| File | Owns |
|---|---|
| `src/storage/wal.blood` | The log's bytes in SQLite's format: frames, checksums, which frames count |
| `src/storage/pager.blood` | Reads the newest version of a page that its transaction may see, and commits to the log or through the journal |

- **`PRAGMA journal_mode = WAL` and `= DELETE`** switch the file, as in sqlite3. `PRAGMA wal_checkpoint` copies the log into the database file. Other `PRAGMA`s stay refused, so that tests can still give one text to both programs.
- **A commit appends its changed pages** and syncs the log once. The last frame has the new page count, and that marks the commit. A frame counts only if the checksums of all frames up to it are right.
- **Recovery** is reading the log up to the last valid commit. There is nothing to undo.
- **A checkpoint** syncs the log, copies the newest pages into the database file, syncs it, and only then may the log start again from its beginning with a new salt. Each sync needs a test that fails without it.
- **sqlite3 is the judge** in both directions: it reads and recovers our logs, and we do the same with its logs, also after a crash.
- **A commit costs one sync instead of five.** On the first machine it did 249 commits per second with the log, and 57 with the journal. bqlite always asks the disk to empty its own cache (`F_FULLFSYNC`). sqlite3 on macOS does not by default. That makes it about 100 times faster, but a power loss can then undo commits.
- **The other syncs:** the log's header before new frames, the log's name in the folder once, frames that another program wrote before they are copied, and the database file before the log starts again.

### 8b: reading during a write

| File | Owns |
|---|---|
| `src/storage/checkpoint.blood` | Copying the log into the database file, as far as the readers allow |
| `src/storage/wal_index.blood` | SQLite's index of the log, in the file `-shm`: which frame has which page, how far each reader may look, and the locks |

- **A reader remembers the last commit when it starts,** and sees only frames up to there. So it never waits, and never sees a half change. One program can write at a time.
- **The index has SQLite's format and locks,** so that bqlite and sqlite3 can use one file at the same time. Blood has no shared memory that can be written. bqlite reads and writes the `-shm` file with ordinary calls instead, which on this system show the same bytes.
- **A checkpoint may not pass a reader:** it copies only what every reader may see already. The log starts again only when no reader needs it. Symptom of a reader that never ends: the log grows without limit.
- **A transaction that read an old state may not write.** It is refused at once, because its reads are no longer true.
- **Measured** for 10 seconds with one reader and one writer. With the journal, 99.5% of the reads and 88% of the commits were refused. With the log, none were. One reader that stayed open for 10,000 commits let the log grow to 41 MB.
- **Not covered:** a network file system, and other systems than macOS. The order in which other programs see the writes to `-shm` was measured there, and no document promises it.

## Block 9: several writers

Question: can two people write at the same time?

```text
transaction A                        transaction B
reads the snapshot of commit 7       reads the snapshot of commit 7
changes row 1, in its own pages      changes row 2, in its own pages
COMMIT: nobody committed since 7
        -> its pages go to the log   (commit 8: row 1)
                                     COMMIT: commit 8 changed row 1. Did I read row 1?
                                       no  -> take the pages of commit 8, change row 2 there, commit 9
                                       yes -> fail: "try again"
```

| File | Owns |
|---|---|
| `src/txn/reads.blood` | What a transaction read: rows, and ranges of rows and index entries |
| `src/txn/changes.blood` | What it changed: each row and index entry with its old and new bytes |
| `src/txn/database.blood` | One open file with its sessions, and the changes of recent commits |
| `src/txn/group.blood` | Commits that share one sync, and why a crash cannot break their order |

- **Row versions stay outside the table, in the log of block 8.** A snapshot reads old pages from there, so nothing new is needed for old versions. The first plan kept a second store of old rows in memory. This one has less code, survives a crash by itself, and lets sessions read in parallel. Its price: while one snapshot stays open, the log grows by whole pages and not by rows.
- **`BEGIN CONCURRENT`** starts a transaction that takes no write lock. It runs like any other one, on its own copies of the changed pages. Nothing in the executor changes.
- **It writes down what it read,** in the cursors of tables and indexes. A range counts as a whole, so a new row inside it counts too. A search that finds nothing is a read as well.
- **At the commit,** bqlite takes the write lock and compares the reads with the changes of every commit since the snapshot. If they touch, the transaction fails and can be tried again. If not, its changes are made again on the newest pages. So the result is always as if the transactions ran one after another in the order of their commits.
- **A transaction that only reads never fails.** Its snapshot is the state after some commit.
- **New rowids** come from a counter that all sessions share, so that two inserts at the end do not collide. As with a sequence in PostgreSQL, a failed transaction leaves a gap. The counter lives only while a concurrent transaction is open, so one session alone never leaves a gap.
- **Other programs may write too.** bqlite does not know which rows such a commit changed, so an open concurrent transaction that wrote something must then try again.
- **Creating or dropping tables and indexes** changes the list of tables, which every statement reads. So it makes all other concurrent transactions try again. A concurrent transaction that does it must itself try again after any other commit, because its new trees got page numbers that the other commit could have taken too.
- **The changes of old commits are forgotten** when no open transaction has an older snapshot. The commit or the end of the last such transaction does that. There is no cleaner in the background.
- **Measured:** in 20,000 random histories, every result was as if the committed transactions ran one after another. Of 31,749 concurrent transactions with changes, 7,416 failed. 53% of these failures were not needed: the commit touched something that was read, but the answer would have been the same. In 10 fixed histories, PostgreSQL 18.3 with SERIALIZABLE lets the same transactions commit in 9. In the other one it fails a transaction that bqlite commits. A scan of a million rows takes 0.17 seconds instead of 0.13 when it writes down what it reads.
- **Not covered:** an ordinary transaction that began to write before the second session opened keeps no list of its changes. So its commit counts as one of another program, and open concurrent transactions must try again. A transaction with 100,000 searches for single rows needs 9 MB to remember them.

### 9b: threads and shared syncs

- **Each session has its own pager,** so threads read and compute at the same time. Only the commit goes one after another.
- **One sync for many commits:** the commit of a `BEGIN CONCURRENT` takes its turn, checks its reads, and adds its pages to the log, but does not sync yet. The next one can already build on it. Then one of them syncs the log for all that are in it, and only then others see these commits, and each one is answered. While that sync runs, the next commits gather. So eight writers do not wait for eight syncs. If the sync or an append fails, all commits that nobody sees yet fail, also those that came during the sync, because they build on the others.
- **After a crash,** the log can hold commits that were not answered yet. Recovery keeps the first ones that are complete. This is right: they are a start of the same order.
- **The commit knows every changed row, its old and new values, and its place in the order.** A later stream of changes can start from there.
- **Other transactions keep their own sync.** `BEGIN` and `BEGIN IMMEDIATE` work as in block 8. Since block 13b, statements alone share syncs too.
- **Other programs get their turn.** Busy writers would never release the write lock. So after 2 seconds they leave it free for 200 ms. A waiting sqlite3 got it after 2.1 seconds at most.
- **The log grows up to 4 MB ahead,** with zeros. On macOS, a write that makes a file longer waits until a running sync of this file is done. A write inside the file does not.
- **Measured** with `tests/measure_writers.py`, commits per second:

| Writers | 1 | 2 | 4 | 8 | 16 |
|---|---|---|---|---|---|
| bqlite | 185 | 208 | 412 | 869 | 1,612 |
| commits per sync | 1.0 | 1.0 | 2.0 | 4.0 | 7.7 |
| sqlite3 with the same strong sync | 212 | 212 | 215 | 197 | 196 |

  One sync takes 4.0 ms, so nobody gets more than about 249 syncs per second. While one half of the writers waits for a sync, the other half appends. So a sync saves about half as many commits as there are writers. Eight threads that scan a table make 152 scans per second, and one makes 23.
- **Checked:** 5,000 random histories with real threads, 500 kills, and a power loss, a failing sync, and a failing write at every call on the simulated disk.
- **Not covered:** block 13c gives the log a limit while writers never pause. Block 13a lets a `COMMIT` wait for another program's write. Under heavy load, `tests/compare_shared.py` failed once in 18 runs because too many reads were refused. The cause is not known.

## Block 10: statistics and hash joins

Question: how does a database choose the fastest way?

```text
ANALYZE:   people: 1,000,000 rows.  index on age: about 12,500 rows for one age
           a search costs 3 pages, one for each level of the tree
question:  WHERE age = 30           index: 12,500 searches, 37,500 pages    scan: 10,055 pages     -> scan
           WHERE email = 'x'        index: 1 search, about 6 pages          scan: 10,055 pages     -> index
```

| File | Owns |
|---|---|
| `src/catalog/statistics.blood` | `ANALYZE`, and its numbers in SQLite's table `sqlite_stat1` |
| `src/exec/cost.blood` | How many rows a step gives, and what it costs: estimates. It also picks the way to read a table |
| `src/exec/order.blood` | The order in which tables are joined |
| `src/exec/hash_join.blood` | A join that reads each side once |
| `tests/compare_joins.py`, `measure_joins.py` | The same rows with every way to join, and how fast each one is |

- **A plan never changes the rows,** only the time. Without `ORDER BY`, their order may change. Every query must give the same rows for every plan, also with wrong statistics, and the tests force plans to check it.

### 10a: statistics and costs

- **`ANALYZE`** counts rows, and for each index how many rows share the first values. It stores them as sqlite3 does, so both programs use the same numbers. Without `ANALYZE`, fixed guesses take their place, as in SQLite.
- **The cost of a plan** is the pages that it visits, plus 1/50 page for each row that it handles. It replaces the fixed rule of block 7.
- **`sqlite_stat1` has rows, but no pages.** So planning goes down to one leaf page in the middle of each named table, and divides the rows by those of this page. This reads one page per level. Without statistics, it reads nothing.
- **Reading the numbers is not a read of a concurrent transaction,** because they do not change the answer. Otherwise each `ANALYZE` would be a conflict for everybody.
- **`EXPLAIN` shows the estimates.** `EXPLAIN ANALYZE` runs a query and shows the real rows next to them. It refuses changes. `INDEXED BY name` forces an index.
- **Measured** with 250 random queries on 100,000 rows. If the values are even and `ANALYZE` counted them, 247 of the chosen plans read at most twice the pages of the best plan. With ranges and uneven values, it is 198.
- **Not covered:** histograms, and columns that depend on each other, unless one index has both. Symptom: an estimate that is far too low, visible in `EXPLAIN ANALYZE`. The worst plan that the tests found read 8,832 times as many pages as the best one, for a query with several ranges. A correlated subquery counts as free, and `EXISTS` does not say that one row is enough.

### 10b: join order and hash joins

- **A hash join** reads one side into a hash table in memory, and then looks up each row of the other side. `=` and `IS` give the key. Without a key, it compares all pairs, but still reads each side once. So it replaces the kept right side of block 5c.
- **It keeps the side that costs less,** which is mostly the smaller one. The other side keeps its order, so it can save a sort. For outer joins, either side can be kept: each kept row has a mark that it found a partner.
- **The order of tables:** with up to 10 tables, all useful orders are compared. For each set of tables, only the cheapest plan goes on, and the best one that gives the order of `ORDER BY`. With more tables, only the set with the fewest rows goes on after each step.
- **Nothing moves over an outer join or a `CROSS JOIN`.** SQLite does the same for `CROSS JOIN`.
- **A value never changes its position in the row,** whatever the order of the tables is. Values that are not there yet are NULL.
- **Without `ANALYZE`,** a search in an index wins over a hash join. For few rows it is 1,000 times faster, and for many about 5 times slower.
- **Measured:** 100,000 rows join 100,000 others without an index in 72 ms (sqlite3: 66 ms). The nested loop took more than 20 seconds. Planning takes 0.05 ms for 2 tables, 1 ms for 64, and 14 ms in the worst case that was found. 153,253 of the 154,705 public queries are right and none is wrong. The other 1,452 need views or triggers.
- **Not covered:** a hash table that does not fit in memory (a million rows with two values take 390 MB, and then the system runs out of memory), merge joins, and a join of two joined groups, except in parentheses.
- **Symptom of a scan that decodes all columns:** if a small table meets a large one without an index, sqlite3 is about 5 times faster.

## Block 11: user-defined types

Question: can a database learn a new type?

```sql
CREATE TYPE size AS ENUM ('small', 'medium', 'large');
CREATE DOMAIN email AS TEXT CHECK (VALUE LIKE '%_@_%');
CREATE TABLE shirts (id INTEGER PRIMARY KEY, s size, contact email);
SELECT * FROM shirts WHERE s > 'small' ORDER BY s;      -- medium comes before large
```

| File | Owns |
|---|---|
| `src/catalog/types.blood` | The types, stored in an ordinary table of the file, and how a column finds its type |
| `src/exec/enums.blood` | What an enum means to each operator and function |
| `src/exec/type_change.blood` | The statements that change types, and the SQL text that the file gets |
| `src/exec/constraint.blood` | The rules of a domain, next to the other rules for one row |
| `tests/compare_types.py`, `postgres_types.py` | The same rows as plain columns in sqlite3, and the same answers as PostgreSQL 18 |

- **sqlite3 can still open the file.** The types are rows in the table `bqlite_types`, and the stored SQL of a column names the type and then its base: `s size INTEGER`, `contact email TEXT`. sqlite3 takes all these words for one type, and finds `INT` or `TEXT` in them.
- **An enum value is stored as its number,** 1 for the first label. So the order of the labels is the order in every index, and sqlite3 agrees with it. sqlite3 shows the number.
- **A label becomes its number while the statement is planned,** so `s > 'small'` can use an index. The type goes with the value through subqueries, `UNION`, `CASE`, `min`, and `max`, and the last step of a query puts the label back. What does not know enums, such as `s + 1`, refuses them, so nobody sees a number by accident.
- **`DEFAULT`, `CHECK`, and the `WHERE` of an index get numbers in the file:** `CHECK (s <> 'large')` becomes `CHECK (s <> 3)`, because sqlite3 runs them too. bqlite reads the new text again as sqlite3 would, and refuses the statement if it means something else.
- **A domain** is a base type with `CHECK`, `NOT NULL`, and `DEFAULT` for every column that uses it. Its values have exactly the base type. The rules run when a row is written.
- **`ALTER TYPE ... ADD VALUE`** adds a label at the end. In the middle it would change the numbers of stored rows, so it is refused.
- **`DROP TYPE`** is refused while a column uses the type.
- **A wrong label is an error,** in a comparison too, as in PostgreSQL. PostgreSQL is the judge for order and errors. `postgres_types.py` lists the differences on purpose, with their reasons.
- **A name is refused if sqlite3 would read another base type from it:** `point` holds `INT`, so it cannot be a domain over `TEXT`.
- **Types change the answer, so reading them counts as a read** of a concurrent transaction, unlike the numbers of `ANALYZE`. A change of a type is a conflict for every concurrent transaction that writes in a file with types.
- **Not covered:** types with several fields, operators and index methods of the user, `CASCADE`, `ALTER DOMAIN`, and `CAST` to a domain.
- **Symptoms of the limits:** sqlite3 does not check the rules of a domain, and can write a number without a label. Then bqlite names the row and the repair. If sqlite3 drops `bqlite_types`, enum columns become plain integers. If a parent table with the wrong key type comes after its child, the error comes only at the first write.

## Block 12: speed

Question: where does the time go, and how can a database be faster than sqlite3?

The goal: 100,000 INSERTs into a table with two indexes take at most as long as in sqlite3, also if one of the indexes is UNIQUE. At block 11 they take 10 times as long.

- **Measure first.** Each part starts with a profile and ends with the same benchmark, `tests/measure_speed.py`. It checks the files with `PRAGMA integrity_check` and compares the rows and answers with those of sqlite3. A fast wrong answer is worth nothing.
- **Nothing gets weaker for speed:** the same syncs, the same checks of damaged files, and the same results.

| Part | What | Why it is slow at block 11 |
|---|---|---|
| 12a | A page is checked once, when it comes from the disk, and is changed in place. A split moves blocks of bytes | Each INSERT opens 12 pages, and each time all cells are checked. A split makes an object of every cell |
| 12b | The prepared table is kept until the schema changes. Keys are compared with the bytes in the page. The tokenizer reads bytes | Each INSERT parses the CREATE statements again, and its own text three times |
| 12c | New index entries wait in memory, and go into the index in order | Random entries touch a random page each. In order, one page takes many entries at once |
| 12d | A query decodes only the columns that it needs, sorts small numbers instead of rows, and counts by page | Every scan makes a value of every column |
| 12e | Short statements: finds by rowid or index, and changes of one row | Each one is planned from nothing |

### 12a: pages and splits

| File | Owns |
|---|---|
| `src/storage/page.blood` | One page: `check` looks at everything in it once, and `insert`, `remove`, and `fill` change it in place. `Cells` moves many cells as one piece of bytes |
| `src/storage/pager.blood` | `tree_page` gives a checked page without a copy, and `change_page` changes one and keeps the old bytes |
| `src/storage/damage_tests.blood`, `tests/damage_pages.py` | Damaged files give the same answers as at block 11 |
| `tests/measure_speed.py` | The benchmark for block 12 |

- **A page is checked once,** when its bytes come from the file or the log. What depends on the way to the page, such as the rowids that the page above allows, is checked at each visit.
- **Who has the old bytes:** the cache has the page before the transaction, for `ROLLBACK`. `before` has the page before the statement, for `undo`. So a page is copied once per statement that changes it, and not once per change.
- **`tree_page` returns a view,** and the compiler refuses to use it after the next change of the memory. So nobody can read a page that has left the cache.
- **Pages of sqlite3 can have gaps between their cells.** Such a page is packed once before its first change.
- **Measured,** in ms, middle of several runs: 100,000 INSERTs with two indexes 2476 before, 1470 after, sqlite3 248. With 500 rows per INSERT: 1735, 663, and 305. An UPDATE of 50,000 rows: 535, 219, and 107. The pages are as full as before. Queries did not get faster.
- **Damage:** 1,766,720 damaged versions of a small file, every value of every byte among them, give the same rows or the same refusal as at block 11, except for 50 that are refused only now.
- **Two errors of block 11 with damaged files were repaired:** a page that is in use and also in the list of free pages could cost a row, and two equal keys could make good rows unreadable after a merge. Now both are refused.
- **Not covered:** a free page that is in use in another part of the tree is not noticed. `PRAGMA integrity_check` of sqlite3 finds it.

### 12b: statements and searches

| File | Owns |
|---|---|
| `src/exec/known.blood` | What a session keeps between two statements: the list of tables, and how to insert into a table. An INSERT with plain values runs from it without a plan |
| `src/storage/pager.blood` | `schema_version` says whether that is still true. `last_path` is the way to the leaf page of the last new row |
| `src/sql/token.blood` | One scan of the bytes splits a text into statements and tokens. The parser uses the same tokens |
| `src/storage/index_tree.blood` | A search compares the key with the bytes of an entry in its page |
| `tests/compare_known.py`, `tests/same_tokens.py` | Something changes the tables between two statements. Both tokenizers give the same tokens |

- **One number answers "is it still true?"** Everything that can change the tables or the types raises `schema_version`: another session, sqlite3, a statement of its own, and each step back. So nothing asks what happened. The schema cookie of the file is not enough, because a new label of an enum does not raise it.
- **Keeping is reading.** The answer of a statement still depends on the list of tables. So a concurrent transaction writes down that it read the list, also if it did not look at the file.
- **Statistics are not kept.** They change without a change of the schema, so each statement reads those of its tables.
- **The remembered leaf page is checked like any other.** Only what the pages above say is known already. Whatever gives a page another content forgets the path: a split, a merge, `write_page`, `undo`, and another state of the file.
- **Comparing bytes refuses the same damage** as making values from them, also behind the value that decides.
- **Measured,** in ms, middle of several runs, with block 12a and sqlite3: 100,000 INSERTs with two indexes 488, before 1449, sqlite3 264. Without an index 153, 727, and 112. 20,000 finds by index 406, 518, and 151. Scans did not change. What is left of the INSERTs is mostly the index: each entry goes to another page. That is 12c.
- **An error of block 9 was repaired:** `commits_until` found the commits after a snapshot from the front. Each new log counts from 0 again, so a commit of a log that was deleted meanwhile could look like the first one. Then a good commit was refused with "somebody else changed the file". Now it goes back from the newest state.
- **Not covered:** a table with an enum, a domain, or CURRENT_TIMESTAMP in a rule still gets a plan for each INSERT.

### 12c: waiting index entries

| File | Owns |
|---|---|
| `src/storage/waiting.blood` | The new entries that are not in a page yet, one batch per index: their order, their way into the pages, and their undo |
| `src/storage/balance.blood` | `open_root` is the door to a tree: whoever goes into an index first puts its batch into the pages. `insert_cells` adds many cells to a page at once |
| `src/storage/index_tree.blood` | `IndexTree.find` looks for a key of a UNIQUE index in the pages and among the waiting entries |

- **An entry is in the pages or it waits,** never both and never neither. A batch goes into the pages as a whole, or nothing changes.
- **When a batch goes into the pages:** before somebody reads the index, when 16 MB wait, and before the first byte of a commit. If that fails in a commit, the transaction ends and the file stays as it was.
- **UNIQUE does not end the waiting.** Each new row asks whether its key exists. If that put the batch into the pages, each batch would have one entry.
- **A delete ends it only if its own entry may wait.** The batch knows its lowest and highest rowid. So an UPDATE of many rows still collects their new entries.
- **Undo has two halves.** The pages go back as before. Of a batch that still waits, the old entries stay. If the statement already put the batch into the pages, its old entries wait again.
- **Measured,** in ms, middle of 5 runs, with block 12b and sqlite3: 100,000 INSERTs with two indexes 205, before 453, sqlite3 235. With a UNIQUE index 230, 527, and 240. With 500 rows per INSERT 145, 384, and 293. With random rowids 313, 555, and 261, because there the table itself splits its pages.
- **Not covered:** if a search in the same index follows each INSERT, nothing is gained. A million rows with a UNIQUE index take 1.3 times as long as in sqlite3. In a damaged index that is already out of order, a batch can put entries in other places than single inserts do.

### 12d: scans, groups, and sorting

| File | Owns |
|---|---|
| `src/exec/access.blood` | `Access.uses` says which columns of a table the query needs |
| `src/exec/scan.blood` | Fills only these columns of a row, and counts rows by page |
| `src/exec/group.blood` | The table of groups in memory |
| `src/exec/sort.blood` | Rows in blocks of memory, and their order |
| `src/record/compare.blood` | `rank_of`: a number that sorts most values without a look at them. Sorting and index batches use it |

- **A column that was not read is not NULL.** It is `Value.Unread`, and a formula that uses it stops the program. So a mistake of the planner cannot give a wrong answer.
- **The whole record is still checked,** also the values that nobody wants.
- **One row goes through all steps.** `Operator.next` fills the row that the step above gives it. A step that keeps a row takes the values out of it.
- **Groups are found by the bytes of their keys,** in any order of the rows, and only the groups are sorted. sqlite3 sorts all rows. The order of the answer is the same. A group whose result fails stops the query only when it is its turn.
- **`count(*)` alone adds up the cells of the pages.** As in sqlite3, it does not notice a record that is damaged inside. A concurrent transaction writes down that it read the whole table.
- **LIKE compares bytes.** In UTF-8, no character has the bytes of another one inside.
- **Measured,** in ms, middle of 3 runs, with block 12c and sqlite3: `count(*)` of a million rows 10, 106, and 8. Their sum 69, 146, and 35. 10 groups 86, 649, and 179. 100,003 groups 106, 1347, and 174. ORDER BY of 200,000 rows 63, 97, and 63. LIKE 89, 278, and 47. A join without an index 84, 182, and 40.
- **Not covered:** the planner still prices a group in memory as a sort of all rows. With a million groups of one row, the table takes 503 MB, and the sort before took 377.

### 12e: short statements

| File | Owns |
|---|---|
| `src/sql/shape.blood` | `Shape`: a statement without its literals. `Statement.for_all_literals` lists which statements may share a plan |
| `src/exec/known.blood` | The plans that a session keeps, and when they are old |

- **Statements that differ only in their literals share a plan.** A known shape is not even parsed. Before, planning took 57 to 66% of a statement that touches one row.
- **A short list says what may share a plan:** plain columns of one table, UPDATE, and DELETE, with `column = value` joined by AND. For these, the planner does not look at the literal. Everything else is planned each time: ranges, LIMIT, joins, labels of enums, and tables with a partial index. So `EXPLAIN` always shows the plan that runs.
- **A plan is old** when `Pager.schema_version` changes, or when the table has grown enough to change the estimates. A write to `sqlite_stat1` changes the version too.
- **A statement takes the plan out and gives it back only if it worked.** So nothing half-done is used again.
- **A row changes in its place** if the page has room, instead of a delete and an insert. Foreign keys still need the two steps.
- **No sync was taken away.** A commit with a journal makes five, and simulated power losses fail without any one of them. The last one makes it durable that the journal is gone. It takes about 3.9 ms, and sqlite3 does it only with `synchronous = EXTRA`. This is why single commits take 1.3 times as long.
- **Measured,** in ms, middle of 3 runs, with block 12d and sqlite3: 20,000 finds by rowid 112, 322, and 97. By index 175, 392, and 143. 20,000 single UPDATEs 159, 430, and 107. Single DELETEs 211, 476, and 157. INSERT and then a find 137, 296, and 108.

### Block 12 as a whole

Middle times in ms. All programs ran in turn on the same computer.

| Workload | sqlite3 | block 11 | block 12 |
|---|---|---|---|
| 100,000 INSERTs, two indexes | 247 | 2507 | 216 |
| The same, one index UNIQUE | 247 | 2669 | 246 |
| 500 rows per INSERT, two indexes | 303 | 1702 | 146 |
| 100 commits of one INSERT | 1312 | 1681 | 1743 |
| 20,000 single UPDATEs | 107 | 831 | 159 |
| 20,000 finds by rowid | 97 | 530 | 112 |
| Join without an index | 41 | 179 | 91 |
| Sum of a million rows | 35 | 145 | 72 |
| A million rows in 10 groups | 183 | 683 | 88 |
| ORDER BY of 200,000 rows | 66 | 99 | 67 |

## Block 13: many writers without errors

Question: what should a writer do while somebody else writes?

```text
before:  session 1   writes ........ commits
         session 2      refused, although it did nothing wrong
now:     session 1   writes ........ commits, wakes 2
         session 2      stands in line ............... writes ........ commits, wakes 3
```

| Part | What changes |
|---|---|
| 13a | A writer waits for its turn |
| 13b | Single statements of several sessions share a sync, as the commits of `BEGIN CONCURRENT` do |
| 13c | The log has a limit, also if the writers never pause |

### 13a: waiting

| File | Owns |
|---|---|
| `src/txn/turns.blood` | The line of the sessions of one process, and the breaks for other programs. Its first lines say why no two sessions wait for each other forever |
| `src/storage/lock.blood` | `Patience`: how often and how long to ask for a lock that another program holds |
| `tests/compare_waiting.py` | Who waits and who is refused at once, with sqlite3 as the judge |

- **`PRAGMA busy_timeout`** says for how many milliseconds a session waits. It is 0 in `shell`, where all sessions share one thread, and 5,000 in `parallel`.
- **In one process, the sessions stand in line.** The first that asks is the first that writes, and it is woken. Only the first in line asks the system for the lock.
- **Between programs, nobody can wake the other one.** So bqlite asks again after 1, 2, 5, and up to 100 ms, as sqlite3 does.
- **Who has read something may not wait.** With a log, the other commit makes its snapshot old. With a journal, the other one waits until this one stops to read, so both would wait forever. It is refused at once, as in sqlite3.
- **Who waits knows nothing of the file yet.** So after the wait it sees the newest state.
- **The turn ends after the locks are released,** also if the session fails, gives up, or closes. Otherwise all others of the process would be stuck.
- **With a journal, readers stand in line too.** Without that, one commit follows the other so fast that a reader seldom gets in: with 6 writers and 200 ms of patience, 9 of 60 reads were refused, and none with the line.
- **The group of 9b is one member of the line.** New commits join it only while nobody else stands in line. The break of 200 ms after 2 busy seconds now counts for all sessions that wait for each other.
- **Measured:** four sessions with 400 single UPDATEs each. Before, 1,200 to 1,240 of the 1,600 were refused. Now none is, and all of them take 8 seconds with a log and 31 with a journal. One session alone is as fast as before. How long one INSERT took with 16 sessions and a log, in ms:

| | commits per second | middle | 99th percentile | longest |
|---|---|---|---|---|
| bqlite | 199 | 72 | 275 | 276 |
| sqlite3 | 221 | 4 | 1,847 | 3,179 |

  sqlite3 has no line. Whoever has just written usually gets the lock again, and the others sleep. bqlite is fair, and pays for it with its breaks, which cost about a tenth of the commits.
- **Not covered:** each wait for a lock may take the whole time, so a statement with a journal can wait twice as long as the pragma says. A session that never waits makes no break for other programs. A TRUNCATE checkpoint of sqlite3 and a waiting concurrent `COMMIT` can stop each other until one of them gives up.

### 13b: single statements share a sync

```text
session 1   run, append | sync for 1 ................ publish, answer |
session 2                 run, append | wait ............................| sync for 2 and 3 ... |
session 3                               run, append | wait ............................|
```

| File | Owns |
|---|---|
| `src/txn/group.blood` | Who shares a sync, and why nobody hears anything that could still disappear |
| `src/txn/statement_tests.blood` | Statements on top of commits that are not safe yet |

- **With a log, a statement without `BEGIN` runs in the turn of the group.** It begins on the newest state, also if that is not on the disk yet, and adds its pages behind it. Then the next one runs, while the disk still works for the first.
- **It cannot conflict.** Only one statement runs at a time, so nothing that it read gets old. It needs no check of its reads and no second run.
- **It says nothing before everything it saw is safe.** This is also true for an error, and for an UPDATE that found no row: "nothing there" is only right if the DELETE before it survives.
- **If a sync fails, everything built on it falls too,** also the statement that runs at that moment. Each one gets the error of the commit that was lost, whatever it saw or said meanwhile. The session forgets all pages that it knows, because a broken disk can give zeros for them.
- **If the pages of one commit do not fit on the disk, only this commit fails.** In 9b, that ended the whole group.
- **A statement holds no mutex while it runs.** It can take seconds, and those before it still get their answers.
- **Measured,** single INSERTs per second with a log. One sync takes 3.9 ms, so no more than 255 fit into one second:

| Sessions | 1 | 4 | 8 | 16 |
|---|---|---|---|---|
| block 13a | 234 | 209 | 198 | 199 |
| block 13b | 232 | 459 | 914 | 1,844 |
| commits per sync | 1.0 | 2.0 | 3.9 | 7.7 |
| sqlite3 | 241 | 235 | 238 | 235 |

- **Checked:** random orders of three sessions with a failing disk and a power loss, 1,000 random histories, and 150 kills. Every answered commit was left.
- **Not covered:** explicit transactions with `BEGIN` or `BEGIN IMMEDIATE` still sync alone. A `RETURNING` (block 14) must keep its rows until the commit is answered. A session that writes alone without a pause makes no break for other programs.

### 13c: the log has a limit

The log can start again only when three things are true: all of it is copied to the database file, nobody reads it, and no commit in it waits for its sync. With writers that never pause, that moment never came.

```text
frames in the log    ... 998  1,000 | 1,010      1,016 | 2  4  6 ...
session 1            commit, copies the log ....       |
session 2 and 3              commit, commit            |
the group                    nobody new gets in, ends  |
session 4                    stands in line ........... copies the last 16, waits for readers (at most 50 ms), starts the log again
```

| File | Owns |
|---|---|
| `src/storage/checkpoint.blood`, "A log that stays short" | `shorten_log` after a commit, `finish_log` before the next one |
| `src/txn/turns.blood`, "A log that must start again" | When the group must end, and the pause after a reader was in the way |
| `src/storage/wal.blood`, `stop_reading` and `read_same` | How a transaction gives its mark back, and gets its old snapshot again |
| `src/txn/long_log_tests.blood` | Power loss and a failing disk around a log that starts again under a group |

- **Who kept the log long** was measured first: sessions that waited for their shared sync, and concurrent transactions whose `COMMIT` stood in line. Both hold a read mark.
- **A `COMMIT` gives its mark back while it stands in line.** Its changes and the list of what it read are in memory, so it needs no page until its turn. With `busy_timeout = 0` it does so only when it has the turn. A refusal then never costs it the snapshot.
- **If it waited too long, it takes the same snapshot again.** That works only if no checkpoint copied a newer page over an old one, and if the log is still the same. `sqlite3_snapshot_open` has the same two rules. Otherwise the transaction ends, and the message says why.
- **At 1,000 frames, the group ends on purpose.** One session copies the log while the others go on, so only little is left for the moment in which everybody waits.
- **A reader is never pushed out.** If one is in the way for 50 ms, the log grows, and the writers do not try it again for half a second. After it ends, the log starts again, and the file is cut to 2,000 frames.
- **Measured,** 8 sessions that write without a pause, 20,000 commits:

| | largest log, 13b | largest log, 13c |
|---|---|---|
| `INSERT` | 22 MB | 6 MB |
| `BEGIN CONCURRENT` | 90 MB, and growing | 6 MB |

  The commits per second stay the same: 976 with 8 `INSERT` sessions, and 1,979 with 16.
- **Not covered:** with `busy_timeout = 0`, nobody waits for readers, so the log reached 19 MB in a test. After one very large transaction on a busy disk, it took up to 7 seconds until the log was small again. If a program is killed inside `write_snapshot`, others then make exactly as many commits as before and empty the log, and a `COMMIT` stands in line all that time, it can miss a conflict: see `Snapshot.has_same_data`.

## Block 14: everyday SQL

Question: what do people write every day that bqlite still refuses?

| Part | What it adds |
|---|---|
| 14a | `RETURNING`, and `ON CONFLICT ... DO` after an INSERT (UPSERT) |
| 14b | `WITH`, also recursive, and views |
| 14c | `ALTER TABLE` |
| 14d | Functions for dates, text, and numbers |
| 14e | A shell with headers, modes, `.dump`, `.read`, `.import`, and `.timer` |

### 14a: RETURNING and UPSERT

```text
INSERT INTO words VALUES ('hi', 1) ON CONFLICT (word) DO UPDATE SET n = n + excluded.n RETURNING n

new row ('hi', 1)   NOT NULL, types, CHECK   is a key taken?   no    insert ...................... show the row
                                                               yes   update the row that has it .. show the row
```

| File | Owns |
|---|---|
| `src/exec/upsert.blood` | Which unique key a clause means, and the update that replaces the insert |
| `src/exec/change.blood`, "RETURNING" | A query without a table for each changed row |

- **No row is shown before it is safe.** The rows of `RETURNING` wait in memory until `Pager.commit` returns, and are thrown away if it fails. Inside `BEGIN`, they are shown at once.
- **`RETURNING` is a small query.** The changed row is the row of a query around it, so expressions and subqueries work as everywhere. What a subquery reads counts as read in a concurrent transaction.
- **UPSERT is not a second way to insert.** `Writer.change_row` looks for taken keys as always. The clauses only decide in which order, and what happens then. The update goes through `change_row` again, so all rules count.
- **`excluded` is the row that could not be inserted.** In formulas it is an outer row.
- **The word after OR is only for the INSERT.** An update that breaks a rule stops the whole statement, also with `OR IGNORE`, as in sqlite3.
- **Known differences from sqlite3:** without `BEGIN`, a statement that breaks a deferred key shows only the error. sqlite3 shows the rows first, although they are not saved. UPDATE and DELETE return their rows in the order of the rowid. A count of the changing table that stands in a `FROM` inside `RETURNING` is made again for each row, and only once in sqlite3. If a column is not named in the INSERT, `excluded` has its default unconverted, and sqlite3 converts it from the second row on.
- **Not covered:** an alias for the table of an INSERT, `NULLS FIRST` in a target, `SET (a, b) = ...`. An INSERT with such clauses is planned each time.

### 14b: WITH and views

```text
CREATE VIEW adults AS SELECT id, name FROM people WHERE age >= 18
SELECT name FROM adults WHERE id = 5      is planned as      SELECT name FROM people WHERE age >= 18 AND id = 5

WITH RECURSIVE below(id) AS (SELECT 1 UNION ALL SELECT staff.id FROM staff JOIN below ON boss = below.id) SELECT id FROM below

first part --> queue --> take one row out --> the row is part of the answer
                 ^                     |
                 +-- recursive part <--+      the plan starts again for each row, and `below` is only this one row
```

| File | Owns |
|---|---|
| `src/exec/names.blood` | What a name in `FROM` means: a table of `WITH`, a view, or a real table |
| `src/exec/recursion.blood` | The queue behind a recursive `WITH` |
| `src/exec/from.blood`, "The tables" | Flattening: joining the tables of an inner query directly |
| `src/catalog/table.blood` | Views in the list of tables, with the text that `sqlite3` would store |

- **A view, a name of `WITH`, and a query in `FROM` are the same thing:** a query with a name. So all three are flattened by the same code. The columns of the inner query become formulas over its tables, and a condition from outside can use an index inside.
- **What is not flattened:** a query with `DISTINCT`, `GROUP BY`, an aggregate function, `LIMIT`, or `UNION`. It is computed alone, and conditions from outside look at its rows. `sqlite3` moves some conditions into these too.
- **An outer join needs care.** If a computed column comes from a row that is missing, it must be NULL, also for `coalesce(x, 5)`. So such a column checks the rowid of its table first.
- **A name of `WITH` that is read twice runs once** and keeps its rows in memory. `NOT MATERIALIZED` changes this. A view is planned again at each place. Both are as in sqlite3.
- **Only the queue is in memory.** Counting to a million takes no more than counting to ten. `UNION` also remembers every row that was there, and this ends the walk through a circle. `ORDER BY` in the recursive query says which row leaves the queue next, and does not sort the answer.
- **A query in `FROM` that uses nothing of the outer row runs once,** even if the query around it runs again for each row. It keeps its rows until the file changes.
- **The stack has a budget.** Planning calls itself for each part that is inside another one. A chain such as `a OR b OR c` may have 1000 parts, as in sqlite3. Queries and other expressions inside each other share 5.5 of the 8 MB, and what needs more is refused (`MOST_KB` in `src/exec/bind.blood`). A test runs the deepest statements with a stack of 5 MB, so it fails before a user could see a crash.
- **Known differences from sqlite3:** at most 64 queries and views can be inside each other. sqlite3 3.54 gives wrong rows when the recursive table is on the right side of a `LEFT JOIN`.
- **Not covered:** `CREATE TEMP VIEW`, triggers on views.

### 14c: ALTER TABLE

```text
ALTER TABLE people RENAME name TO full_name

list of tables                                                 what happens
CREATE TABLE people(id INTEGER PRIMARY KEY, name TEXT)         name --> full_name
CREATE TABLE pets(name TEXT, owner REFERENCES people)          stays: this is another column
CREATE INDEX i ON people(name) WHERE name <> 'name'            the first two change, the text in quotes stays
CREATE VIEW v AS SELECT p.name FROM people AS p                p.name --> p.full_name

read all texts --> find the positions --> change the texts --> read them all again --> write them, and count the schema change
                                                                  |
                                                                  +-- one makes no sense any more: refuse, nothing is written
```

| File | Owns |
|---|---|
| `src/exec/alter.blood` | What each form changes, and the parts of a `CREATE TABLE` text |
| `src/exec/search.blood` | Where the texts of a file use a table or a column |
| `src/catalog/table.blood` | Writing the list of tables, and `drop_values`: one pass over the rows for `DROP COLUMN` |
| `src/record/record.blood` | `without_value`: a row without one of its values, while the others keep their bytes |

- **The planner finds the names.** Only it knows what a word means: a column of two tables, an alias, a table of `WITH`, or a text in quotes. So each stored statement is planned as if it would run, and the planner notes the positions of the names that it finds (`Planner.search`). There is no second set of rules for names.
- **Texts are changed at positions, not printed again.** So every space, comment, and quote stays, and the file is the one that `sqlite3` would write.
- **What bqlite cannot read, it does not guess.** If a view or a trigger has something unknown and also the name, `ALTER TABLE` is refused. bqlite cannot run triggers, but it reads those of `sqlite3` for this.
- **Only `DROP COLUMN` writes rows.** After `ADD COLUMN` the old rows are too short, and a reader fills in the default. This is why the default of a new column must be constant. A new rule reads the rows once.
- **A row has at least one value.** SQLite takes a cell of less than 4 bytes for damage. If `DROP COLUMN` takes the only value of a short row, the row gets the default of the next column.
- **Known differences from sqlite3 3.54:** three mistakes that SQLite 3.55 does not make either (`excluded` after `RENAME TO`, `SELECT * ... ORDER BY` after `RENAME COLUMN`, and a new column that ends in a comment). An error in a table of `WITH` that nobody reads is an error here.
- **Not covered:** tables that bqlite cannot open, such as those with generated columns or `WITHOUT ROWID`.

### 14d: functions for dates, text, and numbers

```text
date('2026-01-31', '+1 month', 'floor')

read the text      2026-01-31, as year, month, day
'+1 month'         2026-02-31: no such day, 3 days behind the end of the month. As a number of days it is March 3
'floor'            go back these 3 days: February 28
write              '2026-02-28'
```

| File | Owns |
|---|---|
| `src/exec/function.blood` | The table of all functions with how steady each one is, and what a session knows about its last change (`SessionFacts`) |
| `src/exec/date.blood` | The calendar, reading a time, the modifiers, and writing it |
| `src/exec/format.blood` | `printf` |
| `src/exec/math.blood` | Mathematics |
| `tests/compare_functions.py` | Every function with chosen and with random arguments, next to the SQLite of Python |

- **How steady is an answer?** Each function has one of five kinds (`Steadiness`): a hint to the planner, always the same, the same unless a word such as `'now'` is among the arguments, the same within a statement, and another one in each call. Whoever keeps an answer, moves a condition, or puts a call into a rule asks this one place. So an index cannot use `random()`, and `ORDER BY random()` gets a number for each row.
- **`'now'` is found out only when it runs,** as in SQLite. `CHECK (date(x) IS NOT NULL)` is a good rule until somebody inserts the text `'now'`. The plan knows where a call stands (`Spot`), so the function can refuse the word there.
- **The time belongs to the statement.** It is taken once and stands in the plan. A plan that is kept for the next statement gets the new time, or it is not kept.
- **A time is a number of milliseconds** since noon of the first Julian day. But a text such as `2026-02-31` stays a year, a month, and a day until something needs the number, because `'start of month'` must still see February.
- **`likely(x)` disappears when the query is planned.** So `likely(a = 1)` still finds the row by an index.
- **A condition with `random()` is checked once.** `id = abs(random()) % 10` picks one rowid, as in SQLite. Checking the row again would use another number and lose it.
- **3.54 or 3.55:** bqlite follows 3.55, and `sqlite_version()` says so. In two places it follows 3.54: the text `'inf'` is no number in arithmetic, and -0.0 is stored as 0 in columns for whole numbers.
- **Measured:** `strftime('%Y-%m', c)` for 1,000,000 rows takes 0.23 seconds, against 0.13 in sqlite3, and `printf('%05d', n)` 0.17 against 0.05. No other query got slower.
- **Known differences:** the last digit of functions such as `sin` and `log` can differ, because bqlite uses the library of Blood and SQLite that of the system. A value has at most 100,000,000 bytes. `SELECT 1 FROM (SELECT random() AS x) WHERE x = x` finds a row, but in SQLite `x` is another number on each side, and it finds none.
- **Not covered:** functions for JSON and window functions.

### 14e: a shell for people

```text
a line  ->  statement or dot command  ->  rows  ->  Printer (names, row, row, ..., end)  ->  screen, .output file, or parallel
```

| File in `src/shell/` | Owns |
|---|---|
| `shell.blood` | Where lines come from, where answers and errors go |
| `commands.blood` | The table of all dot commands, and `.help`, which prints that table |
| `statement.blood` | Running one statement in its transaction |
| `sessions.blood` | The sessions, and a file that does not exist yet |
| `modes.blood`, `grid.blood`, `width.blood` | How rows look |
| `dump.blood`, `import.blood` | `.dump` and `.import` |
| `mark.blood`, `parallel.blood` | The mark under an error, and `bqlite parallel` |

- **A person and a program get different defaults.** If the input is a terminal, there are a greeting, a prompt, tables, and marks under errors. A pipe or an argument gets the plain lines of sqlite3, so scripts keep working.
- **A typing mistake leaves no file.** Until the first statement that writes, the shell works on an empty database in a temporary file without a name. The statement also runs there first, so a wrong one makes no file either.
- **A mode sees one row at a time.** Only `box`, `table`, `column`, and `markdown` keep all rows, because the first line needs the width of the last value.
- **Widths of characters** are those of sqlite3, with its table of ranges and its few mistakes, so that the lines are equal.
- **A dump reads one snapshot,** and looks complete only if it is: with an error in it, it ends with `ROLLBACK`. Views and indexes come after the rows.
- **bqlite's types need labels in a dump.** The file stores `s <> 2`, so that sqlite3 can check it, and the dump writes `s <> 'large'` again. The planner finds these numbers, as it found the labels when the table was made.
- **`.import` is one transaction.** A line that breaks a rule is left out and reported, as in sqlite3.
- **Better than sqlite3 where that loses data:** an infinite number is `1e999` in a dump, a text with a zero byte is a `CAST`, and a comment without an end cannot swallow what comes after it.
- **Measured:** 1,000,000 rows in `list` take 1.4 times as long as in sqlite3, and in `csv` 1.3 times.
- **Not covered:** loading a dump with triggers or `AUTOINCREMENT`; dumping tables `WITHOUT ROWID`, generated columns, and virtual tables, which the dump says; colors, a history, and editing a line (`rlwrap` does this).

## Block 15: full-text search

Question: how does a search box find a word in a million texts without reading them, also in Chinese?

```sql
CREATE FULLTEXT INDEX posts_search ON posts(title, body);
SELECT id, highlight(posts, 1, '[', ']') FROM posts WHERE posts MATCH '北京 weather' ORDER BY rank LIMIT 10;
```

| Part | What it adds |
|---|---|
| 15a | Cutting a text into words, and an index of these words that is always right |
| 15b | `MATCH` with words, phrases, `AND`, `OR`, `NOT`, prefixes, and columns |
| 15c | `ORDER BY rank`, `highlight`, and `snippet` |

- **The index is upside down:** a book has pages with words on them, and its index has words with pages behind them. Each entry says: this word stands in this row, at these places.
- **`MATCH` is a condition like any other.** It has a meaning for one row alone, so it gives the same rows with and without the index. The index only makes it fast.
- **Chinese and Japanese have no spaces.** A run of such characters is cut into all pairs of neighbors: 北京天气 is 北京, 京天, 天气. A search for 天气 finds it, and no dictionary is needed.
- **No virtual tables.** SQLite's FTS5 is a table of its own that triggers must keep up to date. Here it is an index of an ordinary table, and the one place that changes rows keeps it right. The queries and functions have the names and the meaning of FTS5, so FTS5 is the judge.
- **sqlite3 can still open and change the file.** It sees ordinary tables, and three triggers that mark the index as old when sqlite3 changes a row. bqlite then reads the table until `REINDEX`, and does not give wrong answers.

### 15a: an index of words

```text
posts    7 | 'It rains.' | '我们明天去北京。 Rain'

s_words  it | 7 | 0      rain | 7 | in the second column at 7     rains | 7 | 1     们明 | 7 | ...     (word, row, places), in this order
s_docs   7 | 2, 8        how many words each column has: for the ranking of 15c
s_state  pairs1 | 0      by which rules the words were cut, and whether the index is old
```

| File | Owns |
|---|---|
| `src/search/cut.blood` | `Words.cut`: a text into words, by the rules `pairs1` |
| `src/search/characters.blood` | What each character means for a word. `tests/make_word_table.py` made it from Unicode 17 |
| `src/catalog/fulltext.blood` | The six parts in the file: finding, making, and removing them |
| `src/exec/fulltext.blood` | Which words a changed row loses and gets, and filling a new index |
| `src/storage/index_tree.blood` | An entry can now have something behind its rowid: the places |

- **The rules for cutting never change under their name.** A `DELETE` cuts the old text again to find the words that it must remove. With other rules, some words would stay forever.
- **An `UPDATE` writes only the words that differ.** The words of the old and of the new row are sorted and read side by side.
- **sqlite3 cannot make the index wrong without a sign.** It knows nothing of the words, but it runs the triggers, and they set `old` to 1. bqlite knows these three triggers by their exact text, does not run them, and keeps the index itself.
- **The update trigger is also the only record of the table and its columns,** because sqlite3 changes the names in a trigger when somebody renames them, and would not do it anywhere else.
- **The table needs an `INTEGER PRIMARY KEY`.** Without one, `VACUUM` of sqlite3 gives the rows other numbers, and starts no trigger.
- **No counter of all rows.** Every transaction would change it, so no two concurrent ones could commit. The ranking will count in `s_docs`.
- **The last character of a run is a word alone.** So a search for one character needs only the words that start with it.
- **Measured,** 100,000 rows of about 60 words, next to FTS5: building the index takes 1.3 times as long, inserting rows in one transaction 1.2 times, with one commit each 1.7 times, deleting 1.4 times, and updating one word a quarter. The file has 152 MB, and with FTS5 89 MB: FTS5 packs all rows of a word into one entry, and here each has its own.
- **Not covered:** if `REPLACE` of sqlite3 deletes another row, it starts no trigger, unless `PRAGMA recursive_triggers` is on, and the index keeps the words of the deleted row. The next change of this row by bqlite can notice it, and `REINDEX` repairs it. `CREATE FULLTEXT INDEX` keeps all words and places in memory. Columns of an enum are refused. A line break inside a Chinese text parts words.

### 15b: MATCH

```text
heavy rain NOT snow        All( heavy, rain ) without snow
天气预报                    the phrase  天气 气预 预报

weather   2  5  9  ...  7000               weather AND rain: rain says 9, so weather jumps to 9, and so on
rain      9  7000                          the short list decides how much of the long one is read
```

| File | Owns |
|---|---|
| `src/search/query.blood` | `read_word_query`: a text into a `WordQuery`. `WordQuery.finds`: whether the words of one row fulfil it |
| `src/search/rows.blood` | `WordQuery.rows`: the same rows out of the index |
| `src/storage/word_cursor.blood` | The entries of one word, in the order of the rowids, with jumps |
| `src/exec/match.blood` | What the left side of `MATCH` means, and its value for one row |
| `src/exec/word_scan.blood` | When a query uses the index, and what `EXPLAIN` says |

- **`MATCH` is a condition about one row,** and the index only makes it fast. So it works inside `CASE`, `OR`, and joins, and `NOT INDEXED` gives the same rows. The tests compare the two ways.
- **Every part of a query answers one question:** which is your first row that is not before this one? `AND` asks its parts in turn until all name the same row. The rows come out in the order of the rowid, so `ORDER BY id LIMIT 10` stops after ten, also backward.
- **A jump costs about 20 steps,** so a list first tries 4 steps. In the measurement, a rare word `AND` a word of 98,272 rows takes 0.06 ms, and the common word alone 4.9 ms.
- **A run of characters without spaces is a phrase of pairs.** Its last character is not looked up, because in a longer text it starts another pair. It keeps its position for the word after it. One character alone is a prefix search.
- **The planner guesses that a search finds 1 row of 100.** Nothing in the file says how often a word occurs. A limit for the rowid makes the search smaller, and `id = 5` is cheaper than the index.
- **An index that is old, not whole, or cut by other rules is not used.** The query is slow and right, and `EXPLAIN` names the reason and the remedy.
- **A concurrent transaction writes down each piece of a list that it read,** also where nothing was. Another one that adds a row with this word then conflicts with it.
- **Refused in `CHECK`, `DEFAULT`, domains, and the `WHERE` of an index:** sqlite3 cannot compute it, and could then not change the table at all.
- **Measured,** 100,000 rows next to FTS5: one common word takes 0.45 times as long, two 0.66, a phrase 1.1, one column 1.2, `NOT` 1.2, and `count(*)` 1.9 times, because here each row of a word has its own entry. A rare word takes 0.025 ms, and 271 ms without the index.
- **Not covered:** `NEAR` and `^`. A prefix reads all entries of its words before the first row comes. If a table with `posts MATCH` in a view gets the name of one of its columns, or a column gets the name of the table, the view then searches only this column: a column comes before a table. `RENAME COLUMN` refuses a column that a view names in a filter inside the query. sqlite3 refuses `ALTER TABLE` in a file where a view has `posts MATCH`, because for it `posts` is no column.

### 15c: rank, highlight, and snippet

```text
            s_docs: words in each row        s_words: rows with `rain`, and how often
            1:4  2:7  3:2  4:3  ...          2:1  4:2  9:1
                     \                        /
                      rank of 2, 4, 9, ...          a heap gives the smallest number first
                              |
                      4  9  2   the table is read only for the rows that somebody asks for
```

| File | Owns |
|---|---|
| `src/search/rank.blood` | The formula BM25, which phrases count in a row, and how often each row has them |
| `src/search/marks.blood` | Where phrases stand in the bytes of a text, the marks, and the best piece for `snippet` |
| `src/exec/search_names.blood` | Which searches `rank`, `bm25`, `highlight`, and `snippet` belong to |
| `src/exec/rank.blood` | The numbers about all rows, how long a session keeps them, and the scan with the best rows first |
| `src/exec/marks.blood` | `highlight` and `snippet` for one row |

- **The names belong to the searches between the ANDs** of `WHERE` or `ON` in the same query, and not to a plan. So the values are the same with an index, without one, and with an old one. After `OR`, a row can be there without the search, and then nobody could say how well it fits: this is refused.
- **`rank` is a name like `rowid`:** a column or an alias with this name comes first. Rows with the same rank come in the order of the rowid.
- **The number is that of FTS5** within 1e-12. Like there, a phrase counts only if the part of the query around it is fulfilled. In one thing it differs: after `title MATCH 'rain'` only the length of the title counts, because an index must not change the value.
- **The scan with the best rows first** computes the rank of each found row from two lists, without the table. The rows of the table are read one after another as the step above asks for them, so `LIMIT 10` needs to tell the scan nothing.
- **A session keeps the lengths of all texts,** because a pass over `s_docs` with 100,000 rows takes 2 ms. The numbers are right as long as `Pager.schema_version` is the same and this session did not touch `s_docs`. The file has no counter of all rows: every transaction would change it, so no two concurrent ones could commit.
- **In a concurrent transaction, `rank` reads the length of every row,** and forgets what the session kept from before. So it conflicts with each change of an indexed text by somebody else. `highlight` and `snippet` read only their row.
- **`UPDATE posts SET title = title || rank`** computes the ranks of all rows before it changes the first one.
- **Marks are decided by bytes, not by words.** 京天 and 天气 are two words of the index, but share a character in 北京天气, so they get one pair of marks. A search for one character finds a pair and marks only that character.
- **Measured,** 100,000 rows next to FTS5: the ten best rows of a word in most rows take 7.8 ms, 0.07 times as long. Two such words take 0.12 times, a phrase 0.32, and a rare word 0.57 times as long. `highlight` of 1,000 texts of 2,000 words takes 1.13 times as long. The first `rank` of a session takes 2.8 ms, and FTS5 needs 1.0 ms, because FTS5 keeps the totals in the file.
- **Not covered:** the words of the marks are cut again from the text, so `highlight` of long texts takes as long as cutting them. After any change of the index, the next `rank` reads `s_docs` again.

## Block 16: backup and restore

Question: how do you copy a database that never stands still, and how do you know that the copy is good?

```text
bqlite shop.db "PRAGMA integrity_check"                      is every page, row, and index entry right?
bqlite shop.db ".backup monday.db"                           one state, while others write
bqlite archive shop.db ./archive                             every commit from now on
bqlite restore ./archive shop-new.db --time '2026-12-30 14:59:00'     the state just before the wrong DELETE
```

| Part | What it adds |
|---|---|
| 16a | `PRAGMA integrity_check`: is the whole file right |
| 16b | A backup of one state while others write, and logs that nobody can mix up |
| 16c | A copy of every commit in a folder, and restoring any of them |
| 16d | An archive that does not grow for ever: new complete copies, and `--keep 7d` |

- **A copy that nobody checked is no backup.** So the check comes first, and backup and restore use it.
- **The log already has every commit** as whole pages, in order, with checksums. To keep a copy of it is to keep the history.
- **Nothing is ever overwritten.** A backup or a restored file is written under another name, made safe, checked, and only then gets its name. If that name exists, it is refused.
- **The target is a folder.** Copying it to another computer is the work of other programs.

### 16a: PRAGMA integrity_check

```text
posts:   row 7 'rain'    row 8 'sun'       should have:  hash(rain, 7) + hash(sun, 8)
index:   'rain', 7       'sun', 9          has:          hash(rain, 7) + hash(sun, 9)       the difference is not 0
```

| File | Owns |
|---|---|
| `src/storage/check.blood` | Pages: each one has exactly one use, trees, overflow pages, the list of free pages, pointer maps |
| `src/exec/check.blood` | Records: the list of tables, rows and their rules, indexes against their tables, full-text words |
| `src/storage/page.blood`, `layout_problem` | What must be true of the free space in a page. Only the check asks for it |
| `tests/compare_check.py` | Damages files, and asks sqlite3 for its verdict |

- **One bit for each page.** The check goes through the list of free pages and all trees. A bit that is set already is a page with two uses, and a page without a bit is lost. This also ends every circle.
- **An index is compared by sums.** To look up each row in each index is a random read for each entry. The check goes through the table once and through each index once, and adds up hashes. The order does not matter, and an entry that is there twice counts twice. The sum has 1,024 parts. If one is wrong, a second pass keeps only the entries of the wrong parts, and names the rows.
- **It is an ordinary reader.** It sees one snapshot and its own changes, and takes no write lock. In `BEGIN CONCURRENT`, the answer `ok` counts no row as read, because no commit breaks the file. After a problem all rows count, because the next commit could repair it.
- **`ok` means that everything was checked.** If bqlite does not understand a table, such as one `WITHOUT ROWID`, it checks the pages, and then ends with an error that names the table.
- **Full-text indexes:** only bqlite knows which words must be in them. An old index is no problem, because `REINDEX` makes it new.
- **Measured:** 1,000,000 rows with 2 indexes take 0.24 seconds, and 1.9 seconds in sqlite3. Reading and copying pages takes most of it.
- **sqlite3 judges the verdict.** In about 3% of the damaged files the two disagree on purpose. `tests/compare_check.py` lists each reason and counts it. For example, with a view in the file, sqlite3 can skip the free pages.
- **Not covered:** the rules of domains and enums are not in the `CREATE TABLE`, so neither program checks them here. Damaged SQL of a view or a trigger is not reported. Pages that the session has in its memory are not read from the disk again.

### 16b: .backup, and the salts of a log

```text
monday.db-unfinished-1    all pages of one snapshot, sync, check of 16a
monday.db                 a second name (hard link) for the same file: the system refuses it if the name exists
                          remove the first name, sync the folder, and only then say that it is done
```

| File | Owns |
|---|---|
| `src/exec/backup.blood` | The copy, and its way from the first name to the last one |
| `src/storage/wal_index.blood`, `Salts` | Which log a frame belongs to |
| `tests/compare_backup.py` | Backups beside eight writers and sqlite3, damaged sources, 30 kills |

- **The backup is an ordinary reader.** With a log, it stops nobody. But the log cannot start again before all pages are copied, so it grows for that long. The sync and the check come after that, without the lock. With a journal, commits wait for the copying.
- **A page comes from the log if the snapshot finds it there, and from the file otherwise.** A checkpoint may write into the file meanwhile, but only pages that this snapshot finds in the log. So 1 MB can be read at once, and the pages from the log go over it. The cache is not used.
- **`rename` would overwrite, and `link` does not.** That is why the file has two names for a moment.
- **The copy keeps the journal mode of the source**, as in sqlite3. So a program that opens it makes a log beside it.
- **No `.restore`.** In sqlite3 it overwrites the open database. Here a backup is a database: open it or copy it.
- **Two random salts for each new log.** When a log starts again, the first one grows by 1 and the second one is random. Until now they began at 0. If a log was deleted and another one began, both could have the same salts, and frames of the old log could fit into the new one.
- **Measured:** 1,000,000 rows with 2 indexes take 0.28 seconds with the check, and 2.2 seconds in sqlite3. A file of 358 MB needs 28 MB of log while eight sessions write. The memory stays at 8 MB.
- **Not covered:** a file system without hard links refuses the backup, but only after the copy. A killed backup leaves its unfinished file, and nobody removes it.

### 16c: every commit in a folder

```text
archive/000001.db     commit 1, a complete copy. It is an ordinary database
archive/000002.log    commits 2 to 940:  | header | record | record | ...     a record has the frames of the log as they are
archive/000003.log    commits 941 to 1200, because the archiver was started again and could go on
archive/000004.db     commit 1201, because it could not go on: commits can be missing before it
```

| File | Owns |
|---|---|
| `src/archive/format.blood` | Headers, records, and their chain of hashes. Which bad bytes are damage, and which are only a torn end |
| `src/archive/folder.blood` | All files together: runs without a gap |
| `src/archive/archiver.blood` | Follows the log, and starts it again |
| `src/archive/restore.blood`, `history.blood`, `commands.blood` | Finding and writing a commit, and what the user sees |
| `tests/compare_archive.py` | Every commit against sqlite3, kills, what happens while no archiver runs, more than 400 kinds of damage |

- **The log is already the history.** Each commit is a few whole pages with checksums. The archiver copies them every 0.1 seconds. To restore commit N: take the complete copy before it, and write the pages of all commits up to N over it.
- **First the log is synced, then the archive.** Otherwise the archive could have a commit that the database loses in a power failure.
- **The archiver holds a read mark all the time**, so nobody can start the log again before everything is copied. But then the log would grow for ever. So the archiver starts it again itself, with the write lock. It first writes the salts of the next log into the archive. After a crash, the database has the old log or the new one, and the archive knows both.
- **Never guess.** After a restart, the archiver goes on only if the salts are the same and the last archived frame is there with the same sum. That sum depends on every frame before it. In any other case it makes a new complete copy and says why.
- **Each hash includes the one before it.** So a missing, changed, or exchanged file is found. A half record at the end is normal after a crash. It is damage if a later record says that the file was safe behind it.
- **The number of a commit belongs to the archive**, and its time is when the archiver saw it.
- **Two old bugs came out here.** When a log started again, the file was made shorter before its new header was written, and the number "already copied" was reset after the new state. If the program was killed between these steps, old data came back, or later commits were lost. The order is now the other way round.
- **Measured by the tests:** an archiver costs up to 8% of the commits per second. With 4 or 16 writers, the slowest 1% of the commits take about 60 ms and not 20.
- **Not covered:** nobody can tell if the newest `.log` was removed.

### 16d: an archive that does not grow for ever

```text
000004.first   000004.db  000005.log   000006.db  000007.log   000008.db  000009.log
     |             |                       |
     |             commit 1201             commit 3400, a copy of the state where 000005.log ends: nothing is missing before it
     empty. The archive begins with 000004.db, and nobody needs the files before it
```

- **A new complete copy comes when the `.log` files after the last one are larger than the database**, and at least 16 MB. So a restore never reads much more than twice the database, and old files can go.
- **The format did not change.** The first record of a `.log` has the commit where the file starts. If that is the commit where the last one ended, nothing is missing. After a gap, it is the next number.
- **`--keep 7d` removes what is before the last copy that the 7 days need.** The archiver first reads this copy and checks its hash. Then it writes the empty `.first` file and syncs the folder, and only then the old files go. If it is stopped in between, the rest does not count, and the next start removes it. A file that somebody else removed is still damage.
- **The clock can be wrong.** So the newest two copies and all commits after them stay, whatever it says.
- **A copy in the middle of a run is never the only way.** If it is damaged, `restore` takes an older one and more of the `.log` files. If the database is damaged, there is no new copy, and the archiver says so and goes on.
- **There is no `verify`.** `history` reads every byte and compares every hash, and each copy passed the check of 16a before it got its name.
- **An old bug came out here:** the last record of a `.log` was not synced before the next file named it as the end. After a power loss, that looked like damage.
- **Measured** with a database of 40 MB: a copy takes 0.07 to 0.14 seconds. Writers do not wait for it: the longest commit took 37 ms during the copies, and 47 ms at other times.
- **Not covered:** while a copy is made, new commits are only in the database. If the clock was ahead and is then corrected, commits with a time in the future stay until that time is over.

## Block 17: changes and jobs

Goal: a program can react to a change without asking all the time, and work that must happen later is kept in the database, next to its data.

```text
bqlite watch shop.db orders          prints each row of orders that a commit inserts, updates, or deletes, whoever made the commit
bqlite jobs work shop.db mail ./send-mail      runs ./send-mail for each job of the queue "mail"
```

| Part | What it adds |
|---|---|
| 17a | `watch`: the changed rows of each commit |
| 17b | `jobs`: a queue in an ordinary table, with retries, and exactly once for work inside the database |

- **The log already says what changed**, as pages. `watch` compares the table before and after a commit, and reads only the pages that the commit wrote. So it needs no trigger, writers do nothing extra, and it also sees the commits of `sqlite3`.
- **A change is a hint, and the table is the truth.** What happens while nobody watches is not reported later.
- **The queue is a plain table.** `sqlite3` can read it, and a job can be added in the same transaction as the data that it belongs to.

### 17a: which rows a commit changed

```text
before:   root - 4 5 6 7        after:   root - 4 5 9 6 7        the commit wrote root, 5, and 9
                                                                 so 4, 6, and 7 are the same, and nobody reads them
```

| File | Owns |
|---|---|
| `src/watch/commits.blood` | Which commits are new in the log, and going from one to the next |
| `src/watch/compare.blood` | Two trees side by side: the rows that differ |
| `src/watch/long_rows.blood` | Long values that changed without a change of their row |
| `src/watch/watcher.blood` | One look after the other, and tables that come, change, and go |
| `src/watch/lines.blood`, `commands.blood` | What the user sees |

- **Hand over hand.** The watcher always holds the state that it reported last. It begins to read the new state before it lets go of the old one. So nobody can start the log again between the two, and no commit is missed.
- **Two readers walk the two trees from left to right.** If both stand in front of the same page, and the commit did not write it, both step over it. The other rows are compared by their rowid. Each side has one leaf page in memory. A row that only moved to another page has the same bytes, so `VACUUM` has no lines.
- **A long value can change without its row.** sqlite3 writes a value of the same length into the same overflow pages. When that happens for the first time in a table, the watcher finds out once which row has which overflow page.
- **The watcher must not keep the log.** sqlite3 copies the log only up to the oldest reader, and the watcher is one commit behind at that moment. So if the log is long, the watcher copies the rest itself.
- **Measured:** a line comes about 70 ms after the commit, and 115 ms at most. In a table with 1,000,000 rows, a commit of one row costs 1 ms of CPU. To read the whole table takes 78 ms.
- **Not covered:** next to eight sessions that never pause, the log grew to 77 to 91 MB, and not to 5. An archiver has the same effect. Next to a sqlite3 that never pauses, it grows until it does.

### 17b: a queue in a plain table

```text
waiting ---- take ----> running ---- done ----> the row is deleted
   ^                       |
   +------- failed --------+---- the 20th try failed ----> dead ---- retry ----> waiting
```

| File | Owns |
|---|---|
| `src/jobs/queue.blood` | The table `jobs`, and every change of a job. Each one is a short transaction |
| `src/jobs/worker.blood` | Threads, the program, holding a job while it runs, and Ctrl-C |
| `src/jobs/commands.blood` | Arguments, and what the user sees |
| `tests/compare_jobs.py` | 20 kills with a log and with a journal, slow and failing programs |

- **A worker has no lock while its program runs.** That can take minutes. It only writes into the row who holds the job, and until when. If the worker is killed, this time ends, and another one takes the job.
- **`due` always answers one question:** from when on may a worker take this job? For a running job, that is the end of its hold. So one index is enough for new jobs, delays, retries, and workers that are gone.
- **The end counts only if the worker still holds the job.** Otherwise it writes nothing.
- **At least once, or exactly once.** Nobody can send a mail and commit in one step, so a program can run twice. But with `--sql`, its output and the end of the job are one transaction. However often the program runs, its SQL counts once.
- **Nobody asks the table again and again.** A worker without a job looks at the number of commits every 100 ms, and reads the table only if there is a new one.
- **Measured:** one worker does about 80 jobs per second with the program `true`, and about 55 with `--sql`. It starts a program at most 270 ms after a commit of sqlite3.
- **Not covered:** a program that hangs holds its job for as long as it runs. If only the worker is killed, its program goes on.
