# Decompilation v1.0 Assurance, Stand-In Breakdown, and Whole-Image Limits

This document records the verified scope of the *Battle Engine Aquila* (2003 PC retail `BEA.exe`, SHA-256 `74154bfa…`) decompilation, the retail-derived binary inputs used during compilation and linking, the closed taxonomy and honest natural-only vs explicit stand-in breakdown of all matched functions, and why unique recovery of the original historical source/build inputs — and whole-image raw PE byte identity without proprietary or erased build metadata — cannot be derived from `BEA.exe` alone.

## 1. Verified Decompilation Scope

Every number below is produced by compiling `src/` and `linklib/` with the pinned Visual C++ 6.0 SP5 compiler and linker (`CL.EXE` / `LINK.EXE`, pinned in `config/toolchain.sha256`) and comparing against the pristine retail specimen:

| Check | Tool | Verified Result |
| --- | --- | --- |
| Retail game functions | `tools/decomp.py check` / `score` | **5,482 / 5,482 (100.00%)** — `1,367,287 / 1,367,287` bytes, `0` non-matches, `0` conflicts (public exports omit the `5` files / `33` functions / `2` vtables listed in `config/public-exclusions.json`, matching `5,449 / 5,449` of the exported set) |
| Object-byte patches | `config/object-patches.tsv` | **0** active rows (`buildConcessions: 0`) |
| Game virtual tables | `tools/decomp.py check` | **723 / 723** verified (`0` bad, `0` unvisited, `0` ambiguous `classes.tsv` rows) |
| Pooled floating-point & string literals | `tools/decomp.py check` | **6,373** literal targets verified, `0` mismatches |
| Compiler unwind funclets | `tools/inventory.py` | **1,185 / 1,185 (19,169 / 19,169 B)** directly verified from COFF `.text$x` / `.xdata$x` `FuncInfo` / `UnwindMap` with full relocation type/target (via `exp_code`, `BEA.map` ICF siblings, 5-byte tail-jump targets, and direct COFF body verification — `0` permissive `.text` fallback hits), linked-candidate byte checks, and literal verification (`1,163` game + `22` `NvTriStrip`; `513 / 513` EH handler stubs verified with `0` failed, `0` unpaired; `0` mismatched; `0` unverified) |
| Relocated `.text` word wiring | `tools/alignedeq.py --breakdown` | **100.00%** aligned byte equality; **26,852 / 26,852** relocated `.text` words verified (`20,446` same function, `4,422` COFF-bounded same-function interior including `4,106` trailing switch-table entries, `506` EH handler stub with `___CxxFrameHandler` + `UnwindMap` check, `63` import thunk, plus `1,406` library function and `9` unindexed/static game code words verified for cross-caller consistency via `decomp.py`'s `discovered` table and `PROVEN_LIBRARY_SYMBOLS` for pinned entries; **`0` different targets**, **`0` unclassified**) |
| Initialized data content & relocations | `tools/datacontent.py` | **7,473** pinned symbols (`206,681` B): `6,587` byte-equal, `886` ref-only (`13,728` verified references right, `0` wrong relocations, plus `664` valid in-image unpinned reference targets explicitly noted), `0` content diffs, `0` conflicts, `0` `.data`/`.bss` storage mismatches, `0` invalid pins |
| Whole-image byte accounting | `tools/inventory.py` | **6,122,845** loaded bytes accounted for: `0` unexplained `.text` (`1,426,912 / 1,426,912` B game `.text`), `.rsrc` rebased equal (`True`), `0` non-zero candidate `.bss`, `354` B PE header diffs (within bound), `2,849` B explicitly attributed third-party library deltas (`1,004` B `d3dx9` `.text` + `431` B `NvTriStrip` `.text` + `632` B `.rdata` + `782` B `.data`), `38` B explicitly pinned unreferenced retail constants (`13` B `.rdata` including `9` B in `splinebasis.obj` + `25` B `.data` across `17` exact spans), `174` B `displaced: content` (`209` B across `content_items`, mostly library/RTTI tail spans), and `459` B `between items, displaced: content` |
| Full link reconstruction | `tools/link.py` | Exit `0` without `/FORCE:UNRESOLVED`; `0` unresolved symbols; `0` unexpected multiply-defined symbols (`32 / 32` expected `thunks.obj` overrides verified against per-DLL pinned import libs in `config/link-thunks.txt`); `linklib/provisional.cpp` holds zero code and zero behavioral stubs (only the `1,608`-byte trailing unreferenced `.bss` array) |
| Function table naming | `config/functions.tsv` | **0** unnamed address-placeholder entries remaining across `config/functions.tsv`, `config/function-corrections.tsv`, `src/`, and `linklib/` |
| Stand-in taxonomy lint | `tools/standin_lint.py` | **0** violations across all `537` `STAND-IN (<tag>)` markers in `151` files (`.h`, `.c`, `.cpp`) |

### Retail-Derived Build & Link Inputs

Five retail-derived inputs participate in the full working build/link and are explicitly disclosed rather than counted as recovered C++ source:

1. **`src/data/NVShaderFragments.inc` (`31,672` B):** shader fragment byte arrays extracted directly from `BEA.exe` by `tools/decomp.py` at build time (never committed to Git or exported to public trees).
2. **`src/splinebasis.c` (`872` B):** retail `.data` spline-basis table typed out from `BEA.exe` solely to preserve link layout (excluded from public exports via `config/public-exclusions.json`).
3. **Pinned prebuilt `retail_rsrc.res` (`12,112` B):** pinned by SHA-256 in `config/link-inputs.sha256` (line 27) and linked as a prebuilt `.res` file rebuilt from retail `.rsrc` (not linked directly out of `BEA.exe` at link time); consequently, `.rsrc` rebased equality verifies the pinned `.res` input against `BEA.exe`'s `.rsrc` rather than from-scratch resource authoring.
4. **Four retail-DLL import libraries (`binkw32.lib`, `zlib.lib`, `ogg.lib`, `vorbis.lib`):** pinned in `config/link-inputs.sha256` (lines 20–23), providing the import descriptors and IAT entries for retail's bundled third-party DLLs.
5. **Two shipped mission-script files (`data/MissionScripts/onsldef.msl` and `data/MissionScripts/text/text.stf`):** pinned in `config/game-data.sha256` and linked into ignored `src/data/` at build time for `Career.cpp` and string-ID definitions.

## 2. Closed `STAND-IN` Taxonomy and Natural-Only Breakdown

Matching retail machine code byte-for-byte under VC6 SP5 sometimes requires explicit source-level stand-ins whose sole purpose is steering VC6's code generation or link-time layout. Every such site in `src/` and `linklib/` (including `.c` files and `#pragma auto_inline(off)` sites) must carry one tag from the closed eight-tag taxonomy enforced by `tools/standin_lint.py` (tested by `tools/standin_lint_tests.py`):

| Tag | Meaning |
| --- | --- |
| `compiler-ids` | VC6 front-end symbol IDs, temporary/CSE value IDs, dead locals, zero-trip loops, or disabled `if (0)` blocks that shift internal compiler numbering buckets without emitting runtime code. |
| `operand-order` | Parenthesization, `(double)` rank casts, late-zero (`float zero = 0`), or local math-operator copies controlling VC6's commutative / x87 evaluation order. |
| `inline-budget` | File-local wrappers, accessor views, `#pragma auto_inline(off)`, or forced/deferred inlines controlling VC6's inline-expansion budget or alias-view boundaries. |
| `scheduling` | Statement ordering, register-allocation anchors, or scheduling-region / cross-jump boundaries. |
| `frame-layout` | Stack-frame slot allocation, local scoping, pinned-VC6 uninitialized-slot reuse, or unreachable address escapes preserving retail frame layout. |
| `control-flow` | Control-flow structuring (`goto`, duplicate arms, redundant tests, branch shape) matching VC6 basic-block layout. |
| `link-layout` | Unreferenced `.bss` layout padding arrays (`gLinkBss_*` / `sLinkBss_*`) and link-time data/import declarations. |
| `rtti-order` | Forward class declarations controlling VC6 end-stage RTTI descriptor emission order. |

### Honest Natural-Only vs Explicit Stand-In Partition

`tools/standin_lint.py` attributes every `STAND-IN (<tag>)` site directly (inside a function body, leading comments, or `#pragma auto_inline(off)` scope) and through one unified fixed-point closure across headers, helpers, operators, inline constructors, and inline-eligible annotated callees (such as `MeshAngularComponents` -> `PublishMeshMotion` -> `CDestroyableExtraUseMeshSegment::SpawnRubble`, `operator^` in `CDropshipGuide::Unknown3`, `MakeRotationF` -> `FMatrix(yaw, pitch, roll)` across all 18 documented dependents, and `CWeapon::GetCurrentMode` -> `CanLock`, `ReadyToFire`, and the six mode getters). Across all **5,482** matched retail game functions (**1,367,287** bytes):

- **Natural-only matched functions** (zero `STAND-IN` sites in body, leading comments, `#pragma auto_inline(off)`, or transitively referenced headers/helpers/inlined callees): **5,136 / 5,482 (93.69%)** — **948,813 / 1,367,287 B (69.39%)**.
- **Functions using at least one explicit `STAND-IN`**: **346 / 5,482 (6.31%)** — **418,474 / 1,367,287 B (30.61%)**.
- **TU/Link/Group-level markers outside individual function bodies** (primarily `link-layout` `.bss` padding arrays, `rtti-order` forward declarations, and TU-scoped macros/helpers): **71** markers.

Per-tag breakdown (note that large functions such as `CMeshRenderer::RenderMeshCore` or `CMesh::Load` carry multiple tags, so per-tag function counts overlap while the natural-only and explicit-stand-in partition above sums exactly to `5,482` functions and `1,367,287` bytes):

| Tag | Marker Lines | Affected Functions | Affected Bytes | TU / Link-Level Markers |
| --- | ---: | ---: | ---: | ---: |
| `compiler-ids` | 70 | 38 | 97,822 | 3 |
| `operand-order` | 186 | 141 | 230,527 | 10 |
| `inline-budget` | 110 | 110 | 158,078 | 6 |
| `scheduling` | 41 | 107 | 178,826 | 1 |
| `frame-layout` | 31 | 17 | 74,504 | 1 |
| `control-flow` | 50 | 55 | 79,400 | 1 |
| `link-layout` | 37 | 0 | 0 | 37 |
| `rtti-order` | 12 | 0 | 0 | 12 |
| **Total** | **537** | **346 unique** | **418,474 unique** | **71** |

Every `STAND-IN` site is an explicit pinned-VC6 matching or link-layout concession documented in place and is never presented as recovered original source. Where natural source from Stuart Gillam's GPL release reproduces retail bytes cleanly (for example, `CMeshRenderer::RenderMeshCore`'s morph-frame `af1`/`af2`/`vffrac`/`aframe` calculation in `src/DXMeshRenderer.cpp`, or clean AI methods such as `CUnitAI::StartFollowingWaypoints`), the stand-in is replaced with the natural form.

### Pinned-VC6 Uninitialized-Read Concessions

Four functions retain explicit pinned-VC6 uninitialized-local concessions to reproduce retail stack-slot reuse under `CL.EXE` 12.00.8804 (none is claimed as portable C++ or proved original intent; native port overlays guard or initialize them where needed):

1. `src/DXMeshRenderer.cpp` (`CMeshRenderer::RenderMeshCore`, lines 664 and 689–713): local `t` is left uninitialized on the skinned-mesh fallback path (`part->mNumVFrames <= 1` or `anim < 0`) before `GetWorldTransforms`, matching retail's uninitialized stack-slot read.
2. `src/DXMeshRenderer.cpp` (`RenderPart2D`, lines 965–994; also carries `STAND-IN (scheduling)` at line 952): locals `s0`, `s1`, and `st` are left uninitialized if the animation-mode guard is false.
3. `src/weapon.cpp` (`CWeapon::Unknown5088b0`, lines 896–899 and 1003): local `lowerRange` is left uninitialized when `rangeA == 0` in the cross-quadrant branch, reproducing VC6's shared stack slot with `vertical` (guarded in the CE overlay).
4. `src/weapon.cpp` (`CWeapon::Unknown509140`, lines 1069–1085): local `pitch` is left uninitialized when no ballistic arc candidate wins, reproducing VC6's reuse of `dz`'s dead stack slot.

## 3. Why Unique Source/Build Recovery Is Impossible from `BEA.exe` Alone (and Whole-Image Raw PE Limits)

Compiling and linking a stripped release PE executable is a lossy, many-to-one projection. Even with 100.00% game-function byte matching, 0 object-byte patches, 100.00% COFF unwind-funclet verification, 100.00% aligned relocation verification, and 100.00% initialized-data verification, **unique recovery of the original historical source and build inputs is impossible from `BEA.exe` alone**, and whole-image raw PE byte identity has not been achieved without proprietary library artifacts or unobservable erased metadata for five concrete reasons:

1. **PE Rich Header Build-History Loss.** Microsoft's `LINK.EXE` writes an XOR-masked Rich header between the DOS stub and PE header recording `(prodID, count)` pairs for every `.obj` and static-library member that entered the link — including translation units whose entire code and data were later discarded by `/OPT:REF` or `/OPT:ICF`. Retail's Rich header records `464` `comp.id 0x0b` (VC6 C++) object records compared to our `330` compiled C++ objects (~`134` missing/discarded C++ objects, documented in the link reconstruction notes), plus exact archive-member pull counts. Because `/OPT:REF` strips dead sections before PE emission, `BEA.exe` retains zero code or data from discarded objects; their original files cannot be uniquely inverted from the PE sections.
2. **Unreferenced `.bss`, `.rdata`, and `.data` Gaps.** Any global or file-static variable that no surviving release instruction addresses leaves zero code references, zero symbol entries, and zero relocations in the final PE image. In `BEA.exe`, this includes `1,608` bytes of trailing unreferenced `.bss` (`linklib/provisional.cpp`), `34` per-object unreferenced `.bss` spans across `src/`, and `38` bytes of explicitly pinned unreferenced retail constants in `tools/inventory.py` (`13` B in `.rdata`: `4` B before `VK_BLINK_PERIOD` plus `9` B in `splinebasis.obj`'s `{5, 6, 5}` table at `0x005e5a94..0x005e5aa0` before CRT `type_info`; `25` B in `.data` across 12 small spans including `gRenderImposters` flags, `"CShell"` floats, and `_sVerts`'s `{0, 1, 2, 3}` index tail). Their original C++ types, variable names, initializers, and owning objects are permanently erased by linking.
3. **Prebuilt Third-Party Static Library Build Deltas.** Retail `BEA.exe` linked vendor-compiled static libraries (`d3dx9.lib`, `LIBCMT.LIB`, and NVIDIA's `NvTriStrip`). Whole-image inventory (`tools/inventory.py`) isolates `2,849` bytes of library-build deltas across four buckets: `1,004` B in `d3dx9` `.text`, `431` B in `NvTriStrip` `.text` (including `RemoveSmallStrips` at `654` B in retail vs `672` B in the published UT2003 static build), `632` B in library `.rdata`, and `782` B in library `.data`. Because those exact vendor-internal library build artifacts are not recoverable from `BEA.exe`, rebuilding from published SDK/library distributions leaves these deltas unless retail binary blobs were copied verbatim.
4. **Erased Front-End & Precompiled-Header State.** VC6 SP5 assigns internal front-end symbol IDs, temporary/CSE value IDs, and frame-slot classes based on header include order, unused inline declarations, dead code behind `if (0)`, and local variable declaration order. Because stripped release PE sections retain no AST, symbol table, or PCH state, compilation is many-to-one: distinct C++ spellings compile to identical machine bytes, and reconstructing unobservable front-end state without the original headers requires explicit `STAND-IN` concessions rather than unique inversion.
5. **Link-Time Metadata & Linker Tie-Breaking Internals.** `IMAGE_FILE_HEADER.TimeDateStamp` (`pe+8..pe+12`) records wall-clock link time (the only 4-byte field masked by `tools/linkcmp.py:whole_file_equal_masked`), while `LINK.EXE`'s IAT ordering and `/OPT:ICF` COMDAT survivor selection depend on exact archive pull order and internal `qsort` tie-breaking over identical COMDATs whose original object boundaries are merged away in the final PE image.

### Practical Assurance Standard

Because unique historical source recovery is impossible from `BEA.exe` alone and whole-image raw byte identity cannot be reached without proprietary library binaries or erased metadata, the strongest honest, falsifiable assurance standard is:

- **100.00%** compiled byte and relocation matching across all **5,482** retail game functions on live VC6 SP5 with **0** object-byte patches;
- **100.00%** verification of all **723** game vtables, **1,185** compiler unwind funclets (`0` permissive fallback hits; `513 / 513` EH stubs), **7,473** pinned initialized data symbols (`13,728` verified references + `664` valid in-image unpinned targets), and **26,852** aligned `.text` relocations (including `1,406` library and `9` static/unindexed words checked for cross-caller consistency via `discovered` and `PROVEN_LIBRARY_SYMBOLS`);
- **Strict whole-image accounting** (`tools/inventory.py`, exiting non-zero on any unaccounted code, funclet, EH stub, `.rsrc`/`.bss`, or data regression) with explicit disclosure of all five retail-derived build/link inputs, all four library delta buckets (`2,849` B), every pinned unreferenced retail constant span (`38` B across `17` spans), and every remaining bounded content-diff bucket (`174` B / `459` B);
- **Closed-taxonomy transparency** (`tools/standin_lint.py`) separating the **93.69%** (`5,136 / 5,482`) natural-only functions from the **6.31%** (`346 / 5,482`) functions that rely on documented VC6 stand-ins (plus `71` TU/link/group-level markers outside function bodies).
