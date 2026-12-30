# claim board

**What can I work on next?**

Claim board lets coding sessions on one computer share a work split task list. Each session can claim a ready job, finish it or give it back.

You need Python 3.9 or newer and a local folder. No installation, account or network connection.

Try it first.

```sh
python3 board.py --demo
```

Save your work split list as `work.txt`.

```text
# name | after | may touch | goal | done when
search | -      | src/search.py   | Ignore case in searches.      | Cat finds cat and CAT.
checks | search | tests/search.py | Test case-insensitive search. | Both case variants pass.
```

Create the board once.

```sh
python3 board.py init
python3 board.py list
```

Each line shows the state, the job, its ticket, who holds it and since when. Then comes the job as you wrote it.

Let the board choose and claim the next ready job in one step.

```sh
python3 board.py claim @next mira
```

Or ask for a particular job.

```sh
python3 board.py claim search mira
```

Start only if the command succeeds. Keep the job name and ticket it returns. After an error, run `list` before you try again.

| You see | What it means |
|---|---|
| `CLAIMED` | You got the job. |
| `HELD` or `OLD` | Someone already has it. |
| `BLOCKED` | A prerequisite is unfinished. |
| `CONFLICT` | A current claim uses something this job needs. The refusal names the job and the overlap. |
| `DONE` | The job is finished. |
| `NO READY JOB` | Nothing is available to claim right now. |

**Finished the job?** Once its completion condition is met, mark it done.

```sh
python3 board.py end search 1 done
```

That job stays finished. Jobs waiting on it can become available.

**Giving it back unfinished?** Release it so another session can take it.

```sh
python3 board.py end search 1 release
```

Use the ticket you actually received. Choose one ending.

Claims become `OLD` after four hours. They stay occupied. Check with the holder before ending someone else's claim.

Everyone must use the same project directory on the same computer and user account. Keep `.task-board` on a local filesystem that supports hard links, outside synchronized folders.

The board remembers the original `work.txt`. Editing that file later won't change the board.

### When jobs get in each other's way

Two jobs listing `src/` and `src/search.py` cannot be held together. For something outside the files, such as one test database, add `@test-database` to both lists. `@next` skips conflicts automatically.

An empty list requires exclusive use of the board. Labels alone allow investigation alongside compatible work. Neither permits edits.

The board trusts your labels, names and completion reports. It cannot check what agents actually use or change.

For scripts, exit `0` means success, `2` means a refusal or no ready job, and `1` means an error.

Run the tests with `python3 test_board.py`.
