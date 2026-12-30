"""Run a test command on two copies of a project."""

import errno
import os
from pathlib import Path
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager

HELP = """Usage:
  python3 pair.py [--rounds N] [--timeout S] BEFORE AFTER -- COMMAND [ARG ...]
  python3 pair.py --demo
  python3 pair.py --help

Use two separate copies of your code. Test pair leaves your folders alone.
Your command does whatever it normally does, including changing files.
It runs in each copy in turn, starting with BEFORE.

  --rounds N    Run 1 to 100 rounds (default 10).
  --timeout S   Allow 1 to 86400 whole seconds per run (default 60).
  --demo        Try a shopping basket example with temporary logs.
  --help        Show this message."""
INVALID = "Invalid arguments. Run with --help to see the command."
LIMIT = 1024 * 1024
MARK = b"[the beginning is missing]\n"
SIDES = ("before", "after")
DEMO = """from pathlib import Path
turn = Path("turn")
number = int(turn.read_text()) + 1 if turn.exists() else 1
turn.write_text(str(number))
bad_turn = {"before": 2, "after": 3}[Path.cwd().name]
basket = [2, 3]
if number == bad_turn:
    basket.pop()
print("Checking the basket total")
raise SystemExit(sum(basket) != 5)
"""


class Problem(Exception):
    pass


def plain(value):
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in str(value))


def reason(exc):
    return plain(exc.strerror or str(exc))


def folder(name):
    try:
        info = os.stat(name)
        if not stat.S_ISDIR(info.st_mode):
            raise OSError(errno.ENOTDIR, os.strerror(errno.ENOTDIR))
        if not os.access(name, os.R_OK | os.X_OK):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
        return Path(name).resolve()
    except OSError as exc:
        raise Problem(f"Cannot use {plain(name)}: {reason(exc)}. Choose an accessible folder.")


def parse(args):
    split = args.index("--") if "--" in args else len(args)
    options, command = args[:split], args[split + 1:]
    # Repeated modes take priority unless they belong to a command missing its separator.
    repeated = None
    for mode in ("--demo", "--help"):
        if options.count(mode) > 1:
            repeated = Problem(f"Repeated option {mode}. Give it once.")
            break
    values, paths = {}, []
    limits = {"--rounds": (100, ""), "--timeout": (86400, " seconds")}
    while options:
        if split == len(args) and len(paths) == 2:
            break
        key = options.pop(0)
        if not key.startswith("-"):
            paths.append(key)
        elif key in values:
            raise repeated or Problem(f"Repeated option {plain(key)}. Give it once.")
        elif key in ("--demo", "--help"):
            raise repeated or Problem(INVALID)
        elif key not in limits:
            raise repeated or Problem(f"Unknown option {plain(key)}. Run with --help.")
        else:
            if not options or options[0].startswith("--"):
                raise repeated or Problem(INVALID)
            raw = options.pop(0)
            maximum, unit = limits[key]
            digits = raw.lstrip("0")
            if not (raw.isascii() and raw.isdecimal() and 0 < len(digits) <= 5
                    and int(digits) <= maximum):
                raise repeated or Problem(f"Invalid {key} {plain(raw)}. Choose 1 through {maximum}{unit}.")
            values[key] = int(digits)
    if len(paths) != 2:
        raise Problem(INVALID)
    if not command or not command[0]:
        raise Problem("Missing test command. Put it after --.")
    short, long = sorted(map(folder, paths), key=lambda path: len(path.parts))
    # Compare directory identities even on case-insensitive filesystems.
    ancestor = Path(*long.parts[:len(short.parts)])
    if short.samefile(ancestor):
        if ancestor == long:
            raise Problem(f"Both paths lead to {plain(short)}. Choose two separate copies.")
        raise Problem("One copy is inside the other. Choose separate folders.")
    return values.get("--rounds", 10), values.get("--timeout", 60), paths, command


def check_temp(paths):
    temp = Path(tempfile.gettempdir()).resolve()
    advice = "Set TMPDIR to a folder outside both copies."
    for path in paths:
        copy = Path(path).resolve()
        if len(copy.parts) <= len(temp.parts) and copy.samefile(Path(*temp.parts[:len(copy.parts)])):
            raise Problem(f"Cannot create results inside {plain(path)}. {advice}")
    try:
        cwd = Path.cwd()
    except FileNotFoundError:
        return
    if temp.samefile(cwd):
        candidates = [os.getenv(key) for key in ("TMPDIR", "TEMP", "TMP")]
        for candidate in candidates + ["/tmp", "/var/tmp", "/usr/tmp"]:
            try:
                if candidate and os.path.samefile(temp, candidate):
                    return
            except OSError:
                continue
        raise Problem(f"Cannot create a results folder: no temporary folder is writable. {advice}")


@contextmanager
def create(path):
    try:
        with path.open("xb") as file:
            yield file
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            raise Problem(f"Disk full at {plain(path)}. Free some space and run again.")
        raise Problem(f"Cannot write {plain(path)}: {reason(exc)}. Check permissions and free space.")


def observation(n, b, a):
    if b == a == n:
        return "Both copies failed every time."
    if b == 0 and a == n:
        return "Every after run failed. Every before run passed."
    if b and a:
        return "Both copies failed at least once."
    if not (b or a):
        return "Neither copy failed in these runs."
    if a:
        return "Only the after copy failed, and sometimes it passed."
    return "Only the before copy failed."


def summary(pairs):
    n = len(pairs)
    lines = []
    if n:
        b, a = (sum(map(bool, column)) for column in zip(*pairs))
        lines.append(f"before: {b} of {n} failed    after: {a} of {n} failed")
        lines.append(observation(n, b, a))
        all_failed = b == a == n
        if b and a and b != a:
            lines.append("They didn't fail equally often.")
        if b and a and (b == n or a == n):
            lines.append("Check a log: the command itself may not work.")
    else:
        return "No complete rounds."
    lines.append("A few runs prove little.")
    if not all_failed:
        chance = 100 * 0.9 ** n
        percent = "under 1%" if chance < 1 else f"about {chance:.0f}%"
        unit = "run" if n == 1 else "runs"
        lines.extend([f"With a steady 1-in-10 failure chance, {n} independent {unit}",
                      f"would miss it {percent} of the time."])
    return "\n".join(lines)


def group(child, sig, run):
    try:
        os.killpg(child.pid, sig)
        return True
    except ProcessLookupError:
        return False
    except OSError as exc:
        if exc.errno == errno.EPERM:
            return True
        raise Problem(f"Cannot stop {run}: {reason(exc)}. Check for remaining processes.")


def stop_group(child, run, drain):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if not group(child, sig, run):
            return
        grace = time.monotonic() + 2
        while True:
            code = child.poll()
            left = grace - time.monotonic()
            if (code is not None or left <= 0) and not group(child, 0, run):
                return
            if left <= 0:
                break
            drain(min(0.05, left))
    raise Problem(f"Cannot stop {run}: it is still running. Check for remaining processes.")


def supervise(child, run, seconds, stopped, tail):
    poller = select.poll()
    poller.register(child.stdout, select.POLLIN)
    reading = True
    read_error = None

    def drain(delay):
        nonlocal reading, read_error
        if not reading:
            time.sleep(delay)
            return False
        try:
            if not poller.poll(int(delay * 1000)):
                return False
            chunk = os.read(child.stdout.fileno(), 65536)
            if not chunk:
                reading = False
                return False
            tail.extend(chunk)
            # The extra byte distinguishes an exact fit from a missing beginning.
            if len(tail) > LIMIT + 1:
                del tail[:-LIMIT - 1]
            return True
        except OSError as exc:
            reading = False
            read_error = f"Cannot read output from {run}: {reason(exc)}. Check the command and retry."
            return False

    deadline = time.monotonic() + seconds
    linger = None
    present = True
    outcome = "interrupted"
    messages = []
    try:
        while True:
            code = child.poll()
            now = time.monotonic()
            if code is not None:
                outcome = code
                present = present and group(child, 0, run)
                if not present and not reading:
                    break
                if linger is None:
                    linger = now + 2
                if now >= linger:
                    break
            if read_error or stopped():
                break
            if code is None and now >= deadline:
                outcome = "timeout"
                messages.append(f"{run} exceeded {seconds} second{'s' if seconds != 1 else ''}. Check its log or raise --timeout.")
                break
            drain(min(0.05, (linger or deadline) - now))

        if present:
            stop_group(child, run, drain)
            if code is not None:
                messages.append(f"{run} left something running. It was ended.")
        if reading:
            # Drain queued bytes without waiting for a writer outside the group.
            end = time.monotonic() + 0.1
            while time.monotonic() < end and drain(0):
                pass
            if reading:
                messages.append(f"{run} left something running that test pair can't end. Look for it before you go on.")
    except Problem as exc:
        messages.append(str(exc))
    if read_error:
        messages.append(read_error)
    return outcome, "\n".join(messages)


class Comparison:
    stopped = reported = closed = error_closed = False

    def __init__(self):
        self.pairs = []

    def interrupt(self, *_):
        self.stopped = True

    def report_stop(self):
        if self.stopped and not self.reported:
            self.say("Stopped before the end. Check the completed rounds below.", True)
            self.reported = True

    def say(self, message, error=False, complete=False, progress=False):
        if (self.closed or progress) and self.error_closed:
            return
        error = self.closed or progress or (error and not self.error_closed)
        stream = sys.stderr if error else sys.stdout
        try:
            if stream is None:
                raise ValueError
            print(message, file=stream, flush=True)
        except (OSError, ValueError):
            if error:
                self.error_closed = True
            else:
                self.closed = True
            # Prevent another failed flush at interpreter shutdown.
            try:
                with open(os.devnull, "w") as sink:
                    os.dup2(sink.fileno(), stream.fileno())
            except (OSError, ValueError, AttributeError):
                pass
            if not error:
                self.say("Output closed. Run again with an open output destination.", True)
                if complete:
                    self.say("Incomplete comparison.", True)
            if not progress:
                self.say(message, not error)

    def launch(self, run, path, command, seconds, tail):
        try:
            child = subprocess.Popen(command, cwd=path, start_new_session=True,
                                     env=dict(os.environ, PWD=str(Path(path).resolve())),
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT)
        except OSError as exc:
            return "start-error", f"Cannot start {plain(command[0])} in {run}: {reason(exc)}. Check the command and its permissions."
        with child.stdout:
            result, message = supervise(child, run, seconds, lambda: self.stopped, tail)
        if isinstance(result, int) and result < 0:
            if message:
                self.say(message, True)
            return f"signal-{-result}", f"{run} ended by signal {-result}. Check its log and try again."
        return result, message

    def compare(self, root, rounds, seconds, paths, command, demo=False):
        with create(root / "runs.tsv") as table:
            table.write(b"round\tside\toutcome\ttruncated\n")
            table.flush()
            for number in range(1, rounds + 1):
                exits = []
                for side, path in zip(SIDES, paths):
                    if self.stopped or self.closed:
                        return
                    run = f"round {number}, {side} ({plain(path)})"
                    tail = bytearray()
                    with create(root / f"{number:03}-{side}.log") as log:
                        try:
                            result, message = self.launch(run, path, command, seconds, tail)
                            self.report_stop()
                            if message:
                                self.say(message, True)
                            if isinstance(result, int):
                                exits.append(result)
                                if len(exits) == 2:
                                    self.pairs.append(tuple(exits))
                        finally:
                            truncated = "yes" if len(tail) > LIMIT else "no"
                            if truncated == "yes":
                                log.write(MARK)
                            log.write(tail[-LIMIT:])
                    table.write(f"{number}\t{side}\t{result}\t{truncated}\n".encode())
                    table.flush()
                    if not isinstance(result, int):
                        return
                if not demo and not self.stopped and number < rounds:
                    self.say(f"round {number} of {rounds} done", progress=True)

    def run(self, args):
        if args == ["--help"]:
            self.say(HELP)
            return 2 if self.closed else 0
        demo = args == ["--demo"]
        root = None
        rounds = 3 if demo else 0
        failed = False
        try:
            if not demo:
                rounds, seconds, paths, command = parse(args)
            check_temp([] if demo else paths)
            root = Path(tempfile.mkdtemp(prefix="test-pair-")).absolute()
            if demo:
                seconds = 60
                paths = [root / side for side in SIDES]
                for path in paths:
                    path.mkdir()
                command = [sys.executable, "-B", "-c", DEMO]
                self.say("Demo: checking a shopping basket")
            unit = "round" if rounds == 1 else "rounds"
            duration = "second" if seconds == 1 else "seconds"
            self.say(f"{rounds} {unit}, {rounds * 2} runs, {seconds} {duration} per run.")
            self.say("Demo logs are temporary.\n" if demo else f"Logs: {plain(root)}/\n")
            if not self.closed and not self.stopped:
                self.compare(root, rounds, seconds, paths, command, demo)
        except Problem as exc:
            self.say(str(exc), True)
            failed = True
        except OSError as exc:
            path = exc.filename or "the temporary folder"
            self.say(f"Cannot create {plain(path)}: {reason(exc)}. Choose a writable location.", True)
            failed = True
        finally:
            if demo and root:
                try:
                    shutil.rmtree(root)
                except OSError as exc:
                    self.say(f"Cannot remove demo folder {plain(root)}: {reason(exc)}. Remove it by hand.", True)
                    failed = True
                    root = None
        self.report_stop()
        if not rounds:
            return 2
        incomplete = failed or self.closed or self.stopped or len(self.pairs) != rounds
        if incomplete:
            self.say("Incomplete comparison.")
        self.say(summary(self.pairs), complete=not incomplete)
        if root:
            self.say("\nDemo folder removed." if demo else f"\nTo remove these logs, delete {plain(root)}")
        if incomplete or self.closed or self.stopped:
            return 2
        before, after = zip(*self.pairs)
        return int(any(before) != any(after))


def main(args):
    # Ignoring SIGCHLD can discard exit statuses and make failed runs look successful.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    if signal.getsignal(signal.SIGTSTP) != signal.SIG_IGN:
        signal.signal(signal.SIGTSTP, lambda *_: None)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="backslashreplace")
            except (OSError, ValueError):
                pass
    comparison = Comparison()
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
        if signal.getsignal(sig) != signal.SIG_IGN:
            signal.signal(sig, comparison.interrupt)
    return comparison.run(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
