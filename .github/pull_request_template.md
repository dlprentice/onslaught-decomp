<!-- Thank you for the pull request. This repository's main branch is generated from the maintainers' working source, so
     an accepted change is imported there and reaches this repository with the next export, with credit; the pull
     request is closed once the export that carries it has landed. There is no hosted CI: the checks below are yours to
     report. -->

**Problem**

What is wrong or missing, and how you saw it.

**Change**

What this changes and which files.

**Base commit**

Give the commit your branch started from (`git rev-parse HEAD` before your first change).

**Checks run**

Give exact commands and sanitised before/after summaries. Set `base` to the commit above and run `git diff --check "$base" HEAD`.
For tools, run `python3 -m unittest discover -p '*_tests.py' -s tools` and report skips and their reasons.
For `src/`, run `python3 tools/decomp.py check` before and after. A single `.c` or `.cpp` path gives a preliminary
comparison. Omit paths for headers or shared declarations. Report missing or changed function results, virtual-table
verdicts and placement conflicts, even if the command exited successfully.

**Checks not run**

What you could not run and why (no compiler, no SDK, no copy of the game).

- [ ] I attached no game files, raw compiler logs, disassembly, captures or anything derived from the game.
- [ ] No file seeded from the game's source release changed its line count (CONTRIBUTING.md, "Rules for `src/`").
- [ ] My patch excludes the paths listed in CONTRIBUTING.md under "How a pull request is taken in". Suggested corrections for them are in this description.
- [ ] My contribution may be licensed under the licence of the paths it changes, and I have the right to license it so.
