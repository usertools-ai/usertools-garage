"""Combine plain-text reviews into a checklist."""
import errno
import json
import os
import re
import stat
import sys
import tempfile
import unicodedata
from collections import Counter, namedtuple
from itertools import zip_longest
from pathlib import Path

VERSION = "review combiner 1"
USAGE = "usage: combine.py -o NEW [--previous OLD] [--root DIR]... REVIEW... | --demo | --help"
RULES = """Boxes use source:first-last. Context has no box.
A heading keeps its first paragraph. Each list item or table row starts separately.
Blank lines end paragraphs. A line that begins with a new location starts another finding,
unless a list item or heading was already placed by its first line.
Fenced code stays together and supplies no locations.
The location on a block's first line places it.
Without one there, a single location further down does. Several leave it unplaced.
Group by identical path, from the first starting line through +2.
MAYBE means nearby. ONLY means one reviewer here.
Agreement isn't proof."""
HELP = f"""{USAGE}

python3 combine.py -o work.txt Ada.md Bo.md Cy.md
python3 combine.py -o next.txt --previous work.txt Ada.md Bo.md Cy.md Dan.md
python3 combine.py --demo
python3 combine.py --help

{RULES}
Blank lines outside findings, standalone commits and table headers are context.
Nested list items start separately. Repeating one location still counts as one.

Use src/io.py:12, src/io.py:12:4, src/io.py:12-18 or src/io.py#L12.
Use positive numbers of up to nine digits. A range cannot end before its start.
Paths may start with one slash or ./ and must contain a dot or slash.
Use ASCII letters, digits, dots, underscores and hyphens in each component.
Omit empty, . and .. components.
No spaces or non-ASCII path characters, URLs, bare line numbers,
prose like 'line 12 of io.py', multiline table cells or other location forms.
--root DIR takes DIR off the front of absolute paths. Repeat it for several folders."""


class Error(Exception):
    pass


class UsageError(Exception):
    pass


def code(exc):
    return errno.errorcode.get(exc.errno, str(exc.errno))


def hidden(c):
    return unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp")


def quote(value):
    return "".join(json.dumps(c)[1:-1] if hidden(c) or unicodedata.category(c) == "Cs"
                   else c for c in json.dumps(value, ensure_ascii=False))


def read(path):
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            raise Error(f"{quote(path)}: not a regular file")
        with open(path, "rb") as f:
            data = f.read()
    except OSError as e:
        raise Error(f"{quote(path)}: cannot read ({code(e)})")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as e:
        line = data[:e.start].replace(b"\r\n", b"\n").replace(b"\r", b"\n").count(b"\n") + 1
        raise Error(f"{quote(path)}:{line}: invalid UTF-8")


COMMIT = re.compile(r"[\s*`>#.-]*(?:commit|head|revision|sha)\b(?:[\s*`]*([:=]))?"
                    r"[\s*`-]*(\w+)[\s*`>#.-]*", re.I)
LOCATION = re.compile(
    r"(?<![^\s`*()\[\]|])([a-zA-Z0-9._/-]+)"
    r"(?::([0-9]{1,9})(?:([:-])([0-9]{1,9}))?|#L([0-9]{1,9}))"
    r"(_*)(?=[.,;!?]*(?:$|[\s`*()\[\]|]|:(?:$|[\s*])))")


def locations(line, roots=()):
    # A space inside a backticked filename must not expose its suffix.
    line = re.sub(r"`[^\s`:#][^`:#]*\s[^`\s:#]+(?:#L|:)[0-9:-]+`",
                  lambda m: "?" * len(m[0]), line)
    for match in LOCATION.finditer(line):
        path, start, kind, extra, fragment, emphasis = match.groups()
        if emphasis and path.startswith(emphasis):
            path = path[len(emphasis):]
        path = path.removeprefix("./")
        if not ("." in path or "/" in path) or any(
                p in ("", ".", "..") for p in path.removeprefix("/").split("/")):
            continue
        for root in roots:
            if path.startswith(root + "/"):
                path = path[len(root) + 1:]
                break
        number, tail = int(start or fragment), int(extra or 1)
        if number and tail and (kind != "-" or tail >= number):
            yield match.start(), (path, number, kind, tail)


Review = namedtuple("Review", "path lines blocks commit")
Block = namedtuple("Block", "location source first last context")


def declarations(line, path, i, commits):
    match = COMMIT.fullmatch(line)
    if not match:
        return None
    explicit, value = match.groups()
    if not re.fullmatch(r"[a-fA-F0-9]{7,64}", value):
        if explicit:
            raise Error(f"{quote(path)}:{i}: invalid commit declaration")
        return None
    commit = value.lower()
    if not commits:
        commits[commit] = f"{quote(path)}:{i}"
    elif commit not in commits:
        other, origin = next(iter(commits.items()))
        raise Error(f"{quote(path)}:{i}: commit {commit} differs from {other} at {origin}")
    return commit


def review(path, commits, roots=()):
    text = read(path)
    if not text:
        raise Error(f"{quote(path)}: empty review")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").removesuffix("\n").split("\n")
    blocks, found = [], set()
    start = i = 0
    heading = False
    first_placed = keep_wrapped = False
    fence = commit = None

    def finish(end, context=False):
        nonlocal start, first_placed, keep_wrapped
        if end > start:
            location = next(iter(found))[:2] if len(found) == 1 else None
            blocks.append((location, start + 1, end, context))
            start = end
            found.clear()
            first_placed = keep_wrapped = False

    while i < len(lines):
        line = lines[i].lstrip(" \t")
        i += 1
        if fence:
            if fence.fullmatch(line):
                fence = None
            continue
        if heading and not line:
            continue
        opener = re.match(r"`{3,}|~{3,}", line)
        if opener:
            heading = False
            fence = re.compile(opener[0] + r"+\s*")
            continue
        standalone = declarations(line, path, i, commits)
        commit = standalone or commit
        heading = not standalone and re.match(r"#{1,6}\s", line)
        table = line.startswith("|") and line.rstrip().endswith("|") and line.count("|") >= 3
        if not line or standalone or table:
            finish(i - 1)
            if not line:
                while i < len(lines) and not lines[i].strip(" \t"):
                    i += 1
            elif table:
                if i < len(lines) and re.fullmatch(r"\s*\|(?:\s*:?-{3,}:?\s*\|){2,}\s*", lines[i]):
                    i += 1
                else:
                    found.update(loc for _, loc in locations(line, roots))
                    finish(i)
                    continue
            finish(i, context=True)
            continue
        hits = list(locations(line, roots))
        leading = hits and not line[:hits[0][0]].strip(" \t`*_[(")
        marked = heading or re.match(r"(?:[-+*]|[0-9]+[.)])\s", line)
        if marked or (found and leading and not keep_wrapped):
            finish(i - 1)
        if not first_placed:
            found.update(loc for _, loc in hits)
        if start == i - 1 and len(found) == 1:
            first_placed = True
            keep_wrapped = bool(marked)
    finish(i)
    return Review(path, lines, blocks, commit)


def groups(placed):
    group = []
    for block in sorted(placed):
        path, number = block.location
        if group and (path != anchor[0] or number > anchor[1] + 2):
            yield group
            group = []
        if not group:
            anchor = block.location
        group.append(block)
    if group:
        yield group


def span(first, last):
    return str(first) if first == last else f"{first}-{last}"


def render(reviews, ticks=()):
    names = sorted(reviews)
    placed, rest, missing = [], [], []
    commit = ""
    longest = total = 0
    for n, name in enumerate(names, 1):
        source = reviews[name]
        total += len(source.lines)
        if source.commit:
            commit = " " + source.commit
        else:
            missing.append(str(n))
        for line in source.lines:
            for run in re.findall("~+", line):
                longest = max(longest, len(run))
        for loc, first, last, context in source.blocks:
            target = placed if loc else rest
            target.append(Block(loc, n, first, last, context))
    if missing:
        commit += (" |" if commit else "") + " unknown in " + ", ".join(missing)
    marker = "~" * (longest + 1)
    out = [VERSION, "Sources " + quote(names), "Commit" + commit, RULES,
           "Original lines begin with > and a space. Controls use " + marker + "{HEX}."]

    def records(title, blocks):
        out.extend(["", title])
        for index, (_, n, first, last, context) in enumerate(blocks):
            if index:
                out.append("")
            name = names[n - 1]
            box = "[x]" if (name, first, last) in ticks else "[ ]"
            out.append(f"{'Context' if context else box} {n}:{span(first, last)}")
            for line in reviews[name].lines[first-1:last]:
                out.append("> " + "".join(f"{marker}{{{ord(c):04X}}}" if hidden(c) else c for c in line))

    for group in groups(placed):
        path, first = group[0].location
        n = group[0].source
        label = "MAYBE | " if len(group) > 1 else ""
        if all(block.source == n for block in group):
            label += f"ONLY {n} HERE | "
        records(f"{label}{quote(path)} {span(first, group[-1].location[1])}", group)
    records("NOT PLACED", rest)
    if not rest:
        out.append("(none)")
    p, u = len(placed), sum(not block.context for block in rest)
    count = sum(b.last - b.first + 1 for b in placed)
    other = sum(b.last - b.first + 1 for b in rest)
    out.extend(["", f"Observations {p} placed + {u} not placed = {p + u}.",
                f"Coverage {count} placed + {other} not placed = {count + other} of {total} lines.", ""])
    text = "\n".join(out)
    coverage(text, reviews, marker)
    return text


def coverage(text, reviews, marker):
    sources = [reviews[name] for name in sorted(reviews)]
    remaining = Counter((n, i, line) for n, source in enumerate(sources, 1)
                        for i, line in enumerate(source.lines, 1))
    escape = re.compile(marker + r"\{([0-9A-F]{4,6})\}")

    def fail(n, i):
        path = sources[n-1 if 1 <= n <= len(sources) else 0].path
        raise Error(f"{quote(path)}:{i}: coverage check failed")

    n = i = 1
    for section in text.split("\n\n")[1:-1]:
        if section == "NOT PLACED\n(none)":
            continue
        rows = iter(section.split("\n"))
        header = next(rows)
        if header.startswith(("MAYBE | ", "ONLY ", "NOT PLACED")):
            header = next(rows, "")
        match = re.fullmatch(r"(?:\[[ x]\]|Context) ([1-9]\d*):([1-9]\d*)(?:-([1-9]\d*))?", header)
        if not match:
            fail(n, i)
        n, first, last = map(int, (match[1], match[2], match[3] or match[2]))
        if match[3] and last <= first:
            fail(n, first)
        for i in range(first, last + 1):
            raw = next(rows, "")
            if not raw.startswith("> "):
                fail(n, i)
            try:
                line = escape.sub(lambda m: chr(int(m[1], 16)), raw[2:])
            except ValueError:
                fail(n, i)
            key = n, i, line
            if not remaining[key]:
                fail(n, i)
            del remaining[key]
        if next(rows, None) is not None:
            fail(n, i)
    if remaining:
        n, i, _ = next(iter(remaining))
        fail(n, i)


def previous(path, reviews):
    old = read(path).split("\n")
    if old[0] != VERSION:
        raise Error(f"{quote(path)}:1: unsupported checklist")
    try:
        if len(old) < 2 or not old[1].startswith("Sources "):
            raise ValueError
        names = json.loads(old[1][8:])
        if not isinstance(names, list) or not names or any(
                not isinstance(s, str) or not s or "/" in s or "\0" in s for s in names
        ) or names != sorted(set(names)):
            raise ValueError
    except (ValueError, RecursionError):
        raise Error(f"{quote(path)}:2: invalid source list")
    for name in names:
        if name not in reviews:
            raise Error(f"{quote(path)}:2: missing previous reviewer {quote(name)}")
    expected = render({name: reviews[name] for name in names}).split("\n")
    ticks = set()
    for i, (before, now) in enumerate(zip_longest(old, expected), 1):
        if before == now:
            continue
        if now and now.startswith("[ ] ") and before == "[x]" + now[3:]:
            n, ref = now[4:].split(":")
            bounds = ref.split("-")
            ticks.add((names[int(n)-1], int(bounds[0]), int(bounds[-1])))
        else:
            raise Error(f"{quote(path)}:{i}: checklist, original review or --root changed")
    return ticks


def combine(output, files, old=None, roots=()):
    paths = {}
    for path in files:
        name = os.path.basename(path)
        if name in paths:
            raise Error(f"duplicate reviewer {quote(name)}: {quote(paths[name])} and {quote(path)}")
        paths[name] = path
    commits = {}
    roots = sorted(roots, key=len, reverse=True)
    reviews = {name: review(paths[name], commits, roots) for name in sorted(paths)}
    text = render(reviews, previous(old, reviews) if old is not None else ())
    try:
        stream = open(output, "x", encoding="utf-8", newline="\n")
    except FileExistsError:
        raise Error(f"{quote(output)}: already exists")
    except OSError as e:
        raise Error(f"{quote(output)}: cannot create ({code(e)})")
    try:
        with stream:
            stream.write(text)
    except KeyboardInterrupt:
        raise KeyboardInterrupt(f"{quote(output)} may be incomplete")
    except OSError as e:
        raise Error(f"{quote(output)}: write failed ({code(e)}); file may be incomplete")


EXAMPLES = {"Ada.md": """Commit: abc1234
- **Descriptor leak** — `src/io.py:8-11`
  If registration fails, the descriptor stays open.
  Check pipes too.
  ```python
  try:
      register(fd)
  except OSError:
      os.close(fd)
      raise
  ```
- **Shutdown can hang**
  A worker waiting on an empty queue never sees the stop flag.
  Send a sentinel before joining the workers.
""", "Bo.md": """### Close the descriptor on registration failure

At `src/io.py#L9`, the caller still owns the descriptor.
Close it if registration raises, then re-raise the exception.
Add a test that forces registration to fail.
""", "Cy.md": """| Location | Finding |
| --- | --- |
| `src/io.py:14` | **Endless retry.** Permission errors never clear. Retry only transient errors and cap the attempts. |
"""}


def demo():
    directory = "temporary folder"
    try:
        directory = tempfile.gettempdir()
        with tempfile.TemporaryDirectory() as directory:
            files = []
            for name, text in EXAMPLES.items():
                path = os.path.join(directory, name)
                Path(path).write_text(text, encoding="utf-8")
                files.append(path)
            output = os.path.join(directory, "work.txt")
            combine(output, files)
            return read(output)
    except OSError as e:
        raise Error(f"{quote(directory)}: demo setup or cleanup failed ({code(e)})")


def main(args):
    try:
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(errors="backslashreplace")
        if args in (["--demo"], ["--help"]):
            text = demo() if args == ["--demo"] else HELP + "\n"
            if sys.stdout is None or sys.stdout.closed:
                raise Error("cannot write standard output (EBADF)")
            try:
                if hasattr(sys.stdout, "reconfigure"):
                    sys.stdout.reconfigure(errors="backslashreplace")
                sys.stdout.write(text)
                sys.stdout.flush()
            except OSError as e:
                # Prevent another flush of the same bytes at interpreter shutdown.
                try:
                    sys.stdout.close()
                except OSError:
                    pass
                raise Error(f"cannot write standard output ({code(e)})")
        else:
            options, files, roots = {}, [], []
            args = iter(args)
            for arg in args:
                if arg == "--root":
                    root = next(args, "").rstrip("/")
                    if not root.startswith("/"):
                        raise UsageError
                    roots.append(root)
                elif arg in ("-o", "--previous") and arg not in options:
                    value = next(args, "")
                    if not value or value.startswith("-"):
                        raise UsageError
                    options[arg] = value
                elif not arg or arg.startswith("-"):
                    raise UsageError
                else:
                    files.append(arg)
            if "-o" not in options or not files:
                raise UsageError
            combine(options["-o"], files, options.get("--previous"), roots)
    except KeyboardInterrupt as e:
        print("error: interrupted" + (f"; {e}" if e.args else ""), file=sys.stderr)
        return 130
    except UsageError:
        print("error:", USAGE, file=sys.stderr)
        return 2
    except Error as e:
        print("error:", e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
