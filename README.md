# bqlite

An embedded SQL database written in [Blood](https://blood-lang.org/). It runs inside your program, with no server, and keeps everything in one file.

- **File format:** SQLite's. The real `sqlite3` reads bqlite's files, and the tests use it as the judge.
- **Power loss:** a change is done completely or not at all, and a finished change survives. Tests cut the power on a simulated disk to check this.
- **Status:** a learning project, built one block at a time. [docs/design.md](docs/design.md) lists the blocks and their limits. Do not keep important data in it.

## Try it

It needs macOS on Apple silicon.

```sh
tools/fetch-blood                      # once: download the pinned Blood release
tools/blood run -- create . school.db
tools/blood run -- shell school.db     # then type: help
```

## Test it

```sh
tools/test-all    # everything below, in about a minute
```

`tests/compare_parser.py` needs the public sqllogictest files, which are not in this repository. Without them it stops and says where to get them.

It runs `tools/blood check`, `lint`, and `test` (unit tests and simulated power losses). Then it runs the scripts that compare bqlite with the real `sqlite3`:

| Script | Compares |
|---|---|
| `tests/compare_sqlite.py` | Both programs read and write the same rows |
| `tests/compare_tree.py` | The same for tables of many pages, up to a million rows. It also prints how many pages a search and a scan read |
| `tests/compare_long_rows.py` | The same for rows longer than a page, and for pages used again |
| `tests/compare_parser.py` | Both read the same SQL the same way: 154,705 public queries, random expressions, and broken texts |
| `tests/compare_recovery.py` | Both programs repair and share files alike |
