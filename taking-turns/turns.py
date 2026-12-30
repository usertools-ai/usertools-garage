#!/usr/bin/env python3
import errno
import fcntl
import json
import os
import secrets
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from typing import NamedTuple

BASE = "/tmp"
HEADER = b"taking-turns/1\n"
PLACE = "TAKING_TURNS_PLACE"
USAGE = """turns.py [--places N] [--wait S] -- COMMAND [ARG ...]
turns.py status
turns.py --demo
turns.py --help"""
HELP = USAGE + """

  --places N  Let 1 to 64 commands run at once (default 1). Every caller gives the same number.
  --wait S    Give up after 0 to 86400 seconds in line (default: wait without a limit)."""


class Error(Exception):
    pass


class Timeout(Exception):
    pass


class Busy(Exception):
    pass


class Replaced(Busy):
    pass


def retry_replaced(action, *args):
    try:
        return action(*args)
    except Replaced:
        return action(*args)


def label(value):
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in value[:120])[:120]


def write(fd, data):
    while data:
        count = os.write(fd, data)
        if not count:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        data = data[count:]


def check_output():
    mode = os.fstat(2).st_mode
    if stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode):
        poll = select.poll()
        poll.register(2, select.POLLOUT)
        if any(flags & (select.POLLERR | select.POLLHUP | select.POLLNVAL)
               for _, flags in poll.poll(0)):
            raise Error("Output closed. Reopen standard error and retry.")
    os.write(2, b"")


def show(message):
    try:
        write(2, (message + "\n").encode())
    except OSError:
        raise Error("Output closed. Reopen standard error and retry.")


def root():
    return os.path.join(os.path.realpath(BASE), f"taking-turns-{os.geteuid()}")


@contextmanager
def access(path):
    try:
        yield
    except OSError as e:
        if e.errno == errno.ENOENT and os.path.isdir(os.path.dirname(path)):
            raise Replaced
        if e.errno == errno.ENOSPC:
            raise Error(f"No space left for {label(path)}. Free some disk space and retry.")
        raise Error(f"Cannot use {label(path)} — {label(e.strerror)}. Check access to the temporary folder.")


def check(info, path, folder=False):
    kind = stat.S_IFDIR | 0o700 if folder else stat.S_IFREG | 0o600
    if (info.st_uid != os.geteuid() or info.st_mode != kind
            or not folder and info.st_nlink != 1):
        raise Error(f"Unsafe file or folder {label(path)}. Check its owner, type and permissions.")


def opened(stack, directory, name, path, create=False):
    folder = directory is None
    flags = os.O_DIRECTORY if folder else os.O_RDWR | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    else:
        check(os.stat(name, dir_fd=directory, follow_symlinks=False), path, folder)
    fd = os.open(name, flags | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    if fd < 3:
        low = fd
        try:
            fd = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3)
        finally:
            os.close(low)
    stack.callback(os.close, fd)
    check(os.fstat(fd), path, folder)
    return fd


def lock(fd, path):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        free = True
    except BlockingIOError:
        free = False
    try:
        if os.path.samestat(os.fstat(fd), os.lstat(path)):
            return free
    except FileNotFoundError:
        pass
    raise Replaced


class Record(NamedTuple):
    state: str
    places: int
    turn: int
    pid: int
    name: str
    since: str
    token: str

    def display(self, demo=False):
        since = self.since[11:] if demo else self.since
        pid = str(self.pid)
        if self.state == "held" and not demo:
            try:
                os.kill(self.pid, 0)
            except (OSError, OverflowError) as e:
                if isinstance(e, OSError) and e.errno == errno.ESRCH:
                    pid += " has ended; something it started still runs"
        return f"{self.state:8} #{self.turn} {self.name} ({pid}) since {since}"


def read_record(fd, path, free):
    data = os.read(fd, 4097)
    if free:
        if data and not data.startswith(HEADER):
            raise Error(f"Unrecognised file {label(path)}. Move it aside after checking its contents.")
        return
    if data.startswith(HEADER):
        try:
            fields = json.loads(data[len(HEADER):].decode())
            r = Record(*fields)
            if (len(data) <= 4096 and isinstance(fields, list)
                    and r.state in ("held", "waiting")
                    and all(type(n) is int and n > 0 for n in (r.places, r.turn, r.pid))
                    and r.places <= 64 and isinstance(r.name, str) and r.name == label(r.name)
                    and time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                      time.strptime(r.since, "%Y-%m-%dT%H:%M:%SZ")) == r.since
                    and isinstance(r.token, str) and len(r.token) == 16
                    and all(c in "0123456789abcdef" for c in r.token)):
                return r
        except (TypeError, ValueError, RecursionError):
            pass
    line = 2 if data.startswith(HEADER) else 1
    raise Error(f"Damaged live record {label(path)}, line {line}. Wait for its holder to finish and retry.")


@contextmanager
def queue(base, joining=False):
    with access(base), ExitStack() as files:
        try:
            os.mkdir(base, 0o700)
        except FileExistsError:
            pass
        directory = opened(files, None, base, base)
        path = os.path.join(base, "gate")
        with access(path):
            try:
                gate = opened(files, directory, "gate", path, True)
            except FileExistsError:
                gate = opened(files, directory, "gate", path)
            if not lock(gate, path):
                raise Busy
            if os.fstat(gate).st_size:
                raise Error(f"Unrecognised file {label(path)}. Move it aside after checking its contents.")
        slot = files.enter_context(ExitStack())
        live, free, numbers, places = {}, None, set(), None
        for name in os.listdir(directory):
            if not (name.isascii() and name.isdecimal()):
                continue
            path = os.path.join(base, name)
            with access(path), ExitStack() as probe:
                fd = opened(probe, directory, name, path)
                if lock(fd, path):
                    read_record(fd, path, True)
                    if joining and free is None:
                        free = name, fd
                        slot.enter_context(probe.pop_all())
                else:
                    record = read_record(fd, path, False)
                    if record.turn in numbers or places is not None and record.places != places:
                        raise Error(f"Damaged live record {label(path)}, line 2. Wait for its holder to finish and retry.")
                    places = record.places
                    numbers.add(record.turn)
                    live[name] = record
        yield directory, live, free, slot


def utc():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class Turn(ExitStack):
    record = None
    fd = None
    nested = False

    def __init__(self, base, name, places=1, pid=None):
        super().__init__()
        self.base, self.name, self.places = base, label(os.path.basename(name)), places
        self.pid = pid or os.getpid()

    def poll(self, deadline=None, now=None):
        joining = self.fd is None
        with queue(self.base, joining) as (directory, live, free, slot):
            others = sorted(live.values(), key=lambda r: r.turn)
            if joining:
                key, _, token = os.environ.get(PLACE, "").partition(":")
                parent = live.get(key)
                if parent and parent.state == "held" and parent.token == token:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise Timeout
                    self.nested = True
                    return []
                if others and others[0].places != self.places:
                    n = others[0].places
                    unit = "place" if n == 1 else "places"
                    raise Error(f"Already using {n} {unit}. Use --places {n} or wait until idle.")
                if free:
                    self.key, self.fd = free
                else:
                    self.key = next(str(i) for i in range(len(live) + 1) if str(i) not in live)
                    path = os.path.join(self.base, self.key)
                    with access(path):
                        fd = opened(slot, directory, self.key, path, True)
                        if not lock(fd, path):
                            raise Busy
                        self.fd = fd
                number = others[-1].turn + 1 if others else 1
                self.record = Record("waiting", self.places, number, self.pid,
                                     self.name, now or utc(), secrets.token_hex(8))
            elif live.get(self.key) != self.record:
                self.close()
                self.fd = None
                raise Replaced
            holders = [r for r in others if r.state == "held"]
            earlier = [r for r in others if r.state == "waiting" and r.turn < self.record.turn]
            blocked = len(holders) >= self.places or bool(earlier)
            if not blocked:
                if deadline is not None and time.monotonic() >= deadline:
                    raise Timeout
                self.record = self.record._replace(state="held", since=now or utc())
            if joining or not blocked:
                with access(os.path.join(self.base, self.key)):
                    data = HEADER + json.dumps(self.record, separators=(",", ":")).encode() + b"\n"
                    os.lseek(self.fd, 0, os.SEEK_SET)
                    write(self.fd, data)
                    os.ftruncate(self.fd, len(data))
            if joining:
                # Keep the new lock beyond the gate only after a complete write.
                self.enter_context(slot.pop_all())
            return holders + earlier if blocked else []

    def wait(self, seconds):
        deadline = time.monotonic() + seconds if seconds is not None else None
        limit = deadline if seconds else None
        previous, busy = None, False
        while True:
            try:
                blockers = retry_replaced(self.poll, limit)
                if not blockers:
                    if self.nested:
                        show("Already in a turn. Starting right away.")
                    return
                if blockers != previous:
                    show(f"{self.name} is waiting for")
                    for r in blockers:
                        show(r.display())
                    previous = blockers
                limit = deadline
            except Busy as e:
                if deadline is not None:
                    limit = deadline if isinstance(e, Replaced) else deadline + 1
                if not busy:
                    show("Waiting for the turn list. Press Ctrl-C to give up.")
                    busy = True
            left = limit - time.monotonic() if limit is not None else 0.1
            if left <= 0:
                raise Timeout
            time.sleep(min(0.1, left))

    def start(self, args, **options):
        env = os.environ.copy()
        if not self.nested:
            env[PLACE] = self.key + ":" + self.record.token
        return subprocess.Popen(args, shell=False, env=env,
                                close_fds=not self.nested,
                                pass_fds=() if self.nested else (self.fd,), **options)


def snapshot(base):
    with queue(base) as (_, live, _, _):
        return sorted(live.values(), key=lambda r: (r.state, r.turn))


def status(base, demo=False):
    try:
        rows = retry_replaced(snapshot, base)
    except Busy:
        raise Error("The turn list is busy. Try status again.")
    show("\n".join(r.display(demo) for r in rows) or "idle")


def run(args, places, seconds):
    with Turn(root(), args[0], places) as turn:
        try:
            turn.wait(seconds)
        except Timeout:
            unit = "second" if seconds == 1 else "seconds"
            show(f"Waited {seconds} {unit}. Command did not start. Retry with more time.")
            return 124
        interrupted = False

        def interrupt(*_):
            nonlocal interrupted
            interrupted = True

        # A caught signal resets on exec. Ignoring it would affect the command too.
        old = signal.getsignal(signal.SIGINT)
        old_quit = signal.getsignal(signal.SIGQUIT)
        handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)}
        pending = []
        child = None
        try:
            if old != signal.SIG_IGN:
                signal.signal(signal.SIGINT, interrupt)
            if old_quit != signal.SIG_IGN:
                signal.signal(signal.SIGQUIT, interrupt)
            for sig, handler in handlers.items():
                if handler != signal.SIG_IGN:
                    signal.signal(sig, lambda number, frame: pending.append(number))
            check_output()
            # Ignoring SIGCHLD can discard the child's exit status and make wait() report 0.
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
            if interrupted:
                raise KeyboardInterrupt
            if pending:
                show("Command did not start.")
                return 128 + pending[0]
            try:
                child = turn.start(args)
            except OSError as e:
                show(f"Cannot start {label(args[0])} — {label(e.strerror)}. Check the command and its permissions. Command did not start.")
                return 126
            try:
                # Only this loop signals or collects the child, never the handler.
                while True:
                    while pending:
                        try:
                            os.kill(child.pid, pending.pop(0))
                        except ProcessLookupError:
                            pass
                    try:
                        result = child.wait(timeout=0.05)
                        break
                    except subprocess.TimeoutExpired:
                        pass
                return result if result >= 0 else 128 - result
            except OSError as e:
                show(f"Cannot collect the result for {turn.name} — {label(e.strerror)}. Check the command before retrying.")
                return 125
        finally:
            for sig, handler in handlers.items():
                if handler != signal.SIG_IGN:
                    signal.signal(sig, handler)
            if old_quit != signal.SIG_IGN:
                signal.signal(signal.SIGQUIT, old_quit)
            if child is None and old != signal.SIG_IGN:
                signal.signal(signal.SIGINT, old)


@contextmanager
def helper(turn, result):
    script = "import sys; print('ready', flush=True); sys.stdin.read(); sys.exit(int(sys.argv[1]))"
    args = [sys.executable, "-c", script, str(result)]
    with turn.start(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        if child.stdout.readline() != b"ready\n":
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        yield
        # Closing the input pipe lets the helper finish on its own.
    turn.close()
    if child.returncode != result:
        raise OSError(errno.EIO, os.strerror(errno.EIO))
    show(f"{turn.name} finished with {child.returncode}")


def demo():
    path = BASE
    try:
        with tempfile.TemporaryDirectory() as path, ExitStack() as stack:
            base = os.path.join(path, "turns")
            first = stack.enter_context(Turn(base, "pytest", pid=4132))
            second = stack.enter_context(Turn(base, "make", pid=4178))
            date = "2026-05-08T14:02:"
            show("taking turns, fictional demo, one place")
            first.poll(now=date + "00Z")
            with helper(first, 0):
                blocker, = second.poll(now=date + "09Z")
                status(base, True)
                show(f"make waits for #{blocker.turn} {blocker.name} since {blocker.since[11:]}")
            second.poll(now=date + "12Z")
            with helper(second, 7):
                status(base, True)
            status(base)
        show("demo finished — temporary folder removed")
        return 0
    except KeyboardInterrupt:
        raise Error("Demo interrupted. Run --demo again.")
    except OSError as e:
        raise Error(f"Demo failed in {label(path)} — {label(e.strerror)}. Check temporary storage and retry.")


def parse(args):
    options = {}
    while args and args[0] != "--":
        key, *args = args
        if key in options or key not in ("--places", "--wait"):
            if not key.startswith("-"):
                raise Error("Put -- before your command. Check the usage below.\n" + USAGE)
            raise Error(f"Unknown or repeated option {label(key)}. Check the usage below.\n" + USAGE)
        if not args:
            raise Error("Invalid arguments. Check the usage below.\n" + USAGE)
        value, *args = args
        digits = value.lstrip("0") or "0"
        n = int(digits) if value.isascii() and value.isdecimal() and len(digits) <= 5 else -1
        if key == "--places" and not 1 <= n <= 64:
            raise Error(f"Invalid --places {label(value)}. Choose 1 through 64.")
        if key == "--wait" and not 0 <= n <= 86400:
            raise Error(f"Invalid --wait {label(value)}. Choose 0 through 86400 seconds.")
        options[key] = n
    if len(args) < 2:
        raise Error("Missing command. Put a command after --.")
    return args[1:], options.get("--places", 1), options.get("--wait")


def main(args):
    command = args not in (["--demo"], ["status"], ["--help"])
    try:
        try:
            check_output()
            if args == ["--help"]:
                show(HELP)
                return 0
            if args == ["--demo"]:
                return demo()
            if args == ["status"]:
                status(root())
                return 0
            return run(*parse(args))
        except KeyboardInterrupt:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            show("Wait cancelled. Command did not start." if command else "Interrupted.")
            return 130
        except Error as e:
            show(str(e) + ("\nCommand did not start." if command else ""))
    except (Error, OSError):
        pass
    return 125


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
