#!/usr/bin/env python3
"""Link the compiled objects into a candidate BEA.exe with the pinned VC6 linker, then compare it with retail.

    python3 tools/link.py [--build DIR] [--out DIR] [--expected EXPECTED.json] [--order FILE]
                          [--lib-order FILE | --no-lib-order] [--no-provisional] [--no-compare]

Objects: every .obj under the build directory (default build/, as decomp.py check leaves it), in retail's link order
as config/link-objects.txt lists it (six groups, each case-insensitive alphabetical); any object it does not list
links after the listed ones, alphabetically. The objects listed after a line "[after libraries]" link after the
library members instead (LINK CONCESSION, see late_objects). Libraries: config/link-inputs.sha256, in its order (the
static libraries, then the import libraries in retail's import-descriptor order); each file is checked against its
SHA-256 first, and the link is refused if one differs or is missing. The retail-derived inputs (the import libraries
made from the game's DLLs) live in the untracked inputs folder (BEA_LAB); only their pins are tracked.

Third-party sources (config/link-sources.sha256, none at present) are checked against their pins, compiled with the
pinned compiler and linked. NVIDIA's NvTriStrip, which retail links as library code, is the prebuilt library retail used
(Visual C++ 6 with the Processor Pack, Rich comp.id (49, 9044) twice): the copy in Unreal Tournament 2003's Engine/Lib,
pinned in link-inputs.sha256 and laid out by the library order. Residual: its NvStripifier::RemoveSmallStrips is 672
bytes where retail's is 654; retail's exact release is not found (71 of retail's 72 NvTriStrip functions are identical). Provisional link-only pieces (linklib/, on unless
--no-provisional): each linklib/*.cpp is compiled and linked, and each alias in linklib/aliases.tsv becomes a weak
external of its target, for references the matched source makes whose retail owner, layout or body is still open.
They let the executable run; they are not part of the decompilation and never match.

Library layout (config/link-library-order.txt unless --lib-order names another file or --no-lib-order): the listed
library members, extracted from the pinned libraries, link as objects in that order after the game's objects, with
`third-party` marking where the compiled third-party objects go; members it does not list still come from the
libraries as the linker pulls them.

Import thunks (config/link-thunks.txt; LINK CONCESSION, on with the library layout): retail has 32 of its import thunks as one
run directly before its first CRT member, because it loaded those import-library members before the CRT members. Ours
are command-line objects, and LINK loads library members only after every object, so they would land at the end of
.text. link.py writes a COFF object (thunk_object) defining each thunk symbol as `jmp [__imp_SYMBOL]`, in retail's
order, and links it before the first library member; the import libraries then supply only the __imp_ data.

/VERBOSE is always on: link.log holds the library search (which members pass 1 loaded, in order), the /OPT:REF
discards and every identical-COMDAT fold, which tools/icfsim.py reads; it does not change the executable.

Writes BEA.exe, BEA.map, link.rsp, link.log and manifest.json (every input with its SHA-256, the unresolved and
multiply-defined symbols) to --out (default local-data/link/), then runs tools/linkcmp.py on the result (with
--expected, the symbol comparison too; tools/linkcmp.py --write-expected makes that file). Runs nothing it links.

The linker runs on Microsoft's C runtime, not Wine's: LINK.EXE imports qsort from MSVCRT.dll, and its identical-COMDAT
folding sorts the code contributions with it by (size, a 16-bit word) and keeps the first identical copy in the sorted
order, so the order qsort leaves equal keys in decides which copy survives (see tools/icfsim.py for the model of
its fold groups). Wine's builtin qsort orders equal keys differently from Microsoft's from 19 elements up; on one
frozen object set the two runtimes keep different survivors in 171 of 248 fold groups, and Microsoft's 6.00.8397 and
6.00.8797 agree in all of them. msvcrt is one of Wine's known DLLs, so a copy beside LINK.EXE is never loaded: link.py
links in its own prefix (link_prefix: a copy of the base prefix whose syswow64/msvcrt.dll is the pinned MSVCRT.DLL,
VC6 SP5's os/system/msvcrt.dll 6.00.8797.0; config/toolchain.sha256), never in a checkout's compile prefix, with
msvcrt=n,b for the process (the linker takes the native DLL; Wine's 64-bit helpers, which have none, fall back to the
builtin), and refuses a link whose loader trace does not show the native DLL.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import struct
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decomp  # noqa: E402

INPUTS = decomp.CONFIG / "link-inputs.sha256"
SOURCES = decomp.CONFIG / "link-sources.sha256"
LINKLIB = decomp.ROOT / "linklib"
OBJECT_ORDER = decomp.CONFIG / "link-objects.txt"
LIBRARY_ORDER = decomp.CONFIG / "link-library-order.txt"
THUNKS = decomp.CONFIG / "link-thunks.txt"
ROOTS = {"vc6": decomp.VC6, "lab": decomp.LAB}
# Base linker options: no /FORCE flags by default. /FORCE:MULTIPLE is added only when thunks.obj overrides
# import-library thunk members (and every resulting LNK4006 is checked against config/link-thunks.txt), or when
# --allow-force is passed explicitly for diagnostic incomplete links.
OPTIONS = ["/nologo", "/VERBOSE", "/MACHINE:IX86", "/SUBSYSTEM:WINDOWS", "/FIXED", "/OPT:REF", "/OPT:ICF",
           "/INCREMENTAL:NO",
           "/NODEFAULTLIB:d3dx8.lib", "/NODEFAULTLIB:d3d8.lib", "/NODEFAULTLIB:d3dxof.lib",
           "/NODEFAULTLIB:nvtristrip.lib"]    # NvTriStrip's own object names its library; it links as listed members


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_inputs(text: str, roots: dict[str, Path]) -> list[tuple[Path, str]]:
    """(path, pinned SHA-256) per line of a link-inputs file, in order; '#' lines are comments."""
    return [(path, digest) for path, digest, _opts in read_sources(text, roots)]


def read_sources(text: str, roots: dict[str, Path]) -> list[tuple[Path, str, list[str]]]:
    """(path, pinned SHA-256, compiler options) per line: <digest> <root> <path> [options]."""
    out = []
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        digest, root, rel, *opts = line.split()
        if root not in roots:
            raise SystemExit(f"unknown root {root!r} in: {line}")
        out.append((roots[root] / rel, digest, opts))
    return out


def verify(inputs: list[tuple[Path, str]]) -> None:
    for path, digest in inputs:
        if not path.is_file():
            raise SystemExit(f"{path}: missing (pinned in {INPUTS.name})")
        if sha256(path) != digest:
            raise SystemExit(f"{path}: differs from its pin in {INPUTS.name}")


def archive_members(lib: Path) -> dict[str, bytes]:
    """A static library's COFF object members by lower-case file name (import members are skipped)."""
    data = lib.read_bytes()
    if data[:8] != b"!<arch>\n":
        raise SystemExit(f"{lib}: not an archive")
    members, longnames, pos = {}, b"", 8
    while pos + 60 <= len(data):
        name, size = data[pos:pos + 16].decode("latin-1").rstrip(), int(data[pos + 48:pos + 58])
        body = data[pos + 60:pos + 60 + size]
        if name == "//":
            longnames = body
        elif name != "/" and body[:2] == b"\x4c\x01":     # i386 COFF; import members start 00 00 ff ff
            if name.startswith("/") and name[1:].isdigit():
                off = int(name[1:])
                name = longnames[off:longnames.index(b"\0", off)].decode("latin-1")
            members.setdefault(name.rstrip("/").replace("\\", "/").rsplit("/", 1)[-1].lower(), body)
        pos += 60 + size + (size & 1)
    return members


def library_layout(text: str, libs: list[Path], out: Path, third: list[Path]) -> list[Path]:
    """The objects a --lib-order file names, in its order: LIB<TAB>member lines become that member, extracted from the
    pinned library whose file stem is LIB into out/libmembers/LIB/; a `third-party` line places the third-party
    objects. '#' starts a comment."""
    by_stem = {p.stem.lower(): p for p in libs}
    cache: dict[str, dict[str, bytes]] = {}
    objs, placed = [], False
    for line in text.splitlines():
        fields = line.split("#", 1)[0].split()
        if not fields:
            continue
        if fields == ["third-party"]:
            objs += third
            placed = True
            continue
        lib, member = fields[0].lower(), fields[1].lower()
        if lib not in by_stem:
            raise SystemExit(f"--lib-order: {fields[0]} is not a pinned library")
        members = cache.setdefault(lib, archive_members(by_stem[lib]))
        if member not in members:
            raise SystemExit(f"--lib-order: {by_stem[lib].name} has no member {fields[1]}")
        path = out / "libmembers" / lib / member
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(members[member])
        objs.append(path)
    return objs + ([] if placed else third)


def objects(build: Path, order: str | None = None, src: Path | None = None, *, strict_manifest: bool = False) -> list[Path]:
    """build's objects: in the order's listing (source paths relative to src/, .cpp or .c, one per line, '#' comments),
    then any unlisted ones alphabetically by file name. An object names one source: a listing that gives both X.cpp and
    X.c is refused, as is an object src (when given) has both sources for. With strict_manifest=True and src given,
    refuses stale/unlisted .obj files under build/ whose source does not exist in src/."""
    rank = {}
    for line in (order or "").splitlines():
        if line.strip() and not line.startswith("#") and line.strip() != "[after libraries]":
            rank.setdefault(line.strip().replace("\\", "/").lower(), len(rank))
    for name in rank:
        if name.endswith(".c") and name + "pp" in rank:
            raise SystemExit(f"link-objects: {name} and {name}pp would both name {name[:-2]}.obj")
    valid_stems: set[str] = set()
    if src is not None:
        for c in src.rglob("*.c"):
            if c.with_suffix(".cpp").exists():
                raise SystemExit(f"{c} and {c.with_suffix('.cpp')} would both build {c.stem}.obj")
            valid_stems.add(c.relative_to(src).with_suffix("").as_posix().lower())
        for cpp in src.rglob("*.cpp"):
            rel_s = cpp.relative_to(src).with_suffix("").as_posix().lower()
            if rel_s != "pch":
                valid_stems.add(rel_s)
    found_objs = [p for p in build.rglob("*.obj") if p.relative_to(build).parts[0].lower() != "pch"]
    if strict_manifest and src is not None:
        found_stems = {p.relative_to(build).with_suffix("").as_posix().lower() for p in found_objs}
        stale = [
            p.relative_to(build).as_posix()
            for p in found_objs
            if p.relative_to(build).with_suffix("").as_posix().lower() not in valid_stems
        ]
        if stale:
            raise SystemExit(f"{build}: stale/unlisted object(s) not backed by src/: {stale[:10]}")
        missing = sorted(valid_stems - found_stems)
        if missing:
            raise SystemExit(f"{build}: missing compiled object(s) for src/ ({len(missing)}): {missing[:10]}")
    def key(p: Path):
        rel = p.relative_to(build).with_suffix("").as_posix().lower()
        place = rank.get(rel + ".cpp", rank.get(rel + ".c", len(rank)))
        return (place, p.name.lower(), str(p))
    return sorted(found_objs, key=key)


def late_objects(objs: list[Path], build: Path, order: str | None = None) -> list[Path]:
    """The objects the order lists after its "[after libraries]" line, which link after the library members.
    LINK CONCESSION, compensating for our tooling: LINK allocates COMMON symbols in reverse input order of their defining
    objects, with commons from library-searched members after every object's. Retail searched LIBCMT as a library, so
    its CRT commons came after the game's; we link the extracted members as objects, after the game's objects, so a
    game object holding commons (pausecommons.c) has to link after them to keep its commons ahead of the CRT's."""
    late, after = set(), False
    for line in (order or "").splitlines():
        if line.strip() == "[after libraries]":
            after = True
        elif after and line.strip() and not line.startswith("#"):
            late.add(line.strip().replace("\\", "/").lower())
    def name(p: Path) -> str:
        return p.relative_to(build).with_suffix("").as_posix().lower()
    return [p for p in objs if name(p) + ".cpp" in late or name(p) + ".c" in late]


def response(objs: list[Path], libs: list[Path], out: Path, order: Path | None = None,
             extra_options: list[str] | None = None) -> str:
    opts = OPTIONS + list(extra_options or []) + ([f"/ORDER:@{decomp.winpath(order)}"] if order else []) + \
        [f"/MAP:{decomp.winpath(out / 'BEA.map')}", f"/OUT:{decomp.winpath(out / 'BEA.exe')}"]
    return "\n".join(opts + [decomp.winpath(p) for p in objs] + [decomp.winpath(p) for p in libs]) + "\n"


def read_aliases(text: str) -> list[tuple[str, str]]:
    """(alias, target) per line of an aliases file: alias<TAB>target<TAB>why; '#' lines are comments."""
    return [tuple(line.split("\t")[:2]) for line in text.splitlines() if line.strip() and not line.startswith("#")]


def alias_object(pairs: list[tuple[str, str]]) -> bytes:
    """A COFF object with one empty section in which each alias is a weak external searched for its target
    (IMAGE_WEAK_EXTERN_SEARCH_ALIAS): the linker resolves the alias to the target's definition."""
    strtab, recs = bytearray(4), []

    def name(n: str) -> bytes:
        b = n.encode("latin-1")
        if len(b) <= 8:
            return b.ljust(8, b"\0")
        off = len(strtab)
        strtab.extend(b + b"\0")
        return struct.pack("<II", 0, off)
    for alias, target in pairs:
        tag = len(recs)
        recs.append(struct.pack("<8sIhHBB", name(target), 0, 0, 0, 2, 0))      # the target, an undefined external
        recs.append(struct.pack("<8sIhHBB", name(alias), 0, 0, 0, 105, 1))     # the alias, a weak external
        recs.append(struct.pack("<II10x", tag, 3))                             # its aux record: search for the target
    struct.pack_into("<I", strtab, 0, len(strtab))
    section = struct.pack("<8sIIIIIIHHI", b".data", 0, 0, 0, 0, 0, 0, 0, 0, 0xC0300040)
    header = struct.pack("<HHIIIHH", 0x14C, 1, 0, 20 + 40, len(recs), 0, 0)
    return header + section + b"".join(recs) + bytes(strtab)


def read_thunks(text: str) -> list[str]:
    """The thunk symbols of a link-thunks file, in order: SYMBOL<TAB>DLL<TAB>import name; '#' lines are comments."""
    return [line.split("\t")[0].strip() for line in text.splitlines() if line.strip() and not line.startswith("#")]


EXPECTED_THUNK_COUNT = 32
THUNK_DLL_TO_LIB: dict[str, str] = {
    "dsound.dll": "dsound.lib",
    "avifil32.dll": "vfw32.lib",
    "zlib.dll": "zlib.lib",
    "ogg.dll": "ogg.lib",
    "vorbis.dll": "vorbis.lib",
    "version.dll": "version.lib",
}


def read_thunk_specs(text: str) -> dict[str, str]:
    """Map thunk symbol -> expected lowercase DLL name from config/link-thunks.txt."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 3 or not parts[0].strip() or not parts[1].strip() or not parts[2].strip():
            raise SystemExit(f"config/link-thunks.txt: malformed thunk line: {line!r}")
        out[parts[0].strip()] = parts[1].strip().lower()
    return out


def thunk_object(names: list[str]) -> bytes:
    """A COFF object with one .text section of `jmp [__imp_NAME]` stubs, six bytes each and contiguous, defining NAME for
    each name (the symbols the import libraries' short-import members would define); each stub's operand is a DIR32
    relocation against the undefined external __imp_NAME."""
    strtab = bytearray(4)

    def name(n: str) -> bytes:
        b = n.encode("latin-1")
        if len(b) <= 8:
            return b.ljust(8, b"\0")
        off = len(strtab)
        strtab.extend(b + b"\0")
        return struct.pack("<II", 0, off)
    code = b"\xff\x25\0\0\0\0" * len(names)
    recs = [struct.pack("<8sIhHBB", name(n), 6 * i, 1, 0x20, 2, 0) for i, n in enumerate(names)]      # the thunks
    relocs = []
    for i, n in enumerate(names):
        recs.append(struct.pack("<8sIhHBB", name("__imp_" + n), 0, 0, 0, 2, 0))                      # the undefined __imp_
        relocs.append(struct.pack("<IIH", 6 * i + 2, len(names) + i, 6))                              # IMAGE_REL_I386_DIR32
    struct.pack_into("<I", strtab, 0, len(strtab))
    raw = 20 + 40
    section = struct.pack("<8sIIIIIIHHI", b".text", 0, 0, len(code), raw, raw + len(code), 0, len(relocs), 0, 0x60100020)
    header = struct.pack("<HHIIIHH", 0x14C, 1, 0, raw + len(code) + 10 * len(relocs), len(recs), 0, 0)
    return header + section + code + b"".join(relocs) + b"".join(recs) + bytes(strtab)


def compile_cpp(src: Path, obj: Path, options: list[str]) -> Path:
    """Compile one source with the pinned compiler and the project's flags (config/flags.txt) plus options."""
    flags = (decomp.CONFIG / "flags.txt").read_text().split()
    opts = [f"/FI{decomp.winpath(decomp.ROOT / o[3:])}" if o.startswith("/FI") else o for o in options]
    obj.parent.mkdir(parents=True, exist_ok=True)
    obj.unlink(missing_ok=True)
    with decomp.prefix_lock():
        paths = decomp.compiler_paths()
        env = decomp.compiler_env(paths)
        with tempfile.TemporaryFile(mode="w+", errors="replace", dir=obj.parent) as stdout, \
                tempfile.TemporaryFile(mode="w+", errors="replace", dir=obj.parent) as stderr:
            r = subprocess.run(["wine", paths["CL"], "/nologo", "/c", *flags, *opts,
                                f"/Fo{decomp.winpath(obj)}", decomp.winpath(src)], env=env, cwd=src.parent,
                               stdout=stdout, stderr=stderr, timeout=600)
            stdout.seek(0)
            stderr.seek(0)
            out_text, err_text = stdout.read(), stderr.read()
    if r.returncode != 0 or not obj.exists():
        raise SystemExit(f"{src}: compile failed\n{out_text}{err_text}")
    return obj


def third_party(out: Path) -> list[Path]:
    """Compile config/link-sources.sha256's sources (each checked against its pin first) into out/third-party."""
    if not SOURCES.exists():
        return []
    sources = read_sources(SOURCES.read_text(), {"vc6": decomp.VC6, "lab": decomp.LAB})
    verify([(p, d) for p, d, _o in sources])
    return [compile_cpp(p, out / "third-party" / p.with_suffix(".obj").name, opts)
            for p, _d, opts in sources if p.suffix.lower() == ".cpp"]


def provisional(out: Path) -> list[Path]:
    """Compile linklib/*.cpp and write the alias object into out/linklib; the objects to link."""
    lib = out / "linklib"
    lib.mkdir(parents=True, exist_ok=True)
    objs = [compile_cpp(src, lib / src.with_suffix(".obj").name, []) for src in sorted(LINKLIB.glob("*.cpp"))]
    aliases = LINKLIB / "aliases.tsv"
    if aliases.exists():
        pairs = read_aliases(aliases.read_text())
        if pairs:
            obj = lib / "aliases.obj"
            obj.write_bytes(alias_object(pairs))
            objs.append(obj)
    return objs


NATIVE_CRT = decomp.VC6 / "os/system/MSVCRT.DLL"


def link_prefix(base: Path | None = None) -> Path:
    """The Wine prefix the linker runs in: a copy of the base prefix (BEA_WINEPREFIX when set, else BEA_WINE_BASE;
    made on first use, like decomp.checkout_prefix) whose 32-bit msvcrt.dll is the pinned native one. Named by the
    DLL's digest, shared by every checkout (the linker reads and writes only Z: paths), and repaired if the DLL there
    no longer matches the pin."""
    if base is None:
        base = Path(os.environ["BEA_WINEPREFIX"]) if os.environ.get("BEA_WINEPREFIX") else decomp.BASE_PREFIX
    digest = sha256(NATIVE_CRT)
    prefix = base.with_name(f"{base.name}-link-msvcrt-{digest[:12]}")
    crt = prefix / "drive_c/windows/syswow64/msvcrt.dll"
    prefix.parent.mkdir(parents=True, exist_ok=True)
    lock_path = prefix.with_name(f".{prefix.name}.init.lock")
    with open(lock_path, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if not prefix.exists():
                if not base.exists():
                    raise SystemExit(f"Wine prefix {base} does not exist: set BEA_WINEPREFIX or BEA_WINE_BASE "
                                     "to an initialized prefix")
                tmp_dir = Path(tempfile.mkdtemp(prefix=f".{prefix.name}.partial-", dir=prefix.parent))
                try:
                    staging = tmp_dir / prefix.name
                    shutil.copytree(base, staging, symlinks=True, ignore=shutil.ignore_patterns(".onslaught-decomp.lock", "ONSLAUGHT2"))
                    staged_crt = staging / "drive_c/windows/syswow64/msvcrt.dll"
                    staged_crt.parent.mkdir(parents=True, exist_ok=True)
                    staged_crt.write_bytes(NATIVE_CRT.read_bytes())
                    staging.rename(prefix)
                finally:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
            if not crt.exists() or sha256(crt) != digest:
                crt.parent.mkdir(parents=True, exist_ok=True)
                crt.write_bytes(NATIVE_CRT.read_bytes())
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    return prefix


def native_crt_loaded(trace: str) -> bool:
    """Whether a +loaddll trace shows the 32-bit MSVCRT.dll loaded as native (the linker's), never as builtin."""
    loads = [l for l in trace.splitlines() if "loaddll" in l and re.search(r'\\msvcrt\.dll" at [0-9A-F]{8}:', l, re.I)]
    return bool(loads) and all(l.rstrip().endswith("native") for l in loads)


def unresolved(log: str) -> list[str]:
    """Each unresolved symbol once, by its decorated name where the linker gives one (handles LNK2001 and LNK2019).
    Strips any 'referenced in function ...' caller clause first so a caller's decorated name is never parsed as the target."""
    found = set()
    for line in log.splitlines():
        if "LNK2001" in line or "LNK2019" in line:
            head = line.split("referenced in function", 1)[0]
            m = re.search(r"unresolved external symbol .*?\((\?\S+)\)", head) or \
                re.search(r'unresolved external symbol ([^\s"]+)', head)
            if m:
                found.add(m.group(1))
    return sorted(found)


_MULT_DEF_RE = re.compile(
    r"^\s*(?P<second>[^:\r\n]+?)\s*:\s*(?:warning|error)\s+LNK(?:2005|4006):\s*"
    r"(?:.*?\((?P<cpp>\?\S+)\)|(?P<c>[^\s\"]+))\s+already defined in\s+(?P<first>\S+)"
)
_IMPORT_LIB_OWNER_RE = re.compile(r"^(?P<lib>[^(\s]+\.lib)\((?P<dll>[^)\s]+)\)$", re.I)


def multiply_defined_details(log: str) -> tuple[list[tuple[str, str, str]], list[str]]:
    """Return ([(symbol, first_owner, second_owner), ...], unparsed_lines) for every LNK2005/LNK4006 diagnostic."""
    found: set[tuple[str, str, str]] = set()
    unparsed: list[str] = []
    for line in log.splitlines():
        if "LNK2005" not in line and "LNK4006" not in line:
            continue
        m = _MULT_DEF_RE.match(line)
        if not m:
            unparsed.append(line.strip())
            continue
        sym = m.group("cpp") or m.group("c")
        first = m.group("first").rstrip(";")
        second = m.group("second").strip()
        found.add((sym, first, second))
    return sorted(found), unparsed


def multiply_defined(log: str) -> list[tuple[str, str]]:
    """Each (symbol, first_owner) from LNK2005/LNK4006 diagnostics (both decorated C++ and undecorated C symbols)."""
    details, _unparsed = multiply_defined_details(log)
    return sorted({(sym, first) for sym, first, _second in details})


def verify_multiply_defined(log: str, thunk_specs: dict[str, str],
                            pinned_libs: set[str],
                            *, expected_count: int | None = None) -> tuple[list[str], list[str], list[str], list[str]]:
    """Validate every LNK2005/LNK4006 line against expected thunks.obj overrides, requiring per-symbol
    import-library/DLL owner agreement (e.g. dsound.lib(DSOUND.dll), VFW32.LIB(AVIFIL32.dll)) and exact count.
    Returns (all_syms, unexpected_syms, missing_expected_thunks, unparsed_lines)."""
    details, unparsed = multiply_defined_details(log)
    all_syms = sorted({sym for sym, _first, _second in details})
    unexpected: set[str] = set()
    seen_expected: set[str] = set()
    pinned_low = {p.lower() for p in pinned_libs}
    if expected_count is not None and len(thunk_specs) != expected_count:
        unexpected.add(f"<thunk-spec-count:{len(thunk_specs)}!=expected:{expected_count}>")
    for sym, first, second in details:
        expected_dll = thunk_specs.get(sym)
        expected_lib = THUNK_DLL_TO_LIB.get(expected_dll) if expected_dll is not None else None
        m_imp = _IMPORT_LIB_OWNER_RE.fullmatch(second)
        if (expected_dll is not None
                and expected_lib is not None
                and first.lower() == "thunks.obj"
                and m_imp is not None
                and m_imp.group("lib").lower() == expected_lib
                and m_imp.group("lib").lower() in pinned_low
                and m_imp.group("dll").lower() == expected_dll):
            seen_expected.add(sym)
        else:
            unexpected.add(f"{sym} ({second} vs {first})")
    missing = sorted(set(thunk_specs) - seen_expected) if thunk_specs else []
    return all_syms, sorted(unexpected), missing, unparsed


def link(build: Path, out: Path, with_provisional: bool = True, order: Path | None = None,
         lib_order: Path | None = None, allow_force: bool = False) -> dict:
    decomp.check_toolchain()
    decomp.require_inputs("LAB")
    roots = {"vc6": decomp.VC6, "lab": decomp.LAB}
    inputs = read_inputs(INPUTS.read_text(), roots)
    verify(inputs)
    objs = objects(build, OBJECT_ORDER.read_text() if OBJECT_ORDER.exists() else None, decomp.ROOT / "src",
                   strict_manifest=True)
    if not objs:
        raise SystemExit(f"{build}: no objects (run tools/decomp.py check first)")
    out.mkdir(parents=True, exist_ok=True)
    third = third_party(out)
    members = library_layout(lib_order.read_text(), [p for p, _ in inputs], out, third) if lib_order else third
    thunk_specs: dict[str, str] = {}
    if lib_order:                           # LINK CONCESSION (config/link-thunks.txt): retail's 32 thunks before the CRT
        if not THUNKS.exists():
            raise SystemExit(f"{THUNKS}: missing required thunk table for lib_order link")
        thunks_text = THUNKS.read_text()
        thunks = read_thunks(thunks_text)
        thunk_specs = read_thunk_specs(thunks_text)
        if len(thunk_specs) != EXPECTED_THUNK_COUNT:
            raise SystemExit(
                f"{THUNKS}: expected {EXPECTED_THUNK_COUNT} thunk entries, found {len(thunk_specs)}"
            )
        (out / "thunks.obj").write_bytes(thunk_object(thunks))
        members = [out / "thunks.obj"] + members
    late = late_objects(objs, build, OBJECT_ORDER.read_text() if OBJECT_ORDER.exists() else None)
    objs = [o for o in objs if o not in late]
    extra = members + (provisional(out) if with_provisional else []) + late
    for name in ("BEA.exe", "BEA.map"):
        (out / name).unlink(missing_ok=True)
    extra_opts: list[str] = []
    if allow_force:
        extra_opts += ["/FORCE:UNRESOLVED", "/FORCE:MULTIPLE"]
    elif thunk_specs:
        # thunks.obj intentionally supplies the 32 retail-ordered jmp [IAT] stubs ahead of the import libraries' own
        # short-import stubs; every resulting LNK4006 is verified below against thunk_specs + pinned import libs.
        extra_opts += ["/FORCE:MULTIPLE"]
    rsp = out / "link.rsp"
    rsp.write_text(response(objs + extra, [p for p, _ in inputs], out, order, extra_opts))
    prefix = link_prefix()
    env = dict(os.environ, WINEPREFIX=str(prefix), WINEDEBUG="-all,+loaddll", WINEDLLOVERRIDES="mscoree,mshtml=;msvcrt=n,b",
               WINEPATH=f"{decomp.winpath(decomp.VC6 / 'VC98/Bin')};{decomp.winpath(decomp.VC6 / 'Common/MSDev98/Bin')}",
               LIB=decomp.winpath(decomp.VC6 / "VC98/Lib"))
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    with open(prefix / ".onslaught-decomp.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with tempfile.TemporaryFile(mode="w+", errors="replace", dir=out) as stdout, \
                    tempfile.TemporaryFile(mode="w+", errors="replace", dir=out) as stderr:
                r = subprocess.run(["wine", str(decomp.VC6 / "VC98/Bin/LINK.EXE"), "@" + decomp.winpath(rsp)], env=env,
                                   cwd=out, stdout=stdout, stderr=stderr, timeout=1800)
                stdout.seek(0)
                stderr.seek(0)
                r = subprocess.CompletedProcess(r.args, r.returncode, stdout.read(), stderr.read())
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    if not native_crt_loaded(r.stderr):
        raise SystemExit(f"{prefix}: the linker did not load the native MSVCRT.dll; its fold order would be Wine's")
    log = (r.stdout + "\n".join(l for l in r.stderr.splitlines() if ":loaddll:" not in l)).replace("\r", "")
    (out / "link.log").write_text(log)
    exe = out / "BEA.exe"
    pinned_lib_names = {p.name for p, _ in inputs}
    all_mult, unexpected_mult, missing_mult, unparsed_mult = verify_multiply_defined(
        log, thunk_specs, pinned_lib_names,
        expected_count=EXPECTED_THUNK_COUNT if lib_order else None,
    )
    manifest = {"linker": [str(decomp.VC6 / "VC98/Bin/LINK.EXE"), sha256(decomp.VC6 / "VC98/Bin/LINK.EXE")],
                "crt": [str(NATIVE_CRT), sha256(prefix / "drive_c/windows/syswow64/msvcrt.dll"), str(prefix)],
                "options": OPTIONS + extra_opts, "objects": [[str(p), sha256(p)] for p in objs],
                "lib_order": str(lib_order) if lib_order else None,
                "provisional": [[str(p), sha256(p)] for p in extra],
                "libraries": [[str(p), d] for p, d in inputs], "returncode": r.returncode,
                "unresolved": unresolved(log),
                "multiply_defined": all_mult,
                "unexpected_multiply_defined": unexpected_mult,
                "missing_expected_overrides": missing_mult,
                "unparsed_multiply_defined": unparsed_mult,
                "exe_sha256": sha256(exe) if exe.exists() else None}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
    print(f"{len(objs)} objects, {len(extra)} library members, third-party and provisional, {len(inputs)} libraries | "
          f"link return code {r.returncode} | "
          f"unresolved {len(manifest['unresolved'])} | multiply defined {len(all_mult)} "
          f"(unexpected {len(unexpected_mult)}, missing {len(missing_mult)}, unparsed {len(unparsed_mult)}) | "
          f"{exe if exe.exists() else 'no executable'}", flush=True)
    return manifest


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--build", type=Path, default=decomp.BUILD)
    ap.add_argument("--out", type=Path, default=decomp.ROOT / "local-data/link")
    ap.add_argument("--expected", type=Path, help="tools/linkcmp.py --write-expected output, for the symbol comparison")
    ap.add_argument("--no-compare", action="store_true")
    ap.add_argument("--order", type=Path, help="a /ORDER file: COMDAT (function) names, one per line, in link order")
    lib = ap.add_mutually_exclusive_group()
    lib.add_argument("--lib-order", type=Path, help=f"library members in link order (default {LIBRARY_ORDER.name})")
    lib.add_argument("--no-lib-order", action="store_true", help="leave the library members to the linker's own pulls")
    ap.add_argument("--no-provisional", action="store_true", help="leave out linklib/ (the link then leaves symbols unresolved)")
    ap.add_argument("--allow-force", action="store_true",
                    help="pass /FORCE:UNRESOLVED /FORCE:MULTIPLE and allow unresolved/multiply-defined symbols (diagnostic)")
    a = ap.parse_args()
    out = a.out.resolve()
    if not a.no_compare:
        decomp.require_inputs("SPECIMEN")
    lib_order = None if a.no_lib_order else (a.lib_order or (LIBRARY_ORDER if LIBRARY_ORDER.exists() else None))
    manifest = link(a.build.resolve(), out, not a.no_provisional, a.order.resolve() if a.order else None,
                    lib_order.resolve() if lib_order else None, allow_force=a.allow_force)
    if manifest["returncode"] != 0:
        raise SystemExit(f"LINK.EXE failed with return code {manifest['returncode']} (see {out / 'link.log'})")
    if not manifest["exe_sha256"] or not (out / "BEA.map").is_file():
        raise SystemExit(f"LINK.EXE did not produce BEA.exe and BEA.map (see {out / 'link.log'})")
    if not a.allow_force and manifest["unresolved"]:
        raise SystemExit(f"link left {len(manifest['unresolved'])} unresolved symbol(s): {manifest['unresolved'][:10]}")
    if not a.allow_force and manifest["unexpected_multiply_defined"]:
        raise SystemExit(f"link had {len(manifest['unexpected_multiply_defined'])} unexpected multiply-defined symbol(s): "
                         f"{manifest['unexpected_multiply_defined'][:10]}")
    if not a.allow_force and manifest.get("missing_expected_overrides"):
        raise SystemExit(f"link missed {len(manifest['missing_expected_overrides'])} expected thunk override(s): "
                         f"{manifest['missing_expected_overrides'][:10]}")
    if not a.allow_force and manifest.get("unparsed_multiply_defined"):
        raise SystemExit(f"link had {len(manifest['unparsed_multiply_defined'])} unparsed LNK2005/LNK4006 line(s): "
                         f"{manifest['unparsed_multiply_defined'][:5]}")
    if not a.no_compare:
        cmd = [sys.executable, str(Path(__file__).with_name("linkcmp.py")), str(out / "BEA.exe"),
               "--map", str(out / "BEA.map"), "--json", str(out / "linkcmp.json")]
        if a.expected:
            cmd += ["--expected", str(a.expected)]
        subprocess.run(cmd, check=True)


if __name__ == "__main__":
    main()
