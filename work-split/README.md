# work split

Have six jobs and three coding agents? Work split helps you
decide which jobs to start together and what to give each agent.

Run the example.

    python3 work_split.py --demo

You need Python 3.9 or later on macOS or Linux. No installation, account
or internet connection is required.

## Make a task file

Save this as work.txt.

    # name | after | may touch | goal | done when
    api | - | src/api.py | Add search. | Search returns matches.
    test | api | tests/api.py | Test search. | Tests pass.
    docs | - | docs/ | Explain search. | Include an example.

Use commas for multiple dependencies or things a job may touch.
Work split fills each round from the top of the list.
Put urgent jobs first, and jobs that others wait for.
Use a trailing slash for a folder. A dash means none.

### When two jobs need the same thing

Put the same label in both jobs' `may touch` lists.

```text
search | - | src/search.py, @browser | Fix search. | Search works.
links  | - | docs/start.md, @browser | Fix links.  | Links open.
```

These jobs use different files but need the same browser.
Work split puts them in different rounds. You invent the
labels. Work split cannot check what they refer to.

Use `@` followed by a valid job name. `@next` is reserved.
`**` covers the project files only.

A job listing only labels may investigate alongside other
jobs. A job listing nothing runs alone. Neither may edit files.

Names use lowercase letters, digits, underscores and hyphens.
Start each name with a letter.

## Plan the work

    python3 work_split.py work.txt --agents 3

## Make job cards

    python3 work_split.py work.txt --agents 3 --cards jobs

Give each agent its Markdown card. Finish one round before
starting the next.

Existing cards are never replaced. To generate a revised set,
choose a new directory.

## What the plan means

Work split compares the paths, shared things and dependencies
you supply. It never reads your project files to discover what
a job might change.

Two jobs can still interfere through shared behaviour,
generated files or paths missing from your list.

An overlap means two jobs may touch the same thing, not that
they will break each other. Work split keeps them apart to be careful.

Review the plan before starting. If an agent needs more
files, update the list and plan the remaining work again.
Take finished jobs out of the list, and out of the `after` column too.

Work split launches no agents and makes no network requests.

Run the tests with `python3 test_work_split.py`.
