#!/usr/bin/env python3
import errno
import os
import stat
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr

LIMIT = 1048576
USAGE = """python3 stop.py run PRODUCER [ARG ...] ::: COMMAND [ARG ...]
python3 stop.py --demo
python3 stop.py --help"""
HELP = USAGE + """

The producer must write a NUL byte after each filename.
List stopper inserts -- before the filenames passed to the command.

Exit  Meaning
   0  Consumer succeeded, help displayed or demo passed
   1  Consumer ran and failed
   2  Invalid invocation, producer failure, invalid list or execution error
   3  Successful producer returned zero entries
 130  Interrupted by keyboard"""


def reason(exc):
    return errno.errorcode.get(exc.errno, f"errno {exc.errno}")


def report(message, code=2):
    print(f"stop: {message}", file=sys.stderr, flush=True)
    return code


def outcome(code):
    if code < 0:
        return f"killed by signal {-code}"
    return f"exited {code}"


def run(producer, command, cwd=None):
    try:
        child = subprocess.Popen(producer, cwd=cwd, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE)
    except OSError as exc:
        return report(f"producer {producer[0]!r} could not start ({reason(exc)})")

    read_error = None
    with child:
        try:
            data = child.stdout.read(LIMIT + 1)
            if len(data) > LIMIT:
                while child.stdout.read(65536):
                    pass
        except OSError as exc:
            read_error = reason(exc)

    if child.returncode:
        return report(f"producer {outcome(child.returncode)}, list discarded")
    if read_error:
        return report(f"producer {producer[0]!r} output read failed ({read_error})")
    if len(data) > LIMIT:
        return report(f"producer output exceeds {LIMIT} bytes")
    if data and not data.endswith(b"\0"):
        return report(f"producer output missing final NUL at byte {len(data) + 1}")
    names = data[:-1].split(b"\0") if data else []
    if b"" in names:
        return report(f"producer output has empty entry {names.index(b'') + 1}")

    print(f"stop: entries={len(names)}", file=sys.stderr, flush=True)
    if not names:
        return report("empty list, command skipped", 3)

    failed = False
    for number, name in enumerate(names, 1):
        path = os.path.join(cwd, name) if cwd else name
        try:
            if stat.S_ISREG(os.stat(path).st_mode):
                continue
            problem = "is not a regular file"
        except OSError as exc:
            problem = f"cannot be checked ({reason(exc)})"
        report(f"entry {number} {name!r} {problem}")
        failed = True
    if failed:
        return 2

    try:
        result = subprocess.Popen(command + [b"--"] + names, cwd=cwd,
                                  stdin=subprocess.DEVNULL)
    except OSError as exc:
        if exc.errno == errno.E2BIG:
            return report(f"command {command[0]!r} arguments and environment too large, no run")
        return report(f"command {command[0]!r} could not start ({reason(exc)})")
    try:
        result.wait()
    except KeyboardInterrupt:
        result.wait()
        raise
    if result.returncode:
        return report(f"command {outcome(result.returncode)}", 1)
    return 0


def demo():
    names = [b"space name.py", b"line\nbreak.py", b"-leading.py"]
    python = [os.fsencode(sys.executable), b"-I", b"-c"]
    command = python + [
        b"import os, signal, sys; signal.signal(signal.SIGPIPE, signal.SIG_DFL); "
        b"print('received:', list(map(os.fsencode, sys.argv[1:])))"
    ]
    cases = [
        ("Three files", b"\0".join(names) + b"\0", 0, 0),
        ("No files", b"", 0, 3),
        ("Producer failed after returning one file", names[0] + b"\0", 7, 2),
    ]
    name = b""
    try:
        with tempfile.TemporaryDirectory() as directory:
            cwd = os.fsencode(directory)
            for name in names:
                with open(os.path.join(cwd, name), "xb"):
                    pass
            for index, (title, data, status, expected) in enumerate(cases):
                if index:
                    print()
                print(title, flush=True)
                script = f"import sys; sys.stdout.buffer.write({data!r}); sys.exit({status})"
                actual = run(python + [script.encode()], command, cwd)
                print(f"exit: {actual}", flush=True)
                if actual != expected:
                    return report(f"demo expected exit {expected}, got {actual}")
    except BrokenPipeError:
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        return 2
    except OSError as exc:
        name = os.path.basename(os.fsencode(exc.filename or name))
        return report(f"demo file {name!r} failed ({reason(exc)})")
    return 0


def usage_error(message):
    report(message)
    print(USAGE, file=sys.stderr)
    return 2


def main(args):
    try:
        if not args or args[0] not in ("run", "--demo", "--help"):
            return usage_error("expected run, --demo or --help")
        if args[0] != "run":
            if len(args) != 1:
                return usage_error(f"{args[0]} takes no arguments")
            if args[0] == "--help":
                print(HELP)
                return 0
            with redirect_stderr(sys.stdout):
                return demo()

        if ":::" not in args:
            return usage_error("missing ::: separator")
        split = args.index(":::")
        if split == 1:
            return usage_error("missing producer before :::")
        if split == len(args) - 1:
            return usage_error("missing command after :::")
        return run(list(map(os.fsencode, args[1:split])),
                   list(map(os.fsencode, args[split + 1:])))
    except KeyboardInterrupt:
        return report("interrupted", 130)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
