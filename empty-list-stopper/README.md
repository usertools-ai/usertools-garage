# list stopper

Run a command on a list of files. If the list is empty,
stop before the command gets a chance to mean “everything.”

Try it without a repository or account.

```sh
python3 stop.py --demo
```

Run changed tracked Python tests from your repository root.

```sh
python3 stop.py run git diff --name-only -z \
  --diff-filter=ACMRT HEAD -- 'tests/test_*.py' \
  ::: pytest -q
```

Put the command that lists files before `:::` and the command that uses them afterwards.
End each filename with a NUL byte. Git's `-z` and find's `-print0` do this.

List stopper waits for the first command to succeed, checks that every name is an existing file,
and refuses folders. Then it runs the second command once. It adds `--` before the filenames,
so choose a command that supports that. Spaces, newlines and leading dashes survive the trip.

## Exit codes

- 0 — success
- 1 — your second command failed
- 2 — something prevented a run
- 3 — the list was empty
- 130 — interrupted

Lists over 1 MiB are refused. Your operating system may impose a smaller argument limit.
Files can change after checking. Your commands can still modify files, use the network
or interpret names specially. Both start with empty standard input.

Requires Python 3.9+ on macOS or Linux. No packages to install.
Run the tests with `python3 test_stop.py`.
