import errno
import fcntl
import os
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
import turns

PYTHON = [sys.executable, "-B", "-c"]
LAUNCH = """import sys, turns
turns.BASE = sys.argv[1]
sys.exit(turns.main(sys.argv[2:]))
"""
READY = """import os, select
os.write(1, b'!')
select.select([0], [], [], 4)
"""
DEMO = """taking turns, fictional demo, one place
held     #1 pytest (4132) since 14:02:00Z
waiting  #2 make (4178) since 14:02:09Z
make waits for #1 pytest since 14:02:00Z
pytest finished with 0
held     #2 make (4178) since 14:02:12Z
make finished with 7
idle
demo finished — temporary folder removed
"""


class Tests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.use = stack.enter_context
        self.tmp = self.use(tempfile.TemporaryDirectory())
        self.use(patch.object(turns, "BASE", self.tmp))
        self.use(patch.dict(os.environ))
        for sig in (signal.SIGINT, signal.SIGQUIT, signal.SIGCHLD):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        signal.signal(signal.SIGINT, signal.default_int_handler)
        os.environ.pop(turns.PLACE, None)
        self.base = turns.root()
        self.folder = Path(self.base)
        self.launch = PYTHON + [LAUNCH, self.tmp]

    def turn(self, name="make", places=1):
        return self.use(turns.Turn(self.base, name, places))

    def held(self, name="pytest", places=1):
        turn = self.turn(name, places)
        self.assertEqual(turn.poll(), [])
        return turn

    def call(self, code, *args):
        with tempfile.TemporaryFile() as output:
            saved = os.dup(2)
            try:
                os.dup2(output.fileno(), 2)
                result = turns.main(list(args))
            finally:
                os.dup2(saved, 2)
                os.close(saved)
            output.seek(0)
            text = output.read().decode()
        self.assertNotIn("Traceback", text)
        self.assertEqual(result, code, text)
        if code in (124, 125, 126, 130) and args != ("status",) and text:
            self.assertIn("Command did not start.", text)
        return text

    def test_folders_and_accounts(self):
        previous = os.getcwd()
        try:
            os.chdir(self.tmp)
            first = self.held()
            os.chdir(self.base)
            self.assertEqual(turns.root(), first.base)
            self.assertTrue(self.turn().poll())
        finally:
            os.chdir(previous)
        with patch("os.geteuid", return_value=os.geteuid() + 1):
            self.assertNotEqual(turns.root(), self.base)

    def test_reuse_and_capacity(self):
        one = self.held(places=2)
        two = self.held(places=2)
        self.assertNotEqual(one.key, two.key)
        self.assertIn("Use --places 2", self.call(125, "--", "make"))
        one.close()
        self.assertEqual(self.held(places=2).key, one.key)
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        for path in self.folder.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_oldest_first(self):
        first = self.held()
        older, newer = self.turn(), self.turn()
        self.assertEqual(older.poll(), [first.record])
        self.assertEqual(newer.poll(), [first.record, older.record])
        first.close()
        self.assertEqual(newer.poll(), [older.record])
        self.assertEqual(older.poll(), [])
        self.assertEqual(newer.poll(), [older.record])

    def test_removed_waiter(self):
        holder, waiter = self.held(), self.turn()
        self.assertEqual(waiter.poll(), [holder.record])
        (self.folder / waiter.key).unlink()
        self.assertEqual(turns.retry_replaced(waiter.poll), [holder.record])
        self.assertEqual(waiter.record.state, "waiting")
        self.assertIn(waiter.record, turns.snapshot(self.base))

    def test_wait_changes_only(self):
        a, b = self.held("a", 2), self.held("b", 2)
        older = self.turn("older", 2)
        older.poll()
        steps = iter([lambda: None, a.close, older.close])
        with patch("time.sleep", side_effect=lambda _: next(steps)()):
            text = self.call(126, "--places", "2", "--", "./missing")
        self.assertEqual(text.count("missing is waiting for\n"), 2)
        self.assertEqual(text.count("#1 a"), 1)
        self.assertEqual(text.count("#2 b"), 2)
        self.assertEqual(text.count("#3 older"), 2)
        b.close()

    def test_deadline(self):
        for end, result in [(0.999, 126), (1, 124)]:
            holder = self.held()

            def release(delay):
                self.assertAlmostEqual(delay, 0.05)
                holder.close()

            with patch("time.monotonic", side_effect=[0, 0.95, end]), \
                    patch("time.sleep", side_effect=release):
                self.call(result, "--wait", "1", "--", "./missing")
        self.assertEqual(self.call(0, "status"), "idle\n")

    def test_busy_gate(self):
        with turns.queue(self.base):
            self.assertIn("busy", self.call(125, "status"))
            with patch("time.monotonic", side_effect=[0, 0.1, 1, 2]), patch("time.sleep") as sleep:
                text = self.call(124, "--wait", "1", "--", "make")
            self.assertEqual(sleep.call_count, 2)
            self.assertEqual(text.count("Waiting for the turn list"), 1)

    def test_busy_callers(self):
        for seconds in (0, 1):
            with self.subTest(seconds=seconds):
                args = self.launch + ["--places", "4", "--wait", str(seconds), "--", *PYTHON, "print('ran')"]
                with turns.queue(self.base):
                    callers = [self.use(subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE))
                               for _ in range(4)]
                    for proc in callers:
                        self.assertTrue(select.select([proc.stderr], [], [], 3)[0])
                        self.assertIn(b"Waiting for the turn list", proc.stderr.readline())
                    time.sleep(seconds + 0.3)
                for proc in callers:
                    out, err = proc.communicate(timeout=3)
                    self.assertEqual(proc.returncode, 0, err)
                    self.assertEqual(out, b"ran\n")

    def test_busy_timeout(self):
        with turns.queue(self.base):
            start = time.monotonic()
            self.call(124, "--wait", "0", "--", *PYTHON, "pass")
            self.assertAlmostEqual(time.monotonic() - start, 1, delta=0.2)

    def test_busy_nested(self):
        first = self.held()
        os.environ[turns.PLACE] = first.key + ":" + first.record.token
        with turns.queue(self.base):
            proc = self.use(subprocess.Popen(self.launch + ["--wait", "1", "--", *PYTHON, "pass"],
                                             stderr=subprocess.PIPE))
            self.assertTrue(select.select([proc.stderr], [], [], 3)[0])
            self.assertIn(b"Waiting for the turn list", proc.stderr.readline())
            time.sleep(1.2)
        _, err = proc.communicate(timeout=3)
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn(b"Already in a turn", err)

    def test_arguments_and_exit(self):
        path = self.tmp + "/unexpected"
        args = ["two words", "$", "*", "", "$(touch " + path + ")"]
        script = f"import sys; sys.exit(124 if sys.argv[1:] == {args!r} else 1)"
        self.assertEqual(self.call(124, "--wait", "0", "--", *PYTHON, script, *args), "")
        self.assertFalse(os.path.exists(path))
        self.held()
        self.assertIn("Waited 0 seconds", self.call(124, "--wait", "0", "--", "make"))

    def test_help(self):
        expected = """turns.py [--places N] [--wait S] -- COMMAND [ARG ...]
turns.py status
turns.py --demo
turns.py --help

  --places N  Let 1 to 64 commands run at once (default 1). Every caller gives the same number.
  --wait S    Give up after 0 to 86400 seconds in line (default: wait without a limit).
"""
        proc = subprocess.run(self.launch + ["--help"], capture_output=True, timeout=5)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, b"")
        self.assertEqual(proc.stderr, expected.encode())
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.call(125, "--help", "pytest"),
                         "Unknown or repeated option --help. Check the usage below.\n"
                         + expected.split("\n\n")[0] + "\nCommand did not start.\n")

    def test_missing_separator(self):
        for args in [["pytest"], ["--wait", "5", "pytest", "-q"]]:
            with self.subTest(args=args):
                self.assertEqual(self.call(125, *args),
                                 "Put -- before your command. Check the usage below.\n"
                                 + turns.USAGE + "\nCommand did not start.\n")
        self.assertEqual(self.call(125, "--wait"), "Invalid arguments. Check the usage below.\n"
                         + turns.USAGE + "\nCommand did not start.\n")

    def test_place_wording(self):
        for n, unit in [(1, "place"), (2, "places")]:
            with self.subTest(n=n), self.held(places=n):
                self.assertEqual(self.call(125, "--places", "3", "--", "./missing"),
                                 f"Already using {n} {unit}. Use --places {n} or wait until idle.\n"
                                 "Command did not start.\n")

    def test_timeout_wording(self):
        with patch.object(turns.Turn, "wait", side_effect=turns.Timeout):
            for n, unit in [(0, "seconds"), (1, "second"), (2, "seconds")]:
                with self.subTest(n=n):
                    self.assertEqual(self.call(124, "--wait", str(n), "--", "./missing"),
                                     f"Waited {n} {unit}. Command did not start. Retry with more time.\n")

    def test_endpoints(self):
        for option, lo, hi in [("--places", 1, 64), ("--wait", 0, 86400)]:
            for n in (lo, lo + 1, hi - 1, hi):
                parsed = turns.parse([option, str(n), "--", "make"])
                self.assertEqual(parsed[1 if option == "--places" else 2], n)
            limit = "1 through 64" if option == "--places" else "0 through 86400 seconds"
            for bad in [str(lo - 1), str(hi + 1), "+1", "1.2", "１", "", "9" * 5000]:
                text = self.call(125, option, bad, "--", "./missing")
                self.assertEqual(text, f"Invalid {option} {bad[:120]}. Choose {limit}.\nCommand did not start.\n")
            self.call(125, option, "1", option, "1", "--", "./missing")
        for args in [[], ["--"], ["make"], ["--wait"], ["-x", "--", "make"]]:
            self.call(125, *args)

    def test_nested(self):
        args = self.launch + ["--wait", "0", "--", *PYTHON, "pass"]
        self.assertEqual(self.call(0, "--", *args), "Already in a turn. Starting right away.\n")

    def test_stale_place(self):
        first = self.held()
        old = first.key + ":" + first.record.token
        first.close()
        os.environ[turns.PLACE] = old
        second = self.held()
        self.assertFalse(second.nested)
        self.assertEqual((second.key, second.record.turn), (first.key, 1))
        for value in [old, "0:0123456789abcdef", "bad"]:
            os.environ[turns.PLACE] = value
            self.call(124, "--wait", "0", "--", "./missing")
        waiter = self.turn()
        waiter.poll()
        os.environ[turns.PLACE] = waiter.key + ":" + waiter.record.token
        self.call(124, "--wait", "0", "--", "./missing")

    def test_damage_and_status(self):
        holder = self.held()
        path = self.folder / holder.key
        self.assertIn("held     #1 pytest", self.call(0, "status"))
        for data, line in [(b"", 1), (turns.HEADER + b'["held",', 2)]:
            path.write_bytes(data)
            self.assertIn(f"line {line}", self.call(125, "--", "./missing"))
        holder.close()
        self.assertEqual(self.call(0, "status"), "idle\n")
        self.held().close()
        self.assertEqual(self.call(0, "status"), "idle\n")

    def test_display(self):
        self.held("été\n\x1b[31m\u2028" + "a" * 200)
        text = self.call(0, "status")
        self.assertIn(r"été\n\x1b[31m\u2028", text)
        self.assertEqual(len(text.splitlines()), 1)
        self.assertLess(len(text), 200)

    def test_unrelated_files(self):
        other = Path(self.tmp) / "other"
        other.write_bytes(b"keep")
        other.chmod(0o600)
        self.folder.mkdir(0o700)
        record = self.folder / "0"
        os.link(other, record)
        self.assertIn("Unsafe file", self.call(125, "--", "make"))
        record.unlink()
        record.write_bytes(b"keep")
        record.chmod(0o600)
        self.assertIn("Unrecognised file", self.call(125, "--", "make"))
        self.assertEqual(record.read_bytes(), b"keep")
        self.assertEqual(other.read_bytes(), b"keep")
        self.folder.chmod(0o500)
        try:
            self.assertIn("Unsafe file", self.call(125, "--", "make"))
        finally:
            self.folder.chmod(0o700)

    def test_link_rejected(self):
        target = Path(self.tmp) / "private"
        target.mkdir(0o700)
        self.folder.symlink_to(target)
        self.assertIn("Unsafe file", self.call(125, "--wait", "0", "--", "./missing"))
        self.assertEqual(list(target.iterdir()), [])
        self.folder.unlink()
        self.folder.mkdir(0o700)
        for name in ("gate", "0"):
            path = target / name
            path.touch(0o600)
            link = self.folder / name
            link.symlink_to(path)
            self.assertIn("Unsafe file", self.call(125, "--wait", "0", "--", "./missing"))
            self.assertEqual(path.read_bytes(), b"")
            link.unlink()

    def test_storage_errors(self):
        original = os.write

        def full(fd, data):
            if fd > 2:
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            return original(fd, data)

        with patch("os.write", side_effect=full):
            self.assertIn("No space left", self.call(125, "--", "make"))
        with patch("os.mkdir", side_effect=OSError(errno.EROFS, os.strerror(errno.EROFS))):
            self.assertIn("Cannot use", self.call(125, "--", "make"))
        self.assertIn("Cannot start", self.call(126, "--", "./missing"))
        self.assertEqual(self.call(0, "status"), "idle\n")

    def test_replaced_locks(self):
        original = fcntl.flock
        for name in ["gate", "0"]:
            path = self.folder / name
            previous = self.folder / ("old-" + name)
            locked = []

            def replace(fd, mode):
                original(fd, mode)
                locked.append(os.fstat(fd))
                if not previous.exists() and path.exists() and os.path.samestat(os.fstat(fd), path.stat()):
                    path.rename(previous)
                    path.touch(0o600)

            with patch("fcntl.flock", side_effect=replace):
                if name == "gate":
                    self.assertEqual(self.call(0, "status"), "idle\n")
                    self.assertTrue(any(os.path.samestat(info, path.stat()) for info in locked))
                else:
                    self.turn().wait(0)
                    self.assertTrue(path.read_bytes().startswith(turns.HEADER))
            self.assertEqual(previous.read_bytes(), b"")

    def test_closed_input(self):
        saved = os.dup(0)
        try:
            os.close(0)
            self.assertGreater(self.held().fd, 2)
            with self.assertRaises(OSError):
                os.fstat(0)
        finally:
            os.dup2(saved, 0)
            os.close(saved)

    def check_device(self, device):
        args = self.launch + ["--", *PYTHON, "print('ran'); raise SystemExit(7)"]
        proc = subprocess.run(args, stdout=subprocess.PIPE, stderr=device, timeout=5)
        self.assertEqual(proc.returncode, 7)
        self.assertEqual(proc.stdout, b"ran\n")

    def test_stderr_devnull(self):
        self.check_device(subprocess.DEVNULL)

    def test_no_poll_on_device(self):
        # macOS can answer that a device is not writable, so a device is never asked.
        with open(os.devnull, "wb") as device:
            saved = os.dup(2)
            try:
                os.dup2(device.fileno(), 2)
                with patch("select.poll", side_effect=AssertionError("polled a device")):
                    turns.check_output()
            finally:
                os.dup2(saved, 2)
                os.close(saved)

    def test_stderr_pty(self):
        try:
            master, slave = os.openpty()
        except PermissionError as e:
            self.skipTest(str(e))
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        self.check_device(slave)

    def test_closed_pipe(self):
        read, write = os.pipe()
        os.close(read)
        saved = os.dup(2)
        try:
            os.dup2(write, 2)
            self.assertEqual(turns.main(["--", "./missing"]), 125)
        finally:
            os.dup2(saved, 2)
            os.close(saved)
            os.close(write)
        self.assertFalse(self.folder.exists())

    def test_pipe_closes_during_wait(self):
        holder = self.held()
        marker = Path(self.tmp) / "started"
        script = f"open({str(marker)!r}, 'w').close()"
        read, write = os.pipe()
        saved = os.dup(2)

        def release(_):
            holder.close()
            os.close(read)

        try:
            os.dup2(write, 2)
            with patch("time.sleep", side_effect=release):
                result = turns.main(["--", *PYTHON, script])
        finally:
            os.dup2(saved, 2)
            os.close(saved)
            os.close(write)
        self.assertFalse(marker.exists())
        self.assertEqual(result, 125)
        self.assertEqual(self.call(0, "status"), "idle\n")

    def helper(self, script, waiting=False):
        proc = subprocess.Popen(self.launch + ["--wait", "2", "--", *PYTHON, script], start_new_session=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self.finish, proc)
        stream = proc.stderr if waiting else proc.stdout
        self.assertTrue(select.select([stream], [], [], 3)[0])
        self.assertTrue(stream.read(1))
        return proc

    def finish(self, proc):
        if not proc.stdin.closed:
            _, err = proc.communicate(timeout=5)
            self.assertNotIn(b"Traceback", err)

    def test_interrupt_wait(self):
        self.held()
        proc = self.helper("pass", waiting=True)
        os.killpg(proc.pid, signal.SIGINT)
        _, err = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 130)
        self.assertIn(b"Wait cancelled. Command did not start.", err)
        self.assertNotIn(b"Traceback", err)
        self.assertNotIn("waiting", self.call(0, "status"))

    def test_interrupt_status(self):
        with patch("turns.status", side_effect=KeyboardInterrupt):
            self.assertEqual(self.call(130, "status"), "Interrupted.\n")

    def test_interrupt_admission(self):
        marker = Path(self.tmp) / "started"
        script = f"open({str(marker)!r}, 'w').close()"
        interrupt = """import signal, turns
old = signal.getsignal(signal.SIGINT)
check = turns.check_output
def interrupt():
    check()
    if signal.getsignal(signal.SIGINT) != old:
        signal.raise_signal(signal.SIGINT)
turns.check_output = interrupt
"""
        args = PYTHON + [interrupt + LAUNCH, self.tmp, "--", *PYTHON, script]
        proc = subprocess.run(args, capture_output=True, timeout=5)
        self.assertFalse(marker.exists())
        self.assertEqual(proc.returncode, 130)
        self.assertEqual(proc.stderr, b"Wait cancelled. Command did not start.\n")

    def test_interrupt_after_start(self):
        old = signal.getsignal(signal.SIGINT)
        self.call(0, "--", *PYTHON, "pass")
        self.assertIsNot(signal.getsignal(signal.SIGINT), old)

    def check_second_interrupt(self, setup, message, *args):
        interrupt = """import signal, turns
show = turns.show
def interrupt(message):
    signal.raise_signal(signal.SIGINT)
    show(message)
turns.show = interrupt
"""
        proc = subprocess.run(PYTHON + [interrupt + setup + LAUNCH, self.tmp, *args],
                              capture_output=True, timeout=5)
        self.assertEqual(proc.returncode, 130, proc.stderr)
        self.assertEqual(proc.stderr, message)

    def test_second_interrupt_status(self):
        setup = "turns.status = lambda base: signal.raise_signal(signal.SIGINT)\n"
        self.check_second_interrupt(setup, b"Interrupted.\n", "status")

    def test_second_interrupt_admission(self):
        setup = """old = signal.getsignal(signal.SIGINT)
def check():
    if signal.getsignal(signal.SIGINT) != old:
        signal.raise_signal(signal.SIGINT)
turns.check_output = check
"""
        self.check_second_interrupt(setup, b"Wait cancelled. Command did not start.\n",
                                    "--wait", "0", "--", "./missing")

    def ignored(self, sig, script):
        ignore = f"import os, signal, sys; signal.signal(signal.{sig}, signal.SIG_IGN); os.execv(sys.argv[1], sys.argv[1:])"
        args = PYTHON + [ignore, *self.launch, "--", *PYTHON, script]
        return subprocess.run(args, capture_output=True, timeout=5)

    def test_ignored_sigchld(self):
        proc = self.ignored("SIGCHLD", "raise SystemExit(1)")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        # macOS can still collect the status when SIG_IGN was inherited across exec.
        ignore = "import signal; signal.signal(signal.SIGCHLD, signal.SIG_IGN)\n"
        args = PYTHON + [ignore + LAUNCH, self.tmp, "--", *PYTHON, "raise SystemExit(1)"]
        proc = subprocess.run(args, capture_output=True, timeout=5)
        self.assertEqual(proc.returncode, 1, proc.stderr)

    def test_ignored_sigint(self):
        proc = self.ignored("SIGINT", "import signal; print(signal.getsignal(signal.SIGINT) == signal.SIG_IGN)")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, b"True\n")

    def test_ignored_sigquit(self):
        proc = self.ignored("SIGQUIT", "import signal; print(signal.getsignal(signal.SIGQUIT) == signal.SIG_IGN)")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, b"True\n")

    def test_sigquit_launcher(self):
        signal.signal(signal.SIGQUIT, signal.SIG_DFL)
        proc = self.helper(READY + "raise SystemExit(7)")
        os.kill(proc.pid, signal.SIGQUIT)
        with self.assertRaises(subprocess.TimeoutExpired):
            proc.wait(timeout=0.1)
        self.finish(proc)
        self.assertEqual(proc.returncode, 7)

    def test_sigquit_restored(self):
        signal.signal(signal.SIGQUIT, signal.default_int_handler)
        self.call(0, "--", *PYTHON, "pass")
        self.assertIs(signal.getsignal(signal.SIGQUIT), signal.default_int_handler)
        self.call(126, "--", "./missing")
        self.assertIs(signal.getsignal(signal.SIGQUIT), signal.default_int_handler)

    def test_signal_exit(self):
        proc = self.helper(READY)
        os.kill(proc.pid, signal.SIGINT)
        self.finish(proc)
        self.assertEqual(proc.returncode, 0)
        self.call(143, "--", *PYTHON, "import os, signal; os.kill(os.getpid(), signal.SIGTERM)")

    def test_forward_signals(self):
        for sig in (signal.SIGTERM, signal.SIGHUP):
            proc = self.helper(READY)
            with self.subTest(sig=sig):
                proc.send_signal(sig)
                self.assertEqual(proc.wait(timeout=3), 128 + sig)
                self.assertTrue(select.select([proc.stdout], [], [], 1)[0])
                self.assertEqual(proc.stdout.read(1), b"")
                self.assertEqual(self.call(0, "status"), "idle\n")
            self.finish(proc)

    def test_caught_term(self):
        proc = self.helper("import signal, sys\nsignal.signal(signal.SIGTERM, lambda *_: sys.exit(7))\n" + READY)
        proc.terminate()
        self.assertEqual(proc.wait(timeout=3), 7)

    def test_ignored_forward_signals(self):
        for sig in ("SIGTERM", "SIGHUP"):
            with self.subTest(sig=sig):
                proc = self.ignored(sig, f"import signal; print(signal.getsignal(signal.{sig}) == signal.SIG_IGN)")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout, b"True\n")

    def test_restored_forward_signals(self):
        for sig in (signal.SIGTERM, signal.SIGHUP):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
            signal.signal(sig, signal.default_int_handler)
        for code, args in [(0, PYTHON + ["pass"]), (126, ["./missing"])]:
            self.call(code, "--", *args)
            for sig in (signal.SIGTERM, signal.SIGHUP):
                self.assertIs(signal.getsignal(sig), signal.default_int_handler)

    def test_signal_before_start(self):
        setup = """import signal, turns
check = turns.check_output
def first():
    check()
    turns.check_output = lambda: signal.raise_signal(signal.SIGHUP)
turns.check_output = first
"""
        args = PYTHON + [setup + LAUNCH, self.tmp, "--", *PYTHON, "print('ran')"]
        proc = subprocess.run(args, capture_output=True, timeout=5)
        self.assertEqual(proc.returncode, 128 + signal.SIGHUP)
        self.assertEqual(proc.stdout, b"")
        self.assertEqual(proc.stderr, b"Command did not start.\n")

    def test_signal_during_start(self):
        setup = """import signal, turns
start = turns.Turn.start
def during(turn, args):
    signal.raise_signal(signal.SIGTERM)
    return start(turn, args)
turns.Turn.start = during
"""
        args = PYTHON + [setup + LAUNCH, self.tmp, "--", *PYTHON, "import time; time.sleep(3)"]
        proc = subprocess.run(args, capture_output=True, timeout=5)
        self.assertEqual(proc.returncode, 143)
        self.assertEqual(proc.stderr, b"")

    def test_ended_holder(self):
        proc = self.helper(READY)
        self.assertIn(f"({proc.pid}) since", self.call(0, "status"))
        proc.kill()
        proc.wait(timeout=3)
        ended = f"({proc.pid} has ended; something it started still runs) since"
        self.assertIn(ended, self.call(0, "status"))
        self.assertIn(ended, self.call(124, "--wait", "0", "--", "./missing"))

    def test_kill_launcher(self):
        proc = self.helper(READY)
        proc.kill()
        proc.wait(timeout=3)
        with self.turn() as other:
            self.assertTrue(other.poll())
        self.finish(proc)
        self.assertEqual(self.call(0, "status"), "idle\n")

    def test_kill_nested_launcher(self):
        inner = "import os; print(os.getpid(), flush=True)\n" + LAUNCH
        args = self.launch + ["--wait", "0", "--", *PYTHON, inner, self.tmp, "--wait", "0", "--", *PYTHON, READY]
        proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self.finish, proc)
        pid = int(proc.stdout.readline())
        self.assertEqual(proc.stdout.read(1), b"!")
        os.kill(pid, signal.SIGKILL)
        self.assertEqual(proc.wait(timeout=3), 137)
        with self.turn() as other:
            self.assertTrue(other.poll())
        self.finish(proc)
        self.assertEqual(self.call(0, "status"), "idle\n")

    def test_descendant(self):
        for close in (False, True):
            script = ("import os\nif os.fork(): os._exit(0)\n"
                      + ("os.closerange(3, 256)\n" if close else "") + READY)
            proc = self.helper(script)
            self.assertEqual(proc.wait(timeout=3), 0)
            with self.turn() as other:
                self.assertEqual(bool(other.poll()), not close)
            self.finish(proc)
            self.assertEqual(self.call(0, "status"), "idle\n")

    def test_demo(self):
        with patch("tempfile.tempdir", self.tmp), patch("os.kill", side_effect=OSError(errno.ESRCH, "gone")) as kill:
            self.assertEqual(self.call(0, "--demo"), DEMO)
            kill.assert_not_called()
        self.assertEqual(os.listdir(self.tmp), [])


if __name__ == "__main__":
    unittest.main()
