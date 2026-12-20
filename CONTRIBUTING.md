# Contributing

Status: active
Last updated: 2026-12-14
Summary: where each kind of work goes, what a first contribution needs and runs, how a pull request on this generated repository is taken in, how to report a problem, the rules for `src/`, and the licence of contributions.

Thank you for your interest. Please read this before opening an issue or a pull request.

Everyone taking part follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## Where to contribute

The project spans several public repositories, and each kind of work has one home. The
[contributing guide in onslaught-ce](https://github.com/dlprentice/onslaught-ce/blob/main/CONTRIBUTING.md)
is the canonical map; this is the short version.

| Your work is about | It goes to |
| --- | --- |
| The byte-matching decompilation: functions, tools, matching notes | This repository, onslaught-decomp. It is generated: open issues and pull requests here as usual (see [How a pull request is taken in](#how-a-pull-request-is-taken-in)). Matching work needs your own copy of the game plus the compiler and SDK inputs [Reproducing the match](README.md#reproducing-the-match) names. |
| Playing Onslaught CE: its bugs, Linux and Windows issues, the native port (`port/`), launcher, updater, and mod loader | [onslaught-ce](https://github.com/dlprentice/onslaught-ce). Also generated, with the same route. |
| How the game works: file formats, saves, mechanics, levels, engine, and history | [onslaught-preservation](https://github.com/dlprentice/onslaught-preservation), edited directly. It uses this repository's function names. |
| Offline Python format decoders, content catalogue, world mod staging, and lore datasets | [onslaught-toolkit](https://github.com/dlprentice/onslaught-toolkit), edited directly (see its [GOAL.md](https://github.com/dlprentice/onslaught-toolkit/blob/main/docs/GOAL.md) and [PROGRAM.md](https://github.com/dlprentice/onslaught-toolkit/blob/main/docs/PROGRAM.md)). |
| The C# rebuild in Godot | [onslaught-godot](https://github.com/dlprentice/onslaught-godot) |

The Onslaught and AYAResourceExtractor forks on the same account are kept as pinned references, not contribution
targets. Security reports follow [SECURITY.md](SECURITY.md). [REUSE.toml](REUSE.toml) says which licence
covers which files, and a contribution comes in under the same terms as the files it changes.

Everyone contributes by fork and pull request. No invitation, collaborator access or maintainer-only repository is
needed, and no response time is promised.

Questions and ideas: https://github.com/dlprentice/onslaught-ce/discussions
(problems and matching findings go to this repository's Issues, using the forms).

## How a pull request is taken in

Maintainers generate `main` from their working source. They review your proposal, import accepted changes into that
source and validate them there. The next export publishes the change with a reference to your pull request and a
`Co-authored-by` credit. Once it lands, GitHub shows the pull request as **Closed**. The closing comment identifies
the public commit that includes your work.

Keep these paths out of the patch. Suggest corrections in an issue or in the pull request description instead.

- The export generates `docs/SCORE.md`, `docs/check/`, every page in `notes/` except `notes/README.md`,
  `config/functions.tsv`, `config/function-corrections.tsv`, `config/objects.tsv` and `config/link-objects.txt`.
- The export substitutes a separate declaration for `src/WavRead.h`. A maintainer must change it at its source.
- `COPYING` and the licence texts in `LICENSES/` are pinned.

## Your first hour

What you need depends on what you change. There is no hosted CI: the checks below are yours to run, and your pull
request should say which you ran and which you could not.

| You are changing | You need | Run before the pull request |
| --- | --- | --- |
| Text or links outside the paths listed above | Git | Open every changed link and check its path and heading. Review the committed diff as described below. |
| A tool under `tools/` | Python 3. See [tools/README.md](tools/README.md) for optional dependencies and expected skips. | Run `python3 -m unittest discover -p '*_tests.py' -s tools` from the repository root. Report the skip count and reasons. |
| `src/` (a function, a match, a fix) | Your own game folder and `BEA.exe`, Visual C++ 6.0 SP5, the DirectX 9.0 SDK, Wine, Python and `llvm-undname`. See [Reproducing the match](README.md#reproducing-the-match). | Run `python3 tools/decomp.py check` before and after. For a preliminary check of one translation unit, append its `.c` or `.cpp` path. For headers or shared declarations, omit all paths. |

You can do the first two rows with no copy of the game at all. Full reconstruction of the linked executable needs
further inputs that are unavailable, so the function check is the route that works from this tree.

1. Fork this repository, clone your fork and create a branch from `main` (`git switch -c my-change`). Record the
   starting commit with `base=$(git rev-parse HEAD)` and `echo "$base"`. Note existing edits with `git status --short`.
2. Read the [README](README.md), the guide for the tool you use ([tools/README.md](tools/README.md)) and the licence
   notices. [AGENTS.md](AGENTS.md) holds the rules automated agents follow; as a person you need this file and the
   README.
3. Run the checks for your kind of change and write down the result before you edit anything.
4. Make one focused change. Run the same checks again, then commit only the intended changes. Keep session links,
   machine paths and material copied from the game out of the commit. Credit co-authors where appropriate.
5. Before pushing, run `git diff --check "$base" HEAD`, review `git diff "$base" HEAD` and check `git status --short`.
   In a new shell set `base` to the starting commit you recorded. Push the branch to your fork and open the pull
   request with the base commit, changed files, exact commands, sanitised before/after summaries and checks you
   could not run. Maintainers review the full comparison for changes that can affect compiled output
   (see [Rules for `src/`](#rules-for-src)). Do not add hosted CI.

## Reporting a problem

Open an issue; the forms ask for what is needed. For a bug or a matching problem, give:

- the commit you ran (`git rev-parse HEAD`) and the exact command;
- the trimmed output: the lines for the functions or files concerned, not the whole log;
- your system: operating system, Python version, Wine version, and whether you used Visual C++ 6.0 SP5 and the
  DirectX 9.0 SDK from the versions the README names (leave your folder paths out);
- what you expected and what happened.

Do not attach raw compiler logs or disassembly: they can contain personal paths or original material. Do not attach
any of the game's files. For a security problem, use the form [SECURITY.md](SECURITY.md) names, not an issue.

Findings that came from your own work on the game, such as a behaviour you measured or a function's purpose, belong in
an issue or a pull request as text: say what you measured, on which function, and how a maintainer can check it. Do not
attach recordings, saves or files taken from the game.

## Rules for `src/`

- **Line counts never change** in a file seeded from the game's source release: `__LINE__` values are compiled into
  the retail code, so moving a line moves bytes. Put new annotations on the definition line (`// FUNCTION: 0x...` at its end) where a line of its own would shift the file.
- **Every function carries its retail address**: a `// FUNCTION: 0xADDRESS` annotation on the line before the
  definition, or trailing on the definition line.
- **Compare the same scope before and after.** A one-file check is preliminary because several translation units can
  emit the same function. For headers or shared declarations, run `python3 tools/decomp.py check` with no paths.
  Passing a header does not select the translation units that include it.
- **Read the results.** A zero exit status means every checked function and virtual table matched with zero symbol
  conflicts or failed import thunks (pass `--allow-mismatch` to inspect mismatches without a non-zero exit). Use the
  results of `check` to judge each match. Report missing or changed function results, virtual-table verdicts and
  placement conflicts in a sanitised summary, even when the totals stay the same. Do not upload raw compiler logs or
  disassembly because they can contain personal paths or original material.
- **Maintainer review.** For changes that can affect compiled output, compare the full `python3 tools/decomp.py score`
  results before and after the change. Save the baseline first because `score` rewrites `docs/SCORE.md`,
  `build/matched.tsv` and `build/discovered.json`. Compare every address and symbol in the two matched tables,
  including folded aliases. One matching alias preserves the address's score
  even if another goes missing. Review mismatches, virtual-table results and conflicts in the log before accepting the
  change. Skip `score` for prose.
- **Concessions are labelled.** Where the source takes a form the original authors would not have written in order to
  reproduce the compiler's output (a stand-in, an ordering forced by the compiler's allocator), mark it with a
  `STAND-IN (<tag>)` comment (using one of the 8 closed taxonomy tags enforced by `tools/standin_lint.py`), or a
  `RECONSTRUCTED` or `CONCESSION` comment that says why and what proved it. These forms exist so that the
  Visual C++ 6 compiler the 2003 game was built with emits the original bytes, including its floating-point term order and temporary
  numbering; they are not an optimisation and not the original authors' style. Their original spelling is unknown, and
  replacing one with a natural form that gives the same bytes is welcome (see `notes/matching-techniques.md` and
  `notes/compiler-findings.md`). No functions currently rely on post-compile object-byte concessions
  (`config/object-patches.tsv` has 0 rows) or link aliases (`linklib/aliases.tsv` is empty).
- Claims about behaviour cite their evidence: a byte comparison, an emulator run (`tools/equiv.py`), a capture, or a
  file and line of the game's source release.

## Licence of contributions

Inbound = outbound: by contributing you agree that your contribution is licensed under the licence of the path it
changes (`REUSE.toml`: the GNU General Public License version 3 only for code, CC BY-SA 4.0 for the notes), and that
you have the right to license it so.

## Never include game or toolchain files

Never attach or commit any of the game's files or anything derived from them (executables, data, text dumps, saves,
captures, byte listings beyond a short signature), Visual C++ 6 toolchain files, additional DirectX SDK binaries,
headers, libraries or sample code, or decompiler output. The existing `d3dapp.cpp`/`.h` sample-framework exception has
its own notice in [THIRD-PARTY.md](THIRD-PARTY.md) and `REUSE.toml`; it does not permit adding other SDK files.
Supply required external inputs from your own appropriately licensed copies.
