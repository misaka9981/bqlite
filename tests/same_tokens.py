"""Compares how this version and the one at the tag block-14d split SQL into tokens and statements, and what they read in it.

Run from the repository root: python3 -I tests/same_tokens.py

The texts are all public queries, some of them with several statements in one text, and 200,000 broken texts. For each one,
both versions write down the tokens (see src/sql/same_tokens_tests.blood) and what `bqlite parse` prints: the statements, or
the error with its place. It exits with 1 at the first difference, unless the old version did not support the statement. It needs
git, to get the old version.
"""

import concurrent.futures
import os
import pathlib
import random
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import compare_parser
import programs
from programs import check

OLD = "block-14d"
BROKEN = 200_000


def all_texts():
    texts = []
    rng = random.Random("same tokens")
    for path in programs.public_files():
        queries = [sql for _, sql in compare_parser.read_public(path)]
        texts += queries
        # Several statements in one text, with comments between them.
        texts += [rng.choice([";\n", "; -- a comment;\n", ";;/* ; */ "]).join(queries[at : at + 5]) + rng.choice(["", ";", " ; "]) for at in range(0, min(len(queries), 500), 5)]
    texts.append("CREATE TRIGGER r INSERT ON t BEGIN DELETE FROM a; SELECT 1; END; EXPLAIN QUERY PLAN CREATE TEMP TRIGGER r BEGIN END; END; SELECT 1")
    originals = compare_parser.cases(compare_parser.GOOD) * 100 + texts
    texts += [compare_parser.broken(rng, rng.choice(originals)[:3000]) for _ in range(BROKEN)]
    # A zero byte separates the texts in the file.
    return [text.replace("\0", "") for text in texts]


def answers_of(checkout, texts):
    """What this version finds in each text."""
    folder = checkout / "tokens"
    folder.mkdir()
    (folder / "texts").write_text("\0".join(texts), newline="")
    environment = {**os.environ, "BQLITE_TOKENS": str(folder), "BLOOD_NO_VERDICT_CACHE": "1", "BLOOD_TEST_TIMEOUT_MS": "600000"}
    for command in (["test", "--release", "bqlite.all tokens"], ["build", "--release", "-o", str(folder / "bqlite")]):
        done = subprocess.run(["tools/blood", *command], cwd=checkout, env=environment, capture_output=True, text=True)
        check(done.returncode == 0, f"tools/blood {command[0]} failed in {checkout}", done.stdout, done.stderr)
    tokens = (folder / "tokens").read_text().split("\n")
    check(len(tokens) == len(texts), f"{len(texts)} texts gave {len(tokens)} lists of tokens")
    return tokens, compare_parser.parse(str(folder / "bqlite"), texts)


def main():
    began = time.monotonic()
    texts = all_texts()
    with tempfile.TemporaryDirectory(prefix="bqlite-tokens-") as path:
        copies = programs.old_and_new(pathlib.Path(path), OLD, "src/sql/same_tokens_tests.blood")
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            old, new = pool.map(lambda copy: answers_of(copy, texts), copies)
    errors = 0
    for text, *before, tokens, read in zip(texts, *old, *new):
        # The old version did not know this statement yet, so its message does not name it.
        read = read.replace("TABLE, INDEX, FULLTEXT INDEX, VIEW", "TABLE, INDEX, VIEW")
        # What the old version did not support can have a meaning now, but its tokens are the same.
        if "bqlite does not support" in before[1]:
            before[1] = read
        check(before == [tokens, read], f"this version reads a text differently than {OLD}", repr(text), *before, tokens, read)
        errors += "error: " in read
    check(0.1 < errors / BROKEN < 0.9, f"{errors} texts gave an error: they do not test much")
    print(f"{len(texts):,} texts have the same tokens and the same meaning as at {OLD}, and {errors:,} of them have an error ({time.monotonic() - began:.0f} s)")


if __name__ == "__main__":
    main()
