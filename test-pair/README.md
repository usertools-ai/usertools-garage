# test pair

Did this test fail before your change too?

Give test pair two copies of your code and one command. It runs the command ten times in each copy, taking turns, and prints both failure counts.

Try it without a project.

```sh
python3 pair.py --demo
```

For a committed change, make two separate copies with Git. Then run your test.

```sh
git worktree add --detach ../before HEAD^
git worktree add --detach ../after HEAD
python3 pair.py ../before ../after -- python3 -m unittest test_cart
```

Use `--rounds 5` for five runs per copy or `--timeout 120` for two minutes per run. Put these options before the folders.

**Your command does whatever it normally does.** It can change files, contact services or spend money. Test pair leaves your folders alone. Use separate copies away from your working folder. Prepare their dependencies first. Apart from `PWD`, both runs get your environment. `PYTHONPATH`, `GIT_DIR` or an editable install can point both at the same code, and then both counts come from that one code.

Each run gets a log in a new temporary folder shared by the comparison. Logs keep the last MiB of output and may contain secrets. Delete that folder when finished.

Ctrl-C shows completed pairs. Let your command finish its own background work. If it leaves something running, test pair ends what it can and tells you. It can't notice a process that has left its group and closed its output.
Ctrl-Z does nothing while test pair runs.
If test pair itself is ended with `kill -9`, your command goes on running.

When you're done with the Git copies, remove them.

```sh
git worktree remove ../before
git worktree remove ../after
```

Git refuses if your tests left new files behind. `git worktree remove --force` deletes those files too.

## What it can't tell you

A failure means a nonzero exit. Two failures might have different causes. A successful command might have run no tests.

The before copy always goes first in a round. Caches, databases and ports can carry trouble between runs. A few passing runs cannot establish reliability. Equal counts cannot establish innocence.

Exit 0 means both copies failed at least once or neither failed. Exit 1 means only one copy failed. Exit 2 means the comparison couldn't start or couldn't finish. Read the counts, not only the exit code. If one copy fails every time, read one of its logs before you believe the answer.

Requires Python 3.9 or later on macOS or Linux, standard library only. No installation or account needed.

Run the tool's own tests with `python3 test_pair.py`.
