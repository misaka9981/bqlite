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
tools/blood check && tools/blood lint
tools/blood test                       # unit tests and simulated power losses
python3 -I tests/compare_sqlite.py     # both programs read and write the same rows
python3 -I tests/compare_recovery.py   # both programs repair and share files alike
```
