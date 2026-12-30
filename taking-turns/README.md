# taking turns

Four coding agents, one laptop, four copies of the test suite.

Put this in front of each expensive command.

```sh
python3 turns.py -- pytest
python3 turns.py -- make test
```

One runs. The other tells you who has the place and waits.

Allow two at once by giving **every caller** `--places 2`.

```sh
python3 turns.py --places 2 --wait 60 -- make
python3 turns.py status
python3 turns.py --demo
```

Requires Python 3.9 or newer on macOS or Linux. No packages to install. Try the demo without an account or a project. Run the tests with `python3 test_turns.py`.

All folders under your user account share the same line. Keep `/tmp` local. Other accounts have separate lines. An agent in a container has its own `/tmp`, so it has its own line.

A command that calls taking turns again inside its turn starts right away. This needs the environment variable `TAKING_TURNS_PLACE`. Some build tools remove it. Then the inner call waits for its own turn, so let the variable through or use `--wait`. It can wait without end, even after the outer call is gone, and everyone behind it waits too. `status` shows it as waiting, with its process number. End that process.

Press Ctrl-C to leave the line. If you press Ctrl-C just as your command starts, you may need to press it again. If you pause a waiting call with Ctrl-Z, everyone behind it waits too. Once started, your command does whatever it normally does, including spending money, contacting services and changing files.

Your command keeps its exit code. If taking turns gets SIGTERM or SIGHUP while your command runs, it passes the signal on to that command only, not to programs the command has started. `--wait 60` limits the wait to 60 seconds, or up to a second longer if the turn list is busy. It does not limit how long the command can run. A wait timeout returns 124. A command can return 124 too. If taking turns gives up before your command starts, it writes "Command did not start." to standard error. If something else ends taking turns while it waits, it may write nothing.

## What it can't tell you

It can't tell how much memory a build needs, whether a test is stuck or whether another agent forgot to join.

The display is a snapshot. `status` shows the program's name, so several `python3` look the same. A surviving child can keep a place occupied. If `status` says a number has ended, or a listed number is gone, something that call started still holds the place. A listed number can belong to another process by now, so look with `lsof` before you end anything. `lsof /tmp/taking-turns-$(id -u)/[0-9]*` shows every process that has one of the line's files open, the real holder among them. A command that closes inherited files can escape the limit if its launcher dies.

Extra open files aren't passed on to your command, so shell forms like `<(...)` may not work.

Many systems clean /tmp after a few days. A command that runs that long can lose its place in line. Another command may then start while it's still running.

The operating system releases a lock when the last process holding it ends. There is no service to run. You have to act when something still holds a place that you no longer want held, like that inner call or something a command left running, or when taking turns names a file to move aside.
