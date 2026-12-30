import errno
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

sys.dont_write_bytecode = True
import pair


DEMO_OUTPUT = """Demo: checking a shopping basket
3 rounds, 6 runs, 60 seconds per run.
Demo logs are temporary.

before: 1 of 3 failed    after: 1 of 3 failed
Both copies failed at least once.
A few runs prove little.
With a steady 1-in-10 failure chance, 3 independent runs
would miss it about 73% of the time.

Demo folder removed.
"""


class PairTests(unittest.TestCase):
    def setUp(self):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
            signal.signal(sig, signal.default_int_handler if sig == signal.SIGINT else signal.SIG_DFL)
        for sig in (signal.SIGCHLD, signal.SIGTSTP):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.paths = [str(self.base / side) for side in ("before", "after")]
        for path in self.paths:
            Path(path).mkdir()
        location = patch.object(tempfile, "tempdir", str(self.base))
        location.start()
        self.addCleanup(location.stop)

    def call(self, args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = pair.main(args)
        self.out, self.err = out.getvalue(), err.getvalue()
        self.assertNotIn("Traceback", self.err)
        return status

    def check(self, script="pass", rounds=1, args=()):
        return self.call(["--rounds", str(rounds)] + self.paths +
                         ["--", sys.executable, "-B", "-c", script, *args])

    def logs(self):
        root, = self.base.glob("test-pair-*")
        return root

    def table(self):
        return (self.logs() / "runs.tsv").read_text()

    def test_demo(self):
        self.assertEqual(self.call(["--demo"]), 0)
        self.assertEqual(self.out, DEMO_OUTPUT)
        self.assertEqual(self.err, "")
        self.assertFalse(list(self.base.glob("test-pair-*")))

    def test_handlers_at_exit(self):
        self.assertEqual(self.call(["--help"]), 0)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
            self.assertIs(getattr(signal.getsignal(sig), "__func__", None), pair.Comparison.interrupt)
            signal.signal(sig, signal.SIG_IGN)
        self.assertEqual(self.call(["--help"]), 0)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
            self.assertEqual(signal.getsignal(sig), signal.SIG_IGN)

    def test_help_and_bounds(self):
        self.assertEqual(self.call(["--help"]), 0)
        self.assertIn("python3 pair.py", self.out)
        args = self.paths + ["--", "run", "--rounds", "--", "a b"]
        self.assertEqual(pair.parse(args), (10, 60, self.paths, args[3:]))
        for n, s in [(1, 1), (100, 86400)]:
            options = ["--rounds", "00" + str(n), "--timeout", str(s)]
            self.assertEqual(pair.parse(options + args)[:2], (n, s))

    def test_invalid_arguments(self):
        invalid = "Invalid arguments. Run with --help to see the command."
        missing = "Missing test command. Put it after --."
        bad = [
            ([], invalid), (["--demo", "--help"], invalid),
            (self.paths + ["--timeout", "--", "cmd"], invalid),
            (["--unknown\n\x1b"], r"Unknown option --unknown\n\x1b. Run with --help."),
            (["--rounds", "5"] * 2, "Repeated option --rounds. Give it once."),
            (["--demo"] * 2, "Repeated option --demo. Give it once."),
            (self.paths, missing), (self.paths + ["--"], missing),
        ]
        for value in ("0", "101", "+1", "-1", "1.5", "１", " 2", "1e2"):
            bad.append((["--rounds", value], f"Invalid --rounds {value}. Choose 1 through 100."))
        for value in ("0", "86401"):
            bad.append((["--timeout", value], f"Invalid --timeout {value}. Choose 1 through 86400 seconds."))
        for args, expected in bad:
            with self.subTest(args=args):
                self.assertEqual(self.call(args), 2)
                self.assertEqual(self.err, expected + "\n")
        self.assertFalse(list(self.base.glob("test-pair-*")))

    def test_missing_separator(self):
        for command in (["python3", "x.py"], ["pytest", "-q"], ["-q"], ["--help", "--help"]):
            with self.subTest(command=command):
                self.assertEqual(self.call(self.paths + command), 2)
                self.assertEqual(self.err, "Missing test command. Put it after --.\n")

    def test_paths(self):
        before, after = self.paths
        bad = after + "\n\x1b\u200b"
        file = self.base / "file"
        file.touch()
        for paths, error in [
            ([before, before + "/../before"], f"Both paths lead to {before}. Choose two separate copies."),
            ([str(self.base), after], "One copy is inside the other. Choose separate folders."),
            ([before, bad], fr"Cannot use {after}\n\x1b\u200b: {os.strerror(errno.ENOENT)}. Choose an accessible folder."),
            ([str(file), after], f"Cannot use {file}: {os.strerror(errno.ENOTDIR)}. Choose an accessible folder."),
        ]:
            self.assertEqual(self.call(paths + ["--", "cmd"]), 2)
            self.assertEqual(self.err, error + "\n")
        with patch.object(os, "access", return_value=False):
            self.assertEqual(self.check(), 2)
            self.assertIn(os.strerror(errno.EACCES), self.err)

    def test_temp_inside_copy(self):
        nested = Path(self.paths[1]) / "temp"
        nested.mkdir()
        for path, temp in zip(self.paths, (self.paths[0], str(nested))):
            with self.subTest(temp=temp), patch.dict(os.environ, TMPDIR=temp), \
                    patch.object(tempfile, "mkdtemp", wraps=tempfile.mkdtemp) as make, \
                    patch.object(pair.Comparison, "launch", return_value=(0, "")) as launch:
                tempfile.tempdir = None
                self.assertEqual(self.check(), 2)
                self.assertEqual(self.err, f"Cannot create results inside {path}. "
                                 "Set TMPDIR to a folder outside both copies.\n")
                make.assert_not_called()
                launch.assert_not_called()

    def test_temp_current_directory(self):
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.base)
        samefile = os.path.samefile

        for in_tmp in (False, True):
            def alias(left, right):
                if str(right) in ("/tmp", "/var/tmp", "/usr/tmp"):
                    return in_tmp and str(right) == "/tmp" and samefile(left, self.base)
                return samefile(left, right)

            with self.subTest(in_tmp=in_tmp), patch.object(os.path, "samefile", alias), \
                    patch.object(tempfile, "_candidate_tempdir_list", return_value=[str(self.base)]), \
                    patch.object(tempfile, "mkdtemp", wraps=tempfile.mkdtemp) as make, \
                    patch.object(pair.Comparison, "launch", return_value=(0, "")) as launch:
                tempfile.tempdir = None
                if in_tmp:
                    self.assertEqual(self.check(), 0)
                    self.assertEqual(launch.call_count, 2)
                else:
                    self.assertEqual(self.check(), 2)
                    self.assertEqual(self.err, "Cannot create a results folder: no temporary folder is writable. "
                                     "Set TMPDIR to a folder outside both copies.\n")
                    make.assert_not_called()
                    launch.assert_not_called()

    def test_deleted_current_directory(self):
        self.addCleanup(os.chdir, Path.cwd())
        cwd = self.base / "deleted"
        cwd.mkdir()
        os.chdir(cwd)
        cwd.rmdir()
        self.assertEqual(self.check(), 0, self.err)
        self.assertIn("1\tbefore\t0\tno\n1\tafter\t0\tno", self.table())

    def test_inside_read_only_copy(self):
        before = Path(self.paths[0])
        fixture = before / "value"
        fixture.write_text("unchanged")
        fixture.chmod(0o444)
        cwd = Path.cwd()
        try:
            os.chdir(before)
            self.assertEqual(self.check(), 0)
        finally:
            os.chdir(cwd)
        self.assertEqual(fixture.read_text(), "unchanged")
        self.assertEqual(list(before.iterdir()), [fixture])
        self.assertEqual(list(Path(self.paths[1]).iterdir()), [])
        root = self.logs()
        self.assertIn(f"Logs: {root}/", self.out)
        self.assertTrue(self.out.endswith(f"To remove these logs, delete {root}\n"))
        self.assertEqual((root / "001-before.log").read_bytes(), b"")
        self.assertEqual(self.table(), "round\tside\toutcome\ttruncated\n1\tbefore\t0\tno\n1\tafter\t0\tno\n")

    def test_pwd(self):
        (Path(self.paths[0]) / "broken").touch()
        self.paths = [os.path.relpath(path) for path in self.paths]
        script = """
import os
from pathlib import Path
pwd = os.environ["PWD"]
if pwd != os.getcwd():
    raise SystemExit(2)
raise SystemExit((Path(pwd) / "broken").exists())
"""
        with patch.dict(os.environ, PWD=str(self.base)):
            self.assertEqual(self.check(script), 1)
            self.assertEqual(os.environ["PWD"], str(self.base))
        self.assertIn("before: 1 of 1 failed    after: 0 of 1 failed", self.out)
        self.assertIn("1\tbefore\t1\tno\n1\tafter\t0\tno", self.table())

    def test_alternation(self):
        marker = self.base / "order"
        script = """
from pathlib import Path
import os, sys, time
assert sys.stdin.read() == ""
assert sys.argv[1:] == ["$x *", "--timeout"]
assert os.environ["PAIR_TEST"] == "yes"
with open("../busy", "x"):
    time.sleep(0.01)
    with open("../order", "a") as order:
        order.write(Path.cwd().name[0].upper())
os.remove("../busy")
raise SystemExit(127 if Path.cwd().name == "after" else 1)
"""
        with patch.dict(os.environ, PAIR_TEST="yes"):
            status = self.check(script, 2, ["$x *", "--timeout"])
        self.assertEqual(marker.read_text(), "BABA")
        self.assertEqual(status, 0)
        self.assertIn("Both copies failed every time.", self.out)
        self.assertIn("1\tbefore\t1\tno\n1\tafter\t127\tno\n", self.table())

    def test_announcement_and_evidence(self):
        original = pair.Comparison.launch

        def launch(obj, run, path, *args):
            root = self.logs()
            self.assertIn(f"1 round, 2 runs, 60 seconds per run.\nLogs: {root}/\n", sys.stdout.getvalue())
            self.assertTrue((root / f"001-{Path(path).name}.log").exists())
            if path == self.paths[1]:
                self.assertIn("1\tbefore\t0\tno\n", self.table())
                self.assertEqual((root / "001-before.log").read_bytes(), b"ready\n")
            return original(obj, run, path, *args)

        with patch.object(pair.Comparison, "launch", launch):
            self.assertEqual(self.check('print("ready")'), 0)
        self.assertNotIn("ready", self.out)

    def test_closed_pipe(self):
        reader, writer = os.pipe()
        os.close(reader)
        err = io.StringIO()
        with os.fdopen(writer, "w") as pipe, redirect_stdout(pipe), redirect_stderr(err):
            with patch.object(pair.subprocess, "Popen") as launch:
                self.assertEqual(pair.main(["--demo"]), 2)
                launch.assert_not_called()
        self.assertIn("Output closed. Run again with an open output destination.", err.getvalue())
        self.assertIn("Incomplete comparison.\nNo complete rounds.", err.getvalue())
        err.close()
        with redirect_stdout(pipe), redirect_stderr(err):
            self.assertEqual(pair.main(["--demo"]), 2)

    def test_closed_stderr(self):
        out, err = io.StringIO(), io.StringIO()
        err.close()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(pair.main(self.paths + ["--", str(self.base / "absent")]), 2)
        self.assertIn(f"Cannot start {self.base / 'absent'} in round 1, before", out.getvalue())
        self.assertIn("Incomplete comparison.\nNo complete rounds.", out.getvalue())
        self.assertIn("To remove these logs", out.getvalue())

    def test_progress(self):
        self.assertEqual(self.check(), 0)
        self.assertEqual(self.err, "")
        pair.shutil.rmtree(self.logs())
        self.assertEqual(self.check(rounds=3), 0)
        self.assertEqual(self.err, "round 1 of 3 done\nround 2 of 3 done\n")
        root = self.logs()
        self.assertEqual(self.out, f"3 rounds, 6 runs, 60 seconds per run.\nLogs: {root}/\n\n"
                         f"{pair.summary([(0, 0)] * 3)}\n\nTo remove these logs, delete {root}\n")

    def test_progress_stderr_failure(self):
        for closed in (True, False):
            out, err = io.StringIO(), io.StringIO()
            if closed:
                err.close()
            else:
                err.write = Mock(side_effect=BrokenPipeError)
            results = [(0, ""), (1, "")] * 2 + [(0, "later message"), (1, "")]
            with self.subTest(closed=closed), redirect_stdout(out), redirect_stderr(err), \
                    patch.object(pair.Comparison, "launch", side_effect=results):
                self.assertEqual(pair.main(["--rounds", "3"] + self.paths + ["--", "cmd"]), 1)
                self.assertIn("later message\n", out.getvalue())
                self.assertIn("before: 0 of 3 failed    after: 3 of 3 failed", out.getvalue())
                self.assertNotIn("of 3 done", out.getvalue())
                if not closed:
                    err.write.assert_called_once_with("round 1 of 3 done")

    def test_progress_interrupted(self):
        def launch(obj, run, *args):
            if run.startswith("round 2, after"):
                obj.interrupt()
            return 0, ""

        with patch.object(pair.Comparison, "launch", launch):
            self.assertEqual(self.check(rounds=3), 2)
        self.assertEqual(self.err, "round 1 of 3 done\nStopped before the end. Check the completed rounds below.\n")

    def test_closed_during_summary(self):
        out, err = io.StringIO(), io.StringIO()

        def finish(*args):
            out.close()
            return 0, ""

        with redirect_stdout(out), redirect_stderr(err), patch.object(pair.Comparison, "launch", finish):
            self.assertEqual(pair.main(["--rounds", "1"] + self.paths + ["--", "cmd"]), 2)
        self.assertIn("Incomplete comparison.\nbefore: 0 of 1 failed", err.getvalue())
        self.assertIn("A few runs prove little.", err.getvalue())

    def test_exit_codes(self):
        for statuses, expected in [([0, 0], 0), ([0, 1], 1), ([1, 0], 1),
                                   ([1, 1, 0, 1], 0), ([1, 0, 0, 1], 0)]:
            with self.subTest(statuses=statuses):
                with patch.object(pair.Comparison, "launch", side_effect=[(s, "") for s in statuses]):
                    self.assertEqual(self.check(rounds=len(statuses) // 2), expected)

    def program(self, args, **env):
        return subprocess.run([sys.executable, "-B", pair.__file__, *args],
                              env={**os.environ, "TMPDIR": str(self.base), **env},
                              capture_output=True, timeout=5)

    def test_program_exit_codes(self):
        args = ["--rounds", "1"] + self.paths + ["--", sys.executable, "-B", "-c"]
        for command, code in [(args + ["import os; raise SystemExit(os.getcwd().endswith('after'))"], 1),
                              ([], 2), (args + ["pass"], 0)]:
            with self.subTest(code=code):
                self.assertEqual(self.program(command).returncode, code)

    def test_ignored_sigchld(self):
        script = """
import pair, signal, sys
signal.alarm(5)
signal.signal(signal.SIGCHLD, signal.SIG_IGN)
sys.exit(pair.main(sys.argv[1:]))
"""
        result = subprocess.run([sys.executable, "-B", "-c", script, "--rounds", "1", *self.paths,
                                 "--", sys.executable, "-B", "-c", "raise SystemExit(1)"],
                                env=dict(os.environ, TMPDIR=str(self.base)), capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("1\tbefore\t1\tno\n1\tafter\t1\tno", self.table())

    def test_sigtstp(self):
        script = """
import pair, signal, sys
signal.alarm(5)
signal.signal(signal.SIGTSTP, signal.SIG_DFL)
sys.exit(pair.main(sys.argv[1:]))
"""
        command = """
from pathlib import Path
import signal, time
signal.alarm(4)
Path("../ready").touch()
while not Path("../go").exists():
    time.sleep(0.01)
raise SystemExit(signal.getsignal(signal.SIGTSTP) != signal.SIG_DFL)
"""
        with subprocess.Popen([sys.executable, "-B", "-c", script, "--rounds", "1", *self.paths,
                               "--", sys.executable, "-B", "-c", command],
                              env=dict(os.environ, TMPDIR=str(self.base)), preexec_fn=os.setpgrp,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as tool:
            try:
                for _ in range(200):
                    if (self.base / "ready").exists():
                        break
                    pair.time.sleep(0.01)
                else:
                    self.fail("Command did not start")
                tool.send_signal(signal.SIGTSTP)
                (self.base / "go").touch()
                out, err = tool.communicate(timeout=2)
            finally:
                tool.kill()
        self.assertEqual(tool.returncode, 0, err)
        self.assertIn(b"Neither copy failed", out)

    def test_latin1(self):
        temp = self.base / "雪"
        temp.mkdir()
        result = self.program(["--rounds", "1"] + self.paths + ["--", sys.executable, "-B", "-c", "pass"],
                              TMPDIR=str(temp), PYTHONIOENCODING="latin-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(br"\u96ea/test-pair-", result.stdout)
        self.assertIn(b"Neither copy failed", result.stdout)

    def test_start_error(self):
        self.assertEqual(self.call(self.paths + ["--", str(self.base / "absent")]), 2)
        self.assertEqual(self.err, f"Cannot start {self.base / 'absent'} in round 1, before ({self.paths[0]}): "
                         f"{os.strerror(errno.ENOENT)}. Check the command and its permissions.\n")
        self.assertIn("before\tstart-error", self.table())
        self.assertIn("No complete rounds.", self.out)

    def test_start_command(self):
        self.assertEqual(self.call(self.paths + ["--", "./pytset\n", "-q"]), 2)
        self.assertEqual(self.err, f"Cannot start ./pytset\\n in round 1, before ({self.paths[0]}): "
                         f"{os.strerror(errno.ENOENT)}. Check the command and its permissions.\n")

    def test_missing_script(self):
        self.assertEqual(self.call(["--rounds", "1"] + self.paths +
                                   ["--", sys.executable, "-B", "missing.py"]), 0)
        self.assertIn("Both copies failed every time.\nCheck a log: the command itself may not work.\n", self.out)

    def test_failure_counts(self):
        unequal = "They didn't fail equally often."
        advice = "Check a log: the command itself may not work."
        for b, a, extra in [
            (1, 2, [unequal]), (2, 1, [unequal]),
            (1, 3, [unequal, advice]), (3, 1, [unequal, advice]),
            (1, 1, []), (3, 3, [advice]),
            (0, 3, []), (3, 0, []),
        ]:
            with self.subTest(before=b, after=a):
                pairs = [(i < b, i < a) for i in range(3)]
                lines = pair.summary(pairs).splitlines()
                expected = [pair.observation(3, b, a), *extra, "A few runs prove little."]
                if (b, a) != (3, 3):
                    expected.extend(["With a steady 1-in-10 failure chance, 3 independent runs",
                                     "would miss it about 73% of the time."])
                self.assertEqual(lines[1:], expected)

    def test_log_advice(self):
        advice = "Check a log: the command itself may not work."
        for passing in [(0, 1), (1, 0)]:
            self.assertIn(advice, pair.summary([(1, 1), passing]))
        self.assertEqual(self.check("assert sum([2, 3]) == 6"), 0)
        self.assertIn(f"Both copies failed every time.\n{advice}\n", self.out)

    def test_signal(self):
        self.assertEqual(self.check("import os, signal; os.kill(os.getpid(), signal.SIGTERM)"), 2)
        self.assertIn("before\tsignal-15", self.table())
        self.assertIn("ended by signal 15. Check its log and try again.", self.err)

    def test_capture_tail(self):
        script = """
import os
if os.path.basename(os.getcwd()) == 'after':
    os.write(1, b'x')
os.write(1, b'a' * (1024 * 1024 - 2))
os.write(2, bytes([0, 255]))
"""
        self.assertEqual(self.check(script), 0)
        expected = b"a" * (1024 * 1024 - 2) + b"\0\xff"
        self.assertEqual((self.logs() / "001-before.log").read_bytes(), expected)
        self.assertEqual((self.logs() / "001-after.log").read_bytes(),
                         b"[the beginning is missing]\n" + expected)
        self.assertIn("before\t0\tno\n1\tafter\t0\tyes", self.table())

    def test_tail_limit(self):
        child = Mock()
        child.poll.return_value = None
        tail = bytearray()
        chunks = iter([b"x" * 65536] * 64)

        def read(*args):
            self.assertLessEqual(len(tail), pair.LIMIT + 1)
            chunk = next(chunks, b"")
            if not chunk:
                child.poll.return_value = 0
            return chunk

        with patch.object(pair.select, "poll"), patch.object(os, "read", read), \
                patch.object(os, "killpg", side_effect=ProcessLookupError):
            self.assertEqual(pair.supervise(child, "run", 60, lambda: False, tail), (0, ""))
        self.assertEqual(len(tail), pair.LIMIT + 1)

    def test_timeout_excludes_after(self):
        script = """
import os, signal
if os.path.basename(os.getcwd()) == 'after':
    signal.alarm(4)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    for _ in range(32):
        os.write(1, b'x' * 65536)
    signal.pause()
"""
        read = os.read
        received = 0

        def count(*args):
            nonlocal received
            data = read(*args)
            received += len(data)
            return data

        ticks = iter([60, 60, 61, 62])
        clock = Mock()
        clock.monotonic.side_effect = lambda: next(ticks, 62) if received > pair.LIMIT else 0
        with patch.object(os, "read", count), patch.object(pair, "time", clock), \
                patch.object(pair, "group", wraps=pair.group) as group, \
                patch.object(pair, "supervise", wraps=pair.supervise) as supervise:
            status = self.check(script)
        child = supervise.call_args.args[0]
        self.assertEqual(child.wait(timeout=5), -signal.SIGKILL)
        self.assertIn("No complete rounds.", self.out)
        self.assertEqual(status, 2)
        self.assertIn("after\ttimeout\tyes", self.table())
        self.assertIn("exceeded 60 seconds. Check its log or raise --timeout.", self.err)
        self.assertTrue((self.logs() / "001-after.log").read_bytes().endswith(b"x"))
        self.assertEqual([c.args[1] for c in group.call_args_list if c.args[1]], [signal.SIGTERM, signal.SIGKILL])

    def test_just_before_deadline(self):
        child = Mock()
        child.poll.side_effect = [None, 0]
        with patch.object(pair, "time") as clock, patch.object(pair.select, "poll") as poll:
            clock.monotonic.side_effect = [0, 0.99, 0.999]
            poll.return_value.poll.return_value = [1]
            with patch.object(os, "read", return_value=b""), \
                    patch.object(os, "killpg", side_effect=ProcessLookupError) as probe:
                self.assertEqual(pair.supervise(child, "run", 1, lambda: False, bytearray()), (0, ""))
                probe.assert_called_once_with(child.pid, 0)

    def test_quiet_child(self):
        script = """
import os, signal, time
from pathlib import Path
if Path.cwd().name == "after":
    raise SystemExit(not Path("../ended").exists())
reader, writer = os.pipe()
if os.fork():
    os.close(writer)
    raise SystemExit(os.read(reader, 1) != b"x")
signal.alarm(5)
os.close(1)
os.close(2)
def finish(*args):
    time.sleep(1)
    Path("../ended").touch()
    os._exit(0)
signal.signal(signal.SIGTERM, finish)
os.write(writer, b"x")
signal.pause()
"""
        out, err = io.StringIO(), io.StringIO()
        err.close()
        with redirect_stdout(out), redirect_stderr(err):
            status = pair.main(["--rounds", "1"] + self.paths + ["--", sys.executable, "-B", "-c", script])
        self.assertIn("left something running. It was ended.", out.getvalue())
        self.assertIn("Neither copy failed", out.getvalue())
        self.assertEqual(status, 0)
        self.assertIn("before\t0\tno\n1\tafter\t0\tno", self.table())

    def test_escaped_child(self):
        script = """
import os, signal, time
from pathlib import Path
reader, writer = os.pipe()
if os.fork():
    os.close(writer)
    assert os.read(reader, 1) == b"x"
    if os.environ["MODE"] != "exit":
        print("ready", flush=True)
        time.sleep(4)
    raise SystemExit(3)
os.setsid()
signal.alarm(5)
signal.signal(signal.SIGTERM, lambda *_: Path("signalled").touch())
os.write(writer, b"x")
while not Path("done").exists():
    time.sleep(0.02)
Path("survived").touch()
"""
        warning = "run left something running that test pair can't end. Look for it before you go on."
        for mode, result in [("exit", 3), ("timeout", "timeout"), ("stop", "interrupted")]:
            with self.subTest(mode=mode):
                path = self.base / mode
                path.mkdir()
                child = subprocess.Popen([sys.executable, "-B", "-c", script], cwd=path,
                                         env=dict(os.environ, MODE=mode), start_new_session=True,
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                calls = []
                killpg = os.killpg

                def record(pid, sig):
                    self.assertEqual(pid, child.pid)
                    self.assertNotIn("gone", calls)
                    calls.append(sig)
                    try:
                        killpg(pid, sig)
                    except ProcessLookupError:
                        calls.append("gone")
                        raise

                with child.stdout, patch.object(os, "killpg", record):
                    if mode != "exit":
                        self.assertTrue(pair.select.select([child.stdout], [], [], 3)[0])
                        self.assertEqual(child.stdout.readline(), b"ready\n")
                    outcome, message = pair.supervise(child, "run", 0 if mode == "timeout" else 5,
                                                      lambda: mode == "stop", bytearray())
                (path / "done").touch()
                self.assertEqual(outcome, result)
                self.assertIn(warning, message)
                if mode == "timeout":
                    self.assertIn("exceeded 0 seconds.", message)
                self.assertEqual(calls[-2:], [0, "gone"])
                if mode == "exit":
                    self.assertEqual(calls, [0, "gone"])
                for _ in range(100):
                    if (path / "survived").exists():
                        break
                    pair.time.sleep(0.01)
                self.assertTrue((path / "survived").exists())
                self.assertFalse((path / "signalled").exists())

    def test_group_probes(self):
        sleep = pair.time.sleep
        for persistent in (False, True):
            probes = []
            signals = []

            def respond(pid, sig):
                if sig:
                    signals.append(sig)
                else:
                    probes.append(pid)
                    if not persistent and probes.count(pid) == 3:
                        raise ProcessLookupError(errno.ESRCH, "gone")
                raise PermissionError(errno.EPERM, "denied")

            with self.subTest(persistent=persistent), patch.object(os, "killpg", respond), \
                    patch.object(pair, "time") as clock:
                clock.monotonic.side_effect = range(100)
                clock.sleep.side_effect = lambda delay: sleep(0.01)
                self.assertEqual(self.check("raise SystemExit(3)"), 0)
                table = self.table()
                pair.shutil.rmtree(self.logs())
                self.assertIn("before\t3\tno\n1\tafter\t3\tno", table)
                if persistent:
                    self.assertIn(f"Cannot stop round 1, before ({self.paths[0]}): "
                                  "it is still running. Check for remaining processes.", self.err)
                    self.assertEqual(signals, [signal.SIGTERM, signal.SIGKILL] * 2)
                else:
                    self.assertEqual(len(probes), 6)
                    self.assertNotIn(signal.SIGKILL, signals)
                    self.assertEqual(self.err, "")

    def test_interrupt_between_runs(self):
        for count, text in [(1, "No complete rounds."), (2, "before: 0 of 1 failed    after: 0 of 1 failed")]:
            calls = []

            def launch(*args):
                calls.append(1)
                if len(calls) == count:
                    signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
                return 0, ""

            with patch.object(pair.Comparison, "launch", launch):
                self.assertEqual(self.check(rounds=2), 2)
            self.assertEqual(len(calls), count)
            self.assertIn("Incomplete comparison.\n" + text, self.out)
            self.assertEqual(self.err, "Stopped before the end. Check the completed rounds below.\n")

    def test_demo_interruption(self):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
            with self.subTest(sig=sig):
                status, out, err = self.signal_demo(sig)
                self.assertEqual(status, 2, err)
                self.assertIn("Stopped before the end. Check the completed rounds below.", err)
                self.assertIn("Demo folder removed.", out)
                self.assertFalse(list(self.base.glob("test-pair-*")))

    def test_ignored_hup(self):
        status, out, err = self.signal_demo(signal.SIGHUP, ignore=True)
        self.assertEqual(status, 0, err)
        self.assertIn("before: 0 of 3 failed    after: 0 of 3 failed", out)
        self.assertFalse(list(self.base.glob("test-pair-*")))

    def signal_demo(self, sig, ignore=False):
        script = r"""
import os, pair, signal, sys
signal.alarm(5)
ignore = sys.argv[1] == "True"
if ignore:
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
pair.DEMO = 'import time; print("started", flush=True); time.sleep(0.1 if %s else 2)' % ignore
read = os.read
def announce(*args):
    data = read(*args)
    if data == b"started\n":
        print("ready", file=sys.stderr, flush=True)
    return data
os.read = announce
supervise = pair.supervise
def observe(child, *args):
    result = supervise(child, *args)
    if not ignore:
        assert child.wait(timeout=3) in (-signal.SIGTERM, -signal.SIGKILL), child.returncode
    return result
pair.supervise = observe
remove = pair.shutil.rmtree
def cleanup(root):
    if not ignore:
        assert "before\tinterrupted" in (root / "runs.tsv").read_text()
        assert (root / "001-before.log").read_bytes() == b"started\n"
    remove(root)
pair.shutil.rmtree = cleanup
sys.exit(pair.main(["--demo"]))
"""
        with subprocess.Popen([sys.executable, "-B", "-c", script, str(ignore)],
                              env=dict(os.environ, TMPDIR=str(self.base)),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as tool:
            self.assertTrue(pair.select.select([tool.stderr], [], [], 3)[0])
            self.assertEqual(tool.stderr.readline(), "ready\n")
            tool.send_signal(sig)
            out, err = tool.communicate(timeout=5)
            return tool.returncode, out, err

    def test_sentences(self):
        for b, a, sentence in [
            (0, 2, "Every after run failed. Every before run passed."),
            (2, 2, "Both copies failed every time."),
            (1, 1, "Both copies failed at least once."),
            (1, 2, "Both copies failed at least once."),
            (2, 1, "Both copies failed at least once."),
            (0, 0, "Neither copy failed in these runs."),
            (0, 1, "Only the after copy failed, and sometimes it passed."),
            (1, 0, "Only the before copy failed."),
            (2, 0, "Only the before copy failed."),
        ]:
            self.assertEqual(pair.observation(2, b, a), sentence)

    def test_all_failed_chance(self):
        self.assertEqual(pair.summary([(1, 2)] * 3).splitlines()[-1], "A few runs prove little.")

    def test_chances(self):
        self.assertEqual(pair.summary([]), "No complete rounds.")
        for n, text in [(3, "about 73%"), (43, "about 1%"), (44, "under 1%")]:
            self.assertIn(f"would miss it {text} of the time.", pair.summary([(0, 0)] * n))

    def test_existing_log_survives(self):
        make = tempfile.mkdtemp

        def plant(**kwargs):
            root = make(**kwargs)
            (Path(root) / "001-before.log").write_bytes(b"sentinel")
            return root

        with patch.object(tempfile, "mkdtemp", plant), patch.object(pair.Comparison, "launch", return_value=(0, "")) as launch:
            status = self.check()
        log = self.logs() / "001-before.log"
        self.assertEqual(log.read_bytes(), b"sentinel")
        launch.assert_not_called()
        self.assertEqual(status, 2)
        self.assertIn(f"Cannot write {log}: {os.strerror(errno.EEXIST)}. Check permissions and free space.", self.err)

    def test_storage_failures(self):
        original = Path.open
        for operation, name in [("write", "001-before.log"), ("flush", "runs.tsv"), ("close", "001-after.log")]:
            def faulty(path, *args):
                file = original(path, *args)
                if path.name != name:
                    return file
                if operation == "close":
                    close = file.close

                    def fail_close():
                        close()
                        raise OSError(errno.ENOSPC, "full")

                    file.close = fail_close
                else:
                    setattr(file, operation, Mock(side_effect=OSError(errno.ENOSPC, "full")))
                return file

            with self.subTest(operation=operation), patch.object(Path, "open", faulty), \
                    patch.object(pair, "supervise", wraps=pair.supervise) as launch:
                if operation == "write":
                    self.assertEqual(self.call(["--timeout", "1"] + self.paths +
                                               ["--", sys.executable, "-B", "-c", "import time; time.sleep(3)"]), 2)
                    self.assertIn("exceeded 1 second. Check its log or raise --timeout.\nDisk full at ", self.err)
                else:
                    self.assertEqual(self.check(rounds=2), 2)
                self.assertIn("Disk full at ", self.err)
                self.assertIn(f"{name}. Free some space and run again.", self.err)
                self.assertEqual(launch.call_count, {"write": 1, "flush": 0, "close": 2}[operation])
                if operation == "close":
                    self.assertIn("before: 0 of 1 failed", self.out)

    def test_folder_errors(self):
        error = OSError(errno.EACCES, "denied", "folder")
        with patch.object(tempfile, "mkdtemp", side_effect=error):
            self.assertEqual(self.check(), 2)
        self.assertEqual(self.err, "Cannot create folder: denied. Choose a writable location.\n")
        with patch.object(pair.shutil, "rmtree", side_effect=error), \
                patch.object(pair.Comparison, "launch", return_value=(0, "")):
            self.assertEqual(self.call(["--demo"]), 2)
        self.assertEqual(self.err, f"Cannot remove demo folder {self.logs()}: denied. Remove it by hand.\n")
        self.assertNotIn("Demo folder removed.", self.out)

    def test_read_and_stop_errors(self):
        with patch.object(pair.select, "poll") as poll:
            poll.return_value.poll.side_effect = OSError(errno.EIO, "read error")
            self.assertEqual(self.check(), 2)
        self.assertIn(f"Cannot read output from round 1, before ({self.paths[0]}): "
                      "read error. Check the command and retry.", self.err)
        with patch.object(os, "killpg", side_effect=OSError(errno.EPERM, "denied")):
            self.assertTrue(pair.group(Mock(), signal.SIGTERM, "run"))
        with patch.object(os, "killpg", side_effect=OSError(errno.EIO, "denied")):
            with self.assertRaises(pair.Problem) as caught:
                pair.group(Mock(), signal.SIGTERM, "run")
        self.assertEqual(str(caught.exception), "Cannot stop run: denied. Check for remaining processes.")


if __name__ == "__main__":
    unittest.main()
