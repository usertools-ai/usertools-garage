"""Plan rounds of work and write individual Markdown job cards."""

import errno
import os
import re
import stat
import sys
from dataclasses import dataclass


DEMO = """# name | after | may touch | goal | done when

guide  | -      | docs/**                 | Update installation instructions. | Both examples use python3.
search | -      | src/search.py, @browser | Ignore case in searches. | Cat finds cat and CAT.
checks | search | tests/search.py         | Test case-insensitive search. | Both case variants pass.
links  | -      | docs/start.md, @browser | Link the FAQ from the start page. | The FAQ link opens docs/faq.md.
theme  | -      | web/theme.css           | Darken the footer text. | Footer text uses #333333.
lag    | -      | -                       | Investigate slow startup. | Report the cause and a proposed fix.
"""

USAGE = "usage: python3 work_split.py (FILE | --demo) [--agents N] [--cards DIR]"
NAME = re.compile(r"[a-z][a-z0-9_-]{0,39}")
SOLO = "nothing listed, runs alone"


class InputError(Exception):
    pass


class FileError(Exception):
    pass


def arguments(args):
    def filename(value):
        return value and not value.startswith("-")

    if not args or not (args[0] == "--demo" or filename(args[0])):
        raise InputError("error: " + USAGE)
    source, *options = args
    count, directory = "3", None
    if len(options) >= 2 and options[0] == "--agents" and not options[1].startswith("--"):
        count = options[1]
        options = options[2:]
    if len(options) == 2 and options[0] == "--cards" and filename(options[1]):
        directory = options[1]
    elif options:
        raise InputError("error: " + USAGE)
    if not re.fullmatch(r"[1-9][0-9]?", count):
        raise InputError("error: --agents must be an integer from 1 to 99")
    return source, int(count), directory


@dataclass
class Job:
    name: str
    line: int
    after: list[str]
    paths: dict[str, tuple[str, ...]]
    things: list[str]
    goal: str
    done: str

    @property
    def solo(self):
        return not self.paths and not self.things


def members(value, field, line):
    if value in ("", "-"):
        return []
    items = [item.strip(" ") for item in value.split(",")]
    if "" in items or "-" in items:
        raise InputError(f"line {line}: invalid list in '{field}'")
    return list(dict.fromkeys(items))


def components(path, line):
    if path == "**":
        return ()
    base = path.removesuffix("/**") if path.endswith("/**") else path.removesuffix("/")
    if any(c in base for c in "*?[]"):
        raise InputError(f"line {line}: unsupported wildcard '{path}' (use folder/** or **)")
    parts = base.split("/")
    for part in parts:
        if part in (".", "..") or not re.fullmatch(r"[A-Za-z0-9._-]+", part):
            raise InputError(f"line {line}: invalid relative path '{path}' "
                             "(write it from the project folder, like src/app.py)")
    return tuple(part.lower() for part in parts)


def parse(data):
    jobs = {}
    for line, raw in enumerate(data.replace(b"\r\n", b"\n").split(b"\n"), 1):
        try:
            row = raw.decode("utf-8").strip(" ")
        except UnicodeDecodeError:
            raise InputError(f"line {line}: invalid UTF-8")
        if not row or row.startswith("#"):
            continue
        if not row.isprintable():
            raise InputError(f"line {line}: nonprintable character")
        fields = [s.strip(" ") for s in row.split("|")]
        if len(fields) != 5:
            raise InputError(f"line {line}: expected 5 fields separated by |")
        name, deps, scope, goal, done = fields
        if not NAME.fullmatch(name):
            raise InputError(f"line {line}: invalid task name '{name}' "
                             "(use at most 40 lowercase letters, digits, _ and -, starting with a letter)")
        if name in jobs:
            raise InputError(f"line {line}: duplicate '{name}' (first on line {jobs[name].line})")

        after = members(deps, "after", line)
        for dep in after:
            if not NAME.fullmatch(dep):
                raise InputError(f"line {line}: invalid dependency name '{dep}'")
        paths, things = {}, []
        for item in members(scope, "may touch", line):
            if item.startswith("@"):
                if not NAME.fullmatch(item[1:]):
                    raise InputError(f"line {line}: invalid shared thing '{item}'")
                if item == "@next":
                    raise InputError(f"line {line}: reserved shared thing '@next'")
                things.append(item)
            else:
                paths[item] = components(item, line)
        if not goal:
            raise InputError(f"line {line}: empty goal")
        if not done:
            raise InputError(f"line {line}: empty done when")
        jobs[name] = Job(name, line, after, paths, things, goal, done)

    if not jobs:
        raise InputError("error: no tasks found")
    for job in jobs.values():
        for dep in job.after:
            if dep not in jobs:
                raise InputError(f"line {job.line}: unknown dependency '{dep}'")
    check_cycles(jobs)
    return list(jobs.values())


def check_cycles(jobs):
    # Stack frames keep long dependency chains independent of Python's recursion limit.
    finished = set()
    for root in jobs:
        if root in finished:
            continue
        active = {root: 0}
        stack = [(root, iter(jobs[root].after))]
        while stack:
            name, edges = stack[-1]
            dep = next(edges, None)
            if dep is None:
                stack.pop()
                del active[name]
                finished.add(name)
            elif dep in active:
                cycle = [n for n, _ in stack[active[dep]:]] + [dep]
                chain = " -> ".join(f"{n} (line {jobs[n].line})" for n in cycle)
                raise InputError(f"line {jobs[name].line}: dependency cycle: {chain}")
            elif dep not in finished:
                active[dep] = len(stack)
                stack.append((dep, iter(jobs[dep].after)))


def first_pair(job, other):
    first, count = None, 0
    for path, left in job.paths.items():
        for candidate, right in other.paths.items():
            size = min(len(left), len(right))
            if left[:size] == right[:size]:
                if count == 0:
                    first = path if path == candidate else f"{path} and {candidate}"
                count += 1
    return first if count < 2 else f"{first} and {count - 1} more"


def conflicts(job, others, card=False):
    for other in others:
        pair = first_pair(job, other)
        if pair:
            verb = "Shares a path with" if card else "overlaps"
            yield f"{verb} {other.name} ({pair})"
        for thing in job.things:
            if thing in other.things:
                verb = "Shares" if card else "shares"
                yield f"{verb} {thing} with {other.name}"


def wait_reason(job, finished, selected, agents):
    needs = [dep for dep in job.after if dep not in finished]
    if needs:
        return "needs " + ", ".join(needs)
    if not selected:
        return None
    if job.solo:
        return SOLO
    if selected[0].solo:
        return f"runs alone: {selected[0].name} has nothing listed"
    matches = ", ".join(conflicts(job, selected))
    if matches:
        return matches
    if len(selected) == agents:
        return "all agent slots occupied"


@dataclass
class Round:
    start: list[Job]
    wait: list[str]


def schedule(jobs, agents):
    rounds = []
    finished = set()
    while len(finished) < len(jobs):
        selected, waiting = [], []
        for job in jobs:
            if job.name in finished:
                continue
            reason = wait_reason(job, finished, selected, agents)
            if reason:
                waiting.append(f"{job.name} - {reason}")
            else:
                selected.append(job)
        finished.update(job.name for job in selected)
        rounds.append(Round(selected, waiting))
    return rounds


def names(jobs):
    return ", ".join(job.name for job in jobs)


def quantity(count, noun):
    return f"{count} {noun}" + ("" if count == 1 else "s")


def plan(jobs, agents, rounds):
    counts = [quantity(len(jobs), "job"), quantity(agents, "agent"), quantity(len(rounds), "round")]
    lines = ["work split", ", ".join(counts), ""]
    if any(job.things for job in jobs):
        lines.extend([
            "No overlap shown within each round by the supplied paths and shared things.",
            "Shared things are labels you supply. Work split cannot check what they refer to.",
        ])
    else:
        lines.append("No overlap shown within each round by the supplied paths.")
    lines.append("Finish each round before starting the next.")
    for number, group in enumerate(rounds, 1):
        lines.extend(["", f"Round {number}", "  Start  " + names(group.start)])
        lines.extend("  Wait   " + entry for entry in group.wait)
        if group.start[0].solo:
            lines.append(f"  Note   {group.start[0].name} - {SOLO}")
    return "\n".join(lines) + "\n"


def bullets(items):
    return "\n".join(f"- `{item}`" for item in items)


def card(job, number, rounds):
    sections = [f"# {job.name}", f"Round {number} of {len(rounds)}", "## Goal", job.goal,
                "## May touch", bullets(job.paths) or "No paths supplied. Investigation only."]
    if job.things:
        sections.extend([
            "## Shared things", bullets(job.things),
            "According to the supplied list, no other job in this round\nuses these shared things.",
        ])
    limit = ("Do not create, edit, rename or delete anything outside the\nlisted scope."
             if job.paths else "Do not change any file.")
    if number == 1:
        waits = ["May start immediately."]
    else:
        previous = names(rounds[number - 2].start)
        waits = [f"Finish round {number - 1} first ({previous})."]
    waits.append("Explicit dependencies: " + ", ".join(job.after) + "."
                 if job.after else "No explicit dependencies.")
    for earlier in rounds[:number - 1]:
        waits.extend(reason + "." for reason in conflicts(job, earlier.start, card=True))

    stop = ("You need another path, the goal is unclear, a prerequisite\n"
            "is incomplete or you find conflicting changes.")
    if not job.paths:
        stop += "\nRequest file scope before making any edits."
    sections.extend([
        "## Must not touch", limit, "## Waits for", "\n".join(waits),
        "## Hand back", "List changed files, checks run, results and anything unresolved.",
        "## Done when", job.done, "## Stop and ask when", stop,
    ])
    return "\n\n".join(sections) + "\n"


def reason(exc):
    return errno.errorcode.get(exc.errno, "EIO")


def read_source(source):
    if source == "--demo":
        return DEMO.encode(), None
    try:
        with open(source, "rb") as stream:
            return stream.read(), os.fstat(stream.fileno())
    except OSError as exc:
        raise FileError(f"cannot read '{source}' ({reason(exc)})")


def preflight(path, source_stat):
    try:
        target = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise FileError(f"cannot inspect '{path}' ({reason(exc)})")
    if not stat.S_ISREG(target.st_mode):
        raise FileError(f"refusing nonregular card or symlink '{path}'")
    if source_stat and os.path.samestat(source_stat, target):
        raise FileError(f"refusing to overwrite input '{path}'")
    raise FileError(f"card exists '{path}'")


def write_cards(directory, source_stat, jobs, rounds, numbers):
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as exc:
        raise FileError(f"cannot prepare directory '{directory}' ({reason(exc)})")
    paths = {job.name: os.path.join(directory, job.name + ".md") for job in jobs}
    for path in paths.values():
        preflight(path, source_stat)
    completed = []
    for job in jobs:
        path = paths[job.name]
        created = False
        try:
            with open(path, "x", encoding="utf-8", newline="\n") as stream:
                created = True
                stream.write(card(job, numbers[job.name], rounds))
        except KeyboardInterrupt:
            prior = ", ".join(completed) or "none"
            raise KeyboardInterrupt(f"interrupted at '{path}'; completed: {prior}")
        except OSError as exc:
            prior = ", ".join(completed) or "none"
            warning = "; file may be incomplete" if created else ""
            raise FileError(f"cannot write '{path}' ({reason(exc)}){warning}; completed: {prior}")
        completed.append(job.name)


def run(args):
    source, agents, directory = arguments(args)
    data, source_stat = read_source(source)
    jobs = parse(data)
    rounds = schedule(jobs, agents)
    output = plan(jobs, agents, rounds)
    numbers = {job.name: n for n, group in enumerate(rounds, 1) for job in group.start}
    if source == "--demo":
        links = next(job for job in jobs if job.name == "links")
        output += "\nExample card\n\n" + card(links, numbers["links"], rounds)
    if directory:
        write_cards(directory, source_stat, jobs, rounds, numbers)
        output += f"Wrote {len(jobs)} cards to {escape(directory)}.\n"
    return output


def escape(message):
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii")
                   for c in message)


def main(args):
    try:
        output = memoryview(run(args).encode("utf-8"))
        while output:
            output = output[os.write(1, output):]
    except KeyboardInterrupt as exc:
        print("error: " + escape(str(exc) or "interrupted"), file=sys.stderr)
        return 130
    except InputError as exc:
        print(escape(str(exc)), file=sys.stderr)
        return 2
    except FileError as exc:
        print("error: " + escape(str(exc)), file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: cannot write standard output ({reason(exc)})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
