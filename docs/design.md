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
| `src/storage/` | The file: header, pages, reading and writing them. Later: the journal, the page cache, the B-tree |
| `src/record/` | Values and rows as bytes |
| `src/catalog/` | Which tables exist, and the operations on them |
| `src/sql/`, `src/exec/` | Added in block 5: the parser, and the operators that run a query |
| `src/txn/` | Added in block 9: transactions and row versions |
| `tests/` | Checks against real databases. Unit tests are next to the code, in `*_tests.blood` |
| `tools/` | The pinned Blood release |

## Blocks

Done: block 1.

1. One-page file. 2. One table. 3. Atomic commit. 4. B-tree. 5. SQL and executor. 6. Types and constraints.
7. Secondary indexes. 8. WAL. 9. MVCC. 10. Statistics and hash joins. 11. User-defined types.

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
