# Matching tools

Status: active reference
Last updated: 2026-11-06
Summary: what each tool in this folder is for, what it reads and writes, and its limits.

Every tool reads its inputs from the environment variables in the top-level README ("Reproducing the match") and
writes under this checkout's ignored `build/`, `src/data/` and `local-data/` folders, the Wine prefix, and the
system's temporary folder (`BEA_TMP` for `icfsim.py`). Four commands change a tracked file: `decomp.py score` rewrites
`docs/SCORE.md`, `objmap.py` rewrites `config/objects.tsv`, `rtti.py` rewrites `config/classes.tsv`, and
`witness_scan.py` edits one file under `src/` while it runs and restores it afterwards. `equiv.py` also reads `BEA_MAIN`
and `BEA_NAME_TABLE` (see the top-level README). Each script's docstring gives its full usage; each `*_tests.py` is its
unit tests.

## The unit tests

    python3 -m unittest discover -p '*_tests.py' -s tools     # from the repository root

These need no game, compiler or SDK. On a tree without those inputs, 9 tests skip, and that is expected: 2 need the
Visual C++ 6 toolchain, 2 need the retail executable, 1 module needs Unicorn (`requirements.txt`) and 4 cover research
scanners that are not published. A skip is not a failure; `OK (skipped=9)` is the usual result here. One module runs
alone as `python3 -m unittest tools.decomp_tests`, for example. The tools that demangle names (`decomp.py check` and
`score`, and `rtti.py`) need `llvm-undname` from the LLVM package and stop with its name when it is missing.

## The match

    python3 tools/decomp.py check [src/File.cpp ...] [-v]   # compile and compare
    python3 tools/decomp.py diff 0x004a2a20                 # side-by-side disassembly against retail
    python3 tools/decomp.py dis 0x004a2a20                  # retail disassembly with callee names and import slots
    python3 tools/decomp.py score                           # full check; rewrites docs/SCORE.md
    python3 tools/decomp.py build                           # compile every source into build/ without comparing

- `decomp.py`: compiles each source with the pinned Visual C++ 6 under Wine and compares every annotated function's
  COMDAT section with the retail bytes at its address; its docstring states the matching rules. `binfmt.py` reads the
  COFF objects and the PE image.
- `equiv.py ADDRESS`: a bounded differential test of one function in an emulator (needs Unicorn,
  `requirements.txt`). Both bodies run at the retail address; exit 0/1/2 = sampled agreement, difference,
  inconclusive. It is a falsifier, not an equivalence proof: unobserved branches, faulting runs and unresolved
  dependencies cannot pass, and its call boundaries are a stub model. `tools/tests/inline_budget.cpp` is a small
  fixture that shows the compiler's per-function inline budget; its header comment says how to build it, and
  `notes/compiler-findings.md` records what was measured.
- `witness_scan.py`: header-count witnesses (CGame::DrawDebugStuff, CD3DApplication::BuildDeviceList, the CPDTimeline rows,
  CFEPGoodies::Render, CDamageTexture::Load), functions whose bytes depend on how many declarations precede them in
  their translation unit, and the window in which each still matches.

## The link

    python3 tools/link.py && python3 tools/linkcmp.py local-data/link/BEA.exe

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
