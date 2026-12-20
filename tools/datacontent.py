#!/usr/bin/env python3
"""Compare every initialised data symbol the matched code reaches with the pinned specimen, value for value.

    python3 tools/datacontent.py [--link DIR] [--json FILE] [--strict-unpinned]

Each DIR32 relocation of a matched function that targets an initialised data symbol (.data or .rdata, literals and
other COMDAT constants included) pins that symbol at its retail address: the retail operand minus the instruction's
own addend. Pinned symbols pin the symbols their own relocations reach in the same way, to a fixed point. Each pinned
symbol is compared with retail over its exact size from our COFF (to the next symbol in its section, or the section's
end). A differing byte inside one of our relocated fields is a reference; the reference is right when the retail
value is the target's retail address plus the same addend, the target being a matched function, discovered symbol, or
pinned symbol. Any other differing byte is content: a wrong initial value or string. Reads this checkout's build/*.obj
and the specimen at run time; writes only FILE.
"""
from __future__ import annotations

import argparse
import collections
import json
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decomp  # noqa: E402
from binfmt import PeImage, parse_coff  # noqa: E402
from inventory import coff_extent  # noqa: E402

DATA_LO, DATA_HI_DEFAULT = 0x5D8000, 0x661000   # legacy reference bounds; live bounds come from R.sections


def classify(retail: bytes, ours: bytes, relocated: set[int]) -> tuple[int, int]:
    """(bytes inside one of our relocated 4-byte fields, other differing bytes) between two equal-length images of
    a symbol; RELOCATED holds the fields' start offsets."""
    refs = content = 0
    for i in range(min(len(retail), len(ours))):
        if retail[i] == ours[i]:
            continue
        if any(o <= i < o + 4 for o in relocated):
            refs += 1
        else:
            content += 1
    return refs, content


def _bss_size(c, s) -> int:
    """Exact byte size of a COFF .bss symbol (to next symbol in section or section end; never pads past section end)."""
    sec = c.sections[s.section]
    vals = sorted({x.value for x in c.symbols.values() if x.section == s.section and x.storage in (2, 3)
                   and not x.name.startswith(".")})
    nxt = next((v for v in vals if v > s.value), None)
    if nxt is not None:
        return nxt - s.value
    sec_len = len(sec.data)
    if sec_len > s.value:
        return sec_len - s.value
    return 1


def _resolve_target(by_name: dict, name: str, storage: int, caller_obj: str):
    """Resolve a COFF symbol reference (same-object or cross-object extern) to a unique (obj, coff, sym)."""
    cands = by_name.get(name, [])
    if storage == 3:
        cands = [x for x in cands if x[0] == caller_obj]
    else:
        ext = [x for x in cands if x[2].storage == 2]
        cands = ext if ext else [x for x in cands if x[0] == caller_obj]
    return cands[0] if len(cands) == 1 else None


def run(linkdir: Path | None = None, *, allow_partial: bool = False) -> dict:
    decomp.require_inputs("SPECIMEN")
    R = PeImage(decomp.SPECIMEN, decomp.SPECIMEN_SHA256)
    data_sec = next(s for s in R.sections if s[0] == ".data")
    rdata_sec = next((s for s in R.sections if s[0] == ".rdata"), None)
    init_end = data_sec[1] + data_sec[4]
    data_end = data_sec[1] + max(data_sec[2], data_sec[4])
    init_ranges = [(data_sec[1], init_end)]
    if rdata_sec is not None:
        init_ranges.insert(0, (rdata_sec[1], rdata_sec[1] + rdata_sec[4]))
    image_ranges = [(s[1], s[1] + max(s[2], s[4])) for s in R.sections]

    def in_init(va: int) -> bool:
        return any(lo <= va < hi for lo, hi in init_ranges)

    def range_in_init(va: int, size: int) -> bool:
        return size > 0 and any(lo <= va and va + size <= hi for lo, hi in init_ranges)

    def range_in_bss(va: int, size: int) -> bool:
        return size > 0 and init_end <= va and va + size <= data_end

    def in_data_region(va: int) -> bool:
        return in_init(va) or (init_end <= va < data_end)

    def in_image(va: int) -> bool:
        return va != 0 and any(lo <= va < hi for lo, hi in image_ranges)

    all_sources = [
        s for s in sorted(list((decomp.ROOT / "src").rglob("*.cpp")) + list((decomp.ROOT / "src").rglob("*.c")))
        if s.relative_to(decomp.ROOT).as_posix().lower() != "src/pch.cpp"
    ]
    objects = {}
    missing_sources = []
    for src in all_sources:
        obj = decomp.BUILD / src.relative_to(decomp.ROOT / "src").with_suffix(".obj")
        if obj.exists():
            objects[src] = obj
        else:
            missing_sources.append(str(src.relative_to(decomp.ROOT)))
    if not objects:
        raise SystemExit(f"{decomp.BUILD}: no compiled objects found (run tools/decomp.py check first)")
    if missing_sources and not allow_partial:
        raise SystemExit(f"{decomp.BUILD}: missing {len(missing_sources)} compiled object(s): {missing_sources[:10]}")

    results, checker = decomp.check(objects)
    decomp_non_matches = [r for r in results if r.status != "match"]
    object_of = {str(src.relative_to(decomp.ROOT)): obj.name.lower() for src, obj in objects.items()}
    coffs = {obj.name.lower(): parse_coff(obj) for obj in objects.values()}
    exp = {(r.symbol, object_of.get(r.source.split(":")[0])): r.address
           for r in results if r.symbol and r.status == "match"}

    # Populate fn_retail_ext strictly from SYM_EXTERNAL definitions so file-local static functions never leak across objects.
    fn_storage: dict[tuple[str, str], set[int]] = collections.defaultdict(set)
    for on, c in coffs.items():
        for s in c.symbols.values():
            if s.section > 0 and s.storage in (2, 3) and not s.name.startswith("."):
                fn_storage[(s.name, on)].add(s.storage)

    fn_retail_ext: dict[str, set[int]] = collections.defaultdict(set)
    fn_retail_local: dict[tuple[str, str], set[int]] = collections.defaultdict(set)
    for (n, o), a in exp.items():
        fn_retail_local[(n, o)].add(a)
        if 2 in fn_storage.get((n, o), ()):
            fn_retail_ext[n].add(a)

    # Also fold uniquely discovered targets from decomp.check (e.g. __purecall, library functions, vtable methods).
    discovered = getattr(checker, "discovered", {}) or {}
    for k, addrs in discovered.items():
        if len(addrs) != 1:
            continue
        addr = next(iter(addrs))
        if ":" in k:
            stem, sym_name = k.split(":", 1)
            fn_retail_local[(sym_name, f"{stem.lower()}.obj")].add(addr)
        else:
            fn_retail_ext[k].add(addr)

    by_name = collections.defaultdict(list)
    for on, c in coffs.items():
        for s in c.symbols.values():
            if s.section > 0 and s.storage in (2, 3) and not s.name.startswith("."):
                by_name[s.name].append((on, c, s))

    pins: dict[tuple[str, str], set[int]] = collections.defaultdict(set)   # (symbol, object) -> {retail addresses}
    where: dict[tuple[str, str], tuple] = {}                               # (symbol, object) -> (COFF, symbol)
    bss_pins: dict[tuple[str, str], set[int]] = collections.defaultdict(set)
    bss_where: dict[tuple[str, str], tuple] = {}
    invalid_pins: list[dict] = []
    invalid_relocs: list[dict] = []
    queue: collections.deque[tuple[str, str]] = collections.deque()
    enqueued: set[tuple[str, str]] = set()
    stats = collections.Counter()

    def safe_extent(target_obj: str, target_coff, target_sym):
        try:
            return coff_extent(target_coff, target_sym)
        except ValueError as exc:
            stats["invalid_relocations"] += 1
            invalid_relocs.append({"symbol": target_sym.name, "object": target_obj, "reason": str(exc)})
            return None

    def pin_data(target_obj: str, target_coff, target_sym, ra: int, caller_ctx: str) -> None:
        if not in_data_region(ra):
            stats["invalid_pin_addresses"] += 1
            invalid_pins.append({"symbol": target_sym.name, "object": target_obj,
                                 "retail": f"{ra:08x}", "from": caller_ctx})
            return
        key = (target_sym.name, target_obj)
        ext = safe_extent(target_obj, target_coff, target_sym)
        if ext is None:
            sec = target_coff.sections[target_sym.section]
            if sec.name.startswith(".bss"):
                bss_pins[key].add(ra)
                bss_where[key] = (target_coff, target_sym)
            return
        pins[key].add(ra)
        where[key] = (target_coff, target_sym)
        if key not in enqueued:
            enqueued.add(key)
            queue.append(key)

    for on, c in coffs.items():
        for secnum, symbol in decomp.function_sections(c):
            r = exp.get((symbol, on))
            if r is None:
                continue
            data = c.sections[secnum].data
            for off, si, typ in c.sections[secnum].relocs:
                if typ != 6:
                    continue
                s = c.symbols[si]
                if s.section > 0:
                    resolved = (on, c, s)
                elif s.section == 0 and s.storage == 2:
                    resolved = _resolve_target(by_name, s.name, s.storage, on)
                else:
                    resolved = None
                if resolved is None:
                    continue
                if resolved[1].sections[resolved[2].section].code:
                    continue
                add = struct.unpack("<I", data[off:off + 4])[0]
                raw = R.read(r + off, 4)
                if raw is None or len(raw) != 4:
                    stats["skipped_unreadable"] += 1
                    continue
                raw_val = struct.unpack("<I", raw)[0]
                if raw_val == 0:
                    stats["invalid_pin_addresses"] += 1
                    invalid_pins.append({"symbol": resolved[2].name, "object": resolved[0],
                                         "retail": "00000000", "from": f"{on}:{symbol}+0x{off:x}",
                                         "reason": "retail NULL word before subtracting addend"})
                    continue
                ra = (raw_val - add) & 0xFFFFFFFF
                pin_data(resolved[0], resolved[1], resolved[2], ra, f"{on}:{symbol}+0x{off:x}")

    # Fixed-point worklist propagation through pinned symbols' own DIR32 relocations.
    while queue:
        key = queue.popleft()
        addrs = pins[key]
        if len(addrs) != 1:
            continue
        ra = next(iter(addrs))
        if not in_init(ra):
            continue
        c, s = where[key]
        ext = safe_extent(key[1], c, s)
        if ext is None:
            continue
        _size, rels = ext
        for o, si, add in rels:
            target = c.symbols[si]
            if target.section > 0:
                resolved = (key[1], c, target)
            else:
                resolved = _resolve_target(by_name, target.name, target.storage, key[1])
            if resolved is None:
                continue
            if resolved[1].sections[resolved[2].section].code:
                continue
            raw = R.read(ra + o, 4)
            if raw is None or len(raw) != 4:
                stats["skipped_unreadable"] += 1
                continue
            raw_val = struct.unpack("<I", raw)[0]
            if raw_val == 0:
                stats["invalid_pin_addresses"] += 1
                invalid_pins.append({"symbol": resolved[2].name, "object": resolved[0],
                                     "retail": "00000000", "from": f"{key[1]}:{key[0]}+0x{o:x}",
                                     "reason": "retail NULL word before subtracting addend"})
                continue
            ra2 = (raw_val - add) & 0xFFFFFFFF
            pin_data(resolved[0], resolved[1], resolved[2], ra2, f"{key[1]}:{key[0]}+0x{o:x}")

    conflicts = []
    pinned: dict[tuple[str, str], int] = {}
    for k, addrs in sorted(pins.items()):
        if len(addrs) > 1:
            conflicts.append({"symbol": k[0], "object": k[1], "addresses": [f"{a:08x}" for a in sorted(addrs)]})
        else:
            pinned[k] = next(iter(addrs))

    by_target_ext = collections.defaultdict(set)
    by_target_local = collections.defaultdict(set)
    for (n, o), a in pinned.items():
        _c, sym_ = where[(n, o)]
        if sym_.storage == 2:
            by_target_ext[n].add(a)
        by_target_local[(n, o)].add(a)
    for (n, o), addrs in bss_pins.items():
        if len(addrs) == 1:
            a = next(iter(addrs))
            _c, sym_ = bss_where[(n, o)]
            if sym_.storage == 2:
                by_target_ext[n].add(a)
            by_target_local[(n, o)].add(a)

    content = list(invalid_relocs)
    storage_mismatches = []

    # Check our .bss symbols against retail initialized bytes (retail .data raw tail is 4 KB zero-padded so all-zero
    # slices in [data_sec.va .. init_end) are still valid .bss; validate the full [ra, ra + bsz) range).
    for key, addrs in sorted(bss_pins.items()):
        if len(addrs) != 1:
            conflicts.append({"symbol": key[0], "object": key[1], "addresses": [f"{a:08x}" for a in sorted(addrs)]})
            continue
        ra = next(iter(addrs))
        c, s = bss_where[key]
        bsz = _bss_size(c, s)
        if data_sec[1] <= ra and ra + bsz <= data_end:
            init_overlap = max(0, min(ra + bsz, init_end) - ra)
            if init_overlap > 0:
                rbytes = R.read(ra, init_overlap)
                if rbytes is None or len(rbytes) != init_overlap:
                    stats["skipped_unreadable"] += 1
                    storage_mismatches.append({"symbol": key[0], "object": key[1], "retail": f"{ra:08x}",
                                               "size": bsz, "kind": "unreadable retail slice for .bss symbol"})
                elif any(rbytes):
                    stats["storage_mismatch_ours_bss_retail_init"] += 1
                    storage_mismatches.append({"symbol": key[0], "object": key[1], "retail": f"{ra:08x}",
                                               "size": bsz, "kind": "ours .bss vs retail non-zero initialized"})
                else:
                    stats["bss_checked_zero"] += 1
            else:
                stats["bss_checked_zero"] += 1
        elif range_in_init(ra, bsz):
            rbytes = R.read(ra, bsz)
            if rbytes is None or len(rbytes) != bsz:
                stats["skipped_unreadable"] += 1
                storage_mismatches.append({"symbol": key[0], "object": key[1], "retail": f"{ra:08x}",
                                           "size": bsz, "kind": "unreadable retail slice for .bss symbol"})
            elif any(rbytes):
                stats["storage_mismatch_ours_bss_retail_init"] += 1
                storage_mismatches.append({"symbol": key[0], "object": key[1], "retail": f"{ra:08x}",
                                           "size": bsz, "kind": "ours .bss vs retail non-zero initialized"})
            else:
                stats["bss_checked_zero"] += 1
        else:
            stats["skipped_outside_data"] += 1
            storage_mismatches.append({"symbol": key[0], "object": key[1], "retail": f"{ra:08x}",
                                       "size": bsz, "kind": "pinned .bss extends outside data section"})

    for key, ra in sorted(pinned.items()):
        c, s = where[key]
        ext = safe_extent(key[1], c, s)
        if ext is None:
            continue
        size, rels = ext
        if size <= 0:
            continue
        ours = c.sections[s.section].data[s.value:s.value + size]
        if range_in_bss(ra, size):
            if any(ours) or rels:
                stats["storage_mismatch_ours_init_retail_bss"] += 1
                storage_mismatches.append({"symbol": key[0], "object": key[1], "retail": f"{ra:08x}",
                                           "size": size, "kind": "ours non-zero initialized vs retail .bss"})
            else:
                stats["zero_init_in_retail_bss"] += 1
            continue
        if not range_in_init(ra, size):
            if data_sec[1] <= ra and ra + size <= data_end and not any(ours) and not rels:
                init_overlap = max(0, min(ra + size, init_end) - ra)
                rbytes = R.read(ra, init_overlap) if init_overlap else b""
                if rbytes is not None and len(rbytes) == init_overlap and not any(rbytes):
                    stats["zero_init_in_retail_bss"] += 1
                    continue
            stats["skipped_outside_data"] += 1
            content.append({"symbol": key[0], "object": key[1], "retail": f"{ra:08x}", "size": size,
                            "reason": "pinned slice extends outside initialized data sections"})
            continue
        retail = R.read(ra, size)
        if retail is None or len(retail) != size:
            stats["skipped_unreadable"] += 1
            content.append({"symbol": key[0], "object": key[1], "retail": f"{ra:08x}", "size": size,
                            "reason": "unreadable or truncated retail slice"})
            continue
        stats["checked"] += 1
        stats["bytes"] += size
        refs, diff = classify(retail, ours, {o for o, _i, _a in rels})
        if diff:
            content.append({"symbol": key[0], "object": key[1], "retail": f"{ra:08x}", "size": size,
                            "content_bytes": diff})
            continue
        # Validate EVERY relocation even when retail == ours (catches addend-0 pointers vs retail NULL).
        rel_bad = False
        for o, si, add in rels:
            if o + 4 > size:
                rel_bad = True
                stats["references WRONG"] += 1
                content.append({"symbol": key[0], "object": key[1], "retail": f"{ra:08x}", "size": size,
                                "wrong_reference_at": o, "target": c.symbols[si].name, "reason": "reloc out of bounds"})
                continue
            rv = struct.unpack("<I", retail[o:o + 4])[0]
            tsym = c.symbols[si]
            name = tsym.name
            if tsym.storage == 3:
                targets = fn_retail_local.get((name, key[1])) or by_target_local.get((name, key[1]))
            else:
                targets = fn_retail_ext.get(name) or by_target_ext.get(name)
            if not targets:
                if rv == 0 or not in_image((rv - add) & 0xFFFFFFFF):
                    rel_bad = True
                    stats["references WRONG"] += 1
                    content.append({"symbol": key[0], "object": key[1], "retail": f"{ra:08x}", "size": size,
                                    "wrong_reference_at": o, "target": name,
                                    "reason": f"unpinned relocation points to NULL or outside image (0x{rv:08x})"})
                else:
                    stats["references into unpinned targets"] += 1
            elif any(rv == ((t + add) & 0xFFFFFFFF) for t in targets):
                stats["references right"] += 1
            else:
                rel_bad = True
                stats["references WRONG"] += 1
                content.append({"symbol": key[0], "object": key[1], "retail": f"{ra:08x}", "size": size,
                                "wrong_reference_at": o, "target": name})
        if not rel_bad:
            if retail == ours:
                stats["equal"] += 1
            else:
                stats["reference-only"] += 1
    return {"pinned": len(pinned), "stats": dict(stats), "content": content,
            "conflicts": conflicts, "storage_mismatches": storage_mismatches,
            "invalid_pins": invalid_pins, "decomp_non_matches": len(decomp_non_matches)}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--link", type=Path, default=decomp.ROOT / "local-data/link", help="a tools/link.py output folder")
    ap.add_argument("--json", type=Path)
    ap.add_argument("--allow-partial", action="store_true", help="allow checking an incomplete build/ object set")
    ap.add_argument("--strict-unpinned", action="store_true", help="fail if any data relocation targets an unpinned symbol")
    a = ap.parse_args()
    out = run(a.link.resolve(), allow_partial=a.allow_partial)
    s = out["stats"]
    print(f"{out['pinned']} pinned data symbols; {s.get('checked', 0)} initialised ones compared "
          f"({s.get('bytes', 0):,} bytes): {s.get('equal', 0)} equal, {s.get('reference-only', 0)} differing only in "
          f"references ({s.get('references right', 0)} right, {s.get('references WRONG', 0)} wrong, "
          f"{s.get('references into unpinned targets', 0)} into unpinned targets); "
          f"{len(out['content'])} content/ref errors, {len(out['conflicts'])} pin conflicts, "
          f"{len(out['storage_mismatches'])} storage mismatches, {len(out['invalid_pins'])} invalid pins")
    for x in out["content"][:40]:
        print(" ", x)
    for x in out["conflicts"][:20]:
        print("  conflict:", x)
    for x in out["storage_mismatches"][:20]:
        print("  storage mismatch:", x)
    for x in out["invalid_pins"][:20]:
        print("  invalid pin:", x)
    if a.json:
        a.json.write_text(json.dumps(out, indent=1) + "\n")
    problems = []
    if not a.allow_partial and out.get("decomp_non_matches", 0):
        problems.append(f"{out['decomp_non_matches']} non-matching function(s) in prerequisite decomp.check()")
    if not a.allow_partial and s.get("checked", 0) == 0:
        problems.append("0 initialised data symbols checked")
    if out["content"] or s.get("references WRONG", 0):
        problems.append(f"{len(out['content'])} content/ref error(s)")
    if out["conflicts"]:
        problems.append(f"{len(out['conflicts'])} conflict(s)")
    if out["storage_mismatches"]:
        problems.append(f"{len(out['storage_mismatches'])} storage mismatch(es)")
    if out["invalid_pins"]:
        problems.append(f"{len(out['invalid_pins'])} invalid pin address(es)")
    if s.get("skipped_outside_data", 0) or s.get("skipped_unreadable", 0):
        problems.append(f"{s.get('skipped_outside_data', 0)} outside-data / {s.get('skipped_unreadable', 0)} unreadable")
    if a.strict_unpinned and s.get("references into unpinned targets", 0):
        problems.append(f"{s['references into unpinned targets']} unpinned reference target(s)")
    if problems:
        raise SystemExit("datacontent failed: " + ", ".join(problems))


if __name__ == "__main__":
    main()
