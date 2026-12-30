import contextlib
import errno
import io
import os
from pathlib import Path
import select
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.dont_write_bytecode = True
import work_split as work


DEMO_OUTPUT = """work split
6 jobs, 3 agents, 3 rounds

No overlap shown within each round by the supplied paths and shared things.
Shared things are labels you supply. Work split cannot check what they refer to.
Finish each round before starting the next.

Round 1
  Start  guide, search, theme
  Wait   checks - needs search
  Wait   links - overlaps guide (docs/start.md and docs/**), shares @browser with search
  Wait   lag - nothing listed, runs alone

Round 2
  Start  checks, links
  Wait   lag - nothing listed, runs alone

Round 3
  Start  lag
  Note   lag - nothing listed, runs alone

Example card

# links

Round 2 of 3

## Goal

Link the FAQ from the start page.

## May touch

- `docs/start.md`

## Shared things

- `@browser`

According to the supplied list, no other job in this round
uses these shared things.

## Must not touch

Do not create, edit, rename or delete anything outside the
listed scope.

## Waits for

Finish round 1 first (guide, search, theme).
No explicit dependencies.
Shares a path with guide (docs/start.md and docs/**).
Shares @browser with search.

## Hand back

List changed files, checks run, results and anything unresolved.

## Done when

The FAQ link opens docs/faq.md.

## Stop and ask when

You need another path, the goal is unclear, a prerequisite
is incomplete or you find conflicting changes.
"""


def row(name="a", scope="a", after="-", goal="G", done="D"):
    return f"{name} | {after} | {scope} | {goal} | {done}\n"


def jobs(text):
    return work.parse(text.encode())


def rounds(text, agents=3):
    return work.schedule(jobs(text), agents)


def starts(text, agents=3):
    return [[j.name for j in group.start] for group in rounds(text, agents)]


class Parsing(unittest.TestCase):
    def invalid(self, data, message):
        with self.assertRaises(work.InputError) as error:
            work.parse(data if isinstance(data, bytes) else data.encode())
        self.assertEqual(str(error.exception), message)

    def test_encoding_and_lines(self):
        prefix = "   # comment\r\n  \r\n"
        job, = jobs(prefix + " a | | | café | #333333\r\n")
        self.assertEqual((job.line, job.goal, job.done, job.paths), (3, "café", "#333333", {}))
        self.invalid(prefix.encode() + b"a|-|-|\xff|D", "line 3: invalid UTF-8")
        for c in ["\t", "\r", "\0", "\x7f", "\u200b"]:
            self.invalid(prefix + row(goal="G" + c), "line 3: nonprintable character")
        for empty in ["", prefix]:
            self.invalid(empty, "error: no tasks found")

    def test_fields_and_text(self):
        job, = jobs("a|||G|D")
        self.assertEqual((job.after, job.goal, job.done), ([], "G", "D"))
        for bad in ["a|||G", "a|||G|D|"]:
            self.invalid(bad, "line 1: expected 5 fields separated by |")
        self.invalid(row(goal="  "), "line 1: empty goal")
        self.invalid(row(done="  "), "line 1: empty done when")

    def test_names(self):
        longest = "a_1-" * 10
        self.assertEqual(jobs(row(longest))[0].name, longest)
        for name in [longest + "a", "A", "1a", "ä", ""]:
            self.invalid(row(name), f"line 1: invalid task name '{name}' "
                         "(use at most 40 lowercase letters, digits, _ and -, starting with a letter)")
        self.invalid(row(after="A"), "line 1: invalid dependency name 'A'")
        self.invalid(row() + "\n" + row(), "line 3: duplicate 'a' (first on line 1)")

    def test_lists(self):
        task = jobs(row("c", "x, @db, x,@db, Y", "a,b, a") + row() + row("b"))[0]
        self.assertEqual(task.after, ["a", "b"])
        self.assertEqual(list(task.paths), ["x", "Y"])
        self.assertEqual(task.things, ["@db"])
        for value in ["a,,b", "a,-", ",a", "a,", "A, ,b"]:
            self.invalid(row(after=value), "line 1: invalid list in 'after'")
        for value in ["a,,b", "@db,-", "@A, "]:
            self.invalid(row(scope=value), "line 1: invalid list in 'may touch'")

    def test_paths(self):
        valid = ["a/.env", "a/b", "A-9_b/", "a/**", "**"]
        self.assertEqual(list(jobs(row(scope=",".join(valid)))[0].paths), valid)
        for path in ["/a", "a//b", "../b", "a/..", "./b", "a//", "a\\b", "a b", "é"]:
            self.invalid(row(scope=path), f"line 1: invalid relative path '{path}' "
                         "(write it from the project folder, like src/app.py)")
        for path in ["a/*", "a/**/b", "?.py", "**/", "a/**/**"]:
            self.invalid(row(scope=path),
                         f"line 1: unsupported wildcard '{path}' (use folder/** or **)")

    def test_project_relative_path(self):
        self.invalid(row(scope="./src/app.py"), "line 1: invalid relative path './src/app.py' "
                     "(write it from the project folder, like src/app.py)")

    def test_shared_names_and_order(self):
        valid = ["@a", "@" + "a" * 40, "@next-door"]
        self.assertEqual(jobs(row(scope=",".join(valid)))[0].things, valid)
        for label in ["@", "@A", "@a/b", "@*", "@" + "a" * 41]:
            self.invalid(row(scope=label + ",/x"), f"line 1: invalid shared thing '{label}'")
        self.invalid(row(scope="@next"), "line 1: reserved shared thing '@next'")
        self.invalid(row(scope="/x,@next"), "line 1: invalid relative path '/x' "
                     "(write it from the project folder, like src/app.py)")

    def test_validation_order(self):
        unknown = row(after="missing")
        self.invalid(unknown + "bad", "line 2: expected 5 fields separated by |")
        self.invalid(b"bad\n\xff", "line 1: expected 5 fields separated by |")
        self.invalid(row("b", after="b") + unknown, "line 2: unknown dependency 'missing'")

    def test_readme_remaining_work(self):
        readme = Path(__file__).with_name("README.md").read_text(encoding="utf-8")
        self.assertIn("Take finished jobs out of the list, and out of the `after` column too.", readme)
        example = readme.split("Save this as work.txt.\n\n")[1].split("\n\n")[0]
        header, api, test, docs = example.splitlines()
        self.assertTrue(api.strip().startswith("api |"))
        remaining = "\n".join([header, test, docs])
        self.invalid(remaining, "line 2: unknown dependency 'api'")
        self.assertEqual(starts(remaining.replace("| api |", "| - |")), [["test", "docs"]])

    def test_cycle_order(self):
        self.invalid(row(after="a"), "line 1: dependency cycle: a (line 1) -> a (line 1)")
        graph = (row("root", after="b,a") + row("a", after="a") + row("b", after="c")
                 + "\n" + row("c", after="b"))
        self.invalid(graph, "line 5: dependency cycle: b (line 3) -> c (line 5) -> b (line 3)")


class Planning(unittest.TestCase):
    def together(self, a, b):
        self.assertEqual(starts(row("a", a) + row("b", b)), [["a", "b"]])

    def separate(self, a, b):
        self.assertEqual(starts(row("a", a) + row("b", b)), [["a"], ["b"]])

    def test_component_prefix(self):
        self.separate("app", "app/x")
        self.separate("app/x", "app")
        self.together("app", "apple")
        self.together("app", "apple/x")

    def test_paths(self):
        self.separate("A.py", "a.py")
        self.together("A.py", "ab.py")
        self.separate("A/", "a/**")
        self.separate("**", "x/y")
        self.separate("x,y", "z,Y")
        self.together("x,y", "z")

    def test_different_paths_same_thing(self):
        self.separate("x,@db", "y,@db")
        self.together("x,@db", "y,@db2")

    def test_whole_project(self):
        self.together("**", "@db")
        self.separate("**,@db", "@db")

    def test_conflicting_file_order(self):
        readme = Path(__file__).with_name("README.md").read_text(encoding="utf-8")
        self.assertIn("Work split fills each round from the top of the list.", readme)
        a, b = row("a", "x"), row("b", "x")
        self.assertEqual(starts(a + b), [["a"], ["b"]])
        self.assertEqual(starts(b + a), [["b"], ["a"]])

    def test_overlap_summary(self):
        paths = "scripts/INDEX.md,x,y"
        groups = rounds(row("garage-page", paths) + row("links", paths))
        self.assertEqual(groups[0].wait, ["links - overlaps garage-page (scripts/INDEX.md and 2 more)"])
        self.assertIn("Shares a path with garage-page (scripts/INDEX.md and 2 more).",
                      work.card(groups[1].start[0], 2, groups))

    def test_conflict_order(self):
        text = (row("a", "@db,X/,x/y,@phone,z") + row("b", "@car,w")
                + row("c", "@car,@phone,x/Y,z,w,@db"))
        self.assertEqual(rounds(text, 2)[0].wait, [
            "c - overlaps a (x/Y and X/ and 2 more), shares @phone with a, shares @db with a, "
            "overlaps b (w), shares @car with b"])
        shared = row("a", "@db,@phone") + row("b", "@phone,@db")
        self.assertEqual(rounds(shared, 1)[0].wait,
                         ["b - shares @phone with a, shares @db with a"])

    def test_solo_priority(self):
        self.assertEqual(starts(row(scope="")), [["a"]])
        self.together("@db", "@phone")
        self.separate("", "@phone")
        self.separate("@db", "-")
        text = row("a", "") + row("b", "@db") + row("c", "-", "a") + row("d", "-")
        first = rounds(text, 1)[0]
        self.assertEqual(first.wait, ["b - runs alone: a has nothing listed",
                                      "c - needs a", "d - nothing listed, runs alone"])
        self.assertEqual(rounds(row() + row("b", "-"), 1)[0].wait,
                         ["b - nothing listed, runs alone"])

    def test_parent_child_rounds(self):
        parent = row("a", "a")
        child = row("b", "b", "a")
        for text in [parent + child, child + parent]:
            self.assertEqual(starts(text), [["a"], ["b"]])
            self.assertEqual(rounds(text)[0].wait, ["b - needs a"])

    def test_scan_past_blocked(self):
        text = row("a", "x") + row("b", "x,y") + row("c", "y")
        self.assertEqual(starts(text, 2), [["a", "c"], ["b"]])

    def test_reason_priority(self):
        first = row("a", "x,@db") + row("b", "y")
        for scope, after, expected in [
            ("x,@db", "b,a", "needs b, a"), ("@db", "a", "needs a"),
            ("x", "-", "overlaps a (x)"), ("@db", "-", "shares @db with a"),
            ("z", "-", "all agent slots occupied"),
        ]:
            group = rounds(first + row("c", scope, after), 1)[0]
            self.assertEqual(group.wait, ["b - all agent slots occupied", "c - " + expected])

    def test_deterministic_file_order(self):
        a, b = row(), row("b", "b")

        def render(text):
            return work.plan(jobs(text), 3, rounds(text)).encode()

        self.assertEqual(render(a + b), render(a + b))
        self.assertIn(b"  Start  a, b\n", render(a + b))
        self.assertIn(b"  Start  b, a\n", render(b + a))
        self.assertIn(b"within each round by the supplied paths.\n", render(a + b))
        self.assertNotIn(b"Shared things", render(a + b))

    def test_card_history(self):
        text = (row("c", "X,z,@db", "b,a", "Find it.", "Found.")
                + row("a", "x,@db") + row("b", "x,z", "a"))
        groups = rounds(text)
        card = work.card(groups[2].start[0], 3, groups)
        self.assertIn("## Goal\n\nFind it.\n\n## May touch\n\n- `X`\n- `z`", card)
        self.assertIn("## Done when\n\nFound.", card)
        self.assertIn("Finish round 2 first (b).\nExplicit dependencies: b, a.\n"
                      "Shares a path with a (X and x).\nShares @db with a.\n"
                      "Shares a path with b (X and x and 1 more).\n", card)
        first = work.card(groups[0].start[0], 1, groups)
        self.assertIn("May start immediately.\nNo explicit dependencies.", first)
        self.assertNotIn("Shares a path", first)

    def test_card_scope(self):
        for scope in ["", "@phone,@db", "x"]:
            groups = rounds(row(scope=scope))
            card = work.card(groups[0].start[0], 1, groups)
            self.assertEqual("## Shared things" in card, scope.startswith("@"))
            if scope.startswith("@"):
                self.assertIn("## Shared things\n\n- `@phone`\n- `@db`", card)
            if scope != "x":
                self.assertIn("No paths supplied. Investigation only.", card)
                self.assertIn("Do not change any file.", card)
                self.assertIn("Request file scope before making any edits.", card)


class Commands(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "work.txt"
        self.source.write_text(row("a", "a", "b", "café") + row("b", "b"), encoding="utf-8")
        self.directory = self.root / "cards"
        self.args = [str(self.source), "--cards", str(self.directory)]

    def error(self, args, message, status=1):
        with contextlib.redirect_stderr(io.StringIO()) as stream:
            self.assertEqual(work.main(args), status)
        self.assertEqual(stream.getvalue(), "error: " + message + "\n")

    def test_demo(self):
        result = subprocess.run([sys.executable, work.__file__, "--demo"], capture_output=True)
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        self.assertEqual(result.stdout, DEMO_OUTPUT.encode())
        self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_short_writes(self):
        output = io.BytesIO()

        def short_write(fd, data):
            self.assertEqual(fd, 1)
            return output.write(data[:10])

        with patch("work_split.os.write", short_write):
            self.assertEqual(work.main(["--demo"]), 0)
        self.assertEqual(output.getvalue(), DEMO_OUTPUT.encode())

    def interrupt(self, setup, args, message):
        code = """
import os, signal, sys
signal.signal(signal.SIGINT, signal.default_int_handler)
import work_split as work
""" + setup + "\nsys.exit(work.main(sys.argv[1:]))"
        with subprocess.Popen([sys.executable, "-B", "-c", code] + args,
                              cwd=Path(work.__file__).parent, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                child.stdin.write(b"#")
                child.stdin.flush()
                self.assertTrue(select.select([child.stdout], [], [], 5)[0], "child not ready")
                self.assertEqual(child.stdout.read(1), b"!")
                child.send_signal(signal.SIGINT)
                child.wait(timeout=5)
            finally:
                if child.poll() is None:
                    child.kill()
            self.assertEqual(child.stdout.read(), b"")
            self.assertEqual(child.stderr.read(), f"error: {message}\n".encode())
            self.assertEqual(child.returncode, 130)

    def test_interrupt_read(self):
        # Only stream.read() can acknowledge the first byte. The writer stays open until exit.
        self.interrupt("""
import io
class Tasks(io.BufferedReader):
    def read(self):
        first = super().read(1)
        assert first == b"#"
        os.write(1, b"!")
        return first + super().read()
work.open = lambda path, mode: Tasks(sys.stdin.buffer.raw)
""", ["tasks"], "interrupted")

    def test_interrupt_second_card(self):
        self.source.write_bytes(self.source.read_bytes() + row("c", "c").encode())
        self.interrupt("""
original = work.card
def card(job, number, rounds):
    if job.name == "b":
        os.write(1, b"!")
        signal.pause()
    return original(job, number, rounds)
work.card = card
""", self.args, f"interrupted at '{self.directory}/b.md'; completed: a")
        groups = rounds(self.source.read_text(encoding="utf-8"))
        expected = work.card(groups[1].start[0], 2, groups)
        self.assertEqual((self.directory / "a.md").read_bytes(), expected.encode())
        self.assertTrue((self.directory / "b.md").exists())
        self.assertFalse((self.directory / "c.md").exists())

    def test_all_option_combinations(self):
        for source in [str(self.source), "--demo"]:
            for agents in [[], ["--agents", "1"]]:
                for cards in [False, True]:
                    with self.subTest(source=source, agents=agents, cards=cards):
                        target = self.root / ("one" if agents else "three") / Path(source).name.lstrip("-")
                        args = [source] + agents + (["--cards", str(target)] if cards else [])
                        output = work.run(args)
                        self.assertIn(", 1 agent," if agents else ", 3 agents,", output)
                        self.assertEqual(target.exists(), cards)
                        if cards:
                            count = 6 if source == "--demo" else 2
                            self.assertEqual(len(list(target.iterdir())), count)
                            self.assertTrue(output.endswith(f"Wrote {count} cards to {target}.\n"))
                            if source == "--demo":
                                expected = output.split("Example card\n\n")[1].split("Wrote ")[0]
                                if not agents:
                                    expected = DEMO_OUTPUT.split("Example card\n\n")[1]
                                self.assertEqual((target / "links.md").read_bytes(), expected.encode())
                            else:
                                data = (target / "a.md").read_bytes()
                                self.assertIn("café".encode(), data)
                                self.assertNotIn(b"\r", data)
                                self.assertTrue(data.endswith(b".\n"))

    def test_usage(self):
        for command in [
            "", "a b", "a --demo", "--demo a", "--demo --demo", "--unknown",
            "a --unknown", "a --agents", "a --cards", "a --agents --cards d",
            "a --agents 2 --agents 3", "a --cards d --cards e", "a --cards d --agents 2",
            "--agents 2 a", "--cards d a", "a --overwrite", "a --cards d --overwrite",
            "-a", "a --cards -d", "a --agents 0 --unknown", "a --agents 0 --cards",
        ]:
            with self.subTest(command=command):
                self.error(command.split(),
                           "usage: python3 work_split.py (FILE | --demo) [--agents N] [--cards DIR]", 2)
        for args in [[""], ["a", "--cards", ""]]:
            self.error(args, work.USAGE, 2)
        self.assertEqual(work.arguments(["./-a", "--cards", "./-d"]), ("./-a", 3, "./-d"))

    def test_agent_count(self):
        for n in ["1", "99"]:
            self.assertEqual(work.arguments(["--demo", "--agents", n])[1], int(n))
        for n in ["0", "100", "01", "1.5", "-1", "+1", "９", "1 ", "3\n", ""]:
            self.error(["--demo", "--agents", n], "--agents must be an integer from 1 to 99", 2)

    def test_invalid_input_before_directory(self):
        self.source.write_bytes(b"\nnot a row")
        result = subprocess.run([sys.executable, work.__file__] + self.args, capture_output=True)
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (2, b"", b"line 2: expected 5 fields separated by |\n"))
        self.assertFalse(self.directory.exists())

    def test_read_and_directory_errors(self):
        missing = str(self.root / "missing\n\t")
        self.error([missing], f"cannot read '{self.root}/missing\\n\\t' (ENOENT)")
        self.error(self.args[:2] + [str(self.source)],
                   f"cannot prepare directory '{self.source}' (EEXIST)")

    def test_directory_display(self):
        with patch("work_split.write_cards"):
            output = work.run(["--demo", "--cards", "cards\nnew"])
        self.assertTrue(output.endswith("Wrote 6 cards to cards\\nnew.\n"))

    def test_existing_card_survives(self):
        self.directory.mkdir()
        last = self.directory / "b.md"
        last.write_bytes(b"original\x00bytes")
        self.error(self.args, f"card exists '{last}'")
        self.assertEqual(last.read_bytes(), b"original\x00bytes")
        self.assertEqual(list(self.directory.iterdir()), [last])

    def test_directory_and_symlink(self):
        target = self.directory / "a.md"
        target.mkdir(parents=True)
        refusal = f"refusing nonregular card or symlink '{target}'"
        self.error(self.args, refusal)
        target.rmdir()
        with patch("work_split.os.lstat") as inspect:
            inspect.return_value.st_mode = stat.S_IFLNK
            self.error(self.args, refusal)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_input_and_hard_link(self):
        self.directory.mkdir()
        target = self.directory / "a.md"
        os.link(self.source, target)
        for source in [self.source, target]:
            self.error([str(source)] + self.args[1:], f"refusing to overwrite input '{target}'")
        self.assertEqual(list(self.directory.iterdir()), [target])

    def test_inspection_failure(self):
        with patch("work_split.os.lstat", side_effect=OSError(errno.EACCES, "denied")):
            self.error(self.args, f"cannot inspect '{self.directory}/a.md' (EACCES)")

    def test_exclusive_creation(self):
        target = self.directory / "a.md"
        real_open = open

        def race(path, mode, **kwargs):
            if path == str(target):
                target.write_bytes(b"new")
            return real_open(path, mode, **kwargs)

        with patch("builtins.open", race):
            self.error(self.args, f"cannot write '{target}' (EEXIST); completed: none")
        self.assertEqual(target.read_bytes(), b"new")

    def test_final_write_failure(self):
        self.source.write_bytes(self.source.read_bytes() + row("c", "c").encode())
        target = self.directory / "c.md"
        real_open = open

        def fail_last(path, mode, **kwargs):
            stream = real_open(path, mode, **kwargs)
            if path == str(target):
                write = stream.write

                def partial(text):
                    write(text[:4])
                    stream.flush()
                    raise OSError(errno.ENOSPC, "full")

                stream.write = Mock(side_effect=partial)
            return stream

        with patch("builtins.open", fail_last):
            self.error(self.args, f"cannot write '{target}' (ENOSPC); file may be incomplete; completed: a, b")
        self.assertEqual(target.read_bytes(), b"# c\n")
        for name in ["a", "b"]:
            self.assertTrue((self.directory / (name + ".md")).read_bytes().startswith(b"# "))

    def test_output_failure(self):
        with patch("work_split.os.write", side_effect=OSError(errno.EPIPE, "pipe")):
            self.error(["--demo"], "cannot write standard output (EPIPE)")


class Links(unittest.TestCase):
    def test_real_symlinks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "work.txt"
            source.write_text(row() + row("b", "b"), encoding="utf-8")
            directory = root / "cards"
            directory.mkdir()
            link = directory / "a.md"
            missing = root / "missing"
            existing = root / "existing"
            existing.write_bytes(b"original")
            for target in [missing, existing]:
                try:
                    os.symlink(target, link)
                except OSError as exc:
                    self.skipTest(f"The system refused to create a symbolic link: {exc}")
                with contextlib.redirect_stderr(io.StringIO()) as stream:
                    self.assertEqual(work.main([str(source), "--cards", str(directory)]), 1)
                self.assertEqual(stream.getvalue(), f"error: refusing nonregular card or symlink '{link}'\n")
                self.assertEqual(list(directory.iterdir()), [link])
                self.assertEqual(os.readlink(link), str(target))
                self.assertFalse(missing.exists())
                self.assertEqual(existing.read_bytes(), b"original")
                link.unlink()


if __name__ == "__main__":
    unittest.main()
