"""Damages a small file in many ways, and compares what bqlite answers with what the version at the tag block-11 answers.

Run from the repository root:
    python3 -I tests/damage_pages.py           each byte of each page with 2 other values, and 5,000 random pairs of bytes
    python3 -I tests/damage_pages.py --all     each byte with all 255 other values, and 200,000 pairs

It exits with 1 at the first difference. Only one is allowed: this version may refuse a change for a reason in REFUSED_NOW, where
the old one wrote more damage into the file. What it reads must be the same there too. It needs git, to get the old version. The answers are rows or the reason of a refusal,
for reading the file, reading it again, and changing it: see src/storage/damage_tests.blood.
"""

import concurrent.futures
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
OLD = "block-11"
TESTS = "src/storage/damage_tests.blood"
# A line has the four answers of reading in brackets, and then what the change gave.
REFUSED_NOW = re.compile(r"(.*?\] )the file is damaged: (page \d+ is in use, but it is also in the list of free pages|two children of a table end with rowid -?\d+)\n")


def answers_of(checkout, folder):
    """Runs the unit test that writes down all answers, and returns the files."""
    folder.mkdir()
    environment = {**os.environ, "BQLITE_DAMAGE": str(folder), "BLOOD_NO_VERDICT_CACHE": "1", "BLOOD_TEST_TIMEOUT_MS": "3600000"}
    if "--all" in sys.argv:
        environment["BQLITE_DAMAGE_ALL"] = "1"
    done = subprocess.run(["tools/blood", "test", "--release", "bqlite.all damage"], cwd=checkout, env=environment, capture_output=True, text=True)
    if done.returncode:
        sys.exit(f"the unit test failed in {checkout}:\n{done.stdout}{done.stderr}")
    return sorted(folder.iterdir())


def main():
    began = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="bqlite-damage-") as path:
        folder = pathlib.Path(path)
        copies = {}
        for name in ("old", "new"):
            copies[name] = folder / name
            copies[name].mkdir()
            (copies[name] / ".toolchain").symlink_to((ROOT / ".toolchain").resolve())
        archive = subprocess.run(["git", "archive", OLD], cwd=ROOT, check=True, capture_output=True).stdout
        subprocess.run(["tar", "-x", "-C", copies["old"]], input=archive, check=True)
        for part in ("src", "tools"):
            shutil.copytree(ROOT / part, copies["new"] / part)
        shutil.copy(ROOT / "package.blood", copies["new"])
        # Both versions run the same test, the one of today.
        shutil.copy(ROOT / TESTS, copies["old"] / TESTS)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            old, new = pool.map(lambda name: answers_of(copies[name], folder / f"answers-{name}"), copies)
        count = refused = only_now = 0
        if [file.name for file in old] != [file.name for file in new] or len(old) < 10:
            sys.exit(f"the two versions wrote other files: {old} {new}")
        for ours, theirs in zip(new, old):
            if ours.name == "file.db":
                if ours.read_bytes() != theirs.read_bytes():
                    sys.exit("the two versions make another file from the same rows, so their answers cannot be compared")
                continue
            with ours.open() as now, theirs.open() as before:
                for line, wanted in zip(now, before, strict=True):
                    if line != wanted:
                        now_refused = REFUSED_NOW.fullmatch(line)
                        if now_refused and wanted.startswith(now_refused[1]):
                            only_now += 1
                            continue
                        sys.exit(f"DIFFERENCE in {ours.stem}:\n  {OLD}: {wanted}  now:      {line}")
                    count += 1
                    refused += "damaged" in line
        if not 0.1 < refused / count < 0.9:
            sys.exit(f"{refused} of {count} files refused: this damage does not test much")
    print(f"{count:,} damaged files give the same answers as at {OLD}, and {refused:,} of them refuse something. {only_now:,} others are refused only now ({time.monotonic() - began:.0f} s)")


if __name__ == "__main__":
    main()
