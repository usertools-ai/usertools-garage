import errno
import io
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import combine


DEMO = """review combiner 1
Sources ["Ada.md", "Bo.md", "Cy.md"]
Commit abc1234 | unknown in 2, 3
Boxes use source:first-last. Context has no box.
A heading keeps its first paragraph. Each list item or table row starts separately.
Blank lines end paragraphs. A line that begins with a new location starts another finding,
unless a list item or heading was already placed by its first line.
Fenced code stays together and supplies no locations.
The location on a block's first line places it.
Without one there, a single location further down does. Several leave it unplaced.
Group by identical path, from the first starting line through +2.
MAYBE means nearby. ONLY means one reviewer here.
Agreement isn't proof.
Original lines begin with > and a space. Controls use ~{HEX}.

MAYBE | "src/io.py" 8-9
[ ] 1:2-11
> - **Descriptor leak** — `src/io.py:8-11`
>   If registration fails, the descriptor stays open.
>   Check pipes too.
>   ```python
>   try:
>       register(fd)
>   except OSError:
>       os.close(fd)
>       raise
>   ```

[ ] 2:1-5
> ### Close the descriptor on registration failure
> \n> At `src/io.py#L9`, the caller still owns the descriptor.
> Close it if registration raises, then re-raise the exception.
> Add a test that forces registration to fail.

ONLY 3 HERE | "src/io.py" 14
[ ] 3:3
> | `src/io.py:14` | **Endless retry.** Permission errors never clear. Retry only transient errors and cap the attempts. |

NOT PLACED
Context 1:1
> Commit: abc1234

[ ] 1:12-14
> - **Shutdown can hang**
>   A worker waiting on an empty queue never sees the stop flag.
>   Send a sentinel before joining the workers.

Context 3:1-2
> | Location | Finding |
> | --- | --- |

Observations 3 placed + 1 not placed = 4.
Coverage 16 placed + 6 not placed = 22 of 22 lines.
"""


def put(name, text):
    Path(name).write_bytes(text if isinstance(text, bytes) else text.encode())


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)

    def cli(self, *args, error=None, status=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = combine.main(list(args))
        self.assertEqual(err.getvalue(), "error: " + error + "\n" if error else "")
        self.assertEqual(result, status)
        if error or args[0] not in ("--help", "--demo"):
            self.assertEqual(out.getvalue(), "")
        return out.getvalue()

    def failure(self, message, *files):
        self.cli("-o", "new", *(files or ("Ada.md",)), error=message, status=1)
        self.assertFalse(Path("new").exists())

    def make(self, text, *others):
        put("Ada.md", text)
        self.cli("-o", "work", "Ada.md", *others)
        result = Path("work").read_bytes().decode()
        Path("work").unlink()
        return result

    def test_demo(self):
        with patch.object(tempfile, "tempdir", os.getcwd()):
            self.assertEqual(self.cli("--demo"), DEMO)
            self.assertEqual(os.listdir(), [])

    def test_help_usage(self):
        help_text = self.cli("--help")
        for part in (combine.RULES, ":12:4", ":12-18", "#L12", "URLs", "absolute paths"):
            self.assertIn(part, help_text)
        for args in ([], ["--demo", "-o", "work"], ["--help", "Ada.md"], ["-o", "work"],
                     ["Ada.md"], ["-o", "-o", "work"], ["-o", "work", "-o", "next", "Ada.md"],
                     ["-o", "work", "Ada.md", "--previous"], ["-o", "work", "Ada.md", "-x"]):
            self.cli(*args, error=combine.USAGE, status=2)
        self.assertEqual(os.listdir(), [])

    def test_names(self):
        put("Bo.md", "b.py:1")
        put("Ada.md", "a.py:1")
        self.cli("-o", "work", "Bo.md", "Ada.md")
        self.cli("-o", "next", "Ada.md", "Bo.md")
        self.assertEqual(Path("work").read_bytes(), Path("next").read_bytes())
        Path("dir").mkdir()
        put("dir/Ada.md", "other")
        self.failure('duplicate reviewer "Ada.md": "Ada.md" and "dir/Ada.md"', "Ada.md", "dir/Ada.md")

    def test_json_names(self):
        name = 'é"\u202e\n.md'
        put(name, "a.py:1")
        sources = self.make("a.py:1", name).split("\n")[1]
        self.assertIn('é\\"\\u202e\\n.md', sources)
        self.assertEqual(json.loads(sources[8:]), ["Ada.md", name])

    def test_lines(self):
        self.assertIn("Context 1:1\n> \n\nObservations 0", self.make("\n"))
        self.assertIn("[ ] 1:1-2\n> é \n>  b\n\nObservations", self.make("é \r\n b\r"))
        self.assertEqual(self.make("a"), self.make("a\n"))
        self.assertIn("Context 1:2-3\n> \n>   ~{0009}\n", self.make("a\n\n  \t\n"))
        self.assertIn("Coverage 0 placed + 2 not placed = 2 of 2 lines.", self.make("a\n\n"))
        put("Ada.md", "")
        self.failure('"Ada.md": empty review')
        for ending in (b"\r", b"\r\n", b"\n"):
            put("Ada.md", b"ok" + ending + b"\xff")
            self.failure('"Ada.md":2: invalid UTF-8')

    def test_commits(self):
        put("Bo.md", "**HeAd** = `ABC1234`")
        result = self.make("**commit:** abc1234\nsha abc1234", "Bo.md")
        self.assertIn("\nCommit abc1234\n", result)
        self.assertIn("Context 1:1\n> **commit:** abc1234", result)
        self.assertIn("Commit abc1234 | unknown in 1\n", self.make("ahead abc1234", "Bo.md"))
        self.assertIn("Commit unknown in 1\n", self.make("commit changes"))
        put("Ada.md", "revision abc1235")
        self.failure('"Bo.md":1: commit abc1234 differs from abc1235 at "Ada.md":1', "Bo.md", "Ada.md")
        self.assertIn("\nCommit abc1234\n", self.make("commit abc1234\n```\nsha: abc12345\n```"))
        self.assertIn("Commit unknown in 1\n", self.make("Commit abc1234, revision=ABC1235"))
        for bad in ("Commit: xyz", "HEAD:123456", "revision: " + "a"*65, "sha: abc1234g"):
            put("Ada.md", "text\n" + bad)
            self.failure('"Ada.md":2: invalid commit declaration')
            self.assertIn("Commit unknown in 1\n", self.make("~~~\n" + bad + "\n~~~"))
        self.assertIn("Commit " + "a"*64 + "\n", self.make("commit " + "a"*64))
        for line in ("Commit:", "sha=", "It passes on a clean commit: nothing left.",
                     "HEAD moved to def5678 later", "if head == tail", "git show HEAD:a.py",
                     "sha = hashlib.sha256()"):
            for text in (line, "```\n" + line + "\n```"):
                result = self.make(text)
                self.assertIn("Commit unknown in 1\n", result)
                self.assertIn("Observations 0 placed + 1", result)
        self.assertIn("Commit abc1234 | unknown in 1\n", self.make("Compare commit def5678 here.", "Bo.md"))
        for line in ("# Commit: abc1234", "- **HEAD** abc1234", "> sha=`abc1234`."):
            result = self.make(line)
            self.assertIn("\nCommit abc1234\n", result)
            self.assertIn("Context 1:1\n> " + line, result)
        put("Ada.md", "Commit: abc1234")
        put("Bo.md", "Commit: def5678")
        self.failure('"Bo.md":1: commit def5678 differs from abc1234 at "Ada.md":1', "Ada.md", "Bo.md")
        put("Bo.md", "Commit: abc12345")
        self.failure('"Bo.md":1: commit abc12345 differs from abc1234 at "Ada.md":1', "Ada.md", "Bo.md")

    def test_continuation(self):
        first = "a.py:1\n" + "more\n"*9
        self.assertIn("[ ] 1:1-11\n", self.make(first + "last"))
        result = self.make(first + "\nlast")
        self.assertIn("[ ] 1:1-10\n", result)
        self.assertIn("Context 1:11\n> \n\n[ ] 1:12\n> last", result)

    def test_list(self):
        result = self.make("- **Title**\n  explanation\n  + nested\n* next\n1) item\n2. item\n**bold**")
        self.assertIn("[ ] 1:1-2\n> - **Title**\n>   explanation", result)
        self.assertIn("[ ] 1:6-7\n", result)
        self.assertIn("Observations 0 placed + 5 not placed", result)

    def test_heading(self):
        result = self.make("  ###### Title\n\n \t\nAt a.py:1\nmore\n# Next\nend")
        self.assertIn("[ ] 1:1-5\n", result)
        self.assertIn("[ ] 1:6-7\n", result)
        self.assertIn("Coverage 5 placed + 2 not placed", result)
        self.assertIn("[ ] 1:1-2\n", self.make("text\n####### Title"))

    def test_table(self):
        result = self.make("before\n |a.py:1|x|\n|:---:| ---: |\n|a.py:2|y|\n|a.py:3|z|\nafter")
        self.assertIn("Context 1:2-3\n>  |a.py:1|x|", result)
        self.assertIn("[ ] 1:4\n> |a.py:2|y|\n\n[ ] 1:5\n", result)
        self.assertIn("Observations 2 placed + 2 not placed", result)
        self.assertIn('"a.py" 1\n[ ] 1:1\n', self.make("| /w/a.py:1 | x |", "--root", "/w"))

    def test_fence(self):
        start = "a.py:8\n  ```` a.py:3\n\n- b.py:2\n~~~\n```` prose\n"
        result = self.make(start + "  ````` \n- next")
        self.assertIn("[ ] 1:1-7\n", result)
        self.assertIn("[ ] 1:8\n", result)
        self.assertIn("Coverage 7 placed + 1 not placed", result)
        self.assertIn("[ ] 1:1-8\n", self.make(start + "```\n- next"))
        self.assertIn("Observations 0 placed + 1", self.make("~~~\na.py:1\n~~~"))
        self.assertIn("Observations 0 placed + 1", self.make("```\n~~~\na.py:1\n```"))

    def test_locations(self):
        for loc in ("`a.py:1`", "**a.py:12:4**", "[a.py:12-18]", "(a.py#L12).",
                    "/a.py:1", "src/io.py:12:\nLeak", "**src/io.py:12:** Leak",
                    "a.py:12: prose", "a-b/_a:123456789!", "_a.py:12_", "|a.py:12|x|", "a.py:12-12"):
            with self.subTest(loc=loc):
                self.assertIn("Observations 1 placed", self.make(loc))
        for loc in ("a.py:0", "a.py:12-8", "a.py:12-", "a.py#L0", "a.py:1:0",
                    "a.py:12:4:5", "a.py:1234567890", "a.py:1.2", "a.py:1more",
                    "https://github.com/a.py:1", "x//a.py:1", "../a.py:1", "x/./a.py:1",
                    "//host/x.py:1", "https://github.com/x.py:1", "~/x.py:1", "a.py:12:x", "a.py:12-:",
                    "éa.py:1", "a:2", "line 12 of io.py", "`my file.py:2`"):
            with self.subTest(loc=loc):
                self.assertIn("Observations 0 placed", self.make(loc))
        self.assertIn('"src/io.py" 12\n', self.make("./src/io.py:12"))

    def test_first_line(self):
        result = self.make("- [P1] Title — /w/a/src/io.py:62-63\nSee lib/x.py:9")
        self.assertIn('"/w/a/src/io.py" 62\n[ ] 1:1-2\n', result)
        result = self.make("a.py:1 and b.py:2\nSee a.py:1")
        self.assertIn("Observations 0 placed + 1", result)
        result = self.make("[src/io.py:3](/w/a/src/io.py:3)\nSee b.py:2", "--root", "/w/a")
        self.assertIn('"src/io.py" 3\n[ ] 1:1-2\n', result)

    def test_wrapped(self):
        for mark in ("-", "##"):
            result = self.make(mark + " **Leak** `src/io.py:8`\n  `lib/x.py:9` calls it too.")
            self.assertIn('"src/io.py" 8\n[ ] 1:1-2\n', result)
        result = self.make("## Findings\na.py:1 first\nb.py:2 second")
        self.assertIn('"a.py" 1\n[ ] 1:1-2\n', result)
        self.assertIn('"b.py" 2\n[ ] 1:3\n', result)
        result = self.make("- Leaks\n  a.py:1 one\n  b.py:2 two")
        self.assertIn('"a.py" 1\n[ ] 1:1-2\n', result)
        self.assertIn('"b.py" 2\n[ ] 1:3\n', result)
        result = self.make("- a.py:1 and b.py:2\n  c.py:3 calls it")
        self.assertIn('"c.py" 3\n[ ] 1:2\n', result)
        self.assertIn("Observations 1 placed + 1 not placed", result)

    def test_roots(self):
        put("Bo.md", "/w/b/src/io.py:1")
        text = "/w/a/src/io.py:1"
        result = self.make(text, "Bo.md")
        self.assertIn('ONLY 1 HERE | "/w/a/src/io.py" 1\n', result)
        self.assertIn('ONLY 2 HERE | "/w/b/src/io.py" 1\n', result)
        roots = ("--root", "/w/a", "--root", "/w/b")
        old = self.make(text, "Bo.md", *roots)
        title = 'MAYBE | "src/io.py" 1'
        self.assertIn(title + "\n[ ] 1:1\n> " + text + "\n\n[ ] 2:1\n> /w/b/src/io.py:1\n", old)
        put("old", old)
        args = ("--previous", "old", "Ada.md", "Bo.md")
        self.cli("-o", "next", *args, *roots)
        line = old.split("\n").index(title) + 1
        self.failure(f'"old":{line}: checklist, original review or --root changed', *args)
        self.assertIn('"/w/ab/src/io.py" 1\n', self.make("/w/ab/src/io.py:1", "--root", "/w/a"))
        for a, b in (("/w/a", "/w/a/b/"), ("/w/a/b/", "/w/a")):
            self.assertIn('"x.py" 1\n', self.make("/w/a/b/x.py:1", "--root", a, "--root", b))
        for bad in ("/", "w/a"):
            self.cli("-o", "new", "--root", bad, "Ada.md", error=combine.USAGE, status=2)

    def test_distinct_locations(self):
        self.assertIn("Observations 2 placed", self.make("a.py:1\n  **[a.py:2]**"))
        self.assertIn("Observations 1 placed", self.make("Title\na.py:1\nSee also a.py:1"))
        self.assertIn("Observations 1 placed", self.make("a.py:1 and a.py#L1"))
        self.assertIn("Observations 1 placed", self.make("a.py:1-5 and `a.py:1-5`"))
        self.assertIn("Observations 0 placed + 1", self.make("a.py:1:2 and a.py:1:3"))
        self.assertIn("Observations 0 placed + 1", self.make("Title\na.py:1\nSee also a.py:2"))
        self.assertIn("Observations 0 placed + 1", self.make("a.py:1 and b.py:1"))

    def test_anchor_8_10_12(self):
        for start in ("8", "8-12", "8-100"):
            for last in (12, 11):
                result = self.make(f"a.py:{start}\na.py:10\na.py:{last}")
                self.assertIn('MAYBE | ONLY 1 HERE | "a.py" 8-10\n', result)
                self.assertIn(f'\nONLY 1 HERE | "a.py" {last}\n', result)

    def test_group_order(self):
        put("Bo.md", "a.py:10\nb.py:8")
        result = self.make("a.py:10\na.py:8", "Bo.md")
        self.assertIn('\nMAYBE | "a.py" 8-10\n[ ] 1:2\n> a.py:8\n\n[ ] 1:1\n> a.py:10\n\n[ ] 2:1', result)
        self.assertIn('\nONLY 2 HERE | "b.py" 8\n', result)
        self.assertIn("NOT PLACED\n(none)\n", result)

    def test_escapes(self):
        line = 'é中文🙂e\u0301 "\\|~{001B}\x1b\t\u202e\u2028\u2029\U000e0001'
        result = self.make(line)
        self.assertIn("Controls use ~~{HEX}.", result)
        self.assertIn('> é中文🙂e\u0301 "\\|~{001B}~~{001B}~~{0009}~~{202E}~~{2028}~~{2029}~~{E0001}\n', result)
        self.assertIn("> ~~~~{001B}\n", self.make("~~\n~\x1b"))
        long = "x"*1000
        self.assertIn("\n> [ ] 2:1\n> NOT PLACED\n> " + long + "\n\n", self.make("[ ] 2:1\nNOT PLACED\n" + long))

    def corrupt(self, text, original, replacement, line):
        put("Ada.md", text)
        check = combine.coverage

        def change(output, reviews, marker):
            self.assertIn(original, output)
            check(output.replace(original, replacement, 1), reviews, marker)

        with patch.object(combine, "coverage", change):
            self.failure(f'"Ada.md":{line}: coverage check failed')

    def test_repeated_lines(self):
        text = "a.py:8\na.py:8"
        result = self.make(text)
        self.assertIn('MAYBE | ONLY 1 HERE | "a.py" 8\n', result)
        self.assertEqual(result.count("> a.py:8\n"), 2)
        self.corrupt(text, "[ ] 1:2", "[ ] 1:1", 1)

    def test_coverage(self):
        self.corrupt("a.py:8\nmore", "> more\n", "", 2)
        self.corrupt("a.py:8  \n\n", "> a.py:8  ", "> a.py:8 ", 1)
        self.corrupt("|x|y|\n|---|---|", "Context 1:1-2\n> |x|y|\n> |---|---|\n", "", 1)
        self.corrupt("a.py:8", "[ ] 1:1", "[ ] 2:1", 1)
        self.corrupt("a.py:8", "[ ] 1:1", "[ ] 1:1-", 1)
        self.corrupt("a.py:8", "> a.py:8", "> a.py:8\n> extra", 1)
        self.corrupt("a.py:8", "> a.py:8", "> ~{FFFFFF}", 1)
        self.corrupt("- first\n- last", "\n\n[ ] 1:2\n> - last", "", 2)

    def test_tick_earlier_group(self):
        original = "b.py:2\nmore\t\n"
        put("Bo.md", original)
        self.cli("-o", "old", "Bo.md")
        old = Path("old").read_text().replace("[ ] 1:1-2", "[x] 1:1-2")
        put("old", old)
        put("Ada.md", "a.py:1 ~")
        args = ("--previous", "old", "Bo.md", "Ada.md")
        self.cli("-o", "next", *args)
        result = Path("next").read_text()
        self.assertIn("[ ] 1:1\n> a.py:1 ~", result)
        self.assertIn("[x] 2:1-2\n> b.py:2\n> more~~{0009}", result)
        line = old.split("\n").index("> more~{0009}") + 1
        changed = f'"old":{line}: checklist, original review or --root changed'
        put("old", old.replace("~{0009}", "~{0008}"))
        self.failure(changed, *args)
        put("old", old)
        put("Bo.md", original.replace("more", "less"))
        self.failure(changed, *args)

    def test_previous(self):
        old = self.make("[ ] prose\n\nend")
        args = ("--previous", "old", "Ada.md")
        put("old", old)
        self.cli("-o", "next", *args)
        self.assertEqual(Path("next").read_bytes(), old.encode())
        for text, error in (("review combiner 2", "1: unsupported checklist"),
                            (old.replace("review combiner 1", "Review Combiner 1"), "1: unsupported checklist"),
                            ("review combiner 1\nSources {}", "2: invalid source list"),
                            (old.replace("Ada.md", "Bo.md"), '2: missing previous reviewer "Bo.md"')):
            put("old", text)
            self.failure('"old":' + error, *args)
        for record in ("> [ ] prose", "Context 1:2", "NOT PLACED"):
            put("old", old.replace(record, record.replace("[ ]", "[x]") if "[" in record else "[x] 1:2"))
            i = old.split("\n").index(record) + 1
            self.failure(f'"old":{i}: checklist, original review or --root changed', *args)
        short = old.rsplit("\n", 3)[0]
        for text, i in ((short, short.count("\n") + 2), (old + "\nextra", old.count("\n") + 2)):
            with self.subTest(i=i):
                put("old", text)
                self.cli("-o", f"new{i}", *args, status=1,
                         error=f'"old":{i}: checklist, original review or --root changed')

    def test_trimmed(self):
        old = self.make("a.py:1\n\n\nend").replace("[ ]", "[x]", 1)
        line = old.split("\n").index("> ") + 1
        put("old", "\n".join(row.rstrip() for row in old.split("\n")))
        self.failure(f'"old":{line}: checklist, original review or --root changed',
                     "--previous", "old", "Ada.md")

    def test_tick_regroup(self):
        old = self.make("a.py:10\na.py:12\n\nnotes")
        put("old", old.replace("[ ] 1:2", "[x] 1:2").replace("[ ] 1:4", "[x] 1:4"))
        put("Bo.md", "a.py:8")
        self.cli("-o", "next", "--previous", "old", "Ada.md", "Bo.md")
        result = Path("next").read_text()
        self.assertIn('MAYBE | "a.py" 8-10\n[ ] 2:1', result)
        self.assertIn('ONLY 1 HERE | "a.py" 12\n[x] 1:2', result)
        self.assertIn("Context 1:3\n> \n\n[x] 1:4", result)

    def test_files(self):
        self.failure('".": not a regular file', ".")
        self.failure('"no\\u001b[31m.md": cannot read (ENOENT)', "no\x1b[31m.md")
        self.failure('"Ada.md": cannot read (ENOENT)')
        put("Ada.md", "text")
        self.cli("-o", "Ada.md", "Ada.md", error='"Ada.md": already exists', status=1)
        self.assertEqual(Path("Ada.md").read_bytes(), b"text")
        self.cli("-o", "dir/new", "Ada.md", error='"dir/new": cannot create (ENOENT)', status=1)
        with patch("builtins.open", side_effect=OSError(99999, "")):
            self.failure('"Ada.md": cannot read (99999)')

    def test_exclusive_and_write_failure(self):
        put("Ada.md", "text")
        real_open = open

        def create(path, mode, **kwargs):
            if mode == "rb":
                return real_open(path, mode)
            self.assertEqual(mode, "x")
            if path == "dangling":
                raise FileExistsError(errno.EEXIST, "")
            stream = real_open(path, mode, **kwargs)
            stream.write("partial")
            stream.write = Mock(side_effect=OSError(errno.ENOSPC, ""))
            return stream

        with patch("builtins.open", create):
            self.cli("-o", "dangling", "Ada.md", error='"dangling": already exists', status=1)
            self.cli("-o", "new", "Ada.md", status=1,
                     error='"new": write failed (ENOSPC); file may be incomplete')
        self.assertEqual(Path("new").read_bytes(), b"partial")

    def test_demo_failure(self):
        with patch("tempfile.TemporaryDirectory", side_effect=OSError(errno.EACCES, "")):
            self.cli("--demo", status=1,
                     error=f'"{tempfile.gettempdir()}": demo setup or cleanup failed (EACCES)')
        with patch("tempfile.gettempdir", side_effect=FileNotFoundError(errno.ENOENT, "")):
            self.cli("--demo", status=1,
                     error='"temporary folder": demo setup or cleanup failed (ENOENT)')
        with patch.object(tempfile, "tempdir", os.getcwd()):
            with patch("combine.combine", side_effect=combine.Error("failed")):
                self.cli("--demo", status=1, error="failed")
            self.assertEqual(os.listdir(), [])

    def test_ascii(self):
        result = subprocess.run([sys.executable, "-B", combine.__file__, "--demo"],
                                env=dict(os.environ, PYTHONIOENCODING="ascii"),
                                capture_output=True, timeout=5)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, DEMO.encode("ascii", "backslashreplace"))

    def test_closed_output(self):
        def check(arg, code, **kwargs):
            result = subprocess.run([sys.executable, "-B", combine.__file__, arg],
                                    stderr=subprocess.PIPE, timeout=5, **kwargs)
            self.assertEqual(result.stderr, f"error: cannot write standard output ({code})\n".encode())
            self.assertEqual(result.returncode, 1)

        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as pipe:
            for arg in ("--demo", "--help"):
                with self.subTest(arg=arg):
                    check(arg, "EPIPE", stdout=pipe)
        check("--demo", "EBADF", preexec_fn=lambda: os.close(1))

    def interrupt(self, *args):
        script = """
import builtins, os, signal, sys, tempfile
signal.signal(signal.SIGINT, signal.default_int_handler)
sys.path.insert(0, os.path.dirname(sys.argv[1]))
import combine

def wait(*args):
    os.write(1, b"!")
    signal.pause()

def create(path, mode, **kwargs):
    stream = builtins.open(path, mode, **kwargs)
    if mode == "x":
        stream.write("partial")
        stream.write = wait
    return stream

if sys.argv[2] == "--demo":
    tempfile.tempdir = os.getcwd()
    combine.combine = wait
else:
    combine.open = create
sys.exit(combine.main(sys.argv[2:]))
"""
        with subprocess.Popen([sys.executable, "-B", "-c", script, combine.__file__, *args],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                self.assertTrue(select.select([child.stdout], [], [], 5)[0])
                self.assertEqual(child.stdout.read(1), b"!")
                if args == ("--demo",):
                    self.assertEqual(len(os.listdir()), 1)
                child.send_signal(signal.SIGINT)
                out, err = child.communicate(timeout=5)
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)
            self.assertEqual(out, b"")
            self.assertEqual(child.returncode, 130, err)
            return err

    def test_interrupt_write(self):
        put("Ada.md", "text")
        self.assertEqual(self.interrupt("-o", "work", "Ada.md"),
                         b'error: interrupted; "work" may be incomplete\n')
        self.assertEqual(Path("work").read_bytes(), b"partial")

    def test_interrupt_demo(self):
        self.assertEqual(self.interrupt("--demo"), b"error: interrupted\n")
        self.assertEqual(os.listdir(), [])


class Links(unittest.TestCase):
    def test_links(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory, "Ada.md")
            target = Path(directory, "target")
            output = Path(directory, "work")
            put(source, "text")
            for exists in (False, True):
                if exists:
                    put(target, "original")
                try:
                    os.symlink(target, output)
                except OSError as e:
                    self.skipTest(f"The system refused to create a symbolic link ({e})")
                with self.assertRaises(combine.Error) as caught:
                    combine.combine(str(output), [str(source)])
                self.assertEqual(str(caught.exception), f'{combine.quote(str(output))}: already exists')
                self.assertTrue(output.is_symlink())
                if exists:
                    self.assertEqual(target.read_bytes(), b"original")
                else:
                    self.assertFalse(target.exists())
                output.unlink()


if __name__ == "__main__":
    unittest.main()
