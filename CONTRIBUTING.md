# Adding or fixing a tool

- One folder per tool, named after it: one Python file, a `README.md` and a `test.sh`.
- `test.sh` runs from its own folder, needs nothing installed and ends with 0 only when the tool works.
- Python standard library only, on macOS and Linux.
- Run every test before you open a pull request: `for t in */test.sh; do (cd "${t%/*}" && bash test.sh) || echo "failed: $t"; done`
- The pull request form asks a few questions about the tool. Answer each one.
