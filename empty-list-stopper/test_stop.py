import ast
import errno
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import MagicMock, call, patch

sys.dont_write_bytecode = True
import stop

USAGE = """python3 stop.py run PRODUCER [ARG ...] ::: COMMAND [ARG ...]
python3 stop.py --demo
python3 stop.py --help
"""
HELP = USAGE + """
The producer must write a NUL byte after each filename.
List stopper inserts -- before the filenames passed to the command.

Exit  Meaning
   0  Consumer succeeded, help displayed or demo passed
   1  Consumer ran and failed
   2  Invalid invocation, producer failure, invalid list or execution error
   3  Successful producer returned zero entries
 130  Interrupted by keyboard
"""
DEMO = r"""Three files
stop: entries=3
received: [b'--', b'space name.py', b'line\nbreak.py', b'-leading.py']
exit: 0

No files
stop: entries=0
stop: empty list, command skipped
exit: 3

Producer failed after returning one file
stop: producer exited 7, list discarded
exit: 2
"""
PYTHON = [sys.executable, "-I", "-c"]
TOOL = [sys.executable, "-I", stop.__file__]
RECORD = """
import os, sys
with open("calls", "a") as log:
    print(list(map(os.fsencode, sys.argv[1:])), file=log)
assert sys.stdin.buffer.read() == b""
"""
CONSUMER = PYTHON + [RECORD]
ONE = "stop: entries=1\n"


class StopTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)
        Path("a").touch()

    def check_calls(self, expected):
        try:
            lines = Path("calls").read_text().splitlines()
        except FileNotFoundError:
            lines = []
        self.assertEqual([ast.literal_eval(line) for line in lines], expected)

    def check(self, args, code, err="", out="", calls=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            actual = stop.main(args)
        self.check_calls(calls or [])
        self.assertEqual((actual, stderr.getvalue(), stdout.getvalue()), (code, err, out))

    def producer(self, data, finish=""):
        script = (f"import sys; sys.stdout.buffer.write({data!r}); "
                  f"sys.stdout.flush(); {finish}")
        return ["run"] + PYTHON + [script, ":::"]

    def simulate(self, data, err, code=2, *, producer_exit=0, result=0, names=None):
        with patch("stop.subprocess.Popen") as start:
            child = start.return_value
            child.returncode = producer_exit
            if isinstance(data, OSError):
                child.stdout.read.side_effect = data
            else:
                child.stdout = io.BytesIO(data)
            if not isinstance(result, OSError):
                result = MagicMock(returncode=result)
            start.side_effect = [child, result]
            self.check(["run", "p", ":::", "c"], code, err)
            calls = [call([b"p"], cwd=None, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)]
            if isinstance(data, bytes):
                self.assertEqual(child.stdout.tell(), len(data))
            if names is not None:
                calls.append(call([b"c", b"--"] + names, cwd=None, stdin=subprocess.DEVNULL))
            self.assertEqual(start.call_args_list, calls)

    def test_help_and_usage(self):
        self.check(["--help"], 0, out=HELP)
        for args, message in [
            ([], "expected run, --demo or --help"),
            (["bad"], "expected run, --demo or --help"),
            (["--help", "x"], "--help takes no arguments"),
            (["--demo", "x"], "--demo takes no arguments"),
            (["run", "p", "x:::y"], "missing ::: separator"),
            (["run", "p", ":::"], "missing command after :::"),
            (["run", ":::"] + CONSUMER, "missing producer before :::"),
        ]:
            with self.subTest(args=args):
                self.check(args, 2, f"stop: {message}\n" + USAGE)

    def test_pipe_cannot_replace_producer(self):
        result = subprocess.run(TOOL + ["run", ":::"] + CONSUMER,
                                input=b"a\0", capture_output=True)
        self.check_calls([])
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, ("stop: missing producer before :::\n" + USAGE).encode())

    def test_closed_input_and_literal_arguments(self):
        script = ("import sys; assert not sys.stdin.buffer.read(); "
                  "print('producer', file=sys.stderr); print('a', end='\\0')")
        consumer = RECORD + "print('consumer', file=sys.stderr); print('done')"
        args = ["run"] + PYTHON + [script, ":::"] + PYTHON + [consumer, ":::", "*"]
        result = subprocess.run(TOOL + args, input=b"other\0", capture_output=True)
        self.check_calls([[b":::", b"*", b"--", b"a"]])
        self.assertEqual((result.returncode, result.stdout), (0, b"done\n"))
        self.assertEqual(result.stderr, b"producer\nstop: entries=1\nconsumer\n")

    def test_late_producer_failure(self):
        self.check(self.producer(b"a\0", "sys.exit(7)") + CONSUMER, 2,
                   "stop: producer exited 7, list discarded\n")

    def test_producer_signal(self):
        finish = "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"
        self.check(self.producer(b"a\0", finish) + CONSUMER, 2,
                   "stop: producer killed by signal 15, list discarded\n")

    def test_size_and_failure_precedence(self):
        name = b"x" * 1048575
        with patch("stop.os.stat", return_value=os.stat("a")):
            self.simulate(name + b"\0", ONE, 0, names=[name])
        self.simulate(name + b"x\0", "stop: producer output exceeds 1048576 bytes\n")
        self.simulate(name + b"x" * 70000, "stop: producer exited 7, list discarded\n",
                      producer_exit=7)
        self.simulate(b"\0x", "stop: producer exited 7, list discarded\n", producer_exit=7)
        self.simulate(OSError(errno.EIO, ""), "stop: producer exited 7, list discarded\n",
                      producer_exit=7)

    def test_framing(self):
        self.simulate(b"a\0", ONE, 0, names=[b"a"])
        self.simulate(b"", "stop: entries=0\nstop: empty list, command skipped\n", 3)
        self.simulate(b"a", "stop: producer output missing final NUL at byte 2\n")
        self.simulate(b"\0a", "stop: producer output missing final NUL at byte 3\n")
        self.simulate(b"\0", "stop: producer output has empty entry 1\n")
        self.simulate(b"a\0\0", "stop: producer output has empty entry 2\n")

    def test_newline_filename(self):
        Path("line\nbreak").touch()
        self.check(self.producer(b"line\nbreak\0") + CONSUMER, 0, ONE,
                   calls=[[b"--", b"line\nbreak"]])

    def test_order_and_duplicates(self):
        names = [b"space name", b"line\nbreak", b"-dash", b"*", b"space name", b"end "]
        for name in names:
            Path(os.fsdecode(name)).touch()
        data = b"\0".join(names) + b"\0"
        self.simulate(data.replace(b"-dash", b"\0-dash\0"),
                      "stop: producer output has empty entry 3\n")
        self.check(self.producer(data) + CONSUMER, 0, "stop: entries=6\n",
                   calls=[[b"--"] + names])

    def test_undecodable_bytes(self):
        try:
            with open(b"\xff", "xb"):
                pass
        except OSError as exc:
            if exc.errno not in (errno.EILSEQ, errno.EINVAL, errno.EPERM):
                raise
            self.skipTest(str(exc))
        self.check(self.producer(b"\xff\0") + CONSUMER, 0, ONE, calls=[[b"--", b"\xff"]])

    def test_path_checks(self):
        os.mkdir("dir")
        os.mkfifo("fifo")
        real_stat = os.stat

        # Model link targets without creating symlinks.
        def lookup(path, *, follow_symlinks=True):
            if path in (b"link", b"dangling"):
                self.assertTrue(follow_symlinks)
                path = b"a" if path == b"link" else b"absent"
            return real_stat(path)

        with patch("stop.os.stat", lookup):
            self.simulate(b"a\0link\0", "stop: entries=2\n", 0, names=[b"a", b"link"])
            self.simulate(b"missing\nfile\0a\0dangling\0dir\0fifo\0",
                          "stop: entries=5\n"
                          "stop: entry 1 b'missing\\nfile' cannot be checked (ENOENT)\n"
                          "stop: entry 3 b'dangling' cannot be checked (ENOENT)\n"
                          "stop: entry 4 b'dir' is not a regular file\n"
                          "stop: entry 5 b'fifo' is not a regular file\n")

    def test_execution_errors(self):
        with patch("stop.subprocess.Popen", side_effect=OSError(errno.ENOENT, "")):
            self.check(["run", "bad\nname", ":::"] + CONSUMER, 2,
                       "stop: producer b'bad\\nname' could not start (ENOENT)\n")
        self.simulate(OSError(errno.EIO, ""), "stop: producer b'p' output read failed (EIO)\n")
        self.simulate(b"a\0", ONE + "stop: command b'c' could not start (errno 9999)\n",
                      result=OSError(9999, ""), names=[b"a"])
        self.simulate(b"a\0", ONE + "stop: command b'c' arguments and environment too large, no run\n",
                      result=OSError(errno.E2BIG, ""), names=[b"a"])
        self.simulate(b"a\0", ONE + "stop: command killed by signal 15\n", 1,
                      result=-15, names=[b"a"])

    def test_consumer_exits_3(self):
        self.check(self.producer(b"a\0") + PYTHON + [RECORD + "sys.exit(3)"], 1,
                   ONE + "stop: command exited 3\n", calls=[[b"--", b"a"]])

    def test_interrupt(self):
        with patch("stop.subprocess.Popen", side_effect=KeyboardInterrupt):
            self.check(["run", "p", ":::"] + CONSUMER, 130, "stop: interrupted\n")

    def clean_group(self, tool):
        try:
            os.killpg(tool.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):  # macOS: only ended processes left
            pass
        tool.wait(timeout=3)
        with tool.stdout:
            tool.stdout.read()  # ends when the command is gone

    def interrupt_command(self, script):
        args = TOOL + self.producer(b"a\0") + PYTHON + [script]
        with open("errors", "wb") as errors:
            tool = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=errors, start_new_session=True,
                                    preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        self.addCleanup(self.clean_group, tool)
        deadline = time.monotonic() + 3
        while not Path("ready").exists():
            self.assertIsNone(tool.poll())
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        os.killpg(tool.pid, signal.SIGINT)
        return tool

    def test_interrupt_waits_for_cleanup(self):
        tool = self.interrupt_command("""
import time
try:
    open("ready", "w").close()
    time.sleep(6)
except KeyboardInterrupt:
    time.sleep(1)
    open("done", "w").close()
    raise SystemExit(7)
""")
        self.assertEqual(tool.wait(timeout=3), 130)
        self.assertTrue(Path("done").exists())
        self.assertEqual(Path("errors").read_text(), ONE + "stop: interrupted\n")

    def test_second_interrupt_stops_waiting(self):
        tool = self.interrupt_command("""
import signal, time
signal.signal(signal.SIGINT, signal.SIG_IGN)
open("ready", "w").close()
time.sleep(6)
""")
        time.sleep(1)
        self.assertIsNone(tool.poll())
        os.killpg(tool.pid, signal.SIGINT)
        self.assertEqual(tool.wait(timeout=2), 130)
        os.killpg(tool.pid, 0)
        self.assertEqual(Path("errors").read_text(), ONE + "stop: interrupted\n")

    def test_demo(self):
        result = subprocess.run(TOOL + ["--demo"], env=dict(os.environ, TMPDIR=os.getcwd()),
                                capture_output=True)
        self.assertEqual(os.listdir(), ["a"])
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, DEMO.encode(), b""))

    def test_demo_isolated(self):
        with patch("stop.run", side_effect=[0, 3, 2]) as run, redirect_stdout(io.StringIO()):
            self.assertEqual(stop.demo(), 0)
        for (producer, command, cwd), _ in run.call_args_list:
            self.assertIn(b"-I", producer)
            self.assertIn(b"-I", command)

    def test_demo_closed_pipe(self):
        read, write = os.pipe()
        os.close(read)
        with os.fdopen(write, "wb") as output:
            result = subprocess.run(TOOL + ["--demo"], env=dict(os.environ, TMPDIR=os.getcwd()),
                                    stdout=output, stderr=subprocess.PIPE)
        self.assertEqual(os.listdir(), ["a"])
        self.assertEqual((result.returncode, result.stderr), (2, b""))

    def test_demo_reader_leaves(self):
        for count in (2, 3):
            with self.subTest(lines=count), subprocess.Popen(
                    TOOL + ["--demo"], env=dict(os.environ, TMPDIR=os.getcwd()),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE) as tool:
                lines = [tool.stdout.readline() for _ in range(count)]
                tool.stdout.close()
                self.assertEqual(lines, DEMO.encode().splitlines(True)[:count])
                self.assertEqual(tool.stderr.read(), b"")
                self.assertEqual(tool.wait(), 2)
                self.assertEqual(os.listdir(), ["a"])

    def test_demo_errors(self):
        with patch("tempfile.tempdir", os.getcwd()):
            with patch("stop.open", side_effect=OSError(errno.ENOSPC, "")):
                self.check(["--demo"], 2, out="stop: demo file b'space name.py' failed (ENOSPC)\n")
            self.assertEqual(os.listdir(), ["a"])
            with patch("stop.run", return_value=2):
                self.check(["--demo"], 2, out="Three files\nexit: 2\nstop: demo expected exit 0, got 2\n")
            self.assertEqual(os.listdir(), ["a"])


if __name__ == "__main__":
    unittest.main()
