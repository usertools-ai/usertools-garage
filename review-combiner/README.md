# review combiner

Three agents reviewed the same change. Now you have three files to read.

Review combiner puts nearby findings together in one checklist. Each finding keeps its explanation, example and suggested fix under one checkbox.

Try it first.

```sh
python3 combine.py --demo
```

Then give each review a different filename.

```sh
python3 combine.py -o work.txt Ada.md Bo.md Cy.md
```

Open `work.txt` in a plain-text editor. Turn on word wrap if you like. Turn off removing spaces at line ends. Change `[ ]` to `[x]` as you work.

Another review arrived? Keep the originals unchanged and run:

```sh
python3 combine.py -o next.txt --previous work.txt \
  Ada.md Bo.md Cy.md Dan.md
```

Your ticks follow the original findings.

### What it understands

All of these can appear in one review.

````markdown
- **Leaked descriptor** — `src/io.py:8-11`
  Close it if registration fails.
  ```python
  os.close(fd)
  ```

### Retry limit

At `src/io.py#L14`, permanent errors cause endless retries.
Stop after three attempts.

| Location | Finding |
| --- | --- |
| `src/net.py:42:7` | Check the return value. |
````

A list item, heading or table row starts a finding. A heading keeps the first paragraph beneath it. Ordinary blank lines separate paragraphs. A line that begins with a new location starts another finding, unless a list item or heading was already placed by its first line.

Fenced code stays with its finding. Locations inside the fence are ignored.

Put the path and line number on the finding's first line. Other locations further down are treated as mentions. Columns, inclusive ranges such as `:8-11` and single-line `#L9` references work. Paths use ASCII letters, digits, dots, underscores, hyphens and slashes. URLs, filenames with spaces and bare line numbers are outside the supported forms.

Paths may be absolute, as some review tools write them. If the reviews come from different folders, name each folder once, and the same file will match:

```sh
python3 combine.py -o work.txt --root /tmp/copy-a --root /tmp/copy-b Ada.md Bo.md
```

The tool groups findings within two lines of the group's first location, using the start of each range. Nearby findings might describe different problems. Agreement isn't proof.

### What to check

Review combiner needs reviews that name a file and a line for each finding. Reviews written as an essay end up under NOT PLACED.

Read **NOT PLACED** too. A finding without a recognized location stays there in full, and so does one with several when its first line doesn't settle it. Introductions, separate paragraphs and nested bullets can end up there as well.

Original lines begin with `> `. The words stay readable in their original language. Invisible controls appear as visible character codes.

The coverage count tells you whether every input line survived, including blank lines and table headings. It cannot tell you whether the tool divided the findings correctly.

Add a line `Commit: abc1234` to each review if you know the revision. Two different ones stop the run. So does one that isn't a commit id, such as `Revision: 2` on a line of its own. Missing ones are flagged.

Python 3.9+, macOS or Linux. No installation, accounts, network calls or AI. Existing files are never overwritten.

Run the tests with `python3 test_combine.py`.
