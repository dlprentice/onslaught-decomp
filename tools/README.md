# Matching tools

Status: active reference
Last updated: 2026-12-14
Summary: what each tool in this folder is for, what it reads and writes, and its limits.

Run commands from the repository root. [Reproducing the match](../README.md#reproducing-the-match) lists the
inputs and environment variables. Routine builds write to ignored `build/`, `src/data/` and `local-data/` folders,
the Wine prefix and temporary storage. Check `git status --short` before and after commands that change tracked files.

| Command | Files changed |
| --- | --- |
| `decomp.py score` | Rewrites `docs/SCORE.md`. It also replaces `build/matched.tsv` and `build/discovered.json`. |
| `objmap.py` | Rewrites `config/objects.tsv`. |
| `rtti.py` | Rewrites `config/classes.tsv` when run without a class name. Pass a class name to print its tables instead. |
| `witness_scan.py` | A sweep with nonzero `k` temporarily edits one source file. Use `--state-only` to leave it untouched. |

## The unit tests

    python3 -m unittest discover -p '*_tests.py' -s tools     # from the repository root

These run without the game, compiler or SDK. Expect nine skips on a fresh clone without those inputs or Unicorn.
Two tests need Visual C++ 6, two need the retail executable, one module needs Unicorn and four cover unpublished
research scanners. Add `-v` to see each reason and report which checks ran. To run just one module, use
`python3 -m unittest tools.decomp_tests`.

## The match

    python3 tools/decomp.py check [src/File.cpp ...] [-v]   # compile and compare
    python3 tools/decomp.py diff 0x004a2a20                 # side-by-side disassembly against retail
    python3 tools/decomp.py dis 0x004a2a20                  # retail disassembly with callee names and import slots
    python3 tools/decomp.py build                           # compile every source into build/ without comparing

`decomp.py check` compares compiled function sections and relocations with retail. `binfmt.py` reads the COFF
objects and PE image. Run `check` without file arguments for headers or shared declarations. Only a full check
reports unplaced header annotations. Even on exit zero, read the function rows, virtual tables and conflicts.
For a full comparison that also writes the score, see [Reproducing the match](../README.md#reproducing-the-match).

### Checking a header-defined function

`equiv.py` searches for the literal address annotation in `.c` and `.cpp` files. If only a header has it, find
the address and symbol in [matched.tsv](../docs/check/matched.tsv) and use the `source` column to select the
translation unit. For example, `src/DebugText.h` annotates `0x00472240` and `src/UnitAI.cpp` emits it.

    python3 tools/decomp.py diff 0x00472240 src/UnitAI.cpp
    python3 tools/equiv.py 0x00472240 --file src/UnitAI.cpp

`--file` selects the file to compile. If several symbols share an address, `equiv.py` uses the first result at
that address in the file. Check the reported symbol. Both commands need the matching inputs, `llvm-undname`
and GNU `objdump`. The emulator also needs Unicorn (`python3 -m pip install -r requirements.txt`).

Read the printed verdict. `NO DIFFERENCE OBSERVED` (0) covers only sampled trials under the emulator's bounded
stub model. `DIVERGES` (1) reports a difference and `INCONCLUSIVE` (2) leaves the question open. Setup errors
can also exit 1 or 2 before any trial. A sampled agreement cannot prove equivalence.

### Checking declaration counts

    python3 tools/witness_scan.py . dds --state-only

This checks `CGame::DrawDebugStuff` at the current declaration count. A sweep varies the number of declarations
before a chosen function, then restores the source. Run only one scan per checkout. An include needs room on the
next line for the probe. Repeat older include-based sweeps because a probe on the directive itself can be ignored.

A completed scan exits 0 if at least one `k` passes and 1 if none pass. Each passing `k` needs a witness function
and matching results for all reported witness rows. A checker error or missing witness stops the scan with exit 2.
Keep raw diagnostics local.

The fixture `tools/tests/inline_budget.cpp` shows the compiler's per-function inline budget. Its header gives
build instructions. The [compiler notes](../notes/compiler-findings.md) record the measurement.

## The link

    python3 tools/link.py     # runs linkcmp.py on the result by default

- `link.py`: links the compiled objects into a candidate `BEA.exe` with the pinned linker, in retail's object and
  library-member order (`config/link-objects.txt`, `config/link-library-order.txt`); refuses a changed input
  (`config/link-inputs.sha256`, under `BEA_LAB`). Its further inputs are not freely available ([README, What is left out](../README.md#what-is-left-out)), so it stops when they are missing; the function check does not need them.
- `linkcmp.py`: compares a linked executable with retail, one number per stage (header, sections, symbols, imports,
  resources).
- Linker models, each checked against the real linker: `icfsim.py` (identical-COMDAT folding and its survivors),
  `iatsim.py` (the import address table's order), `bsscreate.py` (an object's `.bss` layout from symbol creation
  order), `rttiorder.py` (the order of RTTI locators), `rtti.py` (the classes retail's RTTI names).

## The whole executable

- `inventory.py`: charges every byte where a linked executable differs from retail to a root cause, and leads with
  `.text` size against retail.
- `datacontent.py`: compares every initialised data symbol the matched code reaches with retail, value for value.
- `dataorder.py`, `placemap.py`, `objmap.py`, `alignedeq.py`, `constowner.py`: where objects, functions, globals and
  float constants sit against retail, and how much code is equal once each function is compared at its own address.

## The function table

`config/functions.tsv` is the project's function table: addresses and sizes measured from the retail executable,
names from the decompilation ([config/README.md](../config/README.md)). `config/function-corrections.tsv` records each
correction to its extents with its evidence: a wrong extent, a block that is not a function, a function the table
lacked.

## Names for your own Ghidra database

    ghidra/ApplyOnslaughtNames.py     # run inside Ghidra, on your own copy of the retail executable

- `ghidra/ApplyOnslaughtNames.py`: names, sizes and source-file comments for every function in the function table
  (`config/functions.tsv` and `config/function-corrections.tsv`), plus Stage-2 labels and RTTI plate comments for
  active virtual tables in `config/classes.tsv`, applied to a Ghidra program imported from your own copy of the game.
  It refuses any other executable by its SHA-256 and publishes no database, bytes or decompiler output.
  [ghidra/README.md](ghidra/README.md) says how to run it, in the GUI and headless, and what it leaves out;
  `ghidra_tests.py` tests it without Ghidra.
