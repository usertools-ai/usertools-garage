import errno
import io
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from itertools import combinations
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
import board

TOOL = Path(board.__file__).resolve()
START = datetime(2026, 3, 12, 9)
ONE = "search|-|src/|Find cat.|Found.\n"
DEMO = """claim board — fictional demo
$ python3 board.py init
One computer only. Use a local folder.
Created board with 3 jobs.
$ python3 board.py claim checks leo
BLOCKED checks - - - | search | tests/search.py | Test case-insensitive search. | Both case variants pass.
WAITING FOR search
$ python3 board.py claim @next mira
CLAIMED search 1 mira 2026-03-12T09:00:00Z | - | src/search.py | Ignore case in searches. | Cat finds cat and CAT.
$ python3 board.py claim search leo
HELD search 1 mira 2026-03-12T09:00:00Z | - | src/search.py | Ignore case in searches. | Cat finds cat and CAT.
$ python3 board.py end search 1 release
RELEASED search 1
$ python3 board.py claim search leo
CLAIMED search 3 leo 2026-03-12T09:12:00Z | - | src/search.py | Ignore case in searches. | Cat finds cat and CAT.
$ python3 board.py end search 1 done
HELD search 3 leo 2026-03-12T09:12:00Z | - | src/search.py | Ignore case in searches. | Cat finds cat and CAT.
WRONG TICKET 1: this job's ticket is 3
$ python3 board.py end search 3 done
DONE search 3
$ python3 board.py claim search mira
DONE search 3 leo - | - | src/search.py | Ignore case in searches. | Cat finds cat and CAT.
$ python3 board.py claim @next mira
CLAIMED checks 5 mira 2026-03-12T09:15:00Z | search | tests/search.py | Test case-insensitive search. | Both case variants pass.
$ python3 board.py list
DONE search 3 leo - | - | src/search.py | Ignore case in searches. | Cat finds cat and CAT.
HELD checks 5 mira 2026-03-12T09:15:00Z | search | tests/search.py | Test case-insensitive search. | Both case variants pass.
FREE guide - - - | - | docs/** | Update installation instructions. | Both examples use python3.
Demo folder removed.
"""

LISTS = [  # what work split's own tests read: (list, the error or None, the pairs that conflict or None)
    (b'a | a | a | G | D\n', 'work.txt: dependency cycle involving a', None),
    (b'root | b,a | a | G | D\na | a | a | G | D\nb | c | a | G | D\n\nc | b | a | G | D\n', 'work.txt: dependency cycle involving b', None),
    (b'   # comment\r\n  \r\n a | | | caf\xc3\xa9 | #333333\r\n', None, []),
    (b'   # comment\r\n  \r\na|-|-|\xff|D', 'work.txt:3: invalid UTF-8', None),
    (b'   # comment\r\n  \r\na | - | a | G\t | D\n', 'work.txt:3: tab or control character in task', None),
    (b'   # comment\r\n  \r\na | - | a | G\r | D\n', 'work.txt:3: tab or control character in task', None),
    (b'   # comment\r\n  \r\na | - | a | G\x00 | D\n', 'work.txt:3: tab or control character in task', None),
    (b'   # comment\r\n  \r\na | - | a | G\x7f | D\n', 'work.txt:3: tab or control character in task', None),
    (b'   # comment\r\n  \r\na | - | a | G\xe2\x80\x8b | D\n', 'work.txt:3: tab or control character in task', None),
    (b'', 'work.txt: no jobs found', None),
    (b'   # comment\r\n  \r\n', 'work.txt: no jobs found', None),
    (b'a|||G|D', None, []),
    (b'a|||G', 'work.txt:1: expected five fields separated by |', None),
    (b'a|||G|D|', 'work.txt:1: expected five fields separated by |', None),
    (b'a | - | a |    | D\n', 'work.txt:1: goal must contain printable text', None),
    (b'a | - | a | G |   \n', 'work.txt:1: done when must contain printable text', None),
    (b'c | a,b, a | x, @db, x,@db, Y | G | D\na | - | a | G | D\nb | - | a | G | D\n', None, ['a-b']),
    (b'a | a,,b | a | G | D\n', 'work.txt:1: invalid after list', None),
    (b'a | a,- | a | G | D\n', 'work.txt:1: invalid after list', None),
    (b'a | ,a | a | G | D\n', 'work.txt:1: invalid after list', None),
    (b'a | a, | a | G | D\n', 'work.txt:1: invalid after list', None),
    (b'a | A, ,b | a | G | D\n', 'work.txt:1: invalid after list', None),
    (b'a | - | a,,b | G | D\n', 'work.txt:1: invalid may touch list', None),
    (b'a | - | @db,- | G | D\n', 'work.txt:1: invalid may touch list', None),
    (b'a | - | @A,  | G | D\n', 'work.txt:1: invalid may touch list', None),
    (b'a_1-a_1-a_1-a_1-a_1-a_1-a_1-a_1-a_1-a_1- | - | a | G | D\n', None, []),
    (b'a_1-a_1-a_1-a_1-a_1-a_1-a_1-a_1-a_1-a_1-a | - | a | G | D\n', "work.txt:1: invalid task name 'a_1-a_1-a_1-a_1-a_1-a_1-a_1-a_1-a_1-a_1-a' (use at most 40 lowercase letters, digits, _ and -, starting with a letter)", None),
    (b'A | - | a | G | D\n', "work.txt:1: invalid task name 'A' (use at most 40 lowercase letters, digits, _ and -, starting with a letter)", None),
    (b'1a | - | a | G | D\n', "work.txt:1: invalid task name '1a' (use at most 40 lowercase letters, digits, _ and -, starting with a letter)", None),
    (b'\xc3\xa4 | - | a | G | D\n', "work.txt:1: invalid task name '\xe4' (use at most 40 lowercase letters, digits, _ and -, starting with a letter)", None),
    (b' | - | a | G | D\n', "work.txt:1: invalid task name '' (use at most 40 lowercase letters, digits, _ and -, starting with a letter)", None),
    (b'a | A | a | G | D\n', 'work.txt:1: invalid dependency name', None),
    (b'a | - | a | G | D\n\na | - | a | G | D\n', 'work.txt:3: duplicate job a; first seen on line 1', None),
    (b'a | - | a/.env,a/b,A-9_b/,a/**,** | G | D\n', None, []),
    (b'a | - | /a | G | D\n', "work.txt:1: invalid relative path '/a' (write it from the project folder, like src/app.py)", None),
    (b'a | - | a//b | G | D\n', "work.txt:1: invalid relative path 'a//b' (write it from the project folder, like src/app.py)", None),
    (b'a | - | ../b | G | D\n', "work.txt:1: invalid relative path '../b' (write it from the project folder, like src/app.py)", None),
    (b'a | - | a/.. | G | D\n', "work.txt:1: invalid relative path 'a/..' (write it from the project folder, like src/app.py)", None),
    (b'a | - | ./b | G | D\n', "work.txt:1: invalid relative path './b' (write it from the project folder, like src/app.py)", None),
    (b'a | - | a// | G | D\n', "work.txt:1: invalid relative path 'a//' (write it from the project folder, like src/app.py)", None),
    (b'a | - | a\\b | G | D\n', "work.txt:1: invalid relative path 'a\\b' (write it from the project folder, like src/app.py)", None),
    (b'a | - | a b | G | D\n', "work.txt:1: invalid relative path 'a b' (write it from the project folder, like src/app.py)", None),
    (b'a | - | \xc3\xa9 | G | D\n', "work.txt:1: invalid relative path '\xe9' (write it from the project folder, like src/app.py)", None),
    (b'a | - | a/* | G | D\n', "work.txt:1: unsupported wildcard 'a/*' (use folder/** or **)", None),
    (b'a | - | a/**/b | G | D\n', "work.txt:1: unsupported wildcard 'a/**/b' (use folder/** or **)", None),
    (b'a | - | ?.py | G | D\n', "work.txt:1: unsupported wildcard '?.py' (use folder/** or **)", None),
    (b'a | - | **/ | G | D\n', "work.txt:1: unsupported wildcard '**/' (use folder/** or **)", None),
    (b'a | - | a/**/** | G | D\n', "work.txt:1: unsupported wildcard 'a/**/**' (use folder/** or **)", None),
    (b'    # name | after | may touch | goal | done when\n    test | api | tests/api.py | Test search. | Tests pass.\n    docs | - | docs/ | Explain search. | Include an example.', 'work.txt:2: unknown dependency api', None),
    (b'    # name | after | may touch | goal | done when\n    test | - | tests/api.py | Test search. | Tests pass.\n    docs | - | docs/ | Explain search. | Include an example.', None, []),
    (b'a | - | @a,@aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa,@next-door | G | D\n', None, []),
    (b'a | - | @,/x | G | D\n', "work.txt:1: invalid shared thing '@'", None),
    (b'a | - | @A,/x | G | D\n', "work.txt:1: invalid shared thing '@A'", None),
    (b'a | - | @a/b,/x | G | D\n', "work.txt:1: invalid shared thing '@a/b'", None),
    (b'a | - | @*,/x | G | D\n', "work.txt:1: invalid shared thing '@*'", None),
    (b'a | - | @aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa,/x | G | D\n', "work.txt:1: invalid shared thing '@aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'", None),
    (b'a | - | @next | G | D\n', "work.txt:1: reserved shared thing '@next'", None),
    (b'a | - | /x,@next | G | D\n', "work.txt:1: invalid relative path '/x' (write it from the project folder, like src/app.py)", None),
    (b'a | missing | a | G | D\nbad', 'work.txt:2: expected five fields separated by |', None),
    (b'bad\n\xff', 'work.txt:1: expected five fields separated by |', None),
    (b'b | b | a | G | D\na | missing | a | G | D\n', 'work.txt:2: unknown dependency missing', None),
    (b'c | b,a | X,z,@db | Find it. | Found.\na | - | x,@db | G | D\nb | a | x,z | G | D\n', None, ['a-b', 'a-c', 'b-c']),
    (b'a | - |  | G | D\n', None, []),
    (b'a | - | @phone,@db | G | D\n', None, []),
    (b'a | - | x | G | D\n', None, []),
    (b'a | - | app | G | D\nb | - | app/x | G | D\n', None, ['a-b']),
    (b'a | - | app/x | G | D\nb | - | app | G | D\n', None, ['a-b']),
    (b'a | - | app | G | D\nb | - | apple | G | D\n', None, []),
    (b'a | - | app | G | D\nb | - | apple/x | G | D\n', None, []),
    (b'a | - | @db,X/,x/y,@phone,z | G | D\nb | - | @car,w | G | D\nc | - | @car,@phone,x/Y,z,w,@db | G | D\n', None, ['a-c', 'b-c']),
    (b'a | - | @db,@phone | G | D\nb | - | @phone,@db | G | D\n', None, ['a-b']),
    (b'a | - | a | G | D\nb | - | b | G | D\n', None, []),
    (b'b | - | b | G | D\na | - | a | G | D\n', None, []),
    (b'a | - | x,@db | G | D\nb | - | y,@db | G | D\n', None, ['a-b']),
    (b'a | - | x,@db | G | D\nb | - | y,@db2 | G | D\n', None, []),
    (b'a | - | a | G | D\nb | a | b | G | D\n', None, []),
    (b'b | a | b | G | D\na | - | a | G | D\n', None, []),
    (b'a | - | A.py | G | D\nb | - | a.py | G | D\n', None, ['a-b']),
    (b'a | - | A.py | G | D\nb | - | ab.py | G | D\n', None, []),
    (b'a | - | A/ | G | D\nb | - | a/** | G | D\n', None, ['a-b']),
    (b'a | - | ** | G | D\nb | - | x/y | G | D\n', None, ['a-b']),
    (b'a | - | x,y | G | D\nb | - | z,Y | G | D\n', None, ['a-b']),
    (b'a | - | x,y | G | D\nb | - | z | G | D\n', None, []),
    (b'a | - | x,@db | G | D\nb | - | y | G | D\nc | b,a | x,@db | G | D\n', None, ['a-c']),
    (b'a | - | x,@db | G | D\nb | - | y | G | D\nc | a | @db | G | D\n', None, ['a-c']),
    (b'a | - | x,@db | G | D\nb | - | y | G | D\nc | - | x | G | D\n', None, ['a-c']),
    (b'a | - | x,@db | G | D\nb | - | y | G | D\nc | - | @db | G | D\n', None, ['a-c']),
    (b'a | - | x,@db | G | D\nb | - | y | G | D\nc | - | z | G | D\n', None, []),
    (b'a | - | x | G | D\nb | - | x,y | G | D\nc | - | y | G | D\n', None, ['a-b', 'b-c']),
    (b'a | - | @db | G | D\nb | - | @phone | G | D\n', None, []),
    (b'a | - |  | G | D\nb | - | @phone | G | D\n', None, ['a-b']),
    (b'a | - | @db | G | D\nb | - | - | G | D\n', None, ['a-b']),
    (b'a | - |  | G | D\nb | - | @db | G | D\nc | a | - | G | D\nd | - | - | G | D\n', None, ['a-b', 'a-c', 'a-d', 'b-c', 'b-d', 'c-d']),
    (b'a | - | a | G | D\nb | - | - | G | D\n', None, ['a-b']),
    (b'a | - | ** | G | D\nb | - | @db | G | D\n', None, []),
    (b'a | - | **,@db | G | D\nb | - | @db | G | D\n', None, ['a-b']),
]


class BoardCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(folder.name)
        self.now = START

    def command(self, command, code=0, error=""):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = board.main(command.split(), lambda: self.now)
        self.assertEqual((result, err.getvalue()), (code, error), (command, out.getvalue()))
        return out.getvalue()

    def reject(self, command, message):
        self.assertEqual(self.command(command, 1, f"Error: {message}.\n"), "")

    def init(self, text=ONE):
        board.WORK.write_text(text, encoding="utf-8")
        self.assertTrue(self.command("init").startswith("One computer only. Use a local folder.\n"))


class BoardTests(BoardCase):
    def test_input_snapshot(self):
        tasks = """  # comment

  checks | search, guide, search | tests/x, tests/x, @db | #333333 | Both pass.
search | - | src/ | Find  cat. | Found.
guide | | docs/** | Update. | Done.
a-b | guide | | Check. | Done.
b_2 | - | - | Check. | Done.
c | checks | ** | Check. | Done."""
        self.init(tasks.replace("\n", "\r\n"))
        board.WORK.write_bytes(b"")
        self.assertEqual(self.command("list"), """BLOCKED checks - - - | search, guide | tests/x, @db | #333333 | Both pass.
FREE search - - - | - | src/ | Find  cat. | Found.
FREE guide - - - | - | docs/** | Update. | Done.
BLOCKED a-b - - - | guide | - | Check. | Done.
FREE b_2 - - - | - | - | Check. | Done.
BLOCKED c - - - | checks | ** | Check. | Done.
""")

    def test_bad_input(self):
        for line, message in [
            ("a|||x", "expected five fields separated by |"),
            ("a|||x|y|z", "expected five fields separated by |"),
            ("@next|||x|y", "invalid task name '@next' (use at most 40 lowercase letters, digits, _ and -, starting with a letter)"),
            ("A|||x|y", "invalid task name 'A' (use at most 40 lowercase letters, digits, _ and -, starting with a letter)"),
            ("a" * 41 + "|||x|y", f"invalid task name '{'a' * 41}' (use at most 40 lowercase letters, digits, _ and -, starting with a letter)"),
            ("a|@next||x|y", "invalid dependency name"),
            ("a|b,,c||x|y", "invalid after list"),
            ("a||b,-|x|y", "invalid may touch list"),
            ("a|missing||x|y", "unknown dependency missing"),
            ("a||| |y", "goal must contain printable text"),
            ("a|||x|", "done when must contain printable text"),
            ("a|||x\t|y", "tab or control character in task"),
            ("a|||x|y\x00", "tab or control character in task"),
            ("a|||x|y\r", "tab or control character in task"),
            (b"a|||x|\xff", "invalid UTF-8"),
        ]:
            with self.subTest(line=line):
                board.WORK.write_bytes(b"#\n" + (line if isinstance(line, bytes) else line.encode()))
                self.reject("init", "work.txt:2: " + message)
        board.WORK.write_bytes((ONE + "\n" + ONE).encode())
        self.reject("init", "work.txt:3: duplicate job search; first seen on line 1")
        for text, message in [
            ("#\n  ", "no jobs found"),
            ("a|a||x|y", "dependency cycle involving a"),
            ("a|b||x|y\nb|c||x|y\nc|b||x|y", "dependency cycle involving b"),
        ]:
            board.WORK.write_bytes(text.encode())
            self.reject("init", "work.txt: " + message)
        self.assertFalse(board.BOARD.exists())

    def test_bad_scopes(self):
        wildcards = ["*.py", "**/x", "x/*", "x?", "[ab]", "x]"]
        for item in ["/a", "a//b", ".", "..", "a/./x", "b/..", "a//", "a//**",
                     "a b", "a\\b", "é", "@", "@Db", "@next", *wildcards]:
            with self.subTest(item=item):
                board.WORK.write_bytes(f"a||{item}|x|y".encode())
                if item == "@next":
                    error = "reserved shared thing '@next'"
                elif item.startswith("@"):
                    error = f"invalid shared thing '{item}'"
                elif item in wildcards:
                    error = f"unsupported wildcard '{item}' (use folder/** or **)"
                else:
                    error = f"invalid relative path '{item}' (write it from the project folder, like src/app.py)"
                self.reject("init", "work.txt:1: " + error)

    def test_lists(self):
        for data, error, pairs in LISTS:
            with self.subTest(data=data):
                if error is not None:
                    with self.assertRaises(board.Error) as caught:
                        board.parse(io.BytesIO(data))
                    self.assertEqual(str(caught.exception), error)
                    continue
                jobs = board.parse(io.BytesIO(data))
                for reverse in (False, True):
                    conflicts = []
                    for a, b in combinations(sorted(jobs), 2):
                        left, right = (b, a) if reverse else (a, b)
                        if board.reasons(jobs[left], jobs[right]):
                            conflicts.append(f"{a}-{b}")
                    self.assertEqual(conflicts, pairs)

    def test_creation_and_locality(self):
        self.reject("list", ".task-board: no board found; run board.py init")
        self.init()
        self.command("claim search mira")
        Path("other").mkdir()
        os.chdir("other")
        board.WORK.write_bytes(ONE.encode())
        board.BOARD.mkdir()
        self.reject("init", ".task-board: already exists; nothing changed")
        board.BOARD.rmdir()
        board.BOARD.write_bytes(b"keep")
        self.reject("init", ".task-board: already exists; nothing changed")
        self.assertEqual(board.BOARD.read_bytes(), b"keep")
        board.BOARD.unlink()
        self.init()
        self.assertTrue(self.command("list").startswith("FREE search"))

    def test_failed_init(self):
        board.WORK.write_bytes(ONE.encode())
        with patch.object(os, "link", side_effect=OSError(errno.ENOTSUP, "failed")):
            self.reject("init", ".task-board/0.json: atomic hard links unavailable; use a local filesystem that supports them")
        self.assertFalse(board.BOARD.exists())
        self.init()

    def test_unfinished(self):
        board.BOARD.mkdir()
        for command in ["list", "claim search mira"]:
            self.reject(command, ".task-board: this board was not finished; if no init is running, remove .task-board and run init again")
        (board.BOARD / "1.json").write_bytes(b"[]")
        self.reject("list", ".task-board/0.json: missing board record")

    def test_board_files(self):
        self.init()
        (board.BOARD / ".DS_Store").touch()
        self.assertTrue(self.command("list").startswith("FREE search"))
        self.assertTrue(self.command("claim search mira").startswith("CLAIMED search 1"))
        for name in ["x.json", "01.json"]:
            path = board.BOARD / name
            path.touch()
            for command in ["list", "claim search mira"]:
                self.reject(command, f"{path}: invalid board record")
            path.unlink()

    def test_symbolic_links(self):
        self.init()
        original = Path.lstat
        for path, kind in [(board.BOARD, "local directory"), (board.BOARD / "0.json", "regular file")]:
            def lstat(p):
                return os.stat_result((stat.S_IFLNK,) + (0,) * 9) if p == path else original(p)
            with patch.object(Path, "lstat", lstat):
                self.reject("list", f"{path}: expected a {kind}, not a symbolic link")
                self.reject("init", ".task-board: already exists; nothing changed")
        self.assertTrue(self.command("list").startswith("FREE"))

    def test_arguments(self):
        self.init()
        for command in ["", "init work.txt", "claim search", "list search", "end search 1 stop"]:
            self.command(command, 1, board.USAGE + "\n")
        for command in ["claim 1 mira", "end @next 1 done", "claim Search mira"]:
            self.reject(command, "invalid job name")
        for ticket in ["0", "01", "+1", "-1", "１"]:
            self.reject(f"end search {ticket} release", "ticket must be a positive decimal number without leading zeros")
        for agent in ["-mira", ".a", "a" * 33, "a/b", "é"]:
            self.reject("claim search " + agent, "agent must be 1–32 ASCII letters, digits, dots, underscores or hyphens, starting with a letter or digit")
        self.reject("claim guide leo", "job guide is not on this board")
        agent = "A.-_" * 8
        self.command("claim search " + agent)
        self.assertEqual(self.command("claim search " + agent, 2), self.command("list"))
        self.command("end search 1 done")

    def test_bad_snapshot(self):
        self.init()
        path = board.BOARD / "0.json"
        path.unlink()
        self.reject("list", ".task-board: this board was not finished; if no init is running, remove .task-board and run init again")
        path.write_bytes(b'["task-board-v1",[]]')
        self.reject("list", f"{path}: unsupported board version")
        for jobs in [None, [], [[]], [["a", [], ["@next"], "x", "y"]],
                     [["a", ["a"], [], "x", "y"]], [["a", [], ["../"], "x", "y"]],
                     [["a", [], ["src", "src"], "x", "y"]]]:
            path.write_bytes(json.dumps([board.VERSION, jobs]).encode())
            self.reject("claim @next mira", f"{path}: invalid board record")

    def test_bad_history(self):
        self.init(ONE + "checks|search|tests|x|y\nguide||Src/x|x|y")
        (board.BOARD / ".pending-abandoned").write_bytes(b"[")
        self.command("claim search mira")
        claim = json.loads((board.BOARD / "1.json").read_bytes())
        self.assertEqual(claim, ["claim", "search", "mira", "2026-03-12T09:00:00Z"])
        path = board.BOARD / "2.json"
        (board.BOARD / "3.json").write_bytes(b"[]")
        self.reject("list", f"{path}: missing board record")
        (board.BOARD / "3.json").unlink()
        for data in [b"[", b"\xff", ["stop"], ["done", "search", True], ["release", "search", 0],
                     ["claim", "search", "mira"], ["claim", "none", *claim[2:]],
                     claim[:2] + ["!", claim[3]], claim[:3] + ["2026-02-30T12:00:00Z"],
                     claim[:3] + ["2026-03-12T09:00:00.123456Z"],
                     claim[:3] + ["2026-03-12T09:00:00"], claim[:3] + [None]]:
            path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
            self.reject("claim @next leo", f"{path}: invalid board record")
        for data in [claim, ["claim", "checks", *claim[2:]], ["claim", "guide", *claim[2:]],
                     ["release", "checks", 1], ["done", "search", 2]]:
            path.write_bytes(json.dumps(data).encode())
            self.reject("list", f"{path}: inconsistent claim history")
        path.unlink()
        self.command("end search 1 done")
        (board.BOARD / "3.json").write_bytes(json.dumps(claim).encode())
        self.reject("list", ".task-board/3.json: inconsistent claim history")

    def test_completion_and_dependencies(self):
        self.init("checks|guide, search|tests|x|y\n" + ONE + "guide||docs|x|y")
        self.assertIn("WAITING FOR guide, search\n", self.command("claim checks leo", 2))
        self.command("claim @next mira")
        self.command("end search 1 done")
        self.assertEqual(self.command("claim search leo", 2), "DONE search 1 mira - | - | src/ | Find cat. | Found.\n")
        self.assertIn("WAITING FOR guide\n", self.command("claim checks leo", 2))
        self.assertTrue(self.command("claim @next leo").startswith("CLAIMED guide 3"))
        self.assertEqual(self.command("claim @next mira", 2), "NO READY JOB\n")
        self.command("end guide 3 done")
        self.assertTrue(self.command("claim @next mira").startswith("CLAIMED checks 5"))

    def test_delayed_end(self):
        self.init(ONE + "checks|search|tests|x|y")
        self.command("claim search mira")
        self.command("end search 1 release")
        self.assertTrue(self.command("claim checks leo", 2).startswith("BLOCKED"))
        self.command("claim search leo")
        for action in ["release", "done"]:
            with self.subTest(action=action):
                self.assertTrue(self.command(f"end search 1 {action}", 2).startswith("HELD search 3 leo"))
        self.command("end search 3 done")
        self.assertTrue(self.command("end search 3 release", 2).startswith("DONE"))

    def test_empty_scope(self):
        self.init("a|||x|y\nb||@db|x|y\nc|||x|y")
        self.command("claim a mira")
        self.assertEqual(self.command("claim b leo", 2),
                         "CONFLICT b - - - | - | @db | x | y\nCONFLICT WITH a: a has nothing listed\n")
        self.assertEqual(self.command("claim c leo", 2),
                         "CONFLICT c - - - | - | - | x | y\nCONFLICT WITH a: c has nothing listed\n")
        self.command("end a 1 done")
        self.command("claim b leo")

    def test_four_hours(self):
        self.init(ONE + "guide||src/x|x|y")
        self.command("claim search mira")
        for seconds in [-1, 14399, 14400]:
            self.now = START + timedelta(seconds=seconds)
            state = "OLD" if seconds == 14400 else "HELD"
            self.assertTrue(self.command("claim search leo", 2).startswith(state))
        self.assertIn("CONFLICT WITH search: src/x and src/", self.command("claim guide leo", 2))
        self.assertEqual(self.command("claim @next leo", 2), "NO READY JOB\n")
        self.command("end search 1 release")
        self.command("claim guide leo")

    def test_scope_pairs(self):
        for left, right, overlap in [
            ("app", "App/x", True), ("app", "apple", False), ("A/B/", "a/b/**", True),
            ("a/b", "a/c", False), ("**", "x", True), ("**", "@db", False),
            ("@db", "@db", True), ("@db", "@db2", False), ("@db", "db", False),
            ("-", "@db", True), ("-", "-", True), ("x", "-", True),
        ]:
            jobs = board.parse([f"a||{left}|x|y".encode(), f"b||{right}|x|y".encode()])
            for a, b in [("a", "b"), ("b", "a")]:
                self.assertEqual(bool(board.reasons(jobs[a], jobs[b])), overlap, (left, right))

    def test_conflict_details(self):
        self.init("""a||app, @db, @x, lib|x|y
b||docs/, @guide|x|y
c||@x, lib/X, app, docs/**, @db, @guide|x|y
d|a|app|x|y
e|||x|y
f||@free|x|y""")
        self.command("claim b leo")
        self.command("claim a mira")
        self.assertEqual(self.command("claim c mira", 2), """CONFLICT c - - - | - | @x, lib/X, app, docs/**, @db, @guide | x | y
CONFLICT WITH a: lib/X and lib
CONFLICT WITH a: @x
CONFLICT WITH a: @db
CONFLICT WITH b: docs/** and docs/
CONFLICT WITH b: @guide
""")
        self.assertEqual(self.command("claim d leo", 2), "BLOCKED d - - - | a | app | x | y\nWAITING FOR a\n")
        self.assertEqual(self.command("claim e leo", 2).count("e has nothing listed"), 2)
        self.assertTrue(self.command("claim @next mira").startswith("CLAIMED f 3"))
        self.command("end a 2 done")
        self.command("end b 1 release")
        self.command("claim c mira")

    def test_same_path(self):
        self.init("a||app|x|y\nb||app|x|y")
        self.command("claim a mira")
        self.assertEqual(self.command("claim b leo", 2),
                         "CONFLICT b - - - | - | app | x | y\nCONFLICT WITH a: app\n")

    def test_filesystem_failures(self):
        self.init()
        for target, number, message in [
            ("link", errno.ENOTSUP, "atomic hard links unavailable; use a local filesystem that supports them"),
            ("link", errno.EACCES, f"link failed (errno {errno.EACCES})"),
            ("fsync", errno.ENOSPC, f"write failed (errno {errno.ENOSPC})"),
        ]:
            with patch.object(os, target, side_effect=OSError(number, "failed")):
                self.reject("claim search mira", ".task-board/1.json: " + message)
            self.assertEqual(os.listdir(board.BOARD), ["0.json"])
        with patch.object(Path, "unlink", side_effect=PermissionError(errno.EACCES, "failed")):
            self.reject("claim search mira", f".task-board/1.json: cleanup failed (errno {errno.EACCES}); check the board before retrying")
        self.assertTrue(self.command("list").startswith("HELD search 1"))

    def test_demo(self):
        self.init()
        original = Path.cwd()
        saved = (board.BOARD / "0.json").read_bytes()
        for _ in range(2):
            self.assertEqual(self.command("--demo").encode(), DEMO.encode())
        publish = board.publish
        folders = []

        def fail(ticket, record):
            if ticket == 3:
                folders.append(Path.cwd())
                raise RuntimeError
            return publish(ticket, record)

        with patch.object(board, "publish", fail), self.assertRaises(RuntimeError):
            self.command("--demo")
        self.assertFalse(folders[0].exists())
        self.assertEqual(Path.cwd(), original)
        self.assertEqual(board.WORK.read_bytes(), ONE.encode())
        self.assertEqual(os.listdir(board.BOARD), ["0.json"])
        self.assertEqual((board.BOARD / "0.json").read_bytes(), saved)

    def test_ascii_claim(self):
        self.init(ONE.replace("cat", "café"))
        result = subprocess.run([sys.executable, "-B", TOOL, "claim", "search", "mira"],
                                env=dict(os.environ, PYTHONIOENCODING="ascii"), capture_output=True)
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        self.assertTrue(result.stdout.startswith(b"CLAIMED search 1 mira "))
        self.assertIn(b"Find caf\\xe9.", result.stdout)

    def test_utc(self):
        self.init()
        result = subprocess.run([sys.executable, "-B", TOOL, "claim", "search", "mira"],
                                env=dict(os.environ, TZ="Asia/Tokyo"), capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        since = datetime.strptime(result.stdout.split()[4], "%Y-%m-%dT%H:%M:%SZ")
        self.assertLess(abs(datetime.utcnow() - since), timedelta(seconds=5))

    def closed_pipe(self, command, warning=""):
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as pipe:
            result = subprocess.run([sys.executable, "-B", TOOL, *command.split()],
                                    stdout=pipe, stderr=subprocess.PIPE, text=True)
        self.assertEqual((result.returncode, result.stderr),
                         (1, f"Error: cannot write the answer (errno {errno.EPIPE}){warning}.\n"))

    def test_closed_claim(self):
        self.init()
        self.closed_pipe("claim search mira", "; the board may have changed; run list before you try again")
        self.assertTrue(self.command("list").startswith("HELD search 1 mira "))

    def test_claim_without_output(self):
        self.init()
        result = subprocess.run(["/bin/sh", "-c", 'exec "$@" >&-', "sh", sys.executable, "-B", TOOL, "claim", "search", "mira"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (1, "", f"Error: cannot write the answer (errno {errno.EBADF}); the board may have changed; run list before you try again.\n"))
        self.assertTrue(self.command("list").startswith("HELD search 1 mira "))

    def test_closed_list(self):
        for count in [1, 500]:
            with self.subTest(count=count):
                Path(str(count)).mkdir()
                os.chdir(str(count))
                self.init("".join(f"job{i}||file{i}|x|y\n" for i in range(count)))
                self.closed_pipe("list")
                os.chdir("..")

    def test_interrupt(self):
        self.init()
        link = os.link
        for stage, state in [("before", "FREE"), ("after", "HELD")]:
            def interrupt(*args):
                if stage == "after":
                    link(*args)
                raise KeyboardInterrupt
            with patch.object(os, "link", interrupt):
                self.assertEqual(self.command("claim search mira", 130,
                                 "Error: interrupted; the board may have changed; run list before you try again.\n"), "")
            self.assertEqual(sorted(os.listdir(board.BOARD)), ["0.json"] if stage == "before" else ["0.json", "1.json"])
            self.assertTrue(self.command("list").startswith(state))

    def test_writer_crash(self):
        self.init()
        script = """
import os, runpy, signal, sys
stage = sys.argv.pop(1)
link = os.link
def crash(*args):
    if stage == "after":
        link(*args)
    os.kill(os.getpid(), signal.SIGKILL)
os.link = crash
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""
        for stage, state in [("before", "FREE"), ("after", "HELD")]:
            result = subprocess.run([sys.executable, "-B", "-c", script, stage, TOOL, "claim", "search", "mira"])
            self.assertEqual(result.returncode, -signal.SIGKILL)
            self.assertTrue(self.command("list").startswith(state))


class Links(BoardCase):
    def check_links(self, path, kind):
        target = path.rename(Path.cwd() / "original")
        record = target / "0.json" if target.is_dir() else target
        saved = record.read_bytes()
        missing = Path.cwd() / "missing"
        for destination in [target, missing]:
            with self.subTest(destination=destination):
                try:
                    os.symlink(destination, path)
                except OSError as exc:
                    self.skipTest(f"The system refused to create a symbolic link: {exc}")
                try:
                    self.reject("list", f"{path}: expected a {kind}, not a symbolic link")
                    self.reject("claim @next mira", f"{path}: expected a {kind}, not a symbolic link")
                    self.assertEqual(record.read_bytes(), saved)
                    if target.is_dir():
                        self.assertEqual(os.listdir(target), ["0.json"])
                    self.assertFalse(missing.exists())
                finally:
                    path.unlink()

    def test_board_links(self):
        self.init()
        self.check_links(board.BOARD, "local directory")

    def test_record_links(self):
        self.init()
        self.command("claim search mira")
        self.check_links(board.BOARD / "1.json", "regular file")


# Reuse at most 32 interpreters. Each command runs the script through SystemExit.
WORKER = """
import io, json, os, runpy, sys
from contextlib import redirect_stdout, redirect_stderr

def pause(event, args):
    global first
    if event in ("os.link", "os.rename", "os.mkdir") and first:
        first = False
        print("ready", file=sys.__stdout__, flush=True)
        if not sys.stdin.readline():
            raise RuntimeError("barrier closed")

tool = sys.argv[1]
first = False
sys.addaudithook(pause)
for request in sys.stdin:
    folder, command = json.loads(request)
    os.chdir(folder)
    sys.argv = [tool] + command.split()
    first = True
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            runpy.run_path(tool, run_name="__main__")
        except SystemExit as exc:
            code = exc.code
    print(json.dumps([code, out.getvalue(), err.getvalue()]), flush=True)
"""


class RaceTests(BoardCase):
    @classmethod
    def setUpClass(cls):
        cls.workers = []

    @classmethod
    def kill_workers(cls):
        for process in cls.workers:
            process.kill()
        for process in cls.workers:
            process.wait(timeout=5)
            process.stdin.close()
            process.stdout.close()
        cls.workers.clear()

    @classmethod
    def tearDownClass(cls):
        deadline = time.monotonic() + 30
        for process in cls.workers:
            process.stdin.close()
        try:
            for process in cls.workers:
                process.stdout.close()
                process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            cls.kill_workers()
            raise AssertionError("worker shutdown timed out after 30 seconds")
        for process in cls.workers:
            assert process.returncode == 0

    def race(self, *commands, error=""):
        deadline = time.monotonic() + 30
        while len(self.workers) < len(commands):
            self.workers.append(subprocess.Popen(
                [sys.executable, "-B", "-c", WORKER, TOOL],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True))
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.exchange, commands, error)
            try:
                return future.result(timeout=max(0, deadline - time.monotonic()))
            except TimeoutError:
                self.kill_workers()
                self.fail("race timed out after 30 seconds")

    def exchange(self, commands, error):
        group = self.workers[:len(commands)]
        for process, command in zip(group, commands):
            print(json.dumps([str(Path.cwd()), command]), file=process.stdin, flush=True)
        signals = [p.stdout.readline() for p in group]
        for process, line in zip(group, signals):
            if line == "ready\n":
                print("go", file=process.stdin, flush=True)
        replies = [p.stdout.readline() if line == "ready\n" else line for p, line in zip(group, signals)]
        self.assertEqual(signals, ["ready\n"] * len(commands))
        results = sorted(json.loads(line) for line in replies)
        for code, out, err in results:
            self.assertEqual(err, error if code == 1 else "")
        return [(code, out) for code, out, err in results]

    def test_init_race(self):
        board.WORK.write_bytes(ONE.encode())
        results = self.race("init", "init", error="Error: .task-board: already exists; nothing changed.\n")
        self.assertEqual(results, [(0, "One computer only. Use a local folder.\nCreated board with 1 job.\n"), (1, "")])
        self.assertTrue(self.command("list").startswith("FREE search"))

    def test_named_contention(self):
        self.init()
        results = self.race(*["claim search mira"] * 32)
        self.assertEqual([code for code, out in results], [0] + [2] * 31)
        self.assertEqual(results[0], (0, self.command("list").replace("HELD", "CLAIMED")))
        self.assertEqual(results[1:], [(2, self.command("list"))] * 31)

    def test_one_ready(self):
        self.init()
        results = self.race(*["claim @next mira"] * 32)
        self.assertTrue(results[0][1].startswith("CLAIMED search 1 "))
        self.assertEqual(results[1:], [(2, "NO READY JOB\n")] * 31)

    def test_simultaneous_selection(self):
        self.init("".join(f"job{i}||file{i}|x|y\n" for i in range(32)))
        results = self.race(*["claim @next mira"] * 32)
        self.assertEqual([code for code, out in results], [0] * 32)
        self.assertEqual({tuple(out.split()[:3]) for code, out in results},
                         {("CLAIMED", f"job{i}", str(i + 1)) for i in range(32)})
        self.assertEqual(self.command("list").count("HELD"), 32)

    def test_named_conflict_race(self):
        for i, (a, b) in enumerate([("app", "App/x"), ("x, @db", "y, @db"), ("-", "src/")]):
            with self.subTest(a=a, b=b):
                Path(str(i)).mkdir()
                os.chdir(str(i))
                self.init(f"a||{a}|x|y\nb||{b}|x|y")
                results = self.race("claim a mira", "claim b leo")
                self.assertEqual([code for code, out in results], [0, 2])
                self.assertEqual(sorted(os.listdir(board.BOARD)), ["0.json", "1.json"])
                winner = results[0][1].split()[1]
                loser, want, have = ("b", b, a) if winner == "a" else ("a", a, b)
                reason = [f"{want} and {have}", "@db", "a has nothing listed"][i]
                self.assertEqual(results[1][1], f"CONFLICT {loser} - - - | - | {want} | x | y\n"
                                 f"CONFLICT WITH {winner}: {reason}\n")
                os.chdir("..")

    def test_next_conflict_race(self):
        for i, third in enumerate(["c||docs|x|y", ""]):
            Path(str(i)).mkdir()
            os.chdir(str(i))
            self.init("a||app|x|y\nb||App/x|x|y\n" + third)
            results = self.race("claim @next mira", "claim @next leo")
            os.chdir("..")
            self.assertEqual([code for code, out in results], [0, 0 if third else 2])
            self.assertTrue(results[0][1].startswith("CLAIMED a 1 "))
            if third:
                self.assertTrue(results[1][1].startswith("CLAIMED c 2 "))
            else:
                self.assertEqual(results[1], (2, "NO READY JOB\n"))

    def test_ending_race(self):
        self.init()
        self.command("claim search mira")
        results = self.race("end search 1 done", "end search 1 release")
        self.assertIn(results[0], [(0, "DONE search 1\n"), (0, "RELEASED search 1\n")])
        self.assertEqual(results[1], (2, self.command("list")))
        self.assertEqual(len(os.listdir(board.BOARD)), 3)


if __name__ == "__main__":
    unittest.main()
