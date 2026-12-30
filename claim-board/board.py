"""Claim ready work split jobs in one local directory."""

import errno
import json
import os
import re
import stat
import sys
import tempfile
from collections import namedtuple
from contextlib import contextmanager, redirect_stdout, suppress
from datetime import datetime, timedelta, timezone
from functools import partial
from graphlib import CycleError, TopologicalSorter
from io import StringIO
from pathlib import Path

BOARD = Path(".task-board")
WORK = Path("work.txt")
VERSION = "task-board-v2"
NAME = re.compile(r"[a-z][a-z0-9_-]{0,39}")
AGENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}")
Job = namedtuple("Job", "name after touch goal when")
Claim = namedtuple("Claim", "ticket agent since")  # A finished claim has no start time.
USAGE = "Usage: board.py init | list | claim JOB AGENT | end JOB TICKET done|release | --demo"


class Error(Exception):
    pass


@contextmanager
def filesystem(path, operation):
    try:
        yield
    except OSError as exc:
        raise Error(f"{path}: {operation} failed (errno {exc.errno})") from exc


def members(text, field, where):
    if text in ("", "-"):
        return []
    values = dict.fromkeys(part.strip(" ") for part in text.split(","))
    if "" in values or "-" in values:
        raise Error(f"{where}: invalid {field} list")
    return list(values)


def validate_scope(item, where):
    if item.startswith("@"):
        if item == "@next":
            raise Error(f"{where}: reserved shared thing '@next'")
        if not NAME.fullmatch(item[1:]):
            raise Error(f"{where}: invalid shared thing '{item}'")
    elif item != "**":
        path = item[:-3] if item.endswith("/**") else item.removesuffix("/")
        if any(c in path for c in "*?[]"):
            raise Error(f"{where}: unsupported wildcard '{item}' (use folder/** or **)")
        if any(p in (".", "..") or not re.fullmatch(r"[A-Za-z0-9._-]+", p)
               for p in path.split("/")):
            raise Error(f"{where}: invalid relative path '{item}' (write it from the project folder, like src/app.py)")


def parse(lines):
    jobs, numbers = {}, {}
    for number, raw in enumerate(lines, 1):
        where = f"{WORK}:{number}"
        try:
            line = raw.decode("utf-8").removesuffix("\r\n").removesuffix("\n").strip(" ")
        except UnicodeDecodeError:
            raise Error(f"{where}: invalid UTF-8")
        if not line or line.startswith("#"):
            continue
        if not line.isprintable():
            raise Error(f"{where}: tab or control character in task")
        fields = [part.strip(" ") for part in line.split("|")]
        if len(fields) != 5:
            raise Error(f"{where}: expected five fields separated by |")
        name, after, touch, goal, when = fields
        if not NAME.fullmatch(name):
            raise Error(f"{where}: invalid task name '{name}' (use at most 40 lowercase letters, digits, _ and -, starting with a letter)")
        if name in jobs:
            raise Error(f"{where}: duplicate job {name}; first seen on line {numbers[name]}")
        after = members(after, "after", where)
        touch = members(touch, "may touch", where)
        if any(not NAME.fullmatch(dep) for dep in after):
            raise Error(f"{where}: invalid dependency name")
        for item in touch:
            validate_scope(item, where)
        for field, text in (("goal", goal), ("done when", when)):
            if not text:
                raise Error(f"{where}: {field} must contain printable text")
        jobs[name] = Job(name, after, touch, goal, when)
        numbers[name] = number
    if not jobs:
        raise Error(f"{WORK}: no jobs found")
    graph = TopologicalSorter()
    for job in jobs.values():
        for dep in job.after:
            if dep not in jobs:
                raise Error(f"{WORK}:{numbers[job.name]}: unknown dependency {dep}")
        graph.add(job.name, *job.after)
    try:
        graph.prepare()
    except CycleError as exc:
        raise Error(f"{WORK}: dependency cycle involving {exc.args[1][0]}")
    return jobs


def path_key(path):
    # Include the separator so app matches app/x but not apple.
    return path.lower().removesuffix("/**").removesuffix("/") + "/"


def reasons(job, held):
    if not job.touch or not held.touch:
        solo = job if not job.touch else held
        return [f"{solo.name} has nothing listed"]
    things = [item for item in job.touch if item.startswith("@") and item in held.touch]
    for want in job.touch:
        if want.startswith("@"):
            continue
        for have in held.touch:
            if have.startswith("@"):
                continue
            a, b = path_key(want), path_key(have)
            if "**" in (want, have) or a.startswith(b) or b.startswith(a):
                return [want if want == have else f"{want} and {have}"] + things
    return things


def status(job, jobs, claims, now):
    if job.name in claims:
        since = claims[job.name].since
        if since is None:
            return "DONE", []
        return ("OLD" if now - since >= timedelta(hours=4) else "HELD"), []
    waiting = [dep for dep in job.after if dep not in claims or claims[dep].since is not None]
    if waiting:
        return "BLOCKED", ["WAITING FOR " + ", ".join(waiting)]
    conflicts = [f"CONFLICT WITH {name}: {reason}"
                 for name, held in jobs.items() if name in claims and claims[name].since is not None
                 for reason in reasons(job, held)]
    return ("CONFLICT" if conflicts else "FREE"), conflicts


def stamp(when):
    return when.isoformat() + "Z"


def row(state, job, claims, requested=None):
    ticket, agent, since = claims.get(job.name, ("-", "-", None))
    head = f"{state} {job.name} {ticket} {agent} {stamp(since) if since else '-'}"
    print(" | ".join([head, ", ".join(job.after) or "-", ", ".join(job.touch) or "-",
                      job.goal, job.when]))
    if requested is not None and state in ("HELD", "OLD") and requested != str(ticket):
        print(f"WRONG TICKET {requested}: this job's ticket is {ticket}")


def read_record(path):
    with filesystem(path, "read"):
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            raise Error(f"{path}: missing board record")
        if not stat.S_ISREG(mode):
            raise Error(f"{path}: expected a regular file, not a symbolic link")
        try:
            data = json.loads(path.read_bytes().decode("utf-8"))
        except (ValueError, RecursionError):
            raise Error(f"{path}: invalid board record")
    if not isinstance(data, list) or not data or not isinstance(data[0], str):
        raise Error(f"{path}: invalid board record")
    return data


def snapshot():
    path = BOARD / "0.json"
    data = read_record(path)
    if data[0] != VERSION:
        raise Error(f"{path}: unsupported board version")
    # Round-trip through the input grammar to check both validity and canonical form.
    try:
        lines = ("|".join([name, ",".join(after), ",".join(touch), goal, when]).encode()
                 for name, after, touch, goal, when in data[1])
        jobs = parse(lines)
        if data == [VERSION, [list(job) for job in jobs.values()]]:
            return jobs
    except (Error, IndexError, TypeError, ValueError):
        pass
    raise Error(f"{path}: invalid board record")


def apply_record(path, ticket, jobs, claims, now):
    record = read_record(path)
    invalid = Error(f"{path}: invalid board record")
    inconsistent = Error(f"{path}: inconsistent claim history")
    if len(record) < 2 or not isinstance(record[1], str) or record[1] not in jobs:
        raise invalid
    op, name = record[:2]
    if op == "claim" and len(record) == 4:
        agent, text = record[2:]
        if not isinstance(agent, str) or not AGENT.fullmatch(agent) or not isinstance(text, str):
            raise invalid
        try:
            since = datetime.fromisoformat(text[:-1])
            if since.tzinfo or since.microsecond or stamp(since) != text:
                raise invalid
        except ValueError:
            raise invalid
        if status(jobs[name], jobs, claims, now)[0] != "FREE":
            raise inconsistent
        claims[name] = Claim(ticket, agent, since)
    elif op in ("release", "done") and len(record) == 3:
        if type(record[2]) is not int or record[2] <= 0:
            raise invalid
        claim = claims.get(name)
        if not claim or claim.since is None or claim.ticket != record[2]:
            raise inconsistent
        if op == "done":
            claims[name] = Claim(claim.ticket, claim.agent, None)
        else:
            del claims[name]
    else:
        raise invalid


def replay(now):
    with filesystem(BOARD, "read"):
        try:
            mode = BOARD.lstat().st_mode
        except FileNotFoundError:
            raise Error(f"{BOARD}: no board found; run board.py init")
        if not stat.S_ISDIR(mode):
            raise Error(f"{BOARD}: expected a local directory, not a symbolic link")
        last = -1
        for filename in os.listdir(BOARD):
            if filename.startswith("."):
                continue
            if not re.fullmatch(r"(0|[1-9][0-9]*)\.json", filename):
                raise Error(f"{BOARD / filename}: invalid board record")
            last = max(last, int(filename[:-5]))
        if last < 0:
            raise Error(f"{BOARD}: this board was not finished; if no init is running, remove {BOARD} and run init again")
    jobs, claims = snapshot(), {}
    for ticket in range(1, last + 1):
        apply_record(BOARD / f"{ticket}.json", ticket, jobs, claims, now)
    return jobs, claims, last + 1


def publish(ticket, record):
    path = BOARD / f"{ticket}.json"
    with filesystem(path, "write"):
        temp = tempfile.NamedTemporaryFile(dir=BOARD, prefix=".pending-", delete=False)
        try:
            with temp:
                temp.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode())
                temp.flush()
                os.fsync(temp.fileno())
            with filesystem(path, "link"):
                try:
                    os.link(temp.name, path)
                except FileExistsError:
                    return False
                except OSError as exc:
                    if exc.errno in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS,
                                     errno.EXDEV, errno.EPERM):
                        raise Error(f"{path}: atomic hard links unavailable; use a local filesystem that supports them")
                    raise
            return True
        finally:
            try:
                Path(temp.name).unlink(missing_ok=True)
            except OSError as exc:
                raise Error(f"{path}: cleanup failed (errno {exc.errno}); check the board before retrying")


def initialize():
    with filesystem(WORK, "read"):
        with WORK.open("rb") as source:
            jobs = parse(source)
    with filesystem(BOARD, "mkdir"):
        try:
            BOARD.mkdir()
        except FileExistsError:
            raise Error(f"{BOARD}: already exists; nothing changed")
    try:
        if not publish(0, [VERSION, list(jobs.values())]):
            raise Error(f"{BOARD}: already exists; nothing changed")
    except BaseException:
        with suppress(OSError):
            BOARD.rmdir()
        raise
    print("One computer only. Use a local folder.")
    print(f"Created board with {len(jobs)} {'job' if len(jobs) == 1 else 'jobs'}.")
    return 0


def operate(args, clock, row=row):
    command = args[0]
    if command == "end":
        row = partial(row, requested=args[2])
    while True:
        now = clock().replace(microsecond=0)
        jobs, claims, ticket = replay(now)
        if command == "list":
            for job in jobs.values():
                row(status(job, jobs, claims, now)[0], job, claims)
            return 0
        name = args[1]
        if name == "@next":
            name = next((j.name for j in jobs.values()
                         if status(j, jobs, claims, now)[0] == "FREE"), None)
            if name is None:
                print("NO READY JOB")
                return 2
        if name not in jobs:
            raise Error(f"job {name} is not on this board")
        job = jobs[name]
        state, details = status(job, jobs, claims, now)
        if command == "claim":
            if state != "FREE":
                row(state, job, claims)
                for line in details:
                    print(line)
                return 2
            if publish(ticket, ["claim", name, args[2], stamp(now)]):
                claims[name] = Claim(ticket, args[2], now)
                row("CLAIMED", job, claims)
                return 0
        else:
            if state not in ("HELD", "OLD") or str(claims[name].ticket) != args[2]:
                row(state, job, claims)
                return 2
            if publish(ticket, [args[3], name, claims[name].ticket]):
                print("DONE" if args[3] == "done" else "RELEASED", name, args[2])
                return 0


EXAMPLE = """# name | after | may touch | goal | done when
search | -      | src/search.py   | Ignore case in searches.      | Cat finds cat and CAT.
checks | search | tests/search.py | Test case-insensitive search. | Both case variants pass.
guide  | -      | docs/**         | Update installation instructions. | Both examples use python3.
"""


def demo():
    print("claim board — fictional demo")
    original = Path.cwd()
    with tempfile.TemporaryDirectory() as folder:
        try:
            os.chdir(folder)
            WORK.write_text(EXAMPLE, encoding="utf-8")
            for minute, command in [
                (0, "init"), (0, "claim checks leo"), (0, "claim @next mira"),
                (0, "claim search leo"), (0, "end search 1 release"),
                (12, "claim search leo"), (12, "end search 1 done"),
                (12, "end search 3 done"), (12, "claim search mira"),
                (15, "claim @next mira"), (15, "list"),
            ]:
                print("$ python3 board.py", command)
                run(command.split(), lambda: datetime(2026, 3, 12, 9, minute))
        finally:
            os.chdir(original)
    print("Demo folder removed.")
    return 0


def run(args, clock):
    if args == ["--demo"]:
        return demo()
    if args == ["init"]:
        return initialize()
    if args == ["list"]:
        return operate(args, clock)
    if len(args) == 3 and args[0] == "claim":
        if not AGENT.fullmatch(args[2]):
            raise Error("agent must be 1–32 ASCII letters, digits, dots, underscores or hyphens, starting with a letter or digit")
    elif len(args) == 4 and args[0] == "end" and args[3] in ("done", "release"):
        if not re.fullmatch(r"[1-9][0-9]*", args[2]):
            raise Error("ticket must be a positive decimal number without leading zeros")
    else:
        print(USAGE, file=sys.stderr)
        return 1
    if not NAME.fullmatch(args[1]) and args[:2] != ["claim", "@next"]:
        raise Error("invalid job name")
    return operate(args, clock)


def utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def main(args, clock=utc):
    warning = ""
    if args and args[0] in ("init", "claim", "end"):
        warning = "; the board may have changed; run list before you try again"
    try:
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(errors="backslashreplace")
        with redirect_stdout(StringIO()) as answer:
            code = run(args, clock)
        try:
            if sys.stdout is None:
                raise OSError(errno.EBADF, "closed")
            print(answer.getvalue(), end="")
            sys.stdout.flush()
        except OSError as exc:
            # Python flushes stdout again at shutdown.
            if sys.stdout and sys.stdout is sys.__stdout__:
                with open(os.devnull, "w") as sink:
                    os.dup2(sink.fileno(), sys.stdout.fileno())
            raise Error(f"cannot write the answer (errno {exc.errno}){warning}") from exc
        return code
    except KeyboardInterrupt:
        print(f"Error: interrupted{warning}.", file=sys.stderr)
        return 130
    except Error as exc:
        print(f"Error: {exc}.", file=sys.stderr)
    except OSError as exc:
        print(f"Error: {exc.filename or BOARD}: access failed (errno {exc.errno}).", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
