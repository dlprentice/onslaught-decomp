#!/usr/bin/env python3
"""Shift-aligned code equality: how much of our linked .text equals retail's once each function is compared at its own address.

    python3 tools/alignedeq.py LINKDIR [--expected EXPECTED.json] [--build DIR] [--json FILE]

LINKDIR is a tools/link.py output folder (BEA.exe and BEA.map). Retail addresses come, as in tools/placemap.py, from the
current source's FUNCTION annotations resolved against this checkout's build/*.obj (run a check first), or from a frozen
tools/linkcmp.py --write-expected file. A function counts when our symbol pairs with a retail function whose address no other
expected entry shares; its length is retail's own extent (config/functions.tsv with the corrections applied) and the bytes
compared are ours at our address against retail's at its address.

Same-address equality (the plain section comparison) loses a whole object's bytes whenever anything before it moves by a few
bytes; comparing each function at its own address does not, so this is the metric for "the code is identical". Three numbers:

  raw      every byte equal.
  rel32    bytes equal after masking the operands of REL32 relocations (calls and jumps to other symbols: their distance moves
           with the layout).
  all      bytes equal after masking the operands of every relocation of the function (REL32 and absolute DIR32 addresses of
           data and code). "Code identical except addresses": the real target. The retail image carries no base-relocation
           table (RELOCS_STRIPPED), so the masks come from our objects' COFF relocations, at the same function-relative offsets
           in both images. A function folded onto another's body (ICF) takes the relocations of whichever name at its address
           has an object section.
"""
from __future__ import annotations

import argparse
import bisect
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decomp  # noqa: E402
import linkcmp  # noqa: E402
import placemap  # noqa: E402
from binfmt import PeImage, REL_WIDTH, parse_coff  # noqa: E402

REL32 = 0x14            # IMAGE_REL_I386_REL32


def masked_equal(ours: bytes, retail: bytes, relocs: list[tuple[int, int]]) -> tuple[int, int, int, int]:
    """(length, raw equal, rel32-masked equal, all-relocations-masked equal) for two byte strings of one function.
    relocs: (function-relative offset, COFF type). Bytes past the shorter string count as unequal."""
    n = max(len(ours), len(retail))
    short = min(len(ours), len(retail))
    equal = [i < short and ours[i] == retail[i] for i in range(n)]
    rel32, every = list(equal), list(equal)
    for off, typ in relocs:
        width = REL_WIDTH.get(typ, 0)
        if not width:
            continue
        for i in range(off, min(off + width, short)):
            every[i] = True
            if typ == REL32:
                rel32[i] = True
    return n, sum(equal), sum(rel32), sum(every)


def function_relocs_and_extents(build: Path) -> tuple[dict[tuple[str, str], list[tuple[int, int]]], dict[tuple[str, str], int]]:
    """Return (relocs, extents) keyed by (symbol, lower case object file name) for every function under build/.
    extents holds each function's exact COFF byte span (including COMDAT tail switch tables/padding)."""
    relocs_out: dict[tuple[str, str], list[tuple[int, int]]] = {}
    extents_out: dict[tuple[str, str], int] = {}
    for obj in sorted(build.rglob("*.obj")):
        try:
            coff = parse_coff(obj)
        except (ValueError, OSError) as exc:
            raise SystemExit(f"{obj}: unreadable COFF object: {exc}") from None
        for secnum, sec in coff.sections.items():
            if not sec.code:
                continue
            funcs = sorted({(s.value, s.name) for s in coff.defined_in(secnum)
                            if s.storage in (decomp.SYM_EXTERNAL, decomp.SYM_STATIC) and s.name != sec.name
                            and (s.type & 0x30) == 0x20})
            for k, (start, name) in enumerate(funcs):
                end = funcs[k + 1][0] if k + 1 < len(funcs) else len(sec.data)
                key = (name, obj.name.lower())
                relocs_out[key] = [(off - start, typ) for off, _sym, typ in sec.relocs if start <= off < end]
                extents_out[key] = end - start
    return relocs_out, extents_out


def function_relocs(build: Path, objects: dict[str, Path] | None = None) -> dict[tuple[str, str], list[tuple[int, int]]]:
    """(symbol, lower case object file name) -> [(function-relative offset, type)] for every function the objects under build/
    define. A COMDAT code section holds one function; a plain .text section holds many, so its relocations are split at the
    function symbols' offsets (a function runs to the next function symbol or the section's end)."""
    return function_relocs_and_extents(build)[0]


def compare(linkdir: Path, expected: dict, relocs: dict, retail_image, our_image, retail_sizes: dict[int, int], visit=None) -> dict:
    ours = placemap.code_symbols(linkdir / "BEA.map")
    by_name = placemap.unique_addresses(expected)
    count: dict[tuple[str, str], int] = {}
    for _a, n, o, _i in ours:
        count[(n, o)] = count.get((n, o), 0) + 1
    names_at: dict[int, int] = {}
    for a in expected.values():
        names_at[a] = names_at.get(a, 0) + 1
    # ICF folds several functions onto one body; the map lists each name, but only the surviving object's section carries the relocations
    at_address: dict[int, list[tuple[str, str]]] = {}
    for a, n, o, _i in ours:
        at_address.setdefault(a, []).append((n, o.lower()))
    seen, totals = set(), [0, 0, 0, 0]
    pairs = 0
    skipped_internal = 0
    skipped_unpaired = 0
    skipped_folded = 0
    per_object: dict[str, list[int]] = {}
    for addr, name, obj, _inline in ours:
        if (name, obj) in seen:
            continue
        seen.add((name, obj))
        if name.startswith(("_$", ".")):
            skipped_internal += 1
            continue
        r = placemap.lookup(expected, name, obj, by_name)
        size = retail_sizes.get(r) if r is not None else None
        if r is None or not size:
            skipped_unpaired += 1
            continue
        if names_at.get(r, 0) != 1:
            skipped_folded += 1
            continue
        a = our_image.read(addr, size)
        b = retail_image.read(r, size)
        owner_key = (name, obj.lower())
        mine = relocs.get(owner_key)
        if mine is None:
            owner_key = next((k for k in at_address[addr] if k in relocs), (name, obj.lower()))
            mine = relocs.get(owner_key, [])
        if visit:
            visit(obj, addr, a, b, mine, r, owner_key)
        n, e, e32, ea = masked_equal(a, b, mine)
        pairs += 1
        for k, v in enumerate((n, e, e32, ea)):
            totals[k] += v
        row = per_object.setdefault(obj, [0, 0, 0, 0])
        for k, v in enumerate((n, e, e32, ea)):
            row[k] += v
    n = totals[0] or 1
    return {"functions": pairs, "bytes": totals[0], "raw": totals[1], "rel32": totals[2], "all": totals[3],
            "raw_pct": 100 * totals[1] / n, "rel32_pct": 100 * totals[2] / n, "all_pct": 100 * totals[3] / n,
            "excluded": {"compiler_internal": skipped_internal, "unpaired_or_library": skipped_unpaired,
                         "folded_aliases": skipped_folded},
            "objects": {o: v for o, v in sorted(per_object.items())}}


THUNK_OBJECT = "thunks.obj"


class TargetKinds:
    """Classifies an address of our image by the map: the public symbol at or before it, its object, and where it lies."""

    def __init__(self, map_path: Path, game_objects: set[str], image_sections: list):
        self.game = game_objects
        self.rows = []      # (address, object lower case)
        self.names: dict[int, list[tuple[str, str]]] = {}   # address -> [(symbol, object)]
        for line in map_path.read_text(errors="replace").splitlines():
            m = linkcmp.MAP_LINE.match(line)
            if m and m.group(7) and not m.group(7).startswith("<"):
                self.rows.append((int(m.group(4), 16), m.group(7).lower()))
                self.names.setdefault(int(m.group(4), 16), []).append((m.group(3), m.group(7)))
        self.rows.sort()
        self.starts = [a for a, _o in self.rows]
        self.sections = image_sections        # (name, va, vsize, rawoff, rawsize)

    def symbol(self, addr: int) -> str:
        k = bisect.bisect_right(self.starts, addr) - 1
        if k < 0:
            return "?"
        names = self.names.get(self.starts[k], [("?", "?")])
        return f"{names[0][0][:40]} ({names[0][1]})"

    def region(self, addr: int) -> str:
        for name, va, vsize, _off, rawsize in self.sections:
            if va <= addr < va + vsize:
                if name == ".data" and addr >= va + rawsize:
                    return ".bss"
                return name
        return "outside"

    def next_start(self, addr: int) -> int:
        k = bisect.bisect_right(self.starts, addr)
        if k < len(self.starts):
            return self.starts[k]
        for _name, va, vsize, _off, _rs in self.sections:
            if va <= addr < va + vsize:
                return va + vsize
        return addr

    def kind(self, addr: int, caller: str) -> str:
        """Text targets: same object / other game object / thunk (import) / library; data targets: the section."""
        region = self.region(addr)
        if region != ".text":
            return region
        k = bisect.bisect_right(self.starts, addr) - 1
        obj = self.rows[k][1] if k >= 0 else "?"
        if obj == THUNK_OBJECT:
            return "import thunk"
        if obj == caller:
            return "same object"
        return "other game object" if obj in self.game else "library"


def _eh_stub_sig(image, va: int, expected_handler: set[int] | None = None,
                 handler_prologue: bytes | None = None,
                 handler_range: tuple[int, int] | None = None,
                 text_range: tuple[int, int] | None = None) -> tuple | None:
    """If VA is a VC6 EH handler stub (`mov eax, FuncInfo; jmp ___CxxFrameHandler`), validate the jump target,
    FuncInfo magic, UnwindMap states/in-image action pointers, and TryBlockMap shapes, and return a structural signature."""
    code = image.read(va, 10)
    if code is None or len(code) < 10 or code[0] != 0xB8 or code[5] != 0xE9:
        return None
    jmp_target = (va + 10 + int.from_bytes(code[6:10], "little", signed=True)) & 0xFFFFFFFF
    if expected_handler is not None:
        if jmp_target not in expected_handler:
            return None
    if handler_range is not None and not (handler_range[0] <= jmp_target < handler_range[1]):
        return None
    if handler_prologue is not None:
        got = image.read(jmp_target, len(handler_prologue))
        if got != handler_prologue:
            return None
    fi = int.from_bytes(code[1:5], "little")
    raw = image.read(fi, 28)
    if raw is None or len(raw) < 28:
        return None
    magic = int.from_bytes(raw[0:4], "little")
    if magic != 0x19930520:
        return None
    max_state = int.from_bytes(raw[4:8], "little")
    p_unwind = int.from_bytes(raw[8:12], "little")
    n_try = int.from_bytes(raw[12:16], "little")
    p_try = int.from_bytes(raw[16:20], "little")
    n_ip = int.from_bytes(raw[20:24], "little")
    if max_state > 1024 or n_try > 256:
        return None
    unwind_shape = []
    if max_state > 0:
        ub = image.read(p_unwind, 8 * max_state)
        if ub is None or len(ub) < 8 * max_state:
            return None
        for k in range(max_state):
            to_state = int.from_bytes(ub[8 * k:8 * k + 4], "little", signed=True)
            action = int.from_bytes(ub[8 * k + 4:8 * k + 8], "little")
            if action != 0:
                if text_range is not None and not (text_range[0] <= action < text_range[1]):
                    return None
                if image.read(action, 1) is None:
                    return None
            unwind_shape.append((to_state, action != 0))
    try_shape = []
    if n_try > 0:
        tb = image.read(p_try, 20 * n_try)
        if tb is None or len(tb) < 20 * n_try:
            return None
        for k in range(n_try):
            t_lo = int.from_bytes(tb[20 * k:20 * k + 4], "little", signed=True)
            t_hi = int.from_bytes(tb[20 * k + 4:20 * k + 8], "little", signed=True)
            c_hi = int.from_bytes(tb[20 * k + 8:20 * k + 12], "little", signed=True)
            n_catches = int.from_bytes(tb[20 * k + 12:20 * k + 16], "little")
            try_shape.append((t_lo, t_hi, c_hi, n_catches))
    return (max_state, n_try, n_ip, tuple(unwind_shape), tuple(try_shape))


def _import_thunk_target(image, va: int) -> tuple[str, str] | None:
    """If VA is a `jmp dword ptr [IAT]` import thunk, return (dll_lower, name_or_ordinal)."""
    code = image.read(va, 6)
    if code is None or len(code) < 6 or code[:2] != b"\xff\x25":
        return None
    slot = getattr(image, "imports", {}).get(int.from_bytes(code[2:6], "little"))
    if not slot or "!" not in slot:
        return None
    dll, imp = slot.split("!", 1)
    return (dll.lower(), imp)


def _lookup_implied(target: int, kinds: TargetKinds, implied: dict[str, int],
                    implied_ci: dict[str, int]) -> tuple[int | None, bool]:
    """Resolve the uniquely implied retail address for the symbol(s) at `target` in our map.
    Prefers object-local (`stem:sym`) over global (`sym`) and rejects contradictions between them
    or across multiple map aliases at `target`. Returns `(addr_or_none, contradicted)`."""
    found: set[int] = set()
    for sym, obj in kinds.names.get(target, ()):
        stem = Path(obj).stem
        local_key = f"{stem}:{sym}"
        local_addr = implied.get(local_key)
        if local_addr is None:
            local_addr = implied_ci.get(local_key.lower())
        global_addr = implied.get(sym)
        if local_addr is not None:
            if global_addr is not None and global_addr != local_addr:
                return None, True
            found.add(local_addr)
        elif global_addr is not None:
            found.add(global_addr)
    if len(found) > 1:
        return None, True
    if len(found) == 1:
        return next(iter(found)), False
    return None, False


def _classify_text_target(addr: int, retail_addr: int, fn_span: int, target: int, rtarget: int,
                          lower: str, kinds: TargetKinds, expected: dict, by_name: dict,
                          our_image, retail_image, r_text_range: tuple[int, int],
                          implied: dict[str, int] | None = None,
                          implied_ci: dict[str, int] | None = None,
                          our_cxx_handlers: set[int] | None = None,
                          cxx_prologue: bytes | None = None,
                          retail_cxx_seen: set[int] | None = None,
                          o_text_range: tuple[int, int] | None = None) -> str:
    """Classify ANY relocated .text target (both equal and unequal words) against retail without 1-byte heuristics."""
    r_lo, r_hi = r_text_range
    if kinds.region(target) != ".text" or not (r_lo <= rtarget < r_hi):
        return "different target"
    # 1. Paired game function start
    want = {placemap.lookup(expected, n, o, by_name) for n, o in kinds.names.get(target, ())} - {None}
    if want:
        return "same function" if rtarget in want else "different target"
    # 2. Same-function interior target (bounded strictly by verified COFF extent, never 64 KiB or inflated retail size)
    if addr <= target < addr + fn_span:
        return "same-function interior" if (rtarget - retail_addr) == (target - addr) else "different target"
    # 3. EH handler stub (.text$x) — requires positive our_cxx_handlers evidence + validates FuncInfo/UnwindMap/TryBlockMap
    if our_cxx_handlers:
        o_eh = _eh_stub_sig(our_image, target, expected_handler=our_cxx_handlers, text_range=o_text_range)
        if o_eh is not None:
            r_eh = _eh_stub_sig(retail_image, rtarget, handler_prologue=cxx_prologue,
                                handler_range=(decomp.GAME_END, r_hi) if cxx_prologue else None,
                                text_range=r_text_range)
            if r_eh != o_eh:
                return "different target"
            if retail_cxx_seen is not None:
                rcode = retail_image.read(rtarget, 10)
                if rcode and len(rcode) == 10:
                    r_jmp = (rtarget + 10 + int.from_bytes(rcode[6:10], "little", signed=True)) & 0xFFFFFFFF
                    if retail_cxx_seen and r_jmp not in retail_cxx_seen:
                        return "different target"
                    retail_cxx_seen.add(r_jmp)
            return "eh handler stub"
    # 4. Import thunk (`jmp [IAT]`)
    o_imp = _import_thunk_target(our_image, target)
    if o_imp is not None:
        r_imp = _import_thunk_target(retail_image, rtarget)
        return "import thunk" if r_imp == o_imp else "different target"
    # 5 & 6. Library function or unindexed/static game code — must match proven symbol identity from implied table
    if implied:
        imp_addr, contradicted = _lookup_implied(target, kinds, implied, implied_ci or {})
        if contradicted:
            return "different target"
        if imp_addr is not None:
            if rtarget != imp_addr:
                return "different target"
            if kinds.kind(target, lower) == "library":
                return "library function" if decomp.GAME_END <= rtarget < r_hi else "different target"
            return "unindexed or static game code" if r_lo <= rtarget < decomp.GAME_END else "different target"
    return "unclassified"


def breakdown(linkdir: Path, expected: dict, relocs: dict, retail_image, our_image, sizes: dict[int, int],
              game_objects: set[str], implied: dict[str, int] | None = None,
              fn_extents: dict[tuple[str, str], int] | None = None) -> dict:
    """Relocated words of the paired functions, by relocation type and target kind, plus complete .text target wiring
    verification across ALL relocated .text words (both equal and unequal raw bytes)."""
    kinds = TargetKinds(linkdir / "BEA.map", game_objects, our_image.sections)
    by_name = placemap.unique_addresses(expected)
    implied_map = implied or {}
    implied_ci = {k.lower(): v for k, v in implied_map.items() if ":" in k}
    extents_map = fn_extents or {}
    r_text = next(((va, va + max(vs, rs)) for nm, va, vs, _p, rs in getattr(retail_image, "sections", ()) if nm == ".text"),
                  (0x401000, 0x5D8000))
    o_text = next(((va, va + max(vs, rs)) for nm, va, vs, _p, rs in getattr(our_image, "sections", ()) if nm == ".text"),
                  None)
    our_cxx_handlers = {a for a, nms in kinds.names.items() if any(n == "___CxxFrameHandler" for n, _o in nms)}
    cxx_prologue: bytes | None = None
    if our_cxx_handlers:
        first_cxx = next(iter(sorted(our_cxx_handlers)))
        p = our_image.read(first_cxx, 16)
        if p and len(p) == 16:
            cxx_prologue = p
    retail_cxx_seen: set[int] = set()
    table: dict[str, dict[str, list[int]]] = {"rel32": {}, "dir32": {}}   # type -> kind -> [words unequal, bytes unequal, words total]
    per_object: dict[str, dict[str, int]] = {}
    wiring = {
        "same function": 0,
        "same-function interior": 0,
        "eh handler stub": 0,
        "import thunk": 0,
        "library function": 0,
        "unindexed or static game code": 0,
        "different target": 0,
        "unclassified": 0,
    }
    wiring_unequal = dict(wiring)
    unclassified_samples: list[dict] = []

    def visit(obj, addr, ours, retail, mine, retail_addr, owner_key=None):
        lower = obj.lower()
        if extents_map:
            fn_span = extents_map.get(owner_key, 0) if owner_key is not None else 0
        else:
            fn_span = len(ours)
        body_len = min(len(ours), len(retail))
        for off, typ in mine:
            width = REL_WIDTH.get(typ, 0)
            if width != 4 or typ not in (REL32, 0x06):
                continue
            if off < 0 or off + 4 > fn_span:
                # Negative or out-of-COFF-extent relocation: count explicitly instead of silently accepting/skipping.
                wiring["different target"] += 1
                wiring_unequal["different target"] += 1
                if len(unclassified_samples) < 25:
                    unclassified_samples.append({
                        "caller_obj": obj, "caller_ours": f"{addr:08x}", "caller_retail": f"{retail_addr:08x}",
                        "off": f"+0x{off:x}", "typ": "rel32" if typ == REL32 else "dir32",
                        "reason": (
                            "negative relocation offset" if off < 0
                            else f"relocation exceeds verified COFF extent ({fn_span} B; body {body_len} B)"
                        ),
                        "category": "different target",
                    })
                continue
            if off + 4 <= body_len:
                w, r = ours[off:off + 4], retail[off:off + 4]
            else:
                # Trailing COMDAT switch-table entry inside verified COFF extent after retail_size: still verify!
                w = our_image.read(addr + off, 4)
                r = retail_image.read(retail_addr + off, 4)
                if w is None or len(w) != 4 or r is None or len(r) != 4:
                    wiring["different target"] += 1
                    wiring_unequal["different target"] += 1
                    if len(unclassified_samples) < 25:
                        unclassified_samples.append({
                            "caller_obj": obj, "caller_ours": f"{addr:08x}", "caller_retail": f"{retail_addr:08x}",
                            "off": f"+0x{off:x}", "typ": "rel32" if typ == REL32 else "dir32",
                            "reason": "unreadable trailing COFF relocation", "category": "different target",
                        })
                    continue
            word = int.from_bytes(w, "little")
            target = (addr + off + 4 + word) & 0xFFFFFFFF if typ == REL32 else word
            rword = int.from_bytes(r, "little")
            rtarget = (retail_addr + off + 4 + rword) & 0xFFFFFFFF if typ == REL32 else rword
            row = table["rel32" if typ == REL32 else "dir32"].setdefault(kinds.kind(target, lower), [0, 0, 0])
            row[2] += 1
            # Classify EVERY REL32 relocation (even if out-of-image) and every DIR32 touching .text on either side.
            if typ == REL32 or kinds.region(target) == ".text" or (r_text[0] <= rtarget < r_text[1]):
                cat = _classify_text_target(
                    addr, retail_addr, fn_span, target, rtarget, lower,
                    kinds, expected, by_name, our_image, retail_image, r_text,
                    implied=implied_map, implied_ci=implied_ci,
                    our_cxx_handlers=our_cxx_handlers,
                    cxx_prologue=cxx_prologue, retail_cxx_seen=retail_cxx_seen,
                    o_text_range=o_text,
                )
                wiring[cat] += 1
                if w != r:
                    wiring_unequal[cat] += 1
                if cat in ("different target", "unclassified") and len(unclassified_samples) < 25:
                    unclassified_samples.append({
                        "caller_obj": obj, "caller_ours": f"{addr:08x}", "caller_retail": f"{retail_addr:08x}",
                        "off": f"+0x{off:x}", "typ": "rel32" if typ == REL32 else "dir32",
                        "target_ours": f"{target:08x}", "target_retail": f"{rtarget:08x}",
                        "target_sym": kinds.symbol(target), "category": cat,
                    })
            if w != r:
                row[0] += 1
                row[1] += sum(x != y for x, y in zip(w, r))
                po = per_object.setdefault(obj, {})
                key = ("rel32 " if typ == REL32 else "dir32 ") + kinds.kind(target, lower)
                po[key] = po.get(key, 0) + 1

    res = compare(linkdir, expected, relocs, retail_image, our_image, sizes, visit)
    return {"summary": res, "kinds": table, "per_object": per_object,
            "wiring": wiring, "wiring_unequal": wiring_unequal,
            "wiring_issues": unclassified_samples}


def data_pairs(linkdir: Path, expected: dict, relocs: dict, retail_image, our_image, sizes: dict[int, int]) -> list[tuple[int, int, str]]:
    """(our data address, retail data address, calling object) for every DIR32 word whose target lies in our data sections:
    the code's own references pair the two images' data without symbol names."""
    kinds = TargetKinds(linkdir / "BEA.map", set(), our_image.sections)
    out = []

    def visit(obj, addr, ours, retail, mine, retail_addr, _owner_key=None):
        for off, typ in mine:
            if typ == 0x06 and off + 4 <= min(len(ours), len(retail)):
                t = int.from_bytes(ours[off:off + 4], "little")
                if kinds.region(t) in (".rdata", ".data", ".bss"):
                    out.append((t, int.from_bytes(retail[off:off + 4], "little"), obj))

    compare(linkdir, expected, relocs, retail_image, our_image, sizes, visit)
    return out


def data_events(pairs: list[tuple[int, int, str]], kinds: "TargetKinds", retail_regions) -> dict:
    """Runs of constant (ours - retail) offset per data region, in our address order, with the step at each boundary and how
    many words would be equal if every negative step (retail has bytes we lack) were filled with that many bytes."""
    by_region: dict[str, dict[int, set]] = {}
    for t, rt, _obj in pairs:
        by_region.setdefault(kinds.region(t), {}).setdefault(t, set()).add(t - rt)
    words: dict[str, dict[int, int]] = {}
    for t, _rt, _obj in pairs:
        r = kinds.region(t)
        words.setdefault(r, {})[t] = words.setdefault(r, {}).get(t, 0) + 1
    result = {}
    for region, targets in sorted(by_region.items()):
        runs = []   # [first address, last address, offset, words, symbol at first, symbol at last]
        conflicts = 0
        for t in sorted(targets):
            offs = targets[t]
            conflicts += len(offs) > 1
            off = min(offs, key=abs)
            if runs and runs[-1][2] == off:
                runs[-1][1] = t
                runs[-1][3] += words[region][t]
            else:
                runs.append([t, t, off, words[region][t]])
        # The chain: the heaviest run of runs whose offset never increases with the address (a missing byte only ever pushes
        # later data further below retail's address); the others are references to data that is placed elsewhere (or not paired).
        best, prev_i = [r[3] for r in runs], [-1] * len(runs)
        for j in range(len(runs)):
            for i in range(j):
                if runs[i][2] >= runs[j][2] and best[i] + runs[j][3] > best[j]:
                    best[j], prev_i[j] = best[i] + runs[j][3], i
        end = max(range(len(runs)), key=lambda j: best[j])
        chain, j = [], end
        while j >= 0:
            chain.append(j)
            j = prev_i[j]
        chain.reverse()
        total = sum(r[3] for r in runs)
        events, prev = [], 0
        for j in chain:
            first, last, off, w = runs[j]
            events.append({"first": first, "last": last, "offset": off, "step": off - prev, "words": w,
                           "symbol_first": kinds.symbol(first), "symbol_last": kinds.symbol(last)})
            prev = off
        # Sizing the fill: inserting bytes at a boundary moves everything after it, so filling the steps from the section start in
        # address order (a prefix) makes each run equal exactly when the bytes filled so far equal its missing offset.
        # Two different starts. The lowest referenced datum (runs[0]) says how many bytes ours has before the first thing the code
        # reaches; the chain's first run can begin later (the chain is the heaviest non-increasing run and may skip the first
        # runs), and the fill curve is anchored there.
        first_datum_offset = runs[0][2] if runs else 0
        chain_start_excess = max(0, events[0]["offset"]) if events else 0
        curve, add, equal = [], chain_start_excess * -1, 0
        for e in events:
            if e["step"] < 0:
                add += -e["step"]
            if e["offset"] + add == 0:
                equal += e["words"]
            curve.append({"through": e["first"], "symbol": e["symbol_first"], "bytes_filled": add, "equal_words": equal})
        result[region] = {"words": total, "runs": len(runs), "chain_runs": len(chain), "chain_words": sum(events_["words"] for events_ in events),
                          "equal_now": sum(e["words"] for e in events if e["offset"] == 0),
                          "first_datum_offset": first_datum_offset, "chain_start_excess": chain_start_excess, "bytes_to_fill_all_chain_steps": sum(-e["step"] for e in events if e["step"] < 0),
                          "conflicting_targets": conflicts, "events": events, "prefix_fill_curve": curve}
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("linkdir", type=Path)
    ap.add_argument("--expected", type=Path)
    ap.add_argument("--build", type=Path, default=decomp.BUILD)
    ap.add_argument("--json", type=Path)
    ap.add_argument("--data-events", action="store_true", help="runs of constant data offset to retail, with the .bss/.rdata/.data steps")
    ap.add_argument("--top", type=int, default=12)
    ap.add_argument("--breakdown", action="store_true", help="classify the unequal relocated words by what they point at")
    a = ap.parse_args()
    decomp.require_inputs("SPECIMEN")
    if a.expected:
        expected = placemap.frozen_expected(a.expected)
        implied = placemap.frozen_implied(a.expected)
    else:
        expected, implied = placemap.expected_and_implied()
    relocs, fn_extents = function_relocs_and_extents(a.build)
    sizes = {addr: f.size for addr, f in decomp.retail_functions().items()}
    retail = PeImage(decomp.SPECIMEN, decomp.SPECIMEN_SHA256)
    ours = PeImage(a.linkdir / "BEA.exe")
    if a.data_events:
        pairs = data_pairs(a.linkdir, expected, relocs, retail, ours, sizes)
        kinds = TargetKinds(a.linkdir / "BEA.map", set(), ours.sections)
        ev = data_events(pairs, kinds, retail.sections)
        for region, d in ev.items():
            print(f"{region}: {d['words']} data-address words; EQUAL at their own address {d['equal_now']} ({100 * d['equal_now'] / max(d['words'], 1):.1f}%); "
                  f"{d['runs']} constant-offset runs; chain {d['chain_runs']} runs / {d['chain_words']} words (off the chain: {d['words'] - d['chain_words']}); "
                  f"the lowest referenced datum sits at offset {d['first_datum_offset']:+d} (ours minus retail); the chain starts with {d['chain_start_excess']} bytes too many; filling every chain step = {d['bytes_to_fill_all_chain_steps']} bytes "
                  f"(chain words can fall while the image improves: the chain is the heaviest non-increasing run; compare equal-at-own-address and the runs)")
            for e in sorted(d["events"], key=lambda e: e["step"])[:a.top]:
                print(f"   {e['first']:#x}..{e['last']:#x} offset {e['offset']:+d} step {e['step']:+d} words {e['words']}  {e['symbol_first']}")
            curve = d["prefix_fill_curve"]
            marks = [c for i, c in enumerate(curve) if i == len(curve) - 1 or c["equal_words"] != curve[i + 1]["equal_words"]]
            print("   fill/remove in address order (bytes inserted so far -> words equal):", [(c["bytes_filled"], c["equal_words"]) for c in marks][:a.top or 12])
        if a.json:
            a.json.write_text(json.dumps(ev, indent=1))
        return
    if a.breakdown:
        game = {p.name.lower() for p in a.build.rglob("*.obj")}
        bd = breakdown(a.linkdir, expected, relocs, retail, ours, sizes, game, implied=implied, fn_extents=fn_extents)
        res = bd["summary"]
    else:
        res = compare(a.linkdir, expected, relocs, retail, ours, sizes)
    print(f"{res['functions']} paired functions, {res['bytes']} bytes compared against retail at each function's own address "
          f"(excluded: {res['excluded']['compiler_internal']} internal, {res['excluded']['folded_aliases']} folded, "
          f"{res['excluded']['unpaired_or_library']} unpaired/library):")
    print(f"  raw aligned            {res['raw']:>9}  {res['raw_pct']:.2f}%")
    print(f"  rel32 operands masked  {res['rel32']:>9}  {res['rel32_pct']:.2f}%")
    print(f"  all relocations masked {res['all']:>9}  {res['all_pct']:.2f}%   (code identical except addresses)")
    if a.breakdown:
        for typ, rows in bd["kinds"].items():
            print(f"unequal {typ} words, by what our word points at (unequal words / bytes / all words):")
            for kind, (w, b, t) in sorted(rows.items(), key=lambda kv: -kv[1][0]):
                print(f"  {kind:18} {w:>8} {b:>8} {t:>8}")
        print("ALL relocated words pointing into .text (all / unequal):")
        for k in bd["wiring"]:
            print(f"  {k:30} {bd['wiring'][k]:>8} {bd['wiring_unequal'][k]:>8}")
        if bd["wiring_issues"]:
            print("wiring issues (first 25):")
            for issue in bd["wiring_issues"]:
                print(" ", issue)
        res = dict(res, breakdown=bd["kinds"], wiring=bd["wiring"], wiring_unequal=bd["wiring_unequal"],
                   wiring_issues=bd["wiring_issues"], per_object_unequal=bd["per_object"])
    if a.json:
        a.json.write_text(json.dumps(res, indent=1))
    if a.breakdown:
        problems = []
        if res["functions"] == 0:
            problems.append("0 paired functions compared")
        if res["all"] != res["bytes"]:
            problems.append(f"masked equality {res['all']}/{res['bytes']} ({res['all_pct']:.2f}%) < 100%")
        if bd["wiring"]["different target"] > 0 or bd["wiring"]["unclassified"] > 0:
            problems.append(
                f"{bd['wiring']['different target']} different target(s), "
                f"{bd['wiring']['unclassified']} unclassified"
            )
        if problems:
            raise SystemExit("alignedeq breakdown failed: " + "; ".join(problems))


if __name__ == "__main__":
    main()
