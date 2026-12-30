"""Calls every function with random and with chosen arguments in bqlite and in the SQLite of Python, and compares the values, their
types, and what is refused. Exits with 1 at the first difference.

The arguments are constants, columns, or other calls: numbers at the edges, texts that are half a number, blobs, times that exist
only on paper, and formats with every flag. Each kind of call must happen, and must give more than NULL. The functions for the time
now, for chance, and about the session have no fixed answer, so they are checked by what must be true for them.

Run from the repository root: python3 -I tests/compare_functions.py [--full]
"""

import collections
import concurrent.futures
import math
import os
import pathlib
import random
import re
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import programs
from programs import check

FULL = "--full" in sys.argv
SEEDS = 400 if FULL else 24
CALLS = 1500
# Each group of calls runs in one of these zones. Summer time comes by one hour, by half an hour, in January, and never.
ZONES = ["America/New_York", "Europe/Berlin", "Australia/Lord_Howe", "UTC", "Asia/Kolkata", "America/Sao_Paulo"]

# SQLite asks the C library of the system for these, and bqlite the one of Blood. Both are allowed to miss the last place of the
# number, so each may be off by one, and a function that is built from two others by a little more.
ALMOST = {"acos": 1, "acosh": 2, "asin": 1, "asinh": 2, "atan": 1, "atan2": 1, "atanh": 2, "cos": 1, "cosh": 1, "exp": 1, "ln": 1, "log": 2, "log10": 1, "log2": 1, "pow": 1, "power": 1, "sin": 1, "sinh": 1, "tan": 2, "tanh": 1}

NUMBERS = """0 1 -1 2 3 7 -7 10 12 59 100 127 128 255 256 999 1000 1234567 2147483647 2147483648 -2147483648 4294967296 9007199254740993 9223372036854775807 -9223372036854775808
0.0 -0.0 0.1 0.5 1.5 2.5 -2.5 0.05 4.35 9.995 1.0 -1.0 3.14159265358979 100.0 1e3 1e15 1e16 1e17 1e18 9.2e18 1e19 1e22 1.5e300 -1.5e300 1e-5 1.25e-7 5e-324 2.2250738585072014e-308 1.7976931348623157e308 9e999 -9e999 0.999999999999 123456789.987654321 1e21""".split()
# SQLite 3.55 also reads the word 'inf' as a number, and bqlite does not, as SQLite 3.54.
TEXTS = ["", " ", "a", "abc", "ABC", "xAbC", "12", "-3.5", " 7 ", "1e3", "0x10", "12abc", "1.", ".5", "-", "+4", "nan", "1e999", "it's", "''", '"q"', "é", "日本語", "😀b", "a\\b", "\\0041", "\\u00e9\\U0001F600", "\\+01F600x", "\\00", "\\", "\\\\", "\\u12", "a\nb\tc", "\x01\x7f", "%", "%d", "100%", "a_c", "[a-c]*", "*b?", "e" * 40, "1234567.891", "9223372036854775808"]
BLOBS = ["x''", "x'61'", "x'3132'", "x'00'", "x'610062'", "x'2D31'", "x'7F01'"]

TIMES = """2026-12-29 2026-12-29T10:30 2026-12-29T10:30:15.678 '2026-12-29 10:30:59.9996' '2026-12-29 23:59:59.9999' 0000-01-01 0000-02-29 9999-12-31 '9999-12-31 23:59:59.999' '9999-12-31 23:59:59.9996' -0001-01-01 -4713-11-24 '-4713-11-24 12:00' -9999-01-01 10000-01-01
2024-02-29 2023-02-29 2023-02-30 2023-02-31 2023-04-31 2023-02-32 2023-13-01 2023-00-10 2023-01-00 1900-02-29 2000-02-29 1582-10-04 1582-10-15 1969-12-31 1970-01-01 2038-01-19 2024-01-31 2024-12-30 2025-12-28 2021-01-01 2020-12-31
12:00 23:59:59.999 24:00 24:00:01 25:00 12:60 12:00:60 00:00:00.0004 1:00 12:00Z 12:00+05:30 12:00-14:00 12:00+15:00 '2026-12-29 10:30Z' '2026-12-29 10:30 +02:00' '2026-12-29 10:30:00.5-08:00' '2026-12-29 10:30:00.5 z ' '2026-12-29   10:30' '2026-12-29 ' ' 2026-12-29' 2026-12-29x 26-12-29 2026-1-2
'2026-03-08 02:30' '2026-03-08 07:00' '2026-11-01 01:30' '2026-11-01 06:30' '2026-03-29 02:30' '2026-10-25 01:30' '2026-04-05 01:45' '1999-07-01 12:00' '2050-07-01 12:00' '1931-07-01 12:00' '0001-01-01 00:00'
0 1 2460000 2460000.5 2461404.25 -1 0.0 1721059.5 1721059.4 5373484.499999 5373484.5 5373485 1.0e10 1700000000 1700000000.123 -62167219200 -62167219201 253402300799 253402300800 -210866760000 -210866760001 1e300 9e999 '2460000.5' ' 2460000.5 ' '1700000000' 12:00:00.5x '' x"""
TIMES = [quoted or plain for quoted, plain in re.findall(r"'([^']*)'|(\S+)", TIMES)]

MODIFIERS = """+1_day -1_day +1_days +1.5_days +0_days +31_days -400_days +1_month -1_month +12_months -13_months +1.5_months +120000_months +1_year -1_year -2026_years +8000_years +1.5_years +14_days_ +90_minutes -90_minutes +3600_seconds +0.0005_seconds +1.9999_second +25_hours -.5_hours +1e2_days
+1_week +1day 1_day 10_days +_day +day +99999999999999_days -5373484_days +5373484_days +5373485_days +464269060799_seconds +464269060800_seconds +1x_day +12:30 -12:30 +12:30:15.5 12:30 +24:00 -23:59:59.999 +25:00 +1:00
+0001-01-01 -0001-02-30 +0000-00-31 +0000-11-00 +0000-12-00 +0000-00-32 +0001-01-01_10:20 -0001-01-01_10:20:30.5 +0001-01-01T10:20 +0001-01-01_ 0001-01-01 +001-01-01 -9999-11-30 +2023-11-30_23:59:59
start_of_month start_of_year start_of_day end_of_month end_of_year end_of_day start_of_week START_OF_MONTH start_of_month_ weekday_0 weekday_1 weekday_3 weekday_6 weekday_7 weekday_2.0 weekday_2.5 weekday_-1 weekday_x weekday_ WEEKDAY_4
ceiling floor CEILING auto unixepoch julianday subsec subsecond Subsec localtime utc UTC LocalTime now ? +1_dayx""".split()
MODIFIERS = ["" if text == "?" else text.replace("_", " ") for text in MODIFIERS]

STRFTIME = "%d %e %f %F %G %g %H %I %j %J %k %l %m %M %p %P %R %s %S %T %u %U %V %w %W %Y %% %x % %A %n %-d %5d".split(" ")
LETTERS = "d i u s z q Q w c f e E g G x X o r j % T S n p y b".split()

DATES = ("date", "time", "datetime", "julianday", "unixepoch", "strftime", "timediff")
MATHS = tuple("acos acosh asin asinh atan atan2 atanh ceil ceiling cos cosh degrees exp floor ln log log10 log2 mod pi pow power radians sin sinh sqrt tan tanh trunc".split())
TEXT_FUNCTIONS = ("printf", "format", "unistr", "unistr_quote")
CHOICES = ("iif", "if", "likely", "unlikely", "likelihood")
# These were there before. They are here because their results go into the new ones, and the other way round.
OLDER = tuple("abs char coalesce concat concat_ws glob hex ifnull instr length like lower ltrim max min nullif octet_length quote replace round rtrim sign substr substring trim typeof unhex unicode upper zeroblob".split())
FIXED = (*DATES, *MATHS, *TEXT_FUNCTIONS, *CHOICES, *OLDER)

# How many arguments are allowed. The random calls have a wrong number now and then.
COUNTS = {
    **dict.fromkeys(MATHS, (1, 1)), "atan2": (2, 2), "log": (1, 2), "mod": (2, 2), "pi": (0, 0), "pow": (2, 2), "power": (2, 2), "unistr": (1, 1), "unistr_quote": (1, 1),
    "iif": (2, 5), "if": (2, 5), "likely": (1, 1), "unlikely": (1, 1), "likelihood": (2, 2), "coalesce": (2, 3), "concat": (1, 3), "concat_ws": (2, 4), "char": (0, 3), "glob": (2, 2), "ifnull": (2, 2),
    "instr": (2, 2), "like": (2, 3), "ltrim": (1, 2), "rtrim": (1, 2), "trim": (1, 2), "max": (2, 3), "min": (2, 3), "nullif": (2, 2), "replace": (3, 3), "round": (1, 2), "substr": (2, 3), "substring": (2, 3), "unhex": (1, 2),
}  # fmt: skip

# Corners that a random call seldom reaches. Each one failed in a planted bug or in a first version, or is a rule of its own in SQLite.
CORNERS = """
date('2023-02-31', 'start of month')|date('2023-02-31', '+0 days')|date('2023-02-31', 'floor')|date('2024-01-31', '+1 month', 'floor')|date('2024-01-31', '+1 month', 'ceiling')|date('2024-01-31', '+1 month')
date('2024-01-31', '+1 month', 'floor', 'floor')|datetime('12:00+09:00', '+0001-00-00')|datetime('1952-02-29 12:00', 'localtime')|printf('%*d|', 4294967291, 42)|printf('%.4g', 0.13105)|printf('%.6g', 0.2092165)|printf('%.11g', 0.414873818605)
date('2024-02-29', '+1 year', 'floor')|date('2024-02-29', '-1 year')|date('2023-01-31', '+1 month', '+1 day', 'floor')|date('2023-12-31', '+2 months', 'floor')|date('2023-02-31', 'weekday 0')
date('0000-01-01', '-1 day')|date('9999-12-31', '+1 day')|datetime('9999-12-31 23:59:59', '+1 second')|datetime('0000-01-01', '-1 second')|date('-4713-11-24')|date(0)|date(-0.5)|date(5373484.4999999)|date(5373484.5)
strftime('%s', '1969-12-31 23:59:59.5')|unixepoch('1969-12-31 23:59:59.5')|unixepoch('1969-12-31 23:59:59.5', 'subsec')|unixepoch(-1.5, 'unixepoch')|unixepoch('2026-12-29', 'subsec')|typeof(unixepoch('2026-12-29', 'subsec'))
time('12:00', 'subsec')|datetime('2026-12-29 10:30:15.9999', 'subsec')|strftime('%f', '2026-12-29 10:30:59.9996')|strftime('%f %S', '10:30:15.9999')|time('23:59:59.9999')|datetime('2026-12-29 23:59:59.9999', '+0 days')
strftime('%G-%V %g', '2021-01-01')|strftime('%G-%V', '2024-12-30')|strftime('%G-%V', '2020-12-31')|strftime('%U %W', '2023-01-01')|strftime('%U %W', '2024-01-07')|strftime('%u %w', '2023-01-01')|strftime('%j', '2024-12-31')
strftime('%I %l %p %P', '00:05')|strftime('%I %l %p %P', '12:05')|strftime('%I %l %p %P', '13:05')|strftime('%Y', '-0044-03-15')|strftime('%Y-%m', 0)|strftime('%J', '2000-01-01')|strftime('')|strftime('%', 0)|strftime('a%', 0)|strftime('%%', 0)|strftime(NULL, 0)|strftime('%Y')IS NULL
timediff('2024-02-29', '2023-02-28')|timediff('2023-03-01', '2024-02-29')|timediff('2023-03-31', '2023-02-28')|timediff('2023-02-28', '2023-03-31')|timediff('9999-12-31', '0000-01-01')|timediff('0000-01-01', '9999-12-31')|timediff('12:00', '12:00:00.001')|timediff('2024-01-31', '2024-02-29')|timediff(NULL, '2024-01-01')|timediff('2000-01-01','x')
date(1700000000, 'auto')|date(2460000, 'auto')|date(-1, 'auto')|date(5373484, 'auto')|date(5373485, 'auto')|date('1700000000', 'auto')|date('2024-01-01', 'auto')|date('2024-01-01', 'unixepoch')|date('2024-01-01', 'julianday')|date(1700000000, '+1 day', 'unixepoch')|date(0, 'unixepoch', 'unixepoch')|date(1700000000, 'julianday')
datetime('2026-03-08 07:30', 'localtime')|datetime('2026-03-08 02:30', 'utc')|datetime('2026-11-01 01:30', 'utc')|datetime('2026-07-01', 'localtime', 'localtime')|datetime('2026-07-01', 'utc', 'utc')|datetime('2026-07-01', 'localtime', 'utc')|datetime('2026-07-01T00:00Z', 'utc')|datetime('2026-07-01 12:00', '+1 day', 'localtime')
datetime('1800-07-01', 'localtime')|date('1900-02-29', 'localtime')|date('2100-02-29', 'localtime')|datetime(-16133547603, 'subsec', 'localtime')|datetime(-16133547603, 'utc')|datetime('2500-07-01', 'localtime')|datetime('0000-01-01', 'localtime')|datetime('9999-12-31 23:00', 'localtime')|datetime('9999-12-31 23:00', 'utc')|datetime('2026-07-01 00:00:00.123', 'localtime', 'subsec')|date('2026-01-01', 'localtime', 'start of year', 'utc')|datetime(1700000000.75, 'unixepoch', 'localtime', 'subsec')
printf('%d', '12abc')|printf('%d', 9e999)|printf('%d', 1e30)|printf('%u', -1)|printf('%x', -1)|printf('%#x %#X %#o', 255, 255, 8)|printf('%#x', 0)|printf('%+d % d', 5, 5)|printf('%+d', -5)|printf('%05d', -42)|printf('%-5d|', 42)|printf('%,d', 1234567)|printf('%,d', -999)|printf('%,d', 1000)|printf('%012,d', 1234567)|printf('%,012d', 1234567)|printf('%.5d', 42)|printf('%8.5d', 42)|printf('%08.3d', 42)
printf('%d', -9223372036854775807 - 1)|printf('%lld %ld', 5, 6)|printf('%5%')|printf('%-5%|')|printf('%c', 'hello')|printf('%c', '')|printf('%5c', 'x')|printf('%.3c', 'xy')|printf('%c', 'é')|printf('%.3c', '日')|printf('%c', 65)|printf('%c', NULL)|printf('%-5c|', 'x')
printf('%s', NULL)|printf('%s', 1.0)|printf('%s', 1e100)|printf('%s', x'6162')|printf('%5s|%-5s|', 'ab', 'cd')|printf('%.2s', 'abc')|printf('%!.2s', '日本語')|printf('%!5s', '日本')|printf('%5s', '日本')|printf('%!-5s|', '日本')|printf('%05s', 'ab')|printf('%s')|printf('%d')|printf('%f')|printf('%q')|printf('%Q')|printf('%z', 5)
printf('%q', 'it''s')|printf('%Q', 'it''s')|printf('%w', 'a"b')|printf('%Q', NULL)|printf('%q', NULL)|printf('%w', NULL)|printf('%.3q', 'a''b''c')|printf('%#Q', char(1, 10, 39))|printf('%#q', char(10))|printf('%#Q', 'a\\b')|printf('%#Q', 'a\\b' || char(1))|printf('%10Q|', 'a')|printf('%-10q|', 'a''')|printf('%!.2Q', '日本語')
printf('%f', 2.5)|printf('%.0f', 0.5)|printf('%.0f', 1.5)|printf('%.0f', 2.5)|printf('%#.0f', 2.5)|printf('%.2f', 2.675)|printf('%.1f', 0.25)|printf('%f', 1e300)|printf('%.20f', 0.1)|printf('%!.20f', 0.1)|printf('%.30f', 1e-10)|printf('%!.17g', 0.1)|printf('%,f', 1234567.891)|printf('%,.0f', 999999.5)|printf('%+.2f', 0.001)|printf('%.2f', -0.001)|printf('%f', -0.0)|printf('%010.2f', -3.14159)|printf('%-10.2f|', 3.14159)|printf('% f', 1.5)|printf('%.400f', 1e-300)
printf('%e', 0)|printf('%e', 12345.678)|printf('%.0e', 15000.0)|printf('%#.0e', 15000.0)|printf('%E', 1e-100)|printf('%.3e', 9.9996)|printf('%!e', 5)|printf('%g', 100000)|printf('%g', 1000000)|printf('%g', 0.0001)|printf('%g', 0.00001)|printf('%#g', 1.0)|printf('%!g', 1.0)|printf('%G', 1e-10)|printf('%.0g', 123)|printf('%.10g', 1e10)|printf('%,g', 123456)|printf('%,.10g', 1234567)|printf('%!.15g', 1e15)|printf('%.3g', 0.00012345)
printf('%f %5.1f %05f %-8f| %+f', 9e999, -9e999, 9e999, 9e999, 9e999)|printf('%d %f', 'x', 'y')|printf('%f', NULL)|printf('%g', '1e400')|printf('%5d|%05d|%-5d|', NULL, NULL, NULL)|printf('%*d|%-*d|%.*f', 5, 42, 5, 42, 2, 3.14159)|printf('%*d|', -5, 42)|printf('%.*d|', -3, 42)|printf('%*s', 'x', 'y')
printf('%r %r %r %r %r %r %r', 1, 2, 3, 4, 11, 112, 121)|printf('%r', -1)|printf('%5r|', 22)|printf('%j', 'a"b' || char(10))|printf('%J', 'x')|printf('%j', NULL)|printf('%T', 1)|printf('a%yb', 1)|printf('a%', 1)|printf('%l', 1)|printf('%-', 1)|printf('%5', 1)|printf('a%ab')|printf(NULL, 1)|printf('')|printf('%n%d', 5)|printf('x%p', 255)|printf(5)|printf(1.50)|printf(x'2564', 7)|printf()
printf('%2147483647d|', 5) IS NULL|length(printf('%*d', 100000, 5))|length(printf('%.*c', 100000, 'xy'))|length(printf('%.99999d', 1))|length(printf('%200.150f', 1.5))|printf('%99999999999d', 1) IS NULL|length(printf('%s', zeroblob(10)))|hex(printf('%s', x'410042'))|length(printf('%.350f', 1.5))|printf('%.100g', 0.1)|printf('%.16f %.17f %.15f', 0.3, 0.3, 0.3)|printf('%.3f', 1234567890123456789)|printf('%!.30f', 1.0/3)|printf('%.1f', 1e22)|printf('%d', 0.99999999999999999)
unistr('\\0041\\u00e9\\+01F600\\U0001F600\\\\')|unistr('\\')|unistr('\\u12')|unistr('\\x41')|unistr('\\+110000')|unistr(NULL)|unistr(5)|unistr('')|unistr_quote('a' || char(10))|unistr_quote('it''s')|unistr_quote(NULL)|unistr_quote(1.5)|unistr_quote(x'01')|unistr_quote('\\')|unistr_quote('\\' || char(1))|unistr(unistr_quote(char(1, 2)))|unhex('41-42', '-')|unhex('4-1', '-')|unhex('-41', '-x')|unhex(' 41 ', ' ')|unhex('41 ')|unhex('41', NULL)|unhex('4')|unhex('')
iif(0, 1)|iif(1, 2)|iif(NULL, 1, 2)|iif('a', 1, 2)|iif(0, 1, 0, 2)|iif(0, 1, 1, 2, 3)|iif(0, 1, 0, 2, 3)|iif(1, 2, abs(-9223372036854775807 - 1))|if(0, abs(-9223372036854775807 - 1), 5)|iif(1)|iif()|if(1)|coalesce(1, abs(-9223372036854775807 - 1))|likelihood(5, 0.5)|likelihood(5, 1.0)|likelihood(5, 0.0)|likelihood(5, 1.1)|likelihood(5, 1)|likelihood(5, -0.5)|likelihood(5, '0.5')|likelihood(5, NULL)|likelihood(5)|likely()|likely(1, 2)|unlikely('5') = 5|likely(NULL)
ceil(2.5)|ceil(-2.5)|typeof(ceil(2.5))|typeof(ceil(2))|ceil('2.5')|ceil('2')|ceil('x')|ceil(x'32')|floor(-0.5)|trunc(-2.7)|trunc('7.9')|typeof(trunc(5))|ceil(9e999)|floor(NULL)|mod(7, 3)|mod(-7, 3)|mod(7.5, 2)|mod(5, 0)|mod(9e999, 3)|mod(3, 9e999)|typeof(mod(7, 3))|sqrt(-1)|sqrt(2)|sqrt('4')|sqrt('x')|sqrt(x'34')|sqrt(' 4 ')|sqrt('4x')
ln(0)|ln(-1)|ln(1)|log(100)|log(2, 8)|log(1, 8)|log(0, 8)|log(-2, 8)|log(2, 0)|log(2, -8)|log(0.5, 8)|log(9e999, 2)|log10(1000)|log10(0)|log2(8)|log2(0.125)|log2(-1)|exp(0)|exp(1000)|exp(-1000)|pow(2, 10)|pow(0, 0)|pow(0, -1)|pow(-8, 1.0/3)|pow(2, 0.5)|pow(9e999, 0)|pow(1, 9e999)|power(2, -1)
acos(2)|acos(1)|asin(-2)|acosh(1)|acosh(0.5)|asinh(0)|asinh(-1e-10)|asinh(1e300)|atanh(1)|atanh(-1)|atanh(2)|atanh(1e-10)|atan2(0, -1)|atan2(-0.0, -1)|atan2(0, 0)|atan2(1, NULL)|sin(9e999)|cos(9e999)|tan(1.5707963267948966)|cosh(1000)|sinh(-1000)|tanh(1000)|sin(1e22)|cos(1e300)|radians(180)|degrees(3.141592653589793)|degrees(1e308)|pi()|pi(1)|sin(NULL)|sin()|sin(-0.0)|asinh(-0.0)|trunc(-0.5)|ceil(-0.5)
changes(1)|total_changes(1)|last_insert_rowid(1)|random(1)|randomblob()|randomblob(1, 2)|sqlite_version(1)|sqlite_version()|typeof(randomblob(NULL))|length(randomblob(-5))|length(randomblob(0))|length(randomblob('7x'))|length(randomblob(NULL))|length(randomblob(1000001))|typeof(random())|typeof(changes())|typeof(total_changes())|nothing(1)|timediff('2024-01-01')|timediff('2024-01-01', '2024-01-01', '+1 day')|strftime()|unistr()|julianday('2000-01-01 12:00')|julianday('2026-12-29 10:30:15.678')
"""


def quoted(text):
    """A text of SQL. The shell of bqlite reads a statement from one line here, so a new line is written as a number."""
    if "\x00" in text or "\n" in text:
        return "(" + " || ".join(f"char({ord(part)})" if part in "\x00\n" else f"'{part.replace(chr(39), chr(39) * 2)}'" for part in re.split("([\x00\n])", text) if part) + ")"
    return f"'{text.replace(chr(39), chr(39) * 2)}'"


class Writer:
    """Random expressions. `columns` says which columns of the table each kind of value has."""

    def __init__(self, seed, columns=None):
        self.rng = random.Random(seed)
        self.columns = columns or {}
        self.calls = collections.Counter()

    def pick(self, *choices):
        return self.rng.choice(choices)

    def from_column(self, kind):
        return self.pick(*self.columns[kind]) if self.columns and self.rng.random() < 0.6 else None

    def number(self, depth):
        if depth and self.rng.random() < 0.25:
            return self.call(self.pick(*MATHS, "unixepoch", "julianday", "abs", "round", "length", "instr", "sign", "max", "min"), depth - 1)
        kind = self.rng.random()
        if kind < 0.5:
            return self.from_column("number") or self.pick(*NUMBERS)
        if kind < 0.8:
            return self.from_column("number") or repr(self.pick(self.rng.uniform(-10, 10), self.rng.random(), 10 ** self.rng.uniform(-20, 20), self.rng.randint(-1000, 1000), self.rng.randint(-(2**63), 2**63 - 1)))
        return self.value(depth)

    def text(self, depth):
        if depth and self.rng.random() < 0.25:
            return self.call(self.pick(*TEXT_FUNCTIONS, "date", "strftime", "substr", "replace", "concat", "upper", "trim", "char", "quote", "hex"), depth - 1)
        return self.from_column("text") or quoted(self.pick(*TEXTS))

    def value(self, depth):
        kind = self.rng.random()
        if depth and kind < 0.2:
            return self.call(self.pick(*FIXED), depth - 1)
        return self.pick("NULL", self.pick(*BLOBS), quoted(self.pick(*TEXTS)), self.pick(*NUMBERS), self.pick(*NUMBERS), self.from_column("any") or "5")

    def time(self, depth):
        """A time in one of its three forms, and seldom something else."""
        kind = self.rng.random()
        if depth and kind < 0.1:
            return self.call(self.pick(*DATES), depth - 1)
        if kind < 0.15:
            return self.value(depth)
        if kind < 0.35:
            return self.from_column("time") or self.pick(str(self.rng.randint(0, 5400000)), repr(self.rng.uniform(1721059, 5373485)), str(self.rng.randint(-62167219300, 253402300900)))
        if kind < 0.6:
            day = f"{self.rng.randint(0, 9999):04}-{self.rng.randint(1, 12):02}-{self.rng.randint(1, 31):02}"
            return quoted(self.pick(day, f"{day}{self.pick(' ', 'T')}{self.rng.randint(0, 24):02}:{self.rng.randint(0, 59):02}{self.pick('', f':{self.rng.uniform(0, 60):07.4f}', ':59.9995')}{self.pick('', '', 'Z', '+01:30', '-11:00')}"))
        return self.from_column("time") or quoted(self.pick(*TIMES))

    def modifiers(self, depth):
        for _ in range(self.pick(0, 0, 1, 1, 2, 2, 3, 5)):
            kind = self.rng.random()
            if kind < 0.3:
                yield quoted(f"{self.pick('+', '-', '')}{self.pick(self.rng.randint(0, 400), self.rng.randint(0, 99999), round(self.rng.uniform(0, 50), 3))} {self.pick('second', 'minutes', 'hour', 'days', 'month', 'years', 'DAY')}")
            elif kind < 0.33:
                yield self.value(depth)
            else:
                yield quoted(self.pick(*MODIFIERS))

    def field(self):
        """One field of a format: `%`, the flags, the width, the precision, and the type."""
        width = self.pick("", "", "", str(self.rng.randint(0, 30)), "*", "0")
        precision = self.pick("", "", "", f".{self.rng.randint(0, 25)}", ".*", ".")
        return f"%{''.join(self.rng.sample('-+ 0#!,', self.pick(0, 0, 1, 1, 2, 3)))}{width}{precision}{self.pick('', '', '', 'l', 'll')}{self.pick(*LETTERS, *'ddsfgeqQ')}"

    def arguments(self, name, depth):
        if name in ("printf", "format"):
            fields = [self.pick(self.field(), self.field(), self.field(), "a", " ", "é", "|") for _ in range(self.pick(1, 1, 2, 3))]
            return [quoted("".join(fields)), *(self.pick(self.number, self.number, self.text, self.value)(depth) for _ in range(self.pick(1, 2, 2, 3, 0)))]
        if name == "strftime":
            return [quoted("".join(self.pick(*STRFTIME, " ", "é") for _ in range(self.pick(1, 1, 2, 4)))), self.time(depth), *self.modifiers(depth)]
        if name == "timediff":
            return [self.time(depth), self.time(depth)]
        if name in DATES:
            return [self.time(depth), *self.modifiers(depth)]
        if name in ("char", "zeroblob"):
            return [str(self.rng.randint(0, 400)) for _ in range(self.pick(1, 1, 2) if name == "char" else 1)]
        least, most = COUNTS.get(name, (1, 1))
        count = self.rng.randint(least, most)
        if name == "likelihood":
            return [self.value(depth), self.pick("0.5", "0.0", "1.0", "0.25", "0.9", "0.01", "1.5", "1")]
        kind = self.number if name in MATHS or name in ("abs", "round", "sign") else self.pick(self.value, self.text) if name not in ("unistr", "unhex") else self.text
        return [(self.value if self.rng.random() < 0.1 else kind)(depth) for _ in range(count)]

    def call(self, name, depth):
        self.calls[name] += 1
        arguments = self.arguments(name, depth)
        if name not in DATES and self.rng.random() < 0.005:
            arguments = arguments[1:] if self.rng.random() < 0.5 else [*arguments, "1"]
        return f"{name}({', '.join(arguments)})"


def distance(a, b):
    """How many numbers a real can have between the two. 1 is the last place."""
    places = [struct.unpack("<q", struct.pack("<d", x))[0] for x in (a, b)]
    return abs(int.__sub__(*(n if n >= 0 else -(n & (2**63 - 1)) for n in places)))


QUERY = "SELECT {id}, typeof(v), hex(quote(v)), hex(v) FROM (SELECT {expr} AS v{table})"

# bqlite says no where SQLite gives a text that is not one, or a value that no row of bqlite can hold.
OWN_LIMITS = ("not UTF-8", "can have at most", "no character has the number")


def answers(db, connection, expressions, table=""):
    """What both programs say about each expression: the lines of its rows, or None and a reason."""
    ids = "id" if table else "0"
    queries = [QUERY.format(id=ids, expr=(f"id, {expr}" if table else expr), table=table) for expr in expressions]
    # The first column names the statement, because one that is refused prints nothing.
    script = "\n".join(query.replace("SELECT ", f"SELECT {i}, ", 1) + ";" for i, query in enumerate(queries))
    done = subprocess.run([programs.bqlite, "shell", str(db)], input=script.encode(), capture_output=True, env=programs.settings(script))
    errors = {int(line) - 1: reason for line, reason in re.findall(r"^error near line (\d+): (.*)$", done.stderr.decode(), re.M)}
    check(done.returncode in (0, 1), "the bqlite shell stopped", script.splitlines()[-1][:500], done.stderr.decode()[-1000:])
    rows = collections.defaultdict(list)
    for line in done.stdout.decode().splitlines():
        number, row = line.split("|", 1)
        rows[int(number)].append(row)
    for i, query in enumerate(queries):
        ours = (None, errors[i]) if i in errors else (rows[i], "")
        try:
            theirs = (["|".join(map(str, row)) for row in connection.execute(query).fetchall()], "")
        except (sqlite3.Error, UnicodeError) as error:
            theirs = (None, str(error))
        yield ours, theirs


def inner_texts(connection, expr):
    """The values of the calls inside this one, as texts."""
    for start in re.finditer(r"\b[a-z0-9_]+\(", expr):
        depth, end = 0, None
        for part in re.finditer(r"'[^']*'|[()]", expr[start.start() :]):
            depth += {"(": 1, ")": -1}.get(part[0], 0)
            if depth == 0 and part[0] == ")":
                end = start.start() + part.end()
                break
        try:
            yield from (str(row[0]) for row in connection.execute(f"SELECT quote({expr[start.start() : end]}){' FROM t' if re.search(r'\b[nrsbd]\b', expr) else ''}"))
        except (sqlite3.Error, UnicodeError):
            pass


def compare(where, connection, expr, ours, theirs, worst):
    """Both must give the same rows, or both must refuse. A number of a function in `ALMOST` can differ in its last place."""
    (rows, reason), (wanted, why) = ours, theirs
    if rows is None and wanted is not None and any(words in reason for words in OWN_LIMITS):
        return "a limit of bqlite"
    check((rows is None) == (wanted is None), f"{where}: only one program refuses this", expr, f"bqlite: {reason or rows}", f"SQLite: {why or wanted}")
    if rows is None:
        return "refused"
    called = re.findall(r"\b([a-z0-9_]+)\(", expr)
    if rows != wanted and len(called) > 1 and re.search(r"e999|\br\b|\b(exp|pow|power|cosh|sinh|degrees)\(", expr) and any("inf" in shown.lower() for shown in inner_texts(connection, expr)):
        return "the word Inf as a number"
    names = [name for name in called if name in ALMOST]
    if rows != wanted and names:
        check(len(rows) == len(wanted), f"{where}: another number of rows", expr)
        # What another function makes of such a number can be anything.
        alone = re.fullmatch(rf"{names[0]}\([^()]*\)", expr)
        for row, other in zip(rows, wanted):
            if row == other:
                continue
            (*_, kind, mine, _), (*_, other_kind, his, _) = row.split("|"), other.split("|")
            read = lambda text: float(bytes.fromhex(text).decode())
            if not alone:
                continue
            places = distance(read(mine), read(his)) if kind == other_kind == "real" else None
            check(places is not None and places <= ALMOST[names[0]], f"{where}: another value", expr, row, other)
            worst[names[0]] = max(worst[names[0]], places)
        return "almost the same"
    check(rows == wanted, f"{where}: another value", expr, *(f"{row}  {other}\n  {readable(row)}  {readable(other)}" for row, other in list(zip(rows, wanted)) if row != other), len(rows), len(wanted))
    return "NULL" if all("|null|" in row for row in rows) else "a value"


def readable(row):
    return bytes.fromhex(row.split("|")[-2]).decode(errors="replace")


COLUMNS = {"number": ["n", "r", "r"], "text": ["s"], "time": ["d", "d", "n"], "any": ["n", "r", "s", "b", "d"]}


# A random width such as in printf('%*d', 78416243, 1) would make texts of hundreds of megabytes.
LONGEST = 5_000_000


def table_of(seed):
    rng = random.Random(seed)
    # SQLite 3.55 keeps -0.0 in a column of numbers, and bqlite makes 0 of it, as SQLite 3.54.
    numbers = ["NULL", *[number for number in NUMBERS if number != "-0.0"] * 2]
    yield "CREATE TABLE t(id INTEGER PRIMARY KEY, n INTEGER, r REAL, s TEXT, b BLOB, d)"
    for i in range(12):
        time = quoted(rng.choice(TIMES)) if rng.random() < 0.7 else str(rng.randint(0, 5373484))
        yield f"INSERT INTO t VALUES ({i + 1}, {rng.choice(numbers)}, {rng.choice(numbers)}, {quoted(rng.choice(TEXTS))}, {rng.choice(BLOBS)}, {time})"


def is_too_long(connection, expr, table):
    try:
        connection.execute(f"SELECT quote({expr}){table}").fetchall()
    except (sqlite3.Error, UnicodeError) as error:
        return "too big" in str(error)
    return False


def compare_seed(folder, seed, zone, expressions=None):
    """Compares many calls, in one session each. This runs in a process of its own, because the zone counts for all of it."""
    os.environ["TZ"] = zone
    time.tzset()
    worst, results = collections.Counter(), collections.Counter()
    db = folder / f"{seed}.db"
    programs.create(db)
    connection = sqlite3.connect(":memory:")
    connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, LONGEST)
    for sql in table_of(seed):
        connection.execute(sql)
    _, errors = programs.shell(db, "".join(f"{sql};\n" for sql in table_of(seed)))
    check(errors == "", "the table was refused", errors[:500])
    if expressions:
        rounds = [(Writer(seed), expressions, "")]
    else:
        constants, columns = Writer(f"{seed} constants"), Writer(f"{seed} columns", COLUMNS)
        rounds = [(writer, [writer.call(name, writer.pick(0, 1, 2)) for name in [writer.pick(*DATES, *MATHS, *TEXT_FUNCTIONS, *TEXT_FUNCTIONS, *FIXED) for _ in range(count)]], table)
                  for writer, count, table in ((constants, CALLS, ""), (columns, CALLS // 6, " FROM t"))]  # fmt: skip
    calls = collections.Counter()
    for writer, texts, table in rounds:
        calls += writer.calls
        if not expressions:
            texts = [text for text in texts if not is_too_long(connection, text, table)]
        for expr, (ours, theirs) in zip(texts, answers(db, connection, texts, table)):
            kind = compare(f"seed {seed} in {zone}", connection, expr, ours, theirs, worst)
            results[expr.split("(")[0], kind] += 1
    return calls, results, worst


def use_program(path):
    programs.bqlite = path


def compare_all(folder):
    # A `|` inside a text of the corners must not cut it.
    corners = [text for line in CORNERS.strip().splitlines() for text in re.split(r"\|(?=(?:[^']*'[^']*')*[^']*$)", line)]
    calls, results, worst = collections.Counter(), collections.Counter(), collections.Counter()
    with concurrent.futures.ProcessPoolExecutor(programs.JOBS, initializer=use_program, initargs=(programs.bqlite,)) as pool:
        jobs = [pool.submit(compare_seed, folder, f"corners{i}", zone, corners) for i, zone in enumerate(ZONES)]
        jobs += [pool.submit(compare_seed, folder, seed, ZONES[seed % len(ZONES)]) for seed in range(SEEDS)]
        for job in jobs:
            for total, part in zip((calls, results), job.result()):
                total.update(part)
            for name, places in job.result()[2].items():
                worst[name] = max(worst[name], places)
    for name in FIXED:
        total = sum(count for (other, _), count in results.items() if other == name)
        check(results[name, "a value"] + results[name, "almost the same"] > total / 20 and total > 20, f"{name} almost never gives a value", total, {kind: count for (other, kind), count in results.items() if other == name})
    return len(corners), sum(results.values()), {kind: sum(count for (_, other), count in results.items() if other == kind) for kind in ("a value", "NULL", "refused", "almost the same", "a limit of bqlite", "the word Inf as a number")}, worst


# --- Where a function may stand, and how often it runs ---

# Each line is a session of its own, and both programs must say the same about every statement. A query with `random()` asks for something
# that is as good as sure, for example that a hundred numbers are all different.
HUNDRED = "CREATE TABLE t(id INTEGER PRIMARY KEY, x, y); INSERT INTO t WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 100) SELECT i, i % 7, i FROM n; CREATE TABLE u(id INTEGER PRIMARY KEY, z); INSERT INTO u SELECT id, x FROM t; CREATE INDEX tx ON t(x)"
PLACES = f"""
{HUNDRED}; SELECT count(DISTINCT random()) FROM t; SELECT count(DISTINCT (SELECT random())) FROM t; SELECT count(DISTINCT (SELECT random() + 0 * t.id)) FROM t; SELECT count(DISTINCT randomblob(8)) FROM t; SELECT count(DISTINCT length(randomblob(x))) FROM t; SELECT random() = random()
{HUNDRED}; SELECT sum(r = r), count(*) FROM (SELECT random() AS r FROM t); SELECT sum(a = b) FROM (SELECT r AS a, r AS b FROM (SELECT random() AS r FROM t)); SELECT r = r FROM (SELECT random() AS r); SELECT sum(r = r) FROM (SELECT random() AS r FROM t LIMIT 50); SELECT sum(r = r) FROM (SELECT DISTINCT random() AS r FROM t)
{HUNDRED}; WITH w AS (SELECT id, random() AS r FROM t) SELECT count(*) FROM w AS a JOIN w AS b ON a.id = b.id AND a.r = b.r; WITH w AS MATERIALIZED (SELECT id, random() AS r FROM t) SELECT count(*) FROM w AS a JOIN w AS b ON a.id = b.id AND a.r = b.r; WITH w AS NOT MATERIALIZED (SELECT id, random() AS r FROM t) SELECT count(*) FROM w AS a JOIN w AS b ON a.id = b.id AND a.r = b.r
{HUNDRED}; WITH w AS (SELECT random() AS r) SELECT (SELECT r FROM w) = (SELECT r FROM w); WITH w AS (SELECT random() AS r) SELECT a.r = b.r FROM w AS a JOIN w AS b; WITH w AS (SELECT id, random() AS r FROM t LIMIT 60) SELECT count(*) FROM w AS a JOIN w AS b ON a.id = b.id AND a.r = b.r; WITH w(i, r) AS (SELECT 1, random() UNION ALL SELECT i + 1, random() FROM w WHERE i < 50) SELECT count(DISTINCT r) FROM w
{HUNDRED}; CREATE VIEW v AS SELECT id, random() AS r FROM t; SELECT sum(r = r) FROM v; SELECT count(*) FROM v AS a JOIN v AS b ON a.id = b.id AND a.r = b.r; SELECT count(DISTINCT r) FROM v
{HUNDRED}; SELECT count(*) FROM (SELECT random() % 5 AS r, count(*) FROM t GROUP BY r); SELECT count(*) FROM (SELECT abs(random() % 5) AS r FROM t GROUP BY 1 ORDER BY 1); SELECT count(DISTINCT id) = 100 FROM (SELECT id FROM t ORDER BY random()); SELECT count(*) FROM (SELECT DISTINCT abs(random()) % 3 FROM t); SELECT group_concat(id) = (SELECT group_concat(id) FROM t) FROM (SELECT id FROM t ORDER BY random())
{HUNDRED}; SELECT count(*) FROM t WHERE id = abs(random()) % 100 + 1; SELECT count(*) FROM t WHERE id = 1 + abs(random()) % 100 AND y > 0; SELECT count(*) FROM t WHERE x = abs(random()) % 2 + 5; SELECT count(*) IN (0, 100) FROM t WHERE id > random(); SELECT count(*) BETWEEN 25 AND 75 FROM t WHERE y > 0 AND random() % 2 = 0; SELECT count(*) BETWEEN 25 AND 75 FROM t WHERE random() > 0; SELECT count(*) IN (0, 100) FROM t WHERE id BETWEEN random() AND 200; SELECT count(*) FROM t WHERE id IN (abs(random()) % 100 + 1)
{HUNDRED}; SELECT count(*) FROM t WHERE id < 2.5; SELECT count(*) FROM t WHERE id <= 2.5; SELECT count(*) FROM t WHERE id > 98.5; SELECT count(*) FROM t WHERE id >= 98.5; SELECT count(*) FROM t WHERE id < 3.0; SELECT count(*) FROM t WHERE id > 1e300; SELECT count(*) FROM t WHERE id < 1e300; SELECT count(*) FROM t WHERE id > -1e300; SELECT count(*) FROM t WHERE id >= 9223372036854775807; SELECT count(*) FROM t WHERE id < -9.3e18; SELECT count(*) FROM t WHERE id > -2.5 AND id < '3.5'; SELECT count(*) FROM t WHERE id <= 2.5 + 0 * random(); INSERT INTO t(id) VALUES (9223372036854775807); SELECT count(*) FROM t WHERE id > 1e300 + 0 * random(); SELECT count(*) FROM t WHERE id >= 9.3e18 + 0 * random()
{HUNDRED}; SELECT id FROM t WHERE likely(x = 3) AND unlikely(id < 20); SELECT id FROM t WHERE likelihood(x = 3 AND id < 20, 0.1); SELECT count(*) FROM t WHERE likely(x) = 3; SELECT count(*) FROM t LEFT JOIN u ON likely(t.x = u.id); SELECT count(*) FROM t JOIN u ON unlikely(t.id = u.id) WHERE likely(t.x < 3); SELECT likely(x) AS a, count(*) FROM t GROUP BY likely(x) ORDER BY a; SELECT likely('a' COLLATE NOCASE) = 'A', likely(5) IS TRUE, typeof(likely(1.0))
{HUNDRED}; UPDATE t SET y = random(); SELECT count(DISTINCT y) FROM t; UPDATE t SET y = (SELECT random()); SELECT count(DISTINCT y) FROM t; DELETE FROM t WHERE id = abs(random()) % 99 + 1; SELECT count(*) FROM t; INSERT INTO t(x) SELECT random() FROM u; SELECT count(DISTINCT x) > 100 FROM t; SELECT id, x FROM t WHERE x = date('now', '+1 day')
CREATE TABLE a(x CHECK (date('now') > x)); INSERT INTO a VALUES (1); INSERT INTO a VALUES (NULL); CREATE TABLE b(x CHECK (x OR date('now'))); INSERT INTO b VALUES (1); INSERT INTO b VALUES (0); CREATE TABLE c(x CHECK (random() <> x)); INSERT INTO c VALUES (1); CREATE TABLE d(x CHECK (changes() >= 0), y CHECK (current_date > 1), z CHECK (sqlite_version() > 1)); INSERT INTO d VALUES (1, 1, 1); SELECT * FROM d
CREATE TABLE a(x CHECK (date(x) > '2')); INSERT INTO a VALUES ('now'); INSERT INTO a VALUES ('2020-01-01'); INSERT INTO a VALUES ('subsec'); CREATE TABLE b(x CHECK (date() > '2')); INSERT INTO b VALUES (1); CREATE TABLE c(y CHECK (strftime('%Y', y, 'localtime') > '2')); INSERT INTO c VALUES ('2020-01-01'); INSERT INTO c VALUES (NULL); CREATE TABLE d(x CHECK (likely(x > 0))); INSERT INTO d VALUES (-1); INSERT INTO d VALUES (1); CREATE TABLE e(x CHECK (timediff(x, 'now') < 5)); INSERT INTO e VALUES ('2020-01-01'); INSERT INTO e VALUES (NULL); CREATE TABLE f(x CHECK (unixepoch(x, 'utc') < 5)); INSERT INTO f VALUES (0)
CREATE TABLE t(a, b); CREATE INDEX i1 ON t(b) WHERE date('now') > b; INSERT INTO t VALUES (2, 2); DROP INDEX i1; INSERT INTO t VALUES (2, 2); CREATE INDEX i1 ON t(b) WHERE date('now') > b; CREATE INDEX i2 ON t(b) WHERE random(); CREATE INDEX i3 ON t(b) WHERE changes() = 0; CREATE INDEX i4 ON t(b) WHERE sqlite_version() > 1; CREATE INDEX i5 ON t(b) WHERE likely(b); CREATE INDEX i6 ON t(b) WHERE current_date > 1; CREATE INDEX i7 ON t(b) WHERE last_insert_rowid(); CREATE INDEX i8 ON t(b) WHERE length(randomblob(1)); CREATE INDEX i9 ON t(b) WHERE total_changes() > b
CREATE TABLE t(a, b); INSERT INTO t VALUES (1, 1), ('2020-02-03', 2); CREATE INDEX i1 ON t(b) WHERE date(a) > '2'; CREATE INDEX i2 ON t(b) WHERE printf('%d', a) = '1'; CREATE INDEX i3 ON t(b) WHERE date('2020-01-01', 'localtime') > b; SELECT b FROM t WHERE date(a) > '2'; SELECT b FROM t WHERE printf('%d', a) = '1' AND b = 1; INSERT INTO t VALUES ('now', 5); CREATE INDEX i4 ON t(b) WHERE strftime('%Y', '2020-01-01', 'utc') > b; SELECT count(*) FROM t
CREATE TABLE g(a, b DEFAULT (random()), c DEFAULT (date('now') = current_date), d DEFAULT (changes()), e DEFAULT (printf('%03d', 7)), f DEFAULT (last_insert_rowid()), h DEFAULT (iif(1, 2, 3))); INSERT INTO g(a) VALUES (1), (2); SELECT count(DISTINCT b), min(c), min(d), min(e), group_concat(f), max(h) FROM g; INSERT INTO g(a) VALUES (3); SELECT d, f FROM g WHERE a = 3; INSERT INTO g DEFAULT VALUES; SELECT f FROM g WHERE a IS NULL
CREATE TABLE t(a); INSERT INTO t VALUES (1); ALTER TABLE t ADD COLUMN b DEFAULT (random()); ALTER TABLE t ADD COLUMN c DEFAULT (date('now')); ALTER TABLE t ADD COLUMN d DEFAULT current_date; ALTER TABLE t ADD COLUMN e DEFAULT (changes()); ALTER TABLE t ADD COLUMN f DEFAULT (abs(-5)); ALTER TABLE t ADD COLUMN g DEFAULT 5; SELECT * FROM t
CREATE TABLE t(a, b); INSERT INTO t VALUES ('2024-02-29', 5); CREATE VIEW v AS SELECT strftime('%Y', a) AS y, printf('%05d|%s', b, a) AS p, iif(b > 3, a, b) AS i, likely(b) AS l, sqrt(b) > 2 AS q FROM t WHERE unlikely(b = 5) AND date(a, 'start of month') < a; SELECT * FROM v; ALTER TABLE t RENAME COLUMN a TO day; SELECT * FROM v; ALTER TABLE t RENAME TO days; SELECT * FROM v; SELECT sql FROM sqlite_master ORDER BY name; ALTER TABLE days DROP COLUMN b
CREATE TABLE t(a, b CHECK (likely(b > 0) AND strftime('%Y', '2024-01-01') = '2024')); INSERT INTO t VALUES (1, 1); CREATE INDEX i ON t(a) WHERE printf('%d', b) = '1'; ALTER TABLE t RENAME COLUMN b TO c; SELECT sql FROM sqlite_master ORDER BY name; INSERT INTO t VALUES (2, 0); INSERT INTO t VALUES (2, 1); SELECT a FROM t WHERE printf('%d', c) = '1' ORDER BY a
"""

# Both must call the same wrong things wrong, but bqlite says it in its own words.
FACTS = "SELECT changes(), total_changes(), last_insert_rowid()"


class Sessions:
    """Random statements of one session, for the functions that say what the statement before did."""

    def __init__(self, seed):
        self.rng = random.Random(f"facts {seed}")
        self.open = False

    def statements(self):
        yield from ("CREATE TABLE p(id INTEGER PRIMARY KEY, x UNIQUE, y CHECK (y < 100))", "CREATE TABLE c(id INTEGER PRIMARY KEY, p REFERENCES p ON DELETE CASCADE ON UPDATE CASCADE, d DEFAULT (last_insert_rowid()))",
                    "CREATE TABLE g(id INTEGER PRIMARY KEY, c REFERENCES c ON DELETE SET NULL ON UPDATE SET NULL)", "CREATE TABLE l(p REFERENCES p DEFERRABLE INITIALLY DEFERRED, n)", "CREATE TABLE n(a, b)")  # fmt: skip
        for _ in range(60):
            yield self.statement()

    def statement(self):
        pick, number = self.rng.choice, lambda: self.rng.randint(1, 12)
        values = lambda width: ", ".join(f"({', '.join(pick([str(number()), str(number()), str(number()), 'NULL', 'changes()', 'last_insert_rowid()', '150']) if i else pick([str(number()), 'NULL']) for i in range(width))})" for _ in range(pick([1, 1, 2, 3])))
        where = pick(["", "", f" WHERE id < {number()}", f" WHERE id = {number()}", f" WHERE id > {number()}", " WHERE 0"])
        shown = pick(["", "", "", f" RETURNING {FACTS[7:]}"])
        word = pick(["", "", " OR IGNORE", " OR REPLACE", " OR FAIL", " OR ABORT", " OR ROLLBACK"])
        conflict = pick(["", "", "", " ON CONFLICT DO NOTHING", " ON CONFLICT(id) DO UPDATE SET y = y + 1", " ON CONFLICT(id) DO UPDATE SET y = 1 WHERE id > 5", " ON CONFLICT(x) DO UPDATE SET id = id + 20"])
        choices = [
            f"INSERT{word if not conflict else ''} INTO p VALUES {values(3)}{conflict}{shown}", f"INSERT{word if not conflict else ''} INTO p VALUES {values(3)}{conflict}{shown}", f"INSERT{word} INTO p(x) VALUES {values(1)}{shown}", f"INSERT{word} INTO c(id, p) VALUES {values(2)}{shown}", f"INSERT{word} INTO c(p) VALUES {values(1)}{shown}",
            f"INSERT INTO g VALUES {values(2)}", f"INSERT INTO n VALUES {values(2)}{shown}", "INSERT INTO n DEFAULT VALUES", f"INSERT INTO l VALUES ({pick([number(), 'NULL'])}, 1)",
            f"INSERT INTO n SELECT id, last_insert_rowid() FROM p{where}", f"INSERT INTO n SELECT a, last_insert_rowid() FROM n ORDER BY rowid LIMIT {number()}", "INSERT INTO n SELECT last_insert_rowid(), (SELECT count(*) FROM n) FROM c", "INSERT INTO n SELECT changes(), total_changes()",
            f"UPDATE{word} p SET y = {pick(['y + 1', '1', '150', 'id * 9'])}{where}{shown}", f"UPDATE{word} p SET id = id + {pick([1, 20, 0])}{where}", f"UPDATE{word} p SET x = {pick(['5', 'x', 'id'])}{where}", f"UPDATE c SET id = id + 30{where}{shown}", f"UPDATE c SET p = {number()}{where}", "UPDATE n SET b = last_insert_rowid()",
            f"DELETE FROM p{where}{shown}", f"DELETE FROM p{where}", f"DELETE FROM c{where}{shown}", f"DELETE FROM g{where}", "DELETE FROM n", "DELETE FROM l", "SELECT count(*), sum(a), sum(b) FROM n", "SELECT * FROM p ORDER BY id", "SELECT * FROM c ORDER BY id", "SELECT * FROM g ORDER BY id",
            "INSERT INTO nowhere VALUES (1)", "INSERT INTO p(nothing) VALUES (1)", "SELECT abs(-9223372036854775807 - 1)", "INSERT INTO n VALUES (abs(-9223372036854775807 - 1), 1)", "UPDATE n SET a = abs(-9223372036854775807 - 1)",
            "CREATE TABLE extra(a REFERENCES p)", "INSERT INTO extra VALUES (NULL), (NULL)", "DROP TABLE IF EXISTS extra", "ALTER TABLE n ADD COLUMN z DEFAULT 5", "ALTER TABLE n DROP COLUMN z", "CREATE INDEX IF NOT EXISTS i ON n(a)", "DROP INDEX IF EXISTS i", "ANALYZE", "DROP TABLE g",
        ]  # fmt: skip
        if self.rng.random() < 0.15:
            self.open = not self.open
            return "BEGIN" if self.open else pick(["COMMIT", "ROLLBACK", "ROLLBACK"])
        return pick(choices)


def shown(value):
    """A value as the shells print it."""
    return "" if value is None else str(value)


def compare_session(folder, name, statements):
    """Runs the statements in one session of each program, and asks for the facts after each one. Returns how many each kind was."""
    os.environ["TZ"] = "UTC"
    time.tzset()
    db = folder / f"{name}.db"
    programs.create(db)
    connection = sqlite3.connect(":memory:", isolation_level=None)
    connection.execute("PRAGMA foreign_keys = ON")
    kinds = collections.Counter()
    session = programs.bqlite_session(db)
    for i, sql in enumerate(statements):
        where, before = f"{name}, statement {i + 1}", ("the statements before:", *statements[max(0, i - 12) : i])
        answer = session.run(f"{sql};").splitlines()
        refused = bool(answer) and answer[-1].startswith("error")
        try:
            wanted, reason = ["|".join(map(shown, row)) for row in connection.execute(sql).fetchall()], None
        except sqlite3.Error as error:
            wanted, reason = None, str(error)
        check(refused == (reason is not None), f"{where}: only one program refuses this", sql, f"bqlite: {answer[-3:]}", f"SQLite: {reason or wanted[:3]}", *before)
        check(refused or answer == wanted, f"{where}: another answer", sql, f"bqlite: {answer[:5]}", f"SQLite: {(wanted or [])[:5]}", *before)
        facts, right = session.run(f"{FACTS};").strip(), "|".join(map(str, connection.execute(FACTS).fetchone()))
        check(facts == right, f"{where}: other changes(), total_changes(), last_insert_rowid()", sql, f"bqlite: {facts}", f"SQLite: {right}", *before)
        kinds[f"{sql.split()[0]} {'refused' if refused else 'works'}"] += 1
    session.leave()
    return kinds


def compare_sessions(folder):
    places = [line.split("; ") for line in PLACES.strip().splitlines()]
    kinds = collections.Counter()
    jobs = [(compare_session, folder, f"place{i}", statements) for i, statements in enumerate(places)]
    jobs += [(compare_session, folder, f"facts{seed}", [*Sessions(seed).statements()]) for seed in range(SEEDS * 5)]
    for found in programs.run_together(jobs):
        kinds.update(found)
    for word in ("INSERT", "UPDATE", "DELETE", "DROP", "COMMIT"):
        for result in ("works", "refused"):
            check(kinds[f"{word} {result}"] > 0, f"no {word} that {result}", kinds)
    return kinds


# --- The time, and the plans ---


def check_time(folder):
    """The time stands still while a statement runs, and moves on for the next one, also if the statement is written in the same way."""
    db = folder / "time.db"
    programs.create(db)
    session = programs.bqlite_session(db)
    ask = lambda sql: session.run(f"{sql};").strip()
    ask("CREATE TABLE t(id INTEGER PRIMARY KEY, x); INSERT INTO t WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 30000) SELECT i, i FROM n")
    # Long enough for many milliseconds.
    now = "julianday('now')", "strftime('%J')", "unixepoch('now', 'subsec')", "unixepoch('subsec')", "julianday()", "strftime('%f', 'now')", "strftime('%s %f')"
    for call in now:
        answer = ask(f"SELECT count(DISTINCT {call}) FROM t")
        check(answer == "1", f"{call} changes while a statement runs", answer)
    check(ask(f"SELECT min({now[0]}) = (SELECT max({now[0]}) FROM t WHERE x > 5) FROM t") == "1", "the time in a query inside is another one")
    check(ask("SELECT datetime() = current_timestamp, date('now') = current_date, time() = current_time") == "1|1|1", "CURRENT_TIMESTAMP means another time than 'now'")
    ask("CREATE TABLE log(id INTEGER PRIMARY KEY, at DEFAULT (unixepoch('now', 'subsec')), day DEFAULT (julianday('now')))")
    for sql in ("SELECT unixepoch('now', 'subsec') FROM t WHERE id = 5", "UPDATE t SET x = unixepoch('subsec') WHERE id = 5 RETURNING x", "INSERT INTO log(id) VALUES (NULL) RETURNING at", "SELECT unixepoch(x, 'subsec') FROM (SELECT 'now' AS x FROM t WHERE id = 5)"):
        before = time.time()
        times = []
        for _ in range(5):
            times.append(float(ask(sql)))
            time.sleep(0.002)
        check(len({*times}) == 5 and times == sorted(times) and before - 0.002 < times[0] <= times[-1] < time.time(), "the time stands still between two statements", sql, times)
    check(ask("SELECT count(DISTINCT at), count(DISTINCT day) FROM log") == "5|5", "a DEFAULT keeps the time of an older statement")
    ask("INSERT INTO log(id) SELECT NULL FROM t LIMIT 20000")
    check(ask("SELECT count(DISTINCT at) FROM log WHERE id > 5") == "1", "the time in a DEFAULT changes while a statement runs")
    # A session keeps what it prepared for an INSERT like this one, but not the time.
    ask("DELETE FROM log")
    for _ in range(5):
        ask("INSERT INTO log(id) VALUES (NULL)")
        time.sleep(0.002)
    check(ask("SELECT count(DISTINCT at), count(DISTINCT day) FROM log") == "5|5", "a DEFAULT keeps the time of an older INSERT")
    first, second = (programs.run_bqlite(db, "SELECT random(), hex(randomblob(8));") for _ in range(2))
    check(first != second, "two sessions get the same random numbers", first)
    session.leave()


def check_plans(folder):
    """A hint changes no answer, and does not hide a condition from an index. Without its hints, a query has the same plan."""
    db = folder / "plans.db"
    programs.create(db)
    _, errors = programs.shell(db, HUNDRED + ";")
    check(errors == "", "the tables were refused", errors)
    queries = {
        "t WHERE likely(id = 5)": "t WHERE id = 5", "t WHERE unlikely(x = 3)": "t WHERE x = 3", "t WHERE likelihood(x = 3, 0.9)": "t WHERE x = 3", "t WHERE likely(x = 3 AND id < 9)": "t WHERE x = 3 AND id < 9",
        "t WHERE likely(x = 3) AND y = 2": "t WHERE x = 3 AND y = 2", "t WHERE likely(unlikely(x = 3))": "t WHERE x = 3", "t WHERE LIKELY(x BETWEEN 2 AND 3)": "t WHERE x BETWEEN 2 AND 3", "t WHERE likely(x IN (2, 3))": "t WHERE x IN (2, 3)",
        "u JOIN t ON likely(t.id = u.z)": "u JOIN t ON t.id = u.z", "u LEFT JOIN t ON unlikely(t.id = u.z) WHERE likely(u.id < 5)": "u LEFT JOIN t ON t.id = u.z WHERE u.id < 5",
    }  # fmt: skip
    for query, plain in queries.items():
        hinted, usual = (programs.run_bqlite(db, f"EXPLAIN SELECT * FROM {text};") for text in (query, plain))
        check(hinted == usual and any(re.search("only|up to|the index", line) for line in hinted), f"a hint changes the plan of {query}", plain, *hinted, *usual)
    scan = programs.run_bqlite(db, "EXPLAIN SELECT * FROM t WHERE likely(x) = 3;")
    check(not any("index" in line for line in scan), "likely(x) is not a column", *scan)
    return len(queries)


def main():
    start = time.monotonic()
    with tempfile.TemporaryDirectory() as name:
        folder = pathlib.Path(name)
        programs.build(folder, syncs=False)
        corners, compared, kinds, worst = compare_all(folder)
        print(f"functions: {corners} corners in {len(ZONES)} zones, {compared} calls compared: {kinds}")
        print(f"  the last place of the number differs in {dict(sorted(worst.items()))}, {time.monotonic() - start:.1f} s")
        sessions = compare_sessions(folder)
        check_time(folder)
        plans = check_plans(folder)
        print(f"  {sum(sessions.values())} statements in {len(PLACES.strip().splitlines()) + SEEDS * 5} sessions, {sum(count for kind, count in sessions.items() if 'refused' in kind)} of them refused, {plans} plans with hints, {time.monotonic() - start:.1f} s")


if __name__ == "__main__":
    main()
