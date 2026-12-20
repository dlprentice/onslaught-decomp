#!/usr/bin/env python3
"""Whole-executable difference inventory: every byte where a linked BEA.exe differs from the pinned retail specimen,
attributed to a root-cause class, so the remaining work for byte identity is one list.

    python3 tools/inventory.py [--link DIR] [--out DIR]

Reads this checkout's build/*.obj (run a check first) and the link in DIR (default local-data/link: BEA.exe, BEA.map,
link.log; run tools/link.py first). Writes OUT/inventory.json and OUT/INVENTORY.md (default local-data/inventory/).
Reads the pinned specimen at run time; writes nothing else.

Pairing (which retail bytes are which of our items): matched game functions (placemap's lookup); data symbols the
matched code implies, and every data symbol a matched function's DIR32 relocation reaches, sized exactly from our
COFF (one more level through those symbols' own relocations); library functions by their bytes with address-like
fields masked; the unwind funclets as one block of equal length; the EH tables through the handler stubs in that
block (mov eax, FuncInfo; jmp); and the remaining unnamed data and library code by 256-byte content chunks near the
displacement of the items around them.

Two views:
1. Bytes at the same address (what linkcmp counts): per section, every retail byte is equal, or it belongs to
   - a paired item at the same address whose bytes differ only in references to moved targets ("ref"), or in
     content ("content");
   - a paired item at another address ("displaced": it moved because something before it changed size), with its
     own bytes, compared at its own address: identical, ref-only or content;
   - an unpaired range: imports, header, padding, or "unpaired".
2. Root causes: the events that make the layout differ (per-object size differences in .text, .rdata, .data and
   .bss, items out of order inside an object, the library members, imports, the Rich header and header fields), each
   with bytes, items, the area and whether source can fix it. The .bss is compared per object: an object starts at
   its lowest retail operand point (a matched function's operand, or a paired library function's for library
   objects), and two neighbours that are neighbours in both images compare their spans.
"""
from __future__ import annotations

import argparse
import array
import bisect
import collections
import json
import re
import struct
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decomp  # noqa: E402
import linkcmp  # noqa: E402
import placemap  # noqa: E402
from binfmt import PeImage, REL_WIDTH, parse_coff  # noqa: E402

KIND_RANK = {2: 0, 3: 1, 4: 2}   # content < ref to an unpaired target < ref to a different target


def compare_coff_item(rr: bytes, oo: bytes, r: int, o: int, exact_relocs: list[tuple[int, int, int]],
                      translate, in_image) -> bytearray:
    """Per-byte comparison using exact COFF relocation spans [(offset, width, type)].
    Only bytes inside an actual COFF relocation may be classified as ref (1/3/4); any differing byte outside a
    relocation is unconditionally content (2) — never heuristically reclassified."""
    n = len(rr)
    mask = bytearray(n)
    if rr == oo:
        return mask
    rel_at: dict[int, tuple[int, int, int]] = {}
    for off, width, typ in exact_relocs:
        for b in range(off, min(off + width, n)):
            rel_at[b] = (off, width, typ)
    for i in range(n):
        if i < len(oo) and rr[i] == oo[i]:
            continue
        info = rel_at.get(i)
        if info is None:
            mask[i] = 2
            continue
        ro, width, typ = info
        if width == 4 and ro + 4 <= n and ro + 4 <= len(oo):
            vr = struct.unpack_from("<I", rr, ro)[0]
            vo = struct.unpack_from("<I", oo, ro)[0]
            if typ == 0x14:  # REL32
                sr = struct.unpack("<i", struct.pack("<I", vr))[0]
                so = struct.unpack("<i", struct.pack("<I", vo))[0]
                tr = (r + ro + 4 + sr) & 0xFFFFFFFF
                to = (o + ro + 4 + so) & 0xFFFFFFFF
            else:            # DIR32 / DIR32NB
                tr, to = vr, vo
            if in_image(tr) and in_image(to):
                t = translate(tr)
                if t == to:
                    mask[i] = 1
                elif t is None:
                    mask[i] = 3
                else:
                    mask[i] = 4
            else:
                mask[i] = 2
        else:
            mask[i] = 2
    return mask


def is_pure_alignment_gap(raw: bytes, max_len: int = 16) -> bool:
    """True iff an entire contiguous unpaired gap between adjacent paired code items is < max_len and purely
    alignment padding (0x90 NOP, 0xCC INT3, or 0x00 zero)."""
    return 0 < len(raw) < max_len and all(b in (0x90, 0xCC, 0x00) for b in raw)


def rich(img: PeImage) -> list[tuple[int, int, int]]:
    d = img.data
    pe = struct.unpack_from("<I", d, 0x3C)[0]
    end = d.find(b"Rich", 0x80, pe)
    if end < 0:
        return []
    key = struct.unpack_from("<I", d, end + 4)[0]
    start = next(i for i in range(0x80, end, 4) if struct.unpack_from("<I", d, i)[0] ^ key == 0x536E6144)
    out = []
    for i in range(start + 16, end, 8):
        cid, cnt = struct.unpack_from("<II", d, i)
        cid ^= key
        cnt ^= key
        out.append((cid >> 16, cid & 0xFFFF, cnt))
    return out


def next_after(starts: list[int], a: int, limit: int) -> int:
    k = bisect.bisect_right(starts, a)
    return min(starts[k], limit) if k < len(starts) else limit


def section_end(table: dict, a: int) -> int:
    for lo, hi in table.values():
        if lo <= a < hi:
            return hi
    return a


def masked(b: bytes) -> bytes:
    m = bytearray(b)
    for i in range(len(b) - 3):
        v = struct.unpack_from("<I", b, i)[0]
        if 0x400000 <= v < 0xA00000:
            m[i:i + 4] = b"\0\0\0\0"
    for i in range(len(b) - 4):
        if b[i] in (0xE8, 0xE9):
            m[i + 1:i + 5] = b"\0\0\0\0"
    return bytes(m)


def addr_mask(b: bytes) -> bytearray:
    m = bytearray(len(b))
    for i in range(len(b) - 3):
        if 0x400000 <= struct.unpack_from("<I", b, i)[0] < 0xA00000:
            m[i:i + 4] = b"\1\1\1\1"
    for i in range(len(b) - 4):
        if b[i] in (0xE8, 0xE9):
            m[i + 1:i + 5] = b"\1\1\1\1"
    return m


def tolerant_find(needle: bytes, hay: bytes, lo: int, hi: int) -> int:
    """First h in [lo, hi) where needle matches hay[h:] byte for byte, except where either side holds an
    address-like field or a call/jump displacement."""
    nm = addr_mask(needle)
    n = len(needle)
    first = next((i for i in range(n) if not nm[i]), None)
    if first is None:
        return -1
    for h in range(lo, min(hi, len(hay) - n + 1)):
        if hay[h + first] != needle[first]:
            continue
        seg = hay[h:h + n]
        if seg == needle:
            return h
        sm = addr_mask(seg)
        if all(nm[i] or sm[i] or seg[i] == needle[i] for i in range(n)):
            return h
    return -1


def reference_kind(vr: int, vo: int, r_site: int, o_site: int, translate, in_image) -> int:
    """One 4-byte window, retail value VR at R_SITE and ours VO at O_SITE, read as an absolute address and as a rel32
    displacement: 1 when the targets correspond (TRANSLATE maps retail to ours), 4 when the retail target is another
    paired item's, 3 when it is in the image but unpaired, 2 when neither reading is a reference into the image."""
    best = 2
    sr = struct.unpack("<i", struct.pack("<I", vr))[0]
    so = struct.unpack("<i", struct.pack("<I", vo))[0]
    for tr, to in ((vr, vo), ((r_site + 4 + sr) & 0xFFFFFFFF, (o_site + 4 + so) & 0xFFFFFFFF)):
        if in_image(tr) and in_image(to):
            t = translate(tr)
            if t == to:
                return 1
            if t is None:
                best = 3 if best == 2 else best
            else:
                best = 4
    return best


def object_spans(points, r_end: int, o_end: int) -> list[dict]:
    """POINTS: (retail address, our address, object). Each object starts at its lowest point on each side; its span
    runs to the next object's start (or the section end). Returns the objects whose spans differ, with "comparable"
    when the next object is the same in both images (a size difference) and not otherwise (order)."""
    first_r, first_o = {}, {}
    for rv, ov, ob in points:
        first_r[ob] = min(first_r.get(ob, rv), rv)
        first_o[ob] = min(first_o.get(ob, ov), ov)
    order_r = sorted(first_r, key=first_r.get)
    order_o = sorted(first_o, key=first_o.get)
    next_o = {x: y for x, y in zip(order_o, order_o[1:])}
    out = []
    for i, ob in enumerate(order_r):
        nxt = order_r[i + 1] if i + 1 < len(order_r) else None
        rs = (first_r[nxt] if nxt else r_end) - first_r[ob]
        no = next_o.get(ob)
        os_ = (first_o[no] if no else o_end) - first_o[ob]
        if os_ != rs:
            out.append({"object": ob, "retail": f"{first_r[ob]:08x}", "retail_span": rs, "our_span": os_,
                        "delta": os_ - rs, "next_retail": nxt, "next_ours": no, "comparable": no == nxt})
    return out


def validate_data_relocs(sec_, start: int, end: int) -> list[tuple[int, int, int]]:
    """Validate the ENTIRE relocation table of an initialized COFF data section first (rejecting unsupported
    relocation types, out-of-bounds relocations anywhere in the section including offset == len(sec_.data),
    and duplicate/overlapping relocations), then extract DIR32 relocations within [start, end) while rejecting
    any relocation straddling [start, end) boundaries."""
    sec_len = len(sec_.data)
    occupied: set[int] = set()
    out: list[tuple[int, int, int]] = []
    for o, i, t in sec_.relocs:
        if t != 6:
            raise ValueError(f"unsupported data relocation type {t:#x} at +0x{o:x} in {sec_.name}")
        if o < 0 or o + 4 > sec_len:
            raise ValueError(f"data relocation at +0x{o:x} exceeds section bounds ({sec_len} B) in {sec_.name}")
        span = range(o, o + 4)
        if any(b in occupied for b in span):
            raise ValueError(f"duplicate or overlapping data relocation at +0x{o:x} in {sec_.name}")
        occupied.update(span)
        if o < end and o + 4 > start:
            if o < start or o + 4 > end:
                raise ValueError(f"data relocation at +0x{o:x} straddles symbol bounds [{start:#x}, {end:#x}) in {sec_.name}")
            out.append((o - start, i, struct.unpack("<I", sec_.data[o:o + 4])[0]))
    return out


def coff_extent(c_, s_):
    """A COFF symbol's exact extent in its initialised section: (size to the next symbol or the section's end, its
    validated DIR32 relocations as (offset inside the symbol, symbol index, addend)); None for .bss or an empty section."""
    sec_ = c_.sections[s_.section]
    if sec_.name.startswith(".bss") or not getattr(sec_, "data", None):
        return None
    vals = sorted({x.value for x in c_.symbols.values() if x.section == s_.section and x.storage in (2, 3)
                   and not x.name.startswith(".")} | {len(sec_.data)})
    end = next((v for v in vals if v > s_.value), len(sec_.data))
    return end - s_.value, validate_data_relocs(sec_, s_.value, end)


ALIGNED_SECTIONS = (".rdata", ".data", ".rsrc")


def aligned_compare(R, C, rva_regions=()) -> dict:
    """What the data sections would compare like if .text had retail's size, so every later section started at its
    retail address: each of .rdata, .data and .rsrc compared at the same offset from its section start. Our aligned
    4-byte words that hold an address inside one of our data sections are first moved by that section's shift (our
    base to retail's), and so are the words in RVA_REGIONS (our (lo, hi) virtual address ranges: the import tables and
    the resource directory, which hold RVAs) that hold an RVA inside one of our data sections. A remaining difference
    is a code pointer (both words inside retail's .text: the code still moved), a data pointer (both inside the image)
    or content."""
    base = R.image_base
    rs = {s[0]: (s[1], max(s[2], s[4])) for s in R.sections}
    cs = {s[0]: (s[1], max(s[2], s[4])) for s in C.sections}
    shift = [(cs[n][0], cs[n][0] + cs[n][1], rs[n][0] - cs[n][0]) for n in ALIGNED_SECTIONS if n in rs and n in cs]
    text_lo, text_hi = rs[".text"][0], rs[".text"][0] + rs[".text"][1]
    image_hi = max(lo + n for lo, n in rs.values())
    our_hi = max(lo + n for lo, n in cs.values())

    def rebased(v: int, rva: bool) -> int:
        a = v + base if rva else v
        for lo, hi, d in shift:
            if lo <= a < hi:
                return v + d
        return v

    out = {}
    for name in ALIGNED_SECTIONS:
        if name not in rs or name not in cs:
            continue
        n = min(rs[name][1], cs[name][1])
        rb_, _m = linkcmp.loaded(R, rs[name][0], n)
        cb_, _m = linkcmp.loaded(C, cs[name][0], n)
        cats = collections.Counter()
        first = None
        for i in range(0, n, 4):
            rw, ow = bytes(rb_[i:i + 4]), bytes(cb_[i:i + 4])
            if rw == ow:
                cats["equal"] += len(rw)
                continue
            if len(rw) == 4:
                v = struct.unpack("<I", ow)[0]
                va = cs[name][0] + i
                in_rva = any(lo <= va < hi for lo, hi in rva_regions)
                w = rebased(v, True) if (in_rva and v < our_hi - base) else rebased(v, False)
                if struct.pack("<I", w & 0xFFFFFFFF) == rw:      # a pointer to the same item, once sections align
                    cats["equal"] += 4
                    continue
                vr = struct.unpack("<I", rw)[0]
                kind = ("code pointer" if text_lo <= vr < text_hi and text_lo <= w < text_hi else
                        "data pointer" if base <= vr < image_hi and base <= w < image_hi else "content")
            else:
                kind = "content"
            diff = sum(1 for x, y in zip(rw, ow) if x != y)
            if kind == "content" and first is None:
                first = rs[name][0] + i
            cats[kind] += diff
            cats["equal"] += len(rw) - diff
        out[name] = {"retail_bytes": rs[name][1], "our_bytes": cs[name][1], "compared": n,
                     "equal": cats["equal"], "code_pointer": cats["code pointer"],
                     "data_pointer": cats["data pointer"], "content": cats["content"],
                     "first_content_difference": f"{first:08x}" if first is not None else None}
    return out


OWNERS = [   # (class prefix, area, fixable from source?)
    (".text game: initializer funclets", "initializer set", "source; mixermap/texture ZERO_FVECTOR are a candidate concession"),
    (".text game: inline/ICF", "emission / ICF", "source (inline-ness, defining object), then ICF survivors follow"),
    (".text game: extra code", "placement + the rows' owners", "source (our helpers retail inlined or lacks)"),
    (".text game: missing code", "placement + the rows' owners", "source"),
    (".text game: function size", "placement + the rows' owners", "source (unmatched rows, COMDAT carries, padding)"),
    (".text game: large span", "placement", "source; listing truncated, inspect the event"),
    (".text game: own function out of order", "in-object order", "source (definition order, statics after first caller); net 0 when only order"),
    ("library: libcmt", "CRT identity", "not source: needs retail's exact LIBCMT build; else concession"),
    ("library: d3dx9", "library identity", "not source: d3dx9 build/version; pairing churn among similar codecs inflates abs"),
    ("library: nvtristrip", "NvTriStrip prebuilt library", "not source: prebuilt UT2003 lib (RemoveSmallStrips differs)"),
    ("library: dxerr9", "library identity", "not source"),
    ("missing objects", "missing objects", "source: write the missing objects"),
    (".rdata", "link data", "source (definition order of strings/constants/vtables per object); some follow code"),
    (".data (initialized)", "link data", "source"),
    (".bss object size: retail larger", "link data + missing objects", "source: missing statics/objects or unreferenced .bss placeholders"),
    (".bss object size: ours larger", "link data", "source: our declared .bss size or extra symbols"),
    (".bss object order", "link data", "source (link object order / .bss placement)"),
    (".bss", "link data", "source (PCH symbol-creation order rule); dynamic-init family has candidate concessions"),
    ("imports/IAT", "imports", "link inputs (import-lib member order); bounded open puzzle"),
    ("Rich header", "imports/objects", "derived: object and import counts (13x 0x0b, import pulls)"),
    ("header fields", "derived", "follows section sizes"),
    (".rsrc", "derived", "follows the .data/.bss extent; resource bytes equal when rebased"),
]


def owner_of(cls: str) -> tuple[str, str]:
    return next(((o, f) for k, o, f in OWNERS if cls.startswith(k)), ("?", "?"))


def verify_funclet_coff(coff, sec, act_off: int, f_sz: int, retail_va: int, ret_bytes: bytes,
                        expected_targets_fn) -> tuple[bool, list[tuple[int, int, int]] | str]:
    """Strictly verify a COFF .text$x unwind funclet against retail bytes.
    Validates relocation types (DIR32/REL32 only), bounds, non-overlap, resolved target identity,
    and exact equality of every non-relocated byte."""
    if act_off < 0 or f_sz <= 0 or act_off + f_sz > len(sec.data) or len(ret_bytes) != f_sz:
        return False, "size or bounds mismatch"
    our_bytes = sec.data[act_off:act_off + f_sz]
    f_rels: list[tuple[int, int, int]] = []
    fmask: set[int] = set()
    for ro, rsi, rt in sec.relocs:
        if not (act_off <= ro < act_off + f_sz):
            continue
        if rt not in (6, 0x14):
            return False, f"unsupported funclet relocation type {rt:#x} at +0x{ro - act_off:x}"
        rel_off = ro - act_off
        if rel_off + 4 > f_sz:
            return False, f"funclet relocation at +0x{rel_off:x} exceeds funclet size {f_sz}"
        span = range(rel_off, rel_off + 4)
        if any(b in fmask for b in span):
            return False, f"overlapping funclet relocation at +0x{rel_off:x}"
        if rsi not in coff.symbols:
            return False, f"invalid symbol index {rsi} at +0x{rel_off:x}"
        add = struct.unpack_from("<I", sec.data, ro)[0]
        raw = struct.unpack_from("<I", ret_bytes, rel_off)[0]
        if rt == 6:
            r_target = (raw - add) & 0xFFFFFFFF
        else:
            r_target = (retail_va + rel_off + 4 + raw - add) & 0xFFFFFFFF
        ok_t, reason = expected_targets_fn(coff, coff.symbols[rsi], r_target, retail_va, act_off)
        if not ok_t:
            return False, f"+0x{rel_off:x} {coff.symbols[rsi].name}: {reason}"
        fmask.update(span)
        f_rels.append((rel_off, 4, rt))
    if not all(our_bytes[j] == ret_bytes[j] or j in fmask for j in range(f_sz)):
        return False, "non-relocated funclet bytes differ"
    return True, f_rels


def verify_eh_stub_pair(r_stub: int, o_stub: int, r_sbytes: bytes, o_sbytes: bytes,
                        rb, cb, in_img, our_cxx_handlers: set[int], cxx_prologue: bytes | None) -> tuple[bool, int, int, tuple, tuple]:
    """Validate BOTH retail and candidate EH handler stubs (opcodes, positive ___CxxFrameHandler target,
    FuncInfo magic 0x19930520, maxState/nTryBlocks/nIPMapEntries, and UnwindMap toState + in-image actions)
    before crediting any EH stub."""
    if not our_cxx_handlers:
        return False, 0, 0, (), ()
    if len(r_sbytes) < 10 or len(o_sbytes) < 10:
        return False, 0, 0, (), ()
    if r_sbytes[0] != 0xB8 or r_sbytes[5] != 0xE9 or o_sbytes[0] != 0xB8 or o_sbytes[5] != 0xE9:
        return False, 0, 0, (), ()
    o_jmp = (o_stub + 10 + struct.unpack_from("<i", o_sbytes, 6)[0]) & 0xFFFFFFFF
    r_jmp = (r_stub + 10 + struct.unpack_from("<i", r_sbytes, 6)[0]) & 0xFFFFFFFF
    if o_jmp not in our_cxx_handlers:
        return False, 0, 0, (), ()
    if not in_img(r_jmp):
        return False, 0, 0, (), ()
    if cxx_prologue is not None and rb(r_jmp, len(cxx_prologue)) != cxx_prologue:
        return False, 0, 0, (), ()
    r_fi = struct.unpack_from("<I", r_sbytes, 1)[0]
    o_fi = struct.unpack_from("<I", o_sbytes, 1)[0]
    if not (in_img(r_fi) and in_img(o_fi)):
        return False, 0, 0, (), ()
    r_fi_raw = rb(r_fi, 28)
    o_fi_raw = cb(o_fi, 28)
    if len(r_fi_raw) < 28 or len(o_fi_raw) < 28:
        return False, 0, 0, (), ()
    ri_ = struct.unpack("<7I", r_fi_raw)
    oi_ = struct.unpack("<7I", o_fi_raw)
    if ri_[0] != 0x19930520 or oi_[0] != 0x19930520:
        return False, 0, 0, (), ()
    if ri_[1] != oi_[1] or ri_[3] != oi_[3] or ri_[5] != oi_[5]:
        return False, 0, 0, (), ()
    for k in range(ri_[1]):
        ru = rb(ri_[2] + 8 * k, 8)
        ou = cb(oi_[2] + 8 * k, 8)
        if len(ru) < 8 or len(ou) < 8:
            return False, 0, 0, (), ()
        r_to, r_act = struct.unpack("<iI", ru)
        o_to, o_act = struct.unpack("<iI", ou)
        if r_to != o_to or (r_act != 0) != (o_act != 0):
            return False, 0, 0, (), ()
        if r_act != 0 and not (in_img(r_act) and in_img(o_act)):
            return False, 0, 0, (), ()
    return True, r_fi, o_fi, ri_, oi_


def display_path(path: Path, root: Path) -> str:
    """A report-safe label for PATH without local absolute machine prefixes."""
    try:
        rel = path.resolve().relative_to(root.resolve()).as_posix()
        return rel or "."
    except ValueError:
        return path.name or "."


def run(linkdir: Path, out: Path) -> dict:
    decomp.require_inputs("SPECIMEN")
    CHECKOUT, LINKDIR, OUT = decomp.ROOT, linkdir, out
    OUT.mkdir(parents=True, exist_ok=True)

    R = PeImage(decomp.SPECIMEN, decomp.SPECIMEN_SHA256)
    C = PeImage(LINKDIR / "BEA.exe")
    BASE = R.image_base
    link_label = display_path(LINKDIR, CHECKOUT)
    report: dict = {"checkout": ".", "linkdir": link_label}


    def subprocess_head() -> str:
        return subprocess.run(["git", "-C", str(CHECKOUT), "log", "--oneline", "-1"], capture_output=True, text=True).stdout.strip()


    report["head"] = subprocess_head()


    def loaded_all(img: PeImage) -> tuple[bytearray, bytearray]:
        end = max(s[1] + max(s[2], s[4]) for s in img.sections)
        return linkcmp.loaded(img, BASE, end - BASE)


    RB, RM = loaded_all(R)
    CB, CM = loaded_all(C)
    if len(CB) < len(RB):
        CB += bytearray(len(RB) - len(CB))
        CM += bytearray(len(RB) - len(CM))
    RB[:R.sections[0][3]] = R.data[:R.sections[0][3]]          # the headers, as mapped at the image base
    CB[:C.sections[0][3]] = C.data[:C.sections[0][3]]
    RM[:R.sections[0][3]] = b"\1" * R.sections[0][3]
    CM[:C.sections[0][3]] = b"\1" * C.sections[0][3]


    def rb(a: int, n: int = 1) -> bytes:
        return bytes(RB[a - BASE:a - BASE + n])


    def cb(a: int, n: int = 1) -> bytes:
        i = a - BASE
        return bytes(CB[i:i + n]) if 0 <= i < len(CB) else b""


    # ---------------------------------------------------------------- Rich header
    # ---------------------------------------------------------------- pairing
    def map_publics() -> list[tuple[int, int, str, str, bool]]:
        """(section, address, name, object, inline) for every public in our map."""
        out = []
        for line in (LINKDIR / "BEA.map").read_text(errors="replace").splitlines():
            m = linkcmp.MAP_LINE.match(line)
            if m and m.group(1) != "0000":
                out.append((int(m.group(1), 16), int(m.group(4), 16), m.group(3), m.group(7) or "", bool(m.group(6))))
        return out


    def map_statics() -> list[tuple[int, int, str, str]]:
        """The map's static symbols section (file-local functions and data)."""
        out, on = [], False
        for line in (LINKDIR / "BEA.map").read_text(errors="replace").splitlines():
            if line.strip().startswith("Static symbols"):
                on = True
                continue
            if on:
                m = linkcmp.MAP_LINE.match(line)
                if m and m.group(1) != "0000":
                    out.append((int(m.group(1), 16), int(m.group(4), 16), m.group(3), m.group(7) or ""))
        return out


    objects = {}
    for src in sorted(list((CHECKOUT / "src").rglob("*.cpp")) + list((CHECKOUT / "src").rglob("*.c"))):
        obj = CHECKOUT / "build" / src.relative_to(CHECKOUT / "src").with_suffix(".obj")
        if obj.exists():
            objects[src] = obj
    results, checker = decomp.check(objects)
    object_of = {str(src.relative_to(CHECKOUT)): obj.name.lower() for src, obj in objects.items()}
    exp_code = {(r.symbol, object_of.get(r.source.split(":")[0])): r.address
                for r in results if r.symbol and r.status == "match"}
    attempted_syms = {(r.symbol, object_of.get(r.source.split(":")[0]))
                      for r in results if r.symbol}
    matched_retail_addrs = {r.address for r in results if r.status == "match"}
    implied = {k: next(iter(v)) for k, v in checker.discovered.items() if len(v) == 1}
    implied_ci = {k.lower(): v for k, v in implied.items() if ":" in k}
    retail_fn = decomp.retail_functions()
    rstarts = sorted(retail_fn)
    GAME_END = decomp.GAME_END
    FUNCLETS = min((a for a in rstarts if a >= GAME_END), default=R.sections[0][1] + R.sections[0][2])
    # Build exclusion intervals for ALL unmatched/failed retail game functions so they can NEVER be
    # re-credited as unindexed compiled code or inter-section alignment padding.
    excluded_game_ranges = [
        (a, a + f.size)
        for a, f in retail_fn.items()
        if a < decomp.IMPORT_THUNKS[0] and a not in matched_retail_addrs
    ] + [
        (r.address, r.address + (retail_fn[r.address].size if r.address in retail_fn else max(r.size, 1)))
        for r in results
        if r.status != "match" and r.address < decomp.IMPORT_THUNKS[0]
    ]

    def _overlaps_excluded_game(lo_: int, hi_: int) -> bool:
        return any(lo_ < ehi and elo < hi_ for elo, ehi in excluded_game_ranges)

    placed_for_checker: dict[str, int] = {}
    for (sym_, on_), addr_ in exp_code.items():
        placed_for_checker[sym_] = addr_
        if on_:
            placed_for_checker[f"{Path(on_).stem}:{sym_}"] = addr_
    pubs = map_publics()
    stats = map_statics()
    sect_of = {1: ".text", 2: ".rdata", 3: ".data"}
    rsec = {s[0]: (s[1], s[1] + s[2]) for s in R.sections}
    csec = {s[0]: (s[1], s[1] + s[2]) for s in C.sections}
    _coffs = {obj.name.lower(): parse_coff(obj) for obj in objects.values()}
    _fn_sec_map = {on: {sym: secnum for secnum, sym in decomp.function_sections(c_)} for on, c_ in _coffs.items()}
    pair_relocs: dict[tuple[int, int], list[tuple[int, int, int]]] = {}

    # code pairs: (retail start, our start, size, name, object, kind)
    code_by_name = placemap.unique_addresses(exp_code)
    code_pairs = []
    tail_pairs = []
    unindexed_game_pairs = []
    seen = set()
    seen_r_code = set()
    for sec, a, n, o, inl in sorted(pubs + [(s, a, n, o, False) for s, a, n, o in stats]):
        if sec != 1 or (n, o) in seen:
            continue
        seen.add((n, o))
        r = placemap.lookup(exp_code, n, o, code_by_name)
        if r is not None and r in retail_fn:
            fsize = retail_fn[r].size
            code_pairs.append((r, a, fsize, n, o, "game"))
            seen_r_code.add(r)
            c_ = _coffs.get(o.lower())
            secnum = _fn_sec_map.get(o.lower(), {}).get(n) if c_ else None
            if c_ is not None and secnum is not None:
                csec_obj = c_.sections[secnum]
                pair_relocs[(r, a)] = [
                    (off, REL_WIDTH.get(typ, 4), typ) for off, _si, typ in csec_obj.relocs if 0 <= off < fsize
                ]
                # Pair verified COFF COMDAT tails (switch jump tables, index tables, trailing NOP alignment)
                # directly from our compiled section.
                if len(csec_obj.data) > fsize and (r + fsize) not in seen_r_code:
                    tsize = len(csec_obj.data) - fsize
                    tail_rel = [(off - fsize, REL_WIDTH.get(typ, 4), typ)
                                for off, _si, typ in csec_obj.relocs if fsize <= off < len(csec_obj.data)]
                    tmask = set()
                    for ro, rw, _rt in tail_rel:
                        tmask.update(range(ro, ro + rw))
                    rtail = rb(r + fsize, tsize)
                    otail = csec_obj.data[fsize:]
                    if len(rtail) == tsize and all(rtail[i] == otail[i] or i in tmask for i in range(tsize)):
                        tail_pairs.append((r + fsize, a + fsize, tsize, f"{n}[tail]", o, "game_tail"))
                        pair_relocs[(r + fsize, a + fsize)] = tail_rel
                        seen_r_code.add(r + fsize)

    # Also verify every matched function's COFF COMDAT tail from decomp.check results (catches ICF-folded or
    # static-map entries whose surviving map object differed from the owning source object).
    _fn_ours = {(n, o.lower()): a_ for sec, a_, n, o, _i in pubs if sec == 1}
    for sec, a_, n, o in stats:
        if sec == 1:
            _fn_ours.setdefault((n, o.lower()), a_)
    _our_addr_by_retail = {p[0]: p[1] for p in code_pairs}
    for mr in results:
        if mr.status != "match" or mr.address >= decomp.IMPORT_THUNKS[0]:
            continue
        on_ = object_of.get(mr.source.split(":")[0])
        c_ = _coffs.get(on_) if on_ else None
        secnum = _fn_sec_map.get(on_, {}).get(mr.symbol) if c_ else None
        if c_ is None or secnum is None:
            continue
        csec_obj = c_.sections[secnum]
        fsize = retail_fn[mr.address].size if mr.address in retail_fn else len(csec_obj.data)
        oa_ = _fn_ours.get((mr.symbol, on_)) or _our_addr_by_retail.get(mr.address)
        if oa_ is None:
            continue
        if mr.address not in seen_r_code:
            code_pairs.append((mr.address, oa_, fsize, mr.symbol, on_, "game"))
            seen_r_code.add(mr.address)
            pair_relocs[(mr.address, oa_)] = [
                (off, REL_WIDTH.get(typ, 4), typ) for off, _si, typ in csec_obj.relocs if 0 <= off < fsize
            ]
        if len(csec_obj.data) > fsize and (mr.address + fsize) not in seen_r_code:
            tsize = len(csec_obj.data) - fsize
            tail_rel = [(off - fsize, REL_WIDTH.get(typ, 4), typ)
                        for off, _si, typ in csec_obj.relocs if fsize <= off < len(csec_obj.data)]
            tmask = set()
            for ro, rw, _rt in tail_rel:
                tmask.update(range(ro, ro + rw))
            rtail = rb(mr.address + fsize, tsize)
            otail = csec_obj.data[fsize:]
            if len(rtail) == tsize and all(rtail[i] == otail[i] or i in tmask for i in range(tsize)):
                tail_pairs.append((mr.address + fsize, oa_ + fsize, tsize, f"{mr.symbol}[tail]", on_, "game_tail"))
                pair_relocs[(mr.address + fsize, oa_ + fsize)] = tail_rel
                seen_r_code.add(mr.address + fsize)

    # Also verify unindexed compiled game functions in [0x401000, IMPORT_THUNKS[0]) omitted from
    # functions.tsv (specifically 0x00544700 ?con_buildlandscapecache@@YAXPAD@Z in DXLandscape.obj, referenced only
    # via function pointer in CONSOLE.RegisterCommand). Keeping functions.tsv's 5,482 denominator unchanged.
    _covered_game_text = bytearray(decomp.IMPORT_THUNKS[0] - rsec[".text"][0])
    # Mark every matched function and its verified COFF COMDAT section from decomp.check (including matched COMDATs
    # that /OPT:REF later discarded from BEA.map, such as GetBasisY/GetBasisZ/RemoveFromMap).
    _verified_fn_mask = bytearray(decomp.IMPORT_THUNKS[0] - rsec[".text"][0])
    _verified_tail_mask = bytearray(decomp.IMPORT_THUNKS[0] - rsec[".text"][0])
    g_base = rsec[".text"][0]
    for mr in results:
        if mr.status != "match" or mr.address >= decomp.IMPORT_THUNKS[0]:
            continue
        fsize = retail_fn[mr.address].size if mr.address in retail_fn else mr.size
        lo_ = mr.address - g_base
        hi_ = min(lo_ + fsize, len(_covered_game_text))
        _covered_game_text[lo_:hi_] = b"\1" * (hi_ - lo_)
        _verified_fn_mask[lo_:hi_] = b"\1" * (hi_ - lo_)
        if mr.size > fsize:
            t_hi = min(lo_ + mr.size, len(_covered_game_text))
            _covered_game_text[hi_:t_hi] = b"\1" * (t_hi - hi_)
            _verified_tail_mask[hi_:t_hi] = b"\1" * (t_hi - hi_)
    for pr_, _po_, psz_, _pn_, _pobj_, _pk_ in code_pairs + tail_pairs:
        if g_base <= pr_ < decomp.IMPORT_THUNKS[0]:
            lo_ = pr_ - g_base
            hi_ = min(lo_ + psz_, len(_covered_game_text))
            _covered_game_text[lo_:hi_] = b"\1" * (hi_ - lo_)
    # Explicitly subtract excluded/unmatched retail game ranges so an adjacent tail or pair can NEVER mask a failed function.
    for elo_, ehi_ in excluded_game_ranges:
        lo_e = max(elo_, g_base) - g_base
        hi_e = min(ehi_, decomp.IMPORT_THUNKS[0]) - g_base
        if lo_e < hi_e:
            _covered_game_text[lo_e:hi_e] = b"\0" * (hi_e - lo_e)
    # Match any remaining uncovered game .text gap against genuinely unannotated compiled game COFF sections
    # (never failed annotated functions or unmatched retail functions), validating relocations & discovery conflicts via decomp.Checker.
    _unannot_coff_fns = []
    for on_, c_ in _coffs.items():
        for secnum_, sym_ in decomp.function_sections(c_):
            if (sym_, on_) not in attempted_syms and (sym_, on_) in _fn_ours:
                _unannot_coff_fns.append((on_, c_, secnum_, sym_, _fn_ours[(sym_, on_)]))
    prev_conflicted_unidx = {k for k, v in checker.discovered.items() if len(v) > 1}
    g_i = 0
    while g_i < len(_covered_game_text):
        if _covered_game_text[g_i]:
            g_i += 1
            continue
        g_j = g_i
        while g_j < len(_covered_game_text) and not _covered_game_text[g_j]:
            g_j += 1
        g_va, g_len = g_base + g_i, g_j - g_i
        g_raw = rb(g_va, g_len)
        if not _overlaps_excluded_game(g_va, g_va + g_len) and not is_pure_alignment_gap(g_raw):
            for on_, c_, secnum_, sym_, oa_ in _unannot_coff_fns:
                sc_ = c_.sections[secnum_]
                if len(sc_.data) == g_len:
                    with checker.transaction(commit=False):
                        diff_, _notes_, rel_ok_ = checker.compare(c_, secnum_, g_va, placed_for_checker)
                        new_conflicted = {k for k, v in checker.discovered.items() if len(v) > 1} - prev_conflicted_unidx
                    if not diff_ and rel_ok_ and not new_conflicted:
                        rlist = [(off, REL_WIDTH.get(typ, 4), typ) for off, _si, typ in sc_.relocs]
                        unindexed_game_pairs.append((g_va, oa_, g_len, sym_, on_, "game_unindexed"))
                        pair_relocs[(g_va, oa_)] = rlist
                        _covered_game_text[g_i:g_j] = b"\1" * g_len
                        break
        g_i = g_j

    # Record complete game .text byte accounting over [0x401000 .. IMPORT_THUNKS[0])
    _gt_align = 0
    _gt_unexplained = 0
    g_i = 0
    while g_i < len(_covered_game_text):
        if _covered_game_text[g_i]:
            g_i += 1
            continue
        g_j = g_i
        while g_j < len(_covered_game_text) and not _covered_game_text[g_j]:
            g_j += 1
        g_va, g_len = g_base + g_i, g_j - g_i
        g_raw = rb(g_va, g_len)
        if not _overlaps_excluded_game(g_va, g_va + g_len) and is_pure_alignment_gap(g_raw):
            _gt_align += g_len
        else:
            _gt_unexplained += g_len
        g_i = g_j
    _gt_fn_bytes = _verified_fn_mask.count(1)
    _gt_tail_bytes = sum(1 for i in range(len(_covered_game_text)) if _verified_tail_mask[i] and not _verified_fn_mask[i])
    _gt_unindexed_bytes = sum(p[2] for p in unindexed_game_pairs)
    report["game_text_verification"] = {
        "range": [f"{g_base:08x}", f"{decomp.IMPORT_THUNKS[0]:08x}"],
        "total_bytes": len(_covered_game_text),
        "matched_function_bytes": _gt_fn_bytes,
        "comdat_tail_bytes": _gt_tail_bytes,
        "unindexed_verified_bytes": _gt_unindexed_bytes,
        "unindexed_symbols": [f"{p[0]:08x}:{p[3]}" for p in unindexed_game_pairs],
        "inter_section_alignment_bytes": _gt_align,
        "unexplained_bytes": _gt_unexplained,
    }
    # Verify and pair the 32 import thunks [0x55D5E0..0x55D6A0) directly against thunks.obj / import table
    thunk_pairs = []
    _our_thunks = {a_: n for sec, a_, n, o, _i in pubs if sec == 1 and o.lower() == "thunks.obj"}
    _our_thunk_by_imp = {}
    for a_ in _our_thunks:
        stub = cb(a_, 6)
        if len(stub) == 6 and stub[:2] == b"\xff\x25":
            slot = C.imports.get(struct.unpack("<I", stub[2:6])[0])
            if slot:
                _our_thunk_by_imp[slot.lower()] = (a_, _our_thunks[a_])
    for ta in range(decomp.IMPORT_THUNKS[0], decomp.IMPORT_THUNKS[1], 6):
        rstub = rb(ta, 6)
        if len(rstub) == 6 and rstub[:2] == b"\xff\x25":
            rslot = R.imports.get(struct.unpack("<I", rstub[2:6])[0])
            hit = _our_thunk_by_imp.get(rslot.lower()) if rslot else None
            if hit is not None:
                thunk_pairs.append((ta, hit[0], 6, hit[1], "thunks.obj", "thunk"))
                pair_relocs[(ta, hit[0])] = [(2, 4, 6)]

    # data pairs from the symbols the matched code implies; sizes run to the next known symbol on each side
    data_r = sorted({a for a in implied.values() if a >= rsec[".rdata"][0]})
    our_data = sorted((a, n, o) for sec, a, n, o, _i in pubs if sec in (2, 3)) + \
        sorted((a, n, o) for sec, a, n, o in stats if sec in (2, 3))
    our_data.sort()
    our_data_addr = {}
    for a, n, o in our_data:
        our_data_addr.setdefault(n, a)
    our_dstarts = sorted({a for a, _n, _o in our_data})


    data_pairs = []
    for n, r in implied.items():
        if r < rsec[".rdata"][0] or n not in our_data_addr:
            continue
        o = our_data_addr[n]
        rs = next_after(data_r, r, section_end(rsec, r)) - r
        os_ = next_after(our_dstarts, o, section_end(csec, o)) - o
        data_pairs.append((r, o, min(rs, os_), n, "", "data"))


    # library code: our library members' functions, paired by bytes with address-like fields masked
    our_code = sorted({(a, n, o) for sec, a, n, o, _i in pubs if sec == 1} |
                      {(a, n, o) for sec, a, n, o in stats if sec == 1})
    our_cstarts = sorted({a for a, _n, _o in our_code})
    game_objs = {obj.name.lower() for obj in objects.values()}
    c_text_end = csec[".text"][1]
    lib_r_lo = GAME_END
    lib_r_hi = min(a for a in rstarts if a >= GAME_END) if any(a >= GAME_END for a in rstarts) else rsec[".text"][1]
    retail_lib = bytes(rb(lib_r_lo, lib_r_hi - lib_r_lo))
    retail_lib_m = masked(retail_lib)
    lib_pairs, lib_unpaired = [], []
    paired_code_ours = {p[1] for p in code_pairs}
    cursor = 0
    done = set()
    for a, n, o in our_code:
        if a in done or a in paired_code_ours or o.lower() in game_objs or n.startswith("Unwind"):
            continue
        done.add(a)
        size = next_after(our_cstarts, a, c_text_end) - a
        if size <= 0:
            continue
        sig = masked(cb(a, size))
        key = sig[:min(len(sig), 48)]
        if len(key) < 6:
            lib_unpaired.append((a, size, n, o))
            continue
        hit = retail_lib_m.find(sig, cursor) if len(sig) <= 4096 else -1
        if hit < 0:
            hit = retail_lib_m.find(sig)
        if hit < 0 and size <= 2048:
            hit = tolerant_find(cb(a, size), retail_lib, cursor, cursor + 0x2000)
        if hit < 0:
            lib_unpaired.append((a, size, n, o))
            continue
        cursor = hit + size
        lib_pairs.append((lib_r_lo + hit, a, size, n, o, "library"))

    # Direct COFF .text$x verification & pairing for ALL 1,185 compiler unwind funclets + EH handler stubs + EH tables.
    # Rather than assuming a linear offset from fr[0], every game function's COFF DIR32 reference into .text$x is
    # followed through stub -> FuncInfo (0x19930520) -> UnwindMap -> funclet COFF section and verified byte-for-byte
    # against retail (handling out-of-order funclet pairs accurately). Remaining library funclets (NvTriStrip) are
    # verified directly from the extracted library .obj .text$x sections in LINKDIR/libmembers/nvtristrip/.
    funclet_pairs, funclet_unpaired = [], []
    eh_stub_pairs, eh_pairs = [], []
    fr = [a for a in rstarts if a >= GAME_END]
    fr_set = set(fr)
    tail_lo = max(csec[".text"][0], c_text_end - (rsec[".text"][1] - min(fr)) - 0x2000) if fr else c_text_end
    our_tail = cb(tail_lo, c_text_end - tail_lo)
    f0 = tolerant_find(rb(fr[0], retail_fn[fr[0]].size), our_tail, 0, len(our_tail)) if fr else -1
    funclet_block = None
    if f0 >= 0:
        our_f = tail_lo + f0
        funclet_block = {"retail": [f"{fr[0]:08x}", f"{rsec['.text'][1]:08x}"], "ours": [f"{our_f:08x}", f"{c_text_end:08x}"],
                         "retail_bytes": rsec[".text"][1] - fr[0], "our_bytes": c_text_end - our_f}

    def _in_img(v: int) -> bool:
        return BASE <= v < BASE + len(RB)

    seen_eh_r = set()
    seen_stub_r = set()
    verified_funclets: dict[int, tuple[int, int, str, str, list[tuple[int, int, int]]]] = {}  # r_act -> (o_act, sz, name, origin, rels)
    mismatched_funclets = []

    def _eh_add(r_: int, o_: int, n: int, what: str) -> None:
        if n > 0 and r_ not in seen_eh_r and _in_img(r_) and _in_img(o_):
            seen_eh_r.add(r_)
            eh_pairs.append((r_, o_, n, what, "", "eh"))

    our_cxx_handlers = {a_ for sec_, a_, n_, _o_, _i_ in pubs if sec_ == 1 and n_ == "___CxxFrameHandler"}
    cxx_prologue = cb(next(iter(sorted(our_cxx_handlers))), 16) if our_cxx_handlers else None
    if cxx_prologue is not None and len(cxx_prologue) < 16:
        cxx_prologue = None
    lib_retail_by_sym: dict[str, set[int]] = collections.defaultdict(set)
    for lp_r, _lp_o, _lp_sz, lp_n, _lp_obj, _lp_k in lib_pairs:
        lib_retail_by_sym[lp_n].add(lp_r)
    exp_code_by_sym: dict[str, set[int]] = collections.defaultdict(set)
    for (esym_, _eon_), eaddr_ in exp_code.items():
        exp_code_by_sym[esym_].add(eaddr_)
    # Load library COFFs (NvTriStrip .text$x) upfront so both ICF resolution and COFF-body verification see them.
    nv_coffs = {}
    libmembers_root = LINKDIR / "libmembers"
    nv_dirs = [p for p in libmembers_root.iterdir() if p.is_dir() and "nvtristrip" in p.name.lower()] if libmembers_root.is_dir() else []
    for folder in nv_dirs + [LINKDIR / "third-party"]:
        if folder.is_dir():
            for p in sorted(folder.glob("*.obj")):
                nv_coffs[p.name.lower()] = parse_coff(p)
    nv_fn_sec = {on: {sym: secnum for secnum, sym in decomp.function_sections(c_)} for on, c_ in nv_coffs.items()}
    # Build BEA.map ICF sibling & linked-VA -> retail-VA maps so ICF-folded COMDAT funclet targets verify genuinely.
    map_addr_syms: dict[int, set[str]] = collections.defaultdict(set)
    map_sym_addrs: dict[str, set[int]] = collections.defaultdict(set)
    for sec_, a_, n_, _o_, _i_ in pubs:
        if sec_ == 1:
            map_addr_syms[a_].add(n_)
            map_sym_addrs[n_].add(a_)
    our_va_to_retail: dict[int, set[int]] = collections.defaultdict(set)
    for pr_, po_, _psz_, _pn_, _po__, _pk_ in code_pairs + lib_pairs:
        our_va_to_retail[po_].add(pr_)
    # Index external COFF code definitions by symbol for direct body comparison of COMDAT helpers called only by funclets.
    coff_code_defs: dict[str, list[tuple]] = collections.defaultdict(list)
    for c_ in list(_coffs.values()) + list(nv_coffs.values()):
        for secnum_, sym_ in decomp.function_sections(c_):
            if any(s_.name == sym_ and s_.storage == 2 for s_ in c_.defined_in(secnum_)):
                coff_code_defs[sym_].append((c_, secnum_))
    funclet_discovered: dict[str, int] = {}
    mismatched_funclet_addrs: set[int] = set()
    eh_stubs_failed: list[str] = []
    eh_stubs_unpaired: list[str] = []
    used_coff_funclet_syms: set[tuple[str, int, str]] = set()

    def _expected_retail_for_sym(sym_name: str) -> set[int]:
        out_set: set[int] = set()
        out_set.update(exp_code_by_sym.get(sym_name, ()))
        if sym_name in implied:
            out_set.add(implied[sym_name])
        out_set.update(lib_retail_by_sym.get(sym_name, ()))
        if sym_name in decomp.PROVEN_LIBRARY_SYMBOLS:
            out_set.add(decomp.PROVEN_LIBRARY_SYMBOLS[sym_name])
        return out_set

    def _check_funclet_target(c_, sym_, r_target: int, retail_va: int, act_off: int) -> tuple[bool, str]:
        if not _in_img(r_target):
            return False, f"target 0x{r_target:08x} outside retail image"
        if sym_.section > 0 and sym_.name.startswith(("??_C@", "__real@")):
            lit_sec = c_.sections[sym_.section].data
            if sym_.value < 0 or sym_.value >= len(lit_sec):
                return False, f"literal offset {sym_.value:#x} out of bounds"
            want = lit_sec[sym_.value:]
            if rb(r_target, len(want)) == want:
                return True, ""
            return False, f"literal {sym_.name} at 0x{r_target:08x} differs"
        on_l = c_.path.name.lower()
        stem = c_.path.stem
        expected_set: set[int] = set()
        if sym_.storage == 3:
            if (sym_.name, on_l) in exp_code:
                expected_set.add(exp_code[(sym_.name, on_l)])
            lkey = f"{stem}:{sym_.name}"
            if lkey in implied:
                expected_set.add(implied[lkey])
            elif lkey.lower() in implied_ci:
                expected_set.add(implied_ci[lkey.lower()])
        else:
            expected_set.update(_expected_retail_for_sym(sym_.name))
            # Resolve ICF-folded COMDATs through BEA.map's exact our_va -> sibling / paired retail_va mapping.
            for o_va in map_sym_addrs.get(sym_.name, ()):
                expected_set.update(our_va_to_retail.get(o_va, ()))
                for sib in map_addr_syms.get(o_va, ()):
                    expected_set.update(_expected_retail_for_sym(sib))
            # If the target symbol's COFF definition is a pure 5-byte tail-jump thunk (`jmp rel32 inner_sym` + pad),
            # retail may jump directly to `inner_sym` instead of through the ICF thunk: allow `inner_sym`'s proven VA too.
            for dc_, dsec_ in coff_code_defs.get(sym_.name, ()):
                ddata = dc_.sections[dsec_].data
                drels = dc_.sections[dsec_].relocs
                if (len(ddata) >= 5 and ddata[0] == 0xE9
                        and all(b in (0x90, 0xCC) for b in ddata[5:])
                        and len(drels) == 1 and drels[0][0] == 1 and drels[0][2] == 0x14
                        and struct.unpack_from("<I", ddata, 1)[0] == 0):
                    inner_sym = dc_.symbols[drels[0][1]]
                    expected_set.update(_expected_retail_for_sym(inner_sym.name))
                    for o_va in map_sym_addrs.get(inner_sym.name, ()):
                        expected_set.update(our_va_to_retail.get(o_va, ()))
                        for sib in map_addr_syms.get(o_va, ()):
                            expected_set.update(_expected_retail_for_sym(sib))
        if expected_set:
            if r_target in expected_set:
                return True, ""
            want_s = ", ".join(f"0x{x:08x}" for x in sorted(expected_set)[:4])
            return False, f"lands at 0x{r_target:08x}, expected {want_s}"
        # Direct COFF code-body verification for unindexed helpers/destructors called only from funclets.
        if sym_.storage == 3:
            cands_def = [(c_, sym_.section)] if (sym_.section > 0 and c_.sections[sym_.section].code) else []
        else:
            cands_def = list(coff_code_defs.get(sym_.name, ()))
            if sym_.section > 0 and c_.sections[sym_.section].code and (c_, sym_.section) not in cands_def:
                cands_def.insert(0, (c_, sym_.section))
        for dc_, dsec_ in cands_def:
            with checker.transaction(commit=False):
                diff_, _notes_, rel_ok_ = checker.compare(dc_, dsec_, r_target, placed_for_checker)
                new_conflicted = {k for k, v in checker.discovered.items() if len(v) > 1} - prev_conflicted_unidx
            if not diff_ and rel_ok_ and not new_conflicted:
                fdisc_key = sym_.name if sym_.storage != 3 else f"{stem}:{sym_.name}"
                prev_r = funclet_discovered.get(fdisc_key)
                if prev_r is not None and prev_r != r_target:
                    return False, f"funclet target {fdisc_key} at 0x{r_target:08x} conflicts with 0x{prev_r:08x}"
                funclet_discovered[fdisc_key] = r_target
                return True, ""
        return False, f"unverified funclet target 0x{r_target:08x} for {sym_.name}"

    def _verify_eh_from_coff(c_, on_, fn_secnum, r_fn, o_fn, origin_tag):
        fn_sec = c_.sections[fn_secnum]
        for off, si, typ in fn_sec.relocs:
            if typ != 6:
                continue
            eh_sym = c_.symbols[si]
            if eh_sym.section <= 0 or c_.sections[eh_sym.section].name != ".text$x":
                continue
            stub_sec = c_.sections[eh_sym.section]
            add_ = struct.unpack_from("<I", fn_sec.data, off)[0]
            stub_off = eh_sym.value + add_
            r_stub = struct.unpack("<I", rb(r_fn + off, 4))[0]
            o_stub = struct.unpack("<I", cb(o_fn + off, 4))[0]
            if not (_in_img(r_stub) and _in_img(o_stub)):
                eh_stubs_failed.append(f"{on_}:{eh_sym.name} out-of-image stub r={r_stub:08x} o={o_stub:08x}")
                continue
            stub_len = len(stub_sec.data) - stub_off
            if stub_len < 10:
                eh_stubs_failed.append(f"{on_}:{eh_sym.name} stub too short ({stub_len} B)")
                continue
            r_sbytes, o_sbytes = rb(r_stub, stub_len), cb(o_stub, stub_len)
            stub_ok, r_fi, o_fi, ri_, oi_ = verify_eh_stub_pair(
                r_stub, o_stub, r_sbytes, o_sbytes, rb, cb, _in_img, our_cxx_handlers, cxx_prologue,
            )
            if not stub_ok:
                eh_stubs_failed.append(f"{on_}:{eh_sym.name} r={r_stub:08x} o={o_stub:08x} failed verify_eh_stub_pair")
                continue
            if r_stub not in seen_stub_r:
                seen_stub_r.add(r_stub)
                s_rels = [(ro - stub_off, REL_WIDTH.get(rt, 4), rt)
                          for ro, _rsi, rt in stub_sec.relocs if stub_off <= ro < stub_off + stub_len]
                eh_stub_pairs.append((r_stub, o_stub, stub_len, eh_sym.name, on_, "eh_stub"))
                pair_relocs[(r_stub, o_stub)] = s_rels
            _eh_add(r_fi, o_fi, 28, "FuncInfo")
            _eh_add(ri_[2], oi_[2], 8 * ri_[1], "UnwindMap")
            _eh_add(ri_[4], oi_[4], 20 * ri_[3], "TryBlockMap")
            _eh_add(ri_[6], oi_[6], 8 * ri_[5], "IPtoStateMap")
            for t in range(min(ri_[3], oi_[3])):
                rt = struct.unpack("<5I", rb(ri_[4] + 20 * t, 20))
                ot = struct.unpack("<5I", cb(oi_[4] + 20 * t, 20))
                _eh_add(rt[4], ot[4], 16 * rt[3], "HandlerArray")
            # Resolve COFF stub (at stub_off) -> COFF FuncInfo (.xdata$x) -> COFF UnwindMap -> COFF .text$x funclets
            fi_rel = next((rsi for ro, rsi, rt in stub_sec.relocs if ro == stub_off + 1 and rt == 6), None)
            um_rel_by_idx = {}
            if fi_rel is not None:
                fi_sym = c_.symbols[fi_rel]
                if fi_sym.section > 0:
                    fi_sec = c_.sections[fi_sym.section]
                    fi_off = fi_sym.value + struct.unpack_from("<I", stub_sec.data, stub_off + 1)[0]
                    um_rel = next((rsi for ro, rsi, rt in fi_sec.relocs if ro == fi_off + 8 and rt == 6), None)
                    if um_rel is not None:
                        um_sym = c_.symbols[um_rel]
                        if um_sym.section > 0:
                            um_sec = c_.sections[um_sym.section]
                            um_off = um_sym.value + struct.unpack_from("<I", fi_sec.data, fi_off + 8)[0]
                            for ro, rsi, rt in um_sec.relocs:
                                if rt == 6 and ro >= um_off and (ro - um_off) % 8 == 4:
                                    act_add = struct.unpack_from("<I", um_sec.data, ro)[0]
                                    um_rel_by_idx[(ro - um_off) // 8] = (c_.symbols[rsi], act_add)
            for k in range(min(ri_[1], oi_[1])):
                r_act = struct.unpack("<I", rb(ri_[2] + 8 * k + 4, 4))[0]
                o_act = struct.unpack("<I", cb(oi_[2] + 8 * k + 4, 4))[0]
                if r_act == 0 or o_act == 0:
                    continue
                if r_act in verified_funclets:
                    prev_o, prev_sz, prev_nm, _prev_orig, prev_rels = verified_funclets[r_act]
                    if o_act != prev_o:
                        cand_bytes = cb(o_act, prev_sz) if _in_img(o_act) else b""
                        ret_bytes = rb(r_act, prev_sz)
                        fmask = set()
                        for ro, rw, _rt in prev_rels:
                            fmask.update(range(ro, ro + rw))
                        if len(cand_bytes) != prev_sz or not all(cand_bytes[j] == ret_bytes[j] or j in fmask for j in range(prev_sz)):
                            mismatched_funclet_addrs.add(r_act)
                            mismatched_funclets.append(
                                f"{r_act:08x}:{prev_nm}({on_}): second linked candidate funclet at 0x{o_act:08x} differs (first 0x{prev_o:08x})"
                            )
                    continue
                entry = um_rel_by_idx.get(k)
                if entry is None:
                    continue
                act_sym, act_add = entry
                if act_sym.section <= 0:
                    continue
                act_sec = c_.sections[act_sym.section]
                act_off = act_sym.value + act_add
                f_sz = retail_fn[r_act].size if r_act in retail_fn else len(act_sec.data) - act_off
                ret_bytes = rb(r_act, f_sz)
                ok_f, res_f = verify_funclet_coff(c_, act_sec, act_off, f_sz, r_act, ret_bytes, _check_funclet_target)
                if ok_f:
                    # Also verify the linked candidate funclet bytes at o_act exist in-image and match modulo relocs!
                    cand_bytes = cb(o_act, f_sz) if _in_img(o_act) else b""
                    fmask = set()
                    for ro, rw, _rt in res_f:
                        fmask.update(range(ro, ro + rw))
                    if len(cand_bytes) != f_sz or not all(cand_bytes[j] == ret_bytes[j] or j in fmask for j in range(f_sz)):
                        mismatched_funclet_addrs.add(r_act)
                        mismatched_funclets.append(f"{r_act:08x}:{act_sym.name}({on_}): linked candidate funclet at 0x{o_act:08x} differs")
                    else:
                        verified_funclets[r_act] = (o_act, f_sz, act_sym.name, origin_tag, res_f)
                        used_coff_funclet_syms.add((on_, act_sym.section, act_sym.name))
                else:
                    mismatched_funclet_addrs.add(r_act)
                    mismatched_funclets.append(f"{r_act:08x}:{act_sym.name}({on_}): {res_f}")

    # 1. Game COFFs -> 1,163 game unwind funclets + 506 game EH stubs
    for r_fn, o_fn, _sz, sym_, obj_, _k in code_pairs:
        on_ = obj_.lower()
        c_ = _coffs.get(on_)
        secnum = _fn_sec_map.get(on_, {}).get(sym_) if c_ else None
        if c_ is not None and secnum is not None:
            _verify_eh_from_coff(c_, on_, secnum, r_fn, o_fn, "game")

    # 2. Library COFFs (NvTriStrip .text$x) -> remaining 22 NvTriStrip funclets + EH stubs
    for r_fn, o_fn, _sz, sym_, obj_, _k in lib_pairs:
        on_ = obj_.lower()
        c_ = nv_coffs.get(on_)
        secnum = nv_fn_sec.get(on_, {}).get(sym_) if c_ else None
        if c_ is not None and secnum is not None:
            _verify_eh_from_coff(c_, on_, secnum, r_fn, o_fn, "library:nvtristrip")

    # Any remaining library EH stubs & funclets in .text$x whose parent (e.g. RemoveSmallStrips) differed in body:
    # verify each remaining retail funclet (excluding any already-mismatched game funclets!) strictly 1-to-1 against
    # NvTriStrip COFF .text$x sections and real candidate UnwindMap actions (no positional fallback, shared symbol tracking).
    our_tail_start = min((p[1] for p in eh_stub_pairs), default=(tail_lo + f0 if f0 >= 0 else c_text_end))
    our_tail_raw = cb(our_tail_start, c_text_end - our_tail_start)
    remaining_for_nv = sorted((fr_set - set(verified_funclets)) - mismatched_funclet_addrs)
    if remaining_for_nv:
        nv_funclet_secs = []
        for on_, c_ in nv_coffs.items():
            for secnum_, sec_ in c_.sections.items():
                if sec_.name != ".text$x":
                    continue
                syms_ = sorted(
                    (s for s in c_.defined_in(secnum_) if not s.name.startswith(".")),
                    key=lambda s: s.value,
                )
                for idx_s, s_ in enumerate(syms_):
                    end_s = syms_[idx_s + 1].value if idx_s + 1 < len(syms_) else len(sec_.data)
                    if end_s > s_.value:
                        nv_funclet_secs.append((on_, secnum_, c_, sec_, s_, end_s - s_.value))
        our_tail_funclets = []
        for m in re.finditer(rb"\xb8....\xe9", our_tail_raw, re.S):
            si_ = m.start()
            o_fi = struct.unpack_from("<I", our_tail_raw, si_ + 1)[0]
            if not _in_img(o_fi) or struct.unpack("<I", cb(o_fi, 4))[0] != 0x19930520:
                continue
            oi_ = struct.unpack("<7I", cb(o_fi, 28))
            for k in range(oi_[1]):
                oa_ = struct.unpack("<I", cb(oi_[2] + 8 * k + 4, 4))[0]
                if oa_ and oa_ not in our_tail_funclets:
                    our_tail_funclets.append(oa_)
        used_o_acts = {v[0] for v in verified_funclets.values()}
        free_o_acts = [oa_ for oa_ in our_tail_funclets if oa_ not in used_o_acts]
        for r_act in remaining_for_nv:
            f_sz = retail_fn[r_act].size
            ret_bytes = rb(r_act, f_sz)
            matched_nv = None
            for on_, secnum_, c_, sec_, s_, slen_ in nv_funclet_secs:
                sym_id = (on_, secnum_, s_.name)
                if sym_id in used_coff_funclet_syms or slen_ < f_sz:
                    continue
                ok_f, res_f = verify_funclet_coff(c_, sec_, s_.value, f_sz, r_act, ret_bytes, _check_funclet_target)
                if not ok_f:
                    continue
                fmask = set()
                for ro, rw, _rt in res_f:
                    fmask.update(range(ro, ro + rw))
                oa_hit = next((oa_ for oa_ in free_o_acts
                               if len(cb(oa_, f_sz)) == f_sz and
                               all(cb(oa_, f_sz)[j] == ret_bytes[j] or j in fmask for j in range(f_sz))), None)
                if oa_hit is not None:
                    free_o_acts.remove(oa_hit)
                    used_coff_funclet_syms.add(sym_id)
                    matched_nv = (oa_hit, f_sz, s_.name, "library:nvtristrip", res_f)
                    break
            if matched_nv is not None:
                verified_funclets[r_act] = matched_nv
            else:
                funclet_unpaired.append(r_act)
    # Unconditionally sweep any remaining EH handler stubs in retail .text$x (e.g. NvTriStrip RemoveSmallStrips stub),
    # using full verify_eh_stub_pair (including handler jump, prologue, nIPMapEntries, and UnwindMap checks).
    if funclet_block:
        rf0 = fr[0]
        rblk = rb(rf0, rsec[".text"][1] - rf0)
        for m in re.finditer(rb"\xb8....\xe9", rblk, re.S):
            r_stub = rf0 + m.start()
            if r_stub in seen_stub_r:
                continue
            r_fi = struct.unpack_from("<I", rblk, m.start() + 1)[0]
            if not _in_img(r_fi) or struct.unpack("<I", rb(r_fi, 4))[0] != 0x19930520:
                continue
            r_sbytes = rb(r_stub, 10)
            if cxx_prologue is not None:
                r_jmp = (r_stub + 10 + struct.unpack_from("<i", r_sbytes, 6)[0]) & 0xFFFFFFFF
                if not _in_img(r_jmp) or rb(r_jmp, len(cxx_prologue)) != cxx_prologue:
                    continue
            ri_ = struct.unpack("<7I", rb(r_fi, 28))
            r_acts = [struct.unpack("<I", rb(ri_[2] + 8 * k + 4, 4))[0] for k in range(ri_[1])]
            want_o_acts = [verified_funclets[a][0] if a in verified_funclets else (0 if a == 0 else None) for a in r_acts]
            paired_stub = False
            for om in re.finditer(rb"\xb8....\xe9", our_tail_raw, re.S):
                o_stub = our_tail_start + om.start()
                o_sbytes = cb(o_stub, 10)
                stub_ok, r_fi2, o_fi2, ri2_, oi2_ = verify_eh_stub_pair(
                    r_stub, o_stub, r_sbytes, o_sbytes, rb, cb, _in_img, our_cxx_handlers, cxx_prologue,
                )
                if not stub_ok:
                    continue
                o_acts = [struct.unpack("<I", cb(oi2_[2] + 8 * k + 4, 4))[0] for k in range(oi2_[1])]
                if all(w is None or w == oa for w, oa in zip(want_o_acts, o_acts)):
                    seen_stub_r.add(r_stub)
                    eh_stub_pairs.append((r_stub, o_stub, 10, f"eh_stub@{r_stub:08x}", "nvtristrip", "eh_stub"))
                    pair_relocs[(r_stub, o_stub)] = [(1, 4, 6), (6, 4, 0x14)]
                    _eh_add(r_fi2, o_fi2, 28, "FuncInfo")
                    _eh_add(ri2_[2], oi2_[2], 8 * ri2_[1], "UnwindMap")
                    _eh_add(ri2_[4], oi2_[4], 20 * ri2_[3], "TryBlockMap")
                    _eh_add(ri2_[6], oi2_[6], 8 * ri2_[5], "IPtoStateMap")
                    for t in range(min(ri2_[3], oi2_[3])):
                        rt = struct.unpack("<5I", rb(ri2_[4] + 20 * t, 20))
                        ot = struct.unpack("<5I", cb(oi2_[4] + 20 * t, 20))
                        _eh_add(rt[4], ot[4], 16 * rt[3], "HandlerArray")
                    paired_stub = True
                    break
            if not paired_stub:
                eh_stubs_unpaired.append(f"0x{r_stub:08x}")

    for r_act in sorted(verified_funclets):
        o_act, f_sz, nm_, orig_, f_rels = verified_funclets[r_act]
        funclet_pairs.append((r_act, o_act, f_sz, nm_, orig_, "funclet"))
        pair_relocs[(r_act, o_act)] = f_rels
    report["funclet_verification"] = {
        "total": len(fr),
        "verified_game": sum(1 for a in fr if a in verified_funclets and verified_funclets[a][3] == "game"),
        "verified_library": sum(1 for a in fr if a in verified_funclets and verified_funclets[a][3] != "game"),
        "mismatched": len(mismatched_funclets),
        "unverified": len(fr) - sum(1 for a in fr if a in verified_funclets),
        "total_bytes": sum(retail_fn[a].size for a in fr),
        "verified_bytes": sum(retail_fn[a].size for a in fr if a in verified_funclets),
        "eh_stubs_verified": len(eh_stub_pairs),
        "eh_stubs_failed": len(eh_stubs_failed),
        "eh_stubs_unpaired": len(eh_stubs_unpaired),
        "eh_stubs_failed_list": eh_stubs_failed[:20],
        "eh_stubs_unpaired_list": eh_stubs_unpaired[:20],
        "mismatched_list": mismatched_funclets[:20],
    }

    # Multi-hop fixed-point COFF data pairing (including cross-object externs and full RTTI chains ??_R4..??_R0).
    init_end = rsec[".data"][0] + next(s_[4] for s_ in R.sections if s_[0] == ".data")
    _extent = coff_extent
    _by_name = collections.defaultdict(list)
    for on_, c_ in _coffs.items():
        for s_ in c_.symbols.values():
            if s_.section > 0 and s_.storage in (2, 3) and not s_.name.startswith("."):
                _by_name[s_.name].append((on_, c_, s_))

    def _resolve_coff_sym(name_: str, stor_: int, caller_on: str):
        cands = _by_name.get(name_, [])
        if stor_ == 3:
            cands = [x for x in cands if x[0] == caller_on]
        else:
            ext_c = [x for x in cands if x[2].storage == 2]
            cands = ext_c if ext_c else [x for x in cands if x[0] == caller_on]
        if len(cands) == 1:
            return cands[0]
        # Identical COMDAT data symbols (such as MSVC RTTI ??_R0..??_R4 and vtables ??_7) appear in many objects.
        if len(cands) > 1 and all(x[1].sections[x[2].section].comdat for x in cands):
            return next((x for x in cands if x[0] == caller_on), cands[0])
        return None

    _seen_r = set()
    _new = []
    _q = collections.deque()

    def _pin_reloc_data(on2: str, c2, s2, ra_: int, oa_: int) -> None:
        if ra_ in _seen_r or not (rsec[".rdata"][0] <= ra_ < init_end):
            return
        ext = _extent(c2, s2)
        if ext is None or ext[0] <= 0:
            return
        _seen_r.add(ra_)
        _new.append((ra_, oa_, ext[0], s2.name, on2, "data"))
        pair_relocs[(ra_, oa_)] = [(ro, 4, 6) for ro, _rsi, _add in ext[1]]
        _q.append((ra_, oa_, on2, c2, ext[1]))

    for on, c_ in _coffs.items():
        for secnum, symbol in decomp.function_sections(c_):
            r_ = exp_code.get((symbol, on))
            a_ = _fn_ours.get((symbol, on))
            if r_ is None or a_ is None:
                continue
            sd = c_.sections[secnum].data
            for off, si, typ in c_.sections[secnum].relocs:
                if typ != 6:
                    continue
                s_ = c_.symbols[si]
                res_ = (on, c_, s_) if s_.section > 0 else (_resolve_coff_sym(s_.name, s_.storage, on) if s_.section == 0 and s_.storage == 2 else None)
                if res_ is None or res_[1].sections[res_[2].section].code:
                    continue
                add_ = struct.unpack("<I", sd[off:off + 4])[0]
                ra_ = (struct.unpack("<I", rb(r_ + off, 4))[0] - add_) & 0xFFFFFFFF
                oa_ = (struct.unpack("<I", cb(a_ + off, 4))[0] - add_) & 0xFFFFFFFF
                _pin_reloc_data(res_[0], res_[1], res_[2], ra_, oa_)

    # Also seed from verified vtables and complete object locators (reaches ??_R4 -> ??_R3 -> ??_R2 -> ??_R1 -> ??_R0).
    # For /GR vtables (sym.value == 4), also pair the 4-byte COL pointer slot immediately preceding the vtable (r_ - 4).
    for n, r_ in implied.items():
        if n.startswith(("??_7", "??_R4")) and n in our_data_addr:
            res_ = _resolve_coff_sym(n, 2, "")
            if res_ is not None:
                oa_vt = our_data_addr[n]
                _pin_reloc_data(res_[0], res_[1], res_[2], r_, oa_vt)
                if n.startswith("??_7") and res_[2].value == 4 and (r_ - 4) not in _seen_r and rsec[".rdata"][0] <= r_ - 4 < init_end:
                    _seen_r.add(r_ - 4)
                    _new.append((r_ - 4, oa_vt - 4, 4, f"{n}[COL]", res_[0], "data"))
                    pair_relocs[(r_ - 4, oa_vt - 4)] = [(0, 4, 6)]

    while _q:
        ra_, oa_, on_, c_, rels = _q.popleft()
        for o, si, add_ in rels:
            s_ = c_.symbols[si]
            res_ = (on_, c_, s_) if s_.section > 0 else _resolve_coff_sym(s_.name, s_.storage, on_)
            if res_ is None or res_[1].sections[res_[2].section].code:
                continue
            rraw = rb(ra_ + o, 4)
            oraw = cb(oa_ + o, 4)
            if len(rraw) < 4 or len(oraw) < 4:
                continue
            rv = (struct.unpack("<I", rraw)[0] - add_) & 0xFFFFFFFF
            ov = (struct.unpack("<I", oraw)[0] - add_) & 0xFFFFFFFF
            _pin_reloc_data(res_[0], res_[1], res_[2], rv, ov)

    _exact = {p[0] for p in _new}
    data_pairs = [p for p in data_pairs if p[0] not in _exact] + _new     # exact COFF sizes replace span-sized pairs
    report["data_pairs_from_relocations"] = len(_new)
    pairs = sorted(code_pairs + tail_pairs + unindexed_game_pairs + thunk_pairs + data_pairs + lib_pairs + funclet_pairs + eh_stub_pairs + eh_pairs)
    pstarts = [p[0] for p in pairs]


    import array as _array
    _cover = None


    def _build_cover() -> None:
        """Per retail byte, the index of the pair that holds it: larger pairs first, so a smaller (more specific) pair
        inside a larger one wins."""
        nonlocal _cover
        _cover = _array.array("i", [-1]) * len(RB)
        for idx in sorted(range(len(pairs)), key=lambda i: -max(pairs[i][2], 1)):
            lo_ = pairs[idx][0] - BASE
            n_ = max(pairs[idx][2], 1)
            if 0 <= lo_ < len(RB):
                hi_ = min(lo_ + n_, len(RB))
                _cover[lo_:hi_] = _array.array("i", [idx]) * (hi_ - lo_)


    def item_of(r: int):
        """The pair whose retail range holds r."""
        if _cover is None:
            _build_cover()
        i = r - BASE
        if not 0 <= i < len(RB):
            return None
        k = _cover[i]
        return pairs[k] if k >= 0 else None


    def translate(r: int) -> int | None:
        p = item_of(r)
        return None if p is None else p[1] + (r - p[0])


    def in_image(v: int) -> bool:
        return BASE <= v < BASE + len(RB)


    def explain(r: int, o: int, i: int, n: int, mask: bytearray) -> int:
        """Classify the differing byte r+i by the 4-byte windows that cover it (see reference_kind); a window whose
        targets correspond marks its four bytes in MASK."""
        best = 2
        for j in range(max(0, i - 3), min(i, n - 4) + 1):
            vo = cb(o + j, 4)
            if len(vo) < 4:
                break
            k = reference_kind(struct.unpack("<I", rb(r + j, 4))[0], struct.unpack("<I", vo)[0], r + j, o + j,
                               translate, in_image)
            if k == 1:
                mask[j:j + 4] = b"\1\1\1\1"
                return 1
            best = k if KIND_RANK[k] > KIND_RANK[best] else best
        return best


    LABELS = ("identical", "ref", "content", "ref to unpaired target", "ref to a different target")


    def interpolated(a: int):
        """For a retail byte in no paired item: the displacement of the paired items on both sides, when they agree
        (or either, when the byte matches under it), as a one-byte pseudo pair."""
        k = bisect.bisect_right(pstarts, a) - 1
        prev = pairs[k] if k >= 0 else None
        nxt = pairs[k + 1] if k + 1 < len(pairs) else None
        deltas = []
        for q in (prev, nxt):
            if q is not None and section_end(rsec, q[0]) == section_end(rsec, a):
                deltas.append(q[1] - q[0])
        for dlt in dict.fromkeys(deltas):
            if RB[a - BASE] == (cb(a + dlt) or b"\0")[0]:
                return dlt, True
        return (deltas[0], False) if deltas and len(set(deltas)) == 1 else (None, False)


    def compare_item(r: int, o: int, n: int) -> bytearray:
        """Per byte of the item: 0 equal at its own address, 1 reference to a corresponding target, 3 reference to an
        unpaired target, 4 reference to a different target, 2 content. Uses exact COFF relocation spans whenever the item
        is COFF-backed so non-relocated bytes are never heuristically reclassified."""
        rr, oo = rb(r, n), cb(o, n)
        exact = pair_relocs.get((r, o))
        if exact is not None:
            return compare_coff_item(rr, oo, r, o, exact, translate, in_image)
        mask = bytearray(n)
        if rr == oo:
            return mask
        for i in range(n):
            if i >= len(oo) or rr[i] != oo[i]:
                if mask[i] != 1:
                    mask[i] = explain(r, o, i, n, mask)
        return mask


    def region_of(a: int) -> str:
        if rsec[".text"][0] <= a < rsec[".text"][1]:
            return "game code" if a < GAME_END else ("library code" if a < FUNCLETS else "unwind funclets")
        for nm, (lo, hi) in rsec.items():
            if lo <= a < hi:
                return nm
        return "?"


    init_end = rsec[".data"][0] + next(s_[4] for s_ in R.sections if s_[0] == ".data")


    # ---------------------------------------------------------------- v2: unnamed library data by content
    def rset(new: list) -> None:
        nonlocal pairs, pstarts, _cover
        pairs = sorted(pairs + new)
        pstarts = [p[0] for p in pairs]
        _cover = None


    # EH tables (FuncInfo, UnwindMap, TryBlockMap, IPtoStateMap, HandlerArray) were already paired directly from the
    # COFF-verified EH handler stubs above. Now pair unnamed library code/data chunks by content near neighbour shift.

    # unnamed data: maximal runs of retail .rdata and initialized .data bytes in no item, cut into chunks and found in our
    # image near the displacement of the paired items around them (exact first, then the tolerant compare)
    content_pairs = []
    for secname in (".text", ".rdata", ".data"):
        lo, hi = rsec[secname]
        if secname == ".data":
            hi = init_end
        if secname == ".text":
            lo, hi = GAME_END, FUNCLETS
        a = lo
        while a < hi:
            if item_of(a) is not None:
                a += 1
                continue
            b = a
            while b < hi and item_of(b) is None:
                b += 1
            run_lo, run_hi = a, b
            a = b
            dlt = None
            k = bisect.bisect_right(pstarts, run_lo) - 1
            guesses = []
            for q in (pairs[k] if k >= 0 else None, pairs[k + 1] if k + 1 < len(pairs) else None):
                if q is not None and section_end(rsec, q[0]) == section_end(rsec, run_lo):
                    guesses.append(q[1] - q[0])
            c = run_lo
            while c < run_hi:
                n = min(256, run_hi - c)
                chunk = rb(c, n)
                if chunk.count(0) == n:
                    c += n
                    continue
                hit = None
                for g in ([dlt] if dlt is not None else []) + guesses:
                    if cb(c + g, n) == chunk:
                        hit = c + g
                        break
                if hit is None:
                    am = addr_mask(chunk)
                    key_at = next((i for i in range(0, n - 12) if not any(am[i:i + 12]) and len(set(chunk[i:i + 12])) > 3), None)
                    if key_at is not None:
                        centre = c + (dlt if dlt is not None else (guesses[0] if guesses else 0)) - BASE
                        lo_s, hi_s = max(0, centre - 0x4000), min(len(CB), centre + 0x4000 + n)
                        key = chunk[key_at:key_at + 12]
                        for wlo, whi in ((lo_s, hi_s), (0, len(CB))):     # near the guess, then anywhere
                            hay = bytes(CB[wlo:whi])
                            pos = hay.find(key)
                            while pos >= 0 and hit is None:
                                cand = BASE + wlo + pos - key_at
                                seg = cb(cand, n)
                                sm = addr_mask(seg)
                                if len(seg) == n and all(am[i] or sm[i] or seg[i] == chunk[i] for i in range(n)):
                                    hit = cand
                                    break
                                pos = hay.find(key, pos + 1)
                            if hit is not None:
                                break
                if hit is not None:
                    dlt = hit - c
                    content_pairs.append((c, hit, n, f"content@{c:08x}", "", "content"))
                c += n
    rset(content_pairs)
    report["v2_pairs"] = {"eh": len(eh_pairs), "eh_bytes": sum(p[2] for p in eh_pairs),
                          "content_chunks": len(content_pairs), "content_bytes": sum(p[2] for p in content_pairs)}


    # ---------------------------------------------------------------- view 1: bytes at the same address
    pe = struct.unpack_from("<I", R.data, 0x3C)[0]
    hdr = linkcmp.header(R)
    ranges_known = []   # (lo, hi, label)
    iat = hdr["DataDirectory12"]
    ranges_known.append((BASE + iat[0], BASE + iat[0] + iat[1], "imports: IAT"))
    imp = hdr["DataDirectory1"]
    ranges_known.append((BASE + imp[0], BASE + imp[0] + imp[1], "imports: descriptors"))
    # the import name tables and hint/name strings follow the descriptors in .rdata
    ilt_lo = BASE + imp[0] + imp[1]
    names = []
    for dll, entries in linkcmp.import_table(R):
        pass
    d = BASE + imp[0]
    lo_names, hi_names = 1 << 40, 0
    while True:
        ilt, _t, _f, nrva, iatrva = struct.unpack("<IIIII", rb(d, 20))
        if not nrva:
            break
        lo_names, hi_names = min(lo_names, BASE + nrva, BASE + ilt), max(hi_names, BASE + nrva + 16)
        k = 0
        while True:
            e = struct.unpack("<I", rb(BASE + ilt + 4 * k, 4))[0]
            hi_names = max(hi_names, BASE + ilt + 4 * k + 4)
            if not e:
                break
            if not e & 0x80000000:
                s = R.cstr(BASE + e + 2)
                hi_names = max(hi_names, BASE + e + 2 + len(s) + 1 + 1)
            k += 1
        d += 20
    ranges_known.append((lo_names, hi_names, "imports: name tables and strings"))
    ranges_known.sort()

    # Precompute pure alignment gaps in .text and zero-padding gaps in .rdata/.data:
    # only an entire contiguous unpaired span < 16 B whose bytes are ALL alignment padding counts.
    pure_align_text: set[int] = set()
    t_lo, t_hi = rsec[".text"]
    ta = t_lo
    while ta < t_hi:
        if item_of(ta) is not None:
            ta += 1
            continue
        tb = ta
        while tb < t_hi and item_of(tb) is None:
            tb += 1
        if not _overlaps_excluded_game(ta, tb) and is_pure_alignment_gap(rb(ta, tb - ta)):
            pure_align_text.update(range(ta, tb))
        ta = tb

    # Also mark the 3 matched-but-/OPT:REF-discarded game COMDATs (which decomp.check verified byte-for-byte
    # against retail even though our link folded/discarded them from BEA.map).
    optref_verified_game_text: set[int] = set()
    for mr in results:
        if mr.status == "match" and mr.address < decomp.IMPORT_THUNKS[0]:
            for a_ in range(mr.address, min(mr.address + mr.size, decomp.IMPORT_THUNKS[0])):
                if item_of(a_) is None:
                    optref_verified_game_text.add(a_)

    # Map library membership for third-party library regions so prebuilt-library deltas (.text, .rdata, .data)
    # are attributed explicitly to their owning third-party library instead of left as generic "unpaired".
    member_lib_early: dict[str, str] = {}
    if (LINKDIR / "libmembers").exists():
        for lib in (LINKDIR / "libmembers").iterdir():
            if lib.is_dir():
                for f in lib.rglob("*.obj"):
                    member_lib_early[f.name.lower()] = lib.name
    if (LINKDIR / "third-party").exists():
        for f in (LINKDIR / "third-party").glob("*.obj"):
            member_lib_early[f.name.lower()] = "nvtristrip"
    lib_text_anchors = sorted((p[0], member_lib_early.get(p[4].lower(), p[4] or "library")) for p in lib_pairs)
    lib_text_starts = [x[0] for x in lib_text_anchors]

    def _third_party_lib_at_text(a_: int) -> str:
        k = bisect.bisect_right(lib_text_starts, a_) - 1
        return lib_text_anchors[k][1] if k >= 0 else "library"

    # Pin retail third-party library data boundaries explicitly (never dynamically shift downward when game items vanish):
    # .rdata library data begins immediately before CRT type_info vtable (0x5E5AA4 -> 0x5E5AA0); .data library data at 0x652000.
    r_lib_rdata_lo = RETAIL_LIB_RDATA_LO
    r_lib_data_lo = RETAIL_LIB_DATA_LO

    def _has_aligned_match(chunk: bytes, windows: list[tuple[int, bytes]], align_mod: int) -> bool:
        clen = len(chunk)
        for w_base, w_bytes in windows:
            start_off = (align_mod - (w_base & 3)) & 3
            for pos in range(start_off, len(w_bytes) - clen + 1, 4):
                if w_bytes[pos:pos + clen] == chunk:
                    return True
        return False

    # Pure zero alignment padding (< 16 B, all 0x00) and short adjacent game constants (<= 32 B between game data items
    # whose exact 4-byte-aligned sequence exists in the local neighborhood [est - 256 .. est + len + 256] of our section).
    pure_zero_data: set[int] = set()
    adj_game_data: set[int] = set()
    for sname_, s_lo_, s_hi_ in ((".rdata", rsec[".rdata"][0], r_lib_rdata_lo),
                                 (".data", rsec[".data"][0], r_lib_data_lo)):
        c_lo_, c_hi_ = csec[sname_]
        c_sec_bytes = bytes(CB[c_lo_ - BASE:min(c_hi_ - BASE, len(CB))])
        ga = s_lo_
        while ga < s_hi_:
            if item_of(ga) is not None or any(x <= ga < y for x, y, _l in ranges_known):
                ga += 1
                continue
            gb = ga
            while gb < s_hi_ and item_of(gb) is None and not any(x <= gb < y for x, y, _l in ranges_known):
                gb += 1
            raw_g = rb(ga, gb - ga)
            if 0 < len(raw_g) < 16 and all(b == 0 for b in raw_g):
                pure_zero_data.update(range(ga, gb))
            elif 0 < len(raw_g) <= 32:
                # Search ONLY at 4-byte-aligned positions within ±256 B of the neighboring paired items' displacement.
                k_nb = bisect.bisect_right(pstarts, ga) - 1
                nb_windows: list[tuple[int, bytes]] = []
                if k_nb >= 0 and s_lo_ <= pairs[k_nb][0] < s_hi_:
                    est = (ga + (pairs[k_nb][1] - pairs[k_nb][0])) - c_lo_
                    w_lo = max(0, est - 256)
                    w_hi = min(len(c_sec_bytes), est + len(raw_g) + 256)
                    if w_lo < w_hi:
                        nb_windows.append((c_lo_ + w_lo, c_sec_bytes[w_lo:w_hi]))
                if k_nb + 1 < len(pairs) and s_lo_ <= pairs[k_nb + 1][0] < s_hi_:
                    est = (ga + (pairs[k_nb + 1][1] - pairs[k_nb + 1][0])) - c_lo_
                    w_lo = max(0, est - 256)
                    w_hi = min(len(c_sec_bytes), est + len(raw_g) + 256)
                    if w_lo < w_hi:
                        nb_windows.append((c_lo_ + w_lo, c_sec_bytes[w_lo:w_hi]))
                if len(raw_g) >= 4 and _has_aligned_match(raw_g, nb_windows, ga & 3):
                    adj_game_data.update(range(ga, gb))
                elif nb_windows:
                    # Adjacent reordered scalar floats/ints within the same ±256 B local neighborhood (4-byte aligned).
                    for wa in range(ga & ~3, gb, 4):
                        wchunk = rb(wa, 4)
                        lo_w, hi_w = max(wa, ga), min(wa + 4, gb)
                        if all(b == 0 for b in wchunk):
                            pure_zero_data.update(range(lo_w, hi_w))
                        elif _has_aligned_match(wchunk, nb_windows, 0):
                            adj_game_data.update(range(lo_w, hi_w))
            ga = gb

    # Check resources early so per-section labels never hardcode rebased equality.
    res = linkcmp.compare_resources(linkcmp.resources(R), linkcmp.resources(C))

    per_section = {}
    detail_content = []
    unexplained_addrs: dict[str, list[int]] = collections.defaultdict(list)
    for name, va, vsize, _p, _rs in [("headers", BASE, R.sections[0][1] - BASE, 0, 0)] + list(R.sections):
        lo, hi = va, va + vsize
        cats = collections.Counter()
        i = lo
        k = bisect.bisect_right(pstarts, lo) - 1
        item_cache = {}
        # walk by items: equal bytes counted directly, differing bytes attributed to the enclosing pair or range
        diffs = [a for a in range(lo, hi) if RB[a - BASE] != CB[a - BASE] or not CM[a - BASE]]
        cats["equal"] = (hi - lo) - len(diffs)
        for a in diffs:
            p = item_of(a)
            if p is None:
                lab = next((l for x, y, l in ranges_known if x <= a < y), None)
                if lab is None and name in (".text", ".rdata", ".data") and not (name == ".data" and a >= va + _rs):
                    dlt, same = interpolated(a)
                    if dlt is not None:
                        region = region_of(a)
                        if same:
                            lab = f"between items, displaced: identical ({region})"
                        else:
                            tmp = bytearray(8)
                            lo4 = max(a - 3, BASE)
                            m = explain(lo4, lo4 + dlt, a - lo4, 8, tmp)
                            lab = f"between items, displaced: {LABELS[m]} ({region})"
                if lab is None:
                    if name == ".text" and a in optref_verified_game_text:
                        lab = "matched game COMDAT (/OPT:REF discarded in link)"
                    elif name == ".text" and a in pure_align_text:
                        lab = "padding (int3/nop/zero)"
                    elif name == ".text" and GAME_END <= a < FUNCLETS:
                        lab = f"third-party library delta (.text: {_third_party_lib_at_text(a)})"
                    elif name == ".rdata" and a >= r_lib_rdata_lo:
                        lab = "third-party library delta (.rdata)"
                    elif name == ".data" and r_lib_data_lo <= a < va + _rs:
                        lab = "third-party library delta (.data)"
                    elif name in (".rdata", ".data") and a in pure_zero_data:
                        lab = "padding (zero alignment)"
                    elif name in (".rdata", ".data") and a in adj_game_data:
                        lab = f"game data (reordered short constant/static in {name})"
                    elif name == ".data" and a >= va + _rs:
                        lab = ".bss (uninitialized; zero in both)" if not CB[a - BASE] else ".bss: ours nonzero"
                    elif name == ".rsrc":
                        lab = ("resources (section at another RVA; rebased image equal)"
                               if res["image_equal_rebased"] else "resources (section differs even rebased)")
                    elif name == "headers":
                        lab = "header"
                    else:
                        lab = f"unpaired ({region_of(a)})"
                        unexplained_addrs[name].append(a)
                cats[lab] += 1
                continue
            pr, po, size = p[:3]
            key = p[:2]
            if key not in item_cache:
                item_cache[key] = compare_item(pr, po, size)
            m = item_cache[key][a - pr]
            where = "same address" if po == pr else "displaced"
            cats[f"{where}: " + LABELS[m]] += 1
        per_section[name] = {"va": va, "bytes": vsize, "categories": dict(cats.most_common())}
        if name in (".text", ".rdata", ".data"):
            # Evaluate every displaced paired item in this section independently so coincidental same-VA equality cannot hide content diffs.
            for p in pairs:
                if lo <= p[0] < hi and p[:2] not in item_cache:
                    item_cache[p[:2]] = compare_item(p[0], p[1], p[2])
            for key, m in item_cache.items():
                content = m.count(2)
                if content:
                    p = next(x for x in pairs if x[:2] == key)
                    detail_content.append({"section": name, "retail": f"{p[0]:08x}", "ours": f"{p[1]:08x}", "size": p[2],
                                           "name": p[3], "kind": p[5], "content_bytes": content, "ref_bytes": m.count(1),
                                           "unpaired_ref_bytes": m.count(3)})
    report["same_address"] = per_section
    report["content_items"] = sorted(detail_content, key=lambda x: -x["content_bytes"])


    # ---------------------------------------------------------------- view 2: root causes
    classes: dict[str, dict] = {}


    def add(cls: str, nbytes: int, item: dict) -> None:
        c = classes.setdefault(cls, {"bytes": 0, "items": 0, "list": []})
        c["bytes"] += abs(nbytes)
        c["items"] += 1
        c["list"].append(item)


    # .text game code: placement events (offset changes between neighbouring chain functions), from tools/placemap.py
    pm = placemap.placement(LINKDIR, exp_code)
    inline_ours = {(n, o) for sec, a, n, o, i in pubs if sec == 1 and i}
    our_by_addr = collections.defaultdict(list)
    for a_, n, o in our_code:
        our_by_addr[a_].append((n, o))
    r2o = {p[0]: p[1] for p in code_pairs}
    r_inline = {p[0] for p in code_pairs if (p[3], p[4]) in inline_ours}
    paired_r = set(r2o)


    def rspan(a_: int) -> int:
        k = bisect.bisect_right(rstarts, a_)
        return (rstarts[k] - a_) if k < len(rstarts) else 0


    def ospan(a_: int) -> int:
        k = bisect.bisect_right(our_cstarts, a_)
        return (our_cstarts[k] - a_) if k < len(our_cstarts) else 0


    for e in pm["events"]:
        ra, rb_ = (int(x, 16) for x in e["retail"])
        oa, ob = (int(x, 16) for x in e["ours"])
        parts = []
        # ours: every address strictly between the two chain neighbours (one entry per address: folded names share it)
        for a_ in our_cstarts[bisect.bisect_right(our_cstarts, oa):bisect.bisect_left(our_cstarts, ob)]:
            names_ = our_by_addr[a_]
            rs_ = [placemap.lookup(exp_code, n, o, code_by_name) for n, o in names_]
            if any(r is not None and ra < r < rb_ for r in rs_):
                continue                                   # in this span on both sides
            n, o = names_[0]
            size = ospan(a_)
            r = next((r for r in rs_ if r is not None), None)
            if n.startswith("_$E"):
                kind = "initializer funclets (set and position)"
            elif r is not None and (n, o) not in inline_ours:
                kind = "own function out of order (moved in/out of this span)"
            elif r is not None:
                kind = "inline/ICF: emitted or kept in another object than retail's"
            else:
                kind = "extra code (no retail counterpart)"
            parts.append([kind, size, f"{n} ({o})", n.startswith("_$E") or r is None])
        # retail: every function strictly between, not placed in our span
        for a_ in rstarts[bisect.bisect_right(rstarts, ra):bisect.bisect_left(rstarts, rb_)]:
            o_ = r2o.get(a_)
            if o_ is not None and oa < o_ < ob:
                continue
            size = rspan(a_)
            nm = retail_fn[a_].name
            if o_ is not None and a_ in r_inline:
                kind = "inline/ICF: emitted or kept in another object than retail's"
            elif o_ is not None:
                kind = "own function out of order (moved in/out of this span)"
            else:
                kind = "missing code (retail item with no counterpart here)"
            parts.append([kind, -size, nm, o_ is None])
        # unnamed items of equal size on both sides cancel (initializer funclets, unannotated functions)
        pos = [x for x in parts if x[1] > 0 and x[3]]
        neg = [x for x in parts if x[1] < 0 and x[3]]
        for x in pos:
            y = next((y for y in neg if -y[1] == x[1]), None)
            if y is not None:
                neg.remove(y)
                parts.remove(x)
                parts.remove(y)
        listed = sum(x[1] for x in parts)
        if e["step"] - listed:
            parts.append(["function size or alignment padding in the span", e["step"] - listed,
                          f"{e['after']} .. {e['before']}", False])
        for kind, size, what, _u in parts:
            add(".text game: " + kind, size, {"at_retail": e["retail"][0], "object": e["object"], "bytes": size,
                                              "what": what})
    report["misplaced_functions"] = pm["misplaced"]

    # library code: per library, the region sizes and the members we could not pair by bytes
    member_lib = {}
    for lib in (LINKDIR / "libmembers").iterdir() if (LINKDIR / "libmembers").exists() else []:
        for f in lib.rglob("*.obj"):
            member_lib[f.name.lower()] = lib.name
    for f in (LINKDIR / "third-party").glob("*.obj") if (LINKDIR / "third-party").exists() else []:
        member_lib[f.name.lower()] = "nvtristrip (third-party objects)"
    lib_ours_lo = min((p[1] for p in lib_pairs), default=0)
    our_funclet_lo = funclet_pairs[0][1] if funclet_pairs else c_text_end
    report["library_region"] = {"retail": [f"{lib_r_lo:08x}", f"{FUNCLETS:08x}"], "retail_bytes": FUNCLETS - lib_r_lo,
                                "funclet_block": funclet_block}
    # library members keep retail's order: compare each span between consecutive paired functions (on the longest run
    # that is in order on both sides): a size step, or at equal size the content of the span
    lp = sorted(lib_pairs, key=lambda p: p[1])
    lchain = [lp[i] for i in placemap.chain([(p[1], p[0], p[3]) for p in lp])]   # increasing in ours and in retail
    lchain.sort(key=lambda p: p[1])
    game_end_ours = lchain[0][1] - (lchain[0][0] - lib_r_lo) if lchain else 0
    for x, y in zip(lchain, lchain[1:]):
        rs, os_ = y[0] - x[0], y[1] - x[1]
        lib = member_lib.get(x[4].lower(), x[4] or "other")
        if os_ != rs:
            add(f"library: {lib}: span size differs", os_ - rs,
                {"after": x[3], "before": y[3], "retail": f"{x[0]:08x}", "ours": f"{x[1]:08x}", "retail_span": rs,
                 "our_span": os_, "step": os_ - rs})
        else:
            m = compare_item(x[0], x[1], rs)
            if m.count(2):
                add(f"library: {lib}: same span size, content differs", m.count(2),
                    {"after": x[3], "before": y[3], "retail": f"{x[0]:08x}", "content": m.count(2), "ref": m.count(1),
                     "unpaired_ref": m.count(3), "other_target": m.count(4)})
    if lchain:
        last = lchain[-1]
        rs, os_ = FUNCLETS - last[0], our_funclet_lo - last[1]
        if rs != os_:
            add(f"library: {member_lib.get(last[4].lower(), last[4] or 'other')}: span size differs", os_ - rs,
                {"after": last[3], "before": "(funclet block)", "retail_span": rs, "our_span": os_, "step": os_ - rs})
    report["library_region"]["ours"] = [f"{lchain[0][1] - (lchain[0][0] - lib_r_lo):08x}" if lchain else None,
                                        f"{our_funclet_lo:08x}"]
    for a_, size, n, o in lib_unpaired:
        if o.lower() in ("provisional.obj", "aliases.obj"):
            add("missing objects: provisional stand-in code (linklib/provisional.obj)", 0,
                {"ours": f"{a_:08x}", "name": n})

    # data sections: offset changes between neighbouring paired symbols (in retail order), charged to the symbol before
    obj_of_data = {}
    for sec, a, n, o, _i in pubs:
        if sec in (2, 3):
            obj_of_data.setdefault(n, o)
    for sec, a, n, o in stats:
        if sec in (2, 3):
            obj_of_data.setdefault(n, o)
    for secname in (".rdata", ".data"):
        lo, hi = rsec[secname]
        dp = sorted(p for p in data_pairs if lo <= p[0] < hi)
        # the longest run in our order too, as in placemap; the rest are out of order
        chain_idx = placemap.chain([(p[0], p[1], p[3]) for p in dp])
        on = [dp[i] for i in chain_idx]
        for a_, b_ in zip(on, on[1:]):
            step = (b_[1] - b_[0]) - (a_[1] - a_[0])
            if step:
                part = secname if secname == ".rdata" else (".data (initialized)" if a_[0] < init_end else ".bss")
                add(f"{part}: order churn (offset change between neighbouring symbols)", step,
                    {"after": a_[3], "object": obj_of_data.get(a_[3], "?"), "before": b_[3],
                     "retail": f"{a_[0]:08x}", "step": step})
        for i in set(range(len(dp))) - set(chain_idx):
            part = secname if secname == ".rdata" else (".data (initialized)" if dp[i][0] < init_end else ".bss")
            add(f"{part}: symbol out of retail's order", 0, {"name": dp[i][3], "object": obj_of_data.get(dp[i][3], "?"),
                                                            "retail": f"{dp[i][0]:08x}", "ours": f"{dp[i][1]:08x}"})
    # .bss extent: each retail symbol the matched code pins owns the slot up to the next pinned symbol; our counterpart's
    # size (to our next symbol) leaves the retail storage beside it with no counterpart of ours; our .bss symbols with no
    # retail pin are the other side. Order does not change these sums; it only moves items (the churn class above).
    contrib = {}
    for line in (LINKDIR / "BEA.map").read_text(errors="replace").splitlines()[:60]:
        m_ = re.match(r"^\s*0003:([0-9a-f]{8})\s+([0-9a-f]{8})H\s+(\S+)", line)
        if m_:
            contrib[m_.group(3)] = (int(m_.group(1), 16), int(m_.group(2), 16))
    our_bss_lo = csec[".data"][0] + contrib[".bss"][0]
    our_bss_hi = our_bss_lo + contrib[".bss"][1]
    r_data_hi = rsec[".data"][1]
    bss_p = sorted((p[0], p[1], p[3]) for p in data_pairs if our_bss_lo <= p[1] < our_bss_hi)
    our3 = sorted({a for a, _n, _o in our_data if csec[".data"][0] <= a < csec[".data"][1]} | {our_bss_hi})
    first = min(bss_p, key=lambda x: x[1])
    retail_bss_lo = first[0] - (first[1] - our_bss_lo)
    rpins = sorted({p[0] for p in data_pairs if p[0] >= retail_bss_lo})
    # v3: per-object .bss extents (pinned-to-pinned slots cross displaced blocks; C, 2026-10-15). Points: every DIR32
    # operand of a matched game function into .bss (retail address = retail operand - addend; a static belongs to the
    # referencing object, a public to the map's), and every 4-byte window of a paired library function where both values
    # fall in .bss (owner: our map's object at our value). An object starts at its lowest retail point; its span runs to
    # the next object's start. Two neighbours that are neighbours in ours too compare their spans (a size difference);
    # otherwise the difference is order.
    pts = []
    our_bss_syms = sorted((a_, o) for a_, n, o in our_data if our_bss_lo <= a_ < our_bss_hi)
    our_bss_starts = [x[0] for x in our_bss_syms]
    code_addr = {(n, o.lower()): a_ for sec, a_, n, o, _i in pubs if sec == 1}
    for sec, a_, n, o in stats:
        if sec == 1:
            code_addr.setdefault((n, o.lower()), a_)
    for src, obj in objects.items():
        on = obj.name.lower()
        c_ = _coffs[on]
        for secnum, symbol in decomp.function_sections(c_):
            r = exp_code.get((symbol, on))
            a_ = code_addr.get((symbol, on))
            if r is None or a_ is None:
                continue
            sdata = c_.sections[secnum].data
            for off, si, typ in c_.sections[secnum].relocs:
                if typ != 6:
                    continue
                s_ = c_.symbols[si]
                rv = struct.unpack("<I", rb(r + off, 4))[0]
                if not retail_bss_lo <= rv < r_data_hi:
                    continue
                ov = struct.unpack("<I", cb(a_ + off, 4))[0]
                if not our_bss_lo <= ov < our_bss_hi:
                    continue
                owner_ = on if s_.storage == 3 else obj_of_data.get(s_.name, "?").lower()
                pts.append((rv, ov, owner_))
    for r_, o_, n_, nm, ob, _k in lib_pairs:
        rr, oo = rb(r_, n_), cb(o_, n_)
        for i in range(n_ - 3):
            rv = struct.unpack_from("<I", rr, i)[0]; ov = struct.unpack_from("<I", oo, i)[0]
            if retail_bss_lo <= rv < r_data_hi and our_bss_lo <= ov < our_bss_hi:
                k = bisect.bisect_right(our_bss_starts, ov) - 1
                if k >= 0:
                    own = (our_bss_syms[k][1] or "?").lower()
                    if own not in game_objs and own != "provisional.obj":   # windows are not exact operands: library
                        pts.append((rv, ov, own))                           # points only own library .bss
    spans = object_spans(pts, r_data_hi, our_bss_hi)
    size_net = order_net = 0
    for x in spans:
        if x["comparable"]:
            size_net += x["delta"]
            add(".bss object size: " + ("retail larger" if x["delta"] < 0 else "ours larger"), x["delta"],
                {"object": x["object"], "retail": x["retail"], "retail_span": x["retail_span"], "our_span": x["our_span"],
                 "bytes": x["delta"]})
        else:
            order_net += x["delta"]
            add(".bss object order (span not comparable: next object differs)", x["delta"],
                {"object": x["object"], "retail": x["retail"], "next_retail": x["next_retail"], "next_ours": x["next_ours"],
                 "bytes": x["delta"]})
    bss_objects = spans
    first_r = {}
    first_o = {}
    for rv, ov, ob in pts:
        first_r[ob] = min(first_r.get(ob, rv), rv)
        first_o[ob] = min(first_o.get(ob, ov), ov)
    order_r = sorted(first_r, key=first_r.get)
    order_o = sorted(first_o, key=first_o.get)
    head_r = (first_r[order_r[0]] - retail_bss_lo) if order_r else 0
    head_o = (first_o[order_o[0]] - our_bss_lo) if order_o else 0
    report["bss_split"] = {"retail_bss": [f"{retail_bss_lo:08x}", f"{r_data_hi:08x}"], "retail_bytes": r_data_hi - retail_bss_lo,
                           "our_bss": [f"{our_bss_lo:08x}", f"{our_bss_hi:08x}"], "our_bytes": our_bss_hi - our_bss_lo,
                           "difference": (our_bss_hi - our_bss_lo) - (r_data_hi - retail_bss_lo),
                           "objects": len(order_r), "points": len(pts), "size_net": size_net, "order_net": order_net,
                           "head": [head_r, head_o], "per_object": bss_objects,
                           "note": "retail .bss start estimated from the first pinned symbol's offset in ours; per-object "
                                   "spans from code operands (game) and library-function operands (library)"}

    dsz_r = next(s_[2] for s_ in R.sections if s_[0] == ".data")
    dsz_c = next(s_[2] for s_ in C.sections if s_[0] == ".data")
    report["data_extent"] = {"retail_vsize": dsz_r, "our_vsize": dsz_c, "difference": dsz_c - dsz_r,
                             "retail_initialized_end": f"{init_end:08x}"}

    # imports
    ri, ci = linkcmp.import_table(R), linkcmp.import_table(C)
    imps = linkcmp.compare_imports(ri, ci)
    for d in imps["dlls"]:
        if not d.get("present"):
            add("imports/IAT", 0, {"dll": d["dll"], "missing": True})
            continue
        if not (d["names_in_order"] and d["hints"]):
            add("imports/IAT: entry order or hints differ", 0, {"dll": d["dll"], "entries": d["entries"],
                                                                "names_in_order": d["names_in_order"], "hints": d["hints"]})
    hc = linkcmp.header(C)
    add("imports/IAT: directory size", hc["DataDirectory12"][1] - hdr["DataDirectory12"][1],
        {"retail": hdr["DataDirectory12"], "ours": hc["DataDirectory12"]})
    report["imports"] = imps

    # Rich header
    rr_, rc_ = rich(R), rich(C)
    cr, cc = collections.Counter({(a, b): n for a, b, n in rr_}), collections.Counter({(a, b): n for a, b, n in rc_})
    for k in sorted(set(cr) | set(cc)):
        if cr[k] != cc[k]:
            add("Rich header", 8, {"comp_id": f"{k[0]:#x}/{k[1]}", "retail": cr[k], "ours": cc[k]})
    report["rich"] = {"retail": rr_, "ours": rc_}

    # header fields (all derive from the layout)
    for k in hdr:
        if k != "TimeDateStamp" and hdr[k] != hc[k]:
            add("header fields (derived from section sizes and addresses)", 4, {"field": k, "retail": hdr[k], "ours": hc[k]})

    # resources (already computed above for conditional labeling)
    report["resources"] = res
    _imp = hc["DataDirectory1"]
    _iat = hc["DataDirectory12"]
    _rsrc = hc["DataDirectory2"]
    _rd = next(s_ for s_ in C.sections if s_[0] == ".rdata")
    report["aligned"] = aligned_compare(R, C, [(BASE + _iat[0], BASE + _iat[0] + _iat[1]),
                                               (BASE + _imp[0], _rd[1] + max(_rd[2], _rd[4])),
                                               (BASE + _rsrc[0], BASE + _rsrc[0] + _rsrc[1])])
    add(".rsrc: whole section at another address (derived from the .data/.bss extent)", 0,
        {"retail_rva": hdr["DataDirectory2"][0], "our_rva": hc["DataDirectory2"][0], **res})

    report["library_pairs"] = [[f"{p[0]:08x}", f"{p[1]:08x}", p[2], p[3], p[4]] for p in lib_pairs]
    report["root_causes"] = {k: {"bytes": v["bytes"], "items": v["items"], "list": v["list"]} for k, v in
                             sorted(classes.items(), key=lambda kv: -kv[1]["bytes"])}
    report["pairs"] = {"code": len(code_pairs), "data": len(data_pairs), "library": len(lib_pairs),
                       "library_unpaired_ours": len(lib_unpaired), "funclets": len(funclet_pairs)}

    # ---------------------------------------------------------------- areas and fixability
    def net_of(v: dict) -> int:
        return sum(x.get("step", x.get("bytes", 0)) for x in v["list"] if isinstance(x.get("step", x.get("bytes", 0)), int))


    L = []
    w = L.append
    w("# Whole-exe difference inventory")
    w("")
    _tx = next(s_[2] for s_ in C.sections if s_[0] == ".text") - next(s_[2] for s_ in R.sections if s_[0] == ".text")
    w(f"**Headline: .text size vs retail {_tx:+,} bytes (0 needed so .rdata/.data land at retail's RVAs; any value "
      f"inside the same 4 KB rounding also works, which is {0x1000 - (next(s_[2] for s_ in R.sections if s_[0] == '.text') % 0x1000):,} "
      f"bytes of slack above retail's size and {(next(s_[2] for s_ in R.sections if s_[0] == '.text') - 1) % 0x1000:,} below).** "
      f".bss extent {report['bss_split']['difference']:+,} bytes (moves .rsrc).")
    w("")
    head = report["head"]
    head_note = f" ({head})" if head else ""
    w(f"Candidate: `{link_label}/BEA.exe`{head_note}, against the pinned retail specimen. "
      "Generated by `tools/inventory.py`; rerun after each integration (see the end).")
    w("")
    w("## 1. Bytes at the same address")
    w("")
    w("Each retail byte that differs at its own address is charged to the item that holds it. *displaced* = a paired "
      "function or symbol that sits at another address (moved by an earlier size change); its own bytes, compared at its "
      "own address, are identical, differ only in references (*ref*: target corresponds; *ref to unpaired target*: the "
      "retail target is an item we have not paired; *ref to a different target*: the target corresponds to another item, "
      "typically an ICF survivor or a different symbol), or in *content*. *between items*: unnamed bytes (strings, "
      "constants, unannotated code) compared at the displacement of the paired items on both sides.")
    w("")
    w("| section | bytes | equal | displaced, identical | ref (target corresponds) | ref to unpaired target | ref to a different target | content | unpaired | other |")
    w("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for sec, v in report["same_address"].items():
        c = v["categories"]
        def tot(pred):
            return sum(n for k, n in c.items() if pred(k))
        ident = tot(lambda k: k.endswith("identical") or "identical (" in k)
        ref = tot(lambda k: k.endswith(": ref") or ": ref (" in k)
        unp_t = tot(lambda k: "ref to unpaired target" in k)
        diff_t = tot(lambda k: "ref to a different target" in k)
        content = tot(lambda k: k.endswith("content") or "content (" in k)
        unp = tot(lambda k: k.startswith("unpaired"))
        other = v["bytes"] - c.get("equal", 0) - ident - ref - unp_t - diff_t - content - unp
        w(f"| {sec} | {v['bytes']:,} | {c.get('equal', 0):,} | {ident:,} | {ref:,} | {unp_t:,} | {diff_t:,} | {content:,} | {unp:,} | {other:,} |")
    w("")
    w("*other*: header fields and Rich bytes, import tables, int3/zero padding, .bss zero in both, and the relocated "
      ".rsrc. Full categories in the JSON (`same_address`).")
    w("")
    rsrc_equal = report["same_address"].get(".rsrc", {}).get("categories", {}).get("equal", 0)
    rsrc_total = report["same_address"].get(".rsrc", {}).get("bytes", 0)
    w(f"**.rsrc** ({rsrc_equal:,} of {rsrc_total:,} equal): the section sits at RVA "
      f"{hc['DataDirectory2'][0]:#x} vs retail {hdr['DataDirectory2'][0]:#x} because .data's virtual size (with .bss) "
      f"is {report['data_extent']['our_vsize']:#x} vs retail {report['data_extent']['retail_vsize']:#x} "
      f"({report['data_extent']['difference']:+,} bytes); resource leaves equal in order: {res['leaves_equal_in_order']}, "
      f"image equal with RVAs rebased: {res['image_equal_rebased']}.")
    w("")
    fb_desc = (
        f"same length ({funclet_block['retail_bytes']:,} bytes)"
        if funclet_block and funclet_block["retail_bytes"] == funclet_block["our_bytes"]
        else f"retail {funclet_block['retail_bytes']:,} vs ours {funclet_block['our_bytes']:,} bytes"
        if funclet_block else "unlocated"
    )
    rdata_shift = csec[".rdata"][0] - rsec[".rdata"][0]
    w(f"**Layout totals.** .text: our game code ends {lchain[0][1] - lib_r_lo if lchain else 0:+} bytes from retail "
      f"(library starts {report['library_region']['ours'][0]} vs {lib_r_lo:08x}); the funclet block moves "
      f"{(our_funclet_lo - FUNCLETS):+} and has {fb_desc}. "
      f".rdata starts at {csec['.rdata'][0]:08x} (retail {rsec['.rdata'][0]:08x}, shift {rdata_shift:+#x}), "
      f".data at {csec['.data'][0]:08x} (retail {rsec['.data'][0]:08x}).")
    w("")
    gtv = report["game_text_verification"]
    fv = report["funclet_verification"]
    w("### Game `.text` & Compiler Unwind Funclet Verification")
    w("")
    w(f"- **Game `.text` (`{gtv['range'][0]}..{gtv['range'][1]}`, {gtv['total_bytes']:,} bytes):** "
      f"{gtv['matched_function_bytes']:,} B matched functions + {gtv['comdat_tail_bytes']:,} B verified COFF COMDAT tails "
      f"+ {gtv['unindexed_verified_bytes']:,} B verified unindexed compiled code ({', '.join(gtv['unindexed_symbols']) or 'none'}) "
      f"+ {gtv['inter_section_alignment_bytes']:,} B inter-section alignment padding = "
      f"**{gtv['unexplained_bytes']:,} unexplained game `.text` bytes**.")
    w(f"- **Compiler unwind funclets (`{FUNCLETS:08x}..{rsec['.text'][1]:08x}`):** "
      f"**{fv['verified_game'] + fv['verified_library']:,} / {fv['total']:,}** funclets directly verified from COFF `.text$x` "
      f"({fv['verified_game']:,} game + {fv['verified_library']:,} NvTriStrip library; "
      f"{fv['verified_bytes']:,} / {fv['total_bytes']:,} bytes; {fv['mismatched']:,} mismatched, {fv['unverified']:,} unverified; "
      f"{fv['eh_stubs_verified']:,} EH handler stubs verified).")
    w("")
    w(f"Placement chain (tools/placemap.py): {pm['pairs']} paired game functions, {pm['chain']} in order on both sides, "
      f"offset {pm['start_offset']:+} at the first and {pm['end_offset']:+} at the last; {len(pm['misplaced'])} functions "
      "out of order (JSON `misplaced_functions`).")
    w("")
    w("## 2. Root causes")
    w("")
    w("*net* = signed bytes the class adds (+) or removes (−) from the layout; *abs* = sum of |step| (order churn "
      "counts both ways, so abs overstates where items swap); *items* = events or entries. Every class below is an "
      "open item for byte identity.")
    w("")
    w("| class | net | abs | items | owner | fix |")
    w("|---|---:|---:|---:|---|---|")
    for k, v in report["root_causes"].items():
        o, f = owner_of(k)
        w(f"| {k} | {net_of(v):+,} | {v['bytes']:,} | {v['items']} | {o} | {f} |")
    w("")
    uc = report["same_address"]
    unexplained_by_section = {
        sec: sum(n for k, n in v["categories"].items() if k.startswith("unpaired"))
        for sec, v in uc.items()
    }
    unexplained = sum(unexplained_by_section.values())
    displaced_content = sum(n for sec in uc.values() for k, n in sec["categories"].items() if k == "displaced: content")
    between_content = sum(n for sec in uc.values() for k, n in sec["categories"].items() if k.startswith("between items, displaced: content"))
    content_b = sum(x["content_bytes"] for x in report["content_items"])
    third_party_delta = {
        k: n
        for sec in uc.values()
        for k, n in sec["categories"].items()
        if k.startswith("third-party library delta")
    }
    unexplained_spans = []
    for sec_nm, addrs in sorted(unexplained_addrs.items()):
        if not addrs:
            continue
        addrs_s = sorted(addrs)
        run_s = run_e = addrs_s[0]
        for a_ in addrs_s[1:]:
            if a_ == run_e + 1:
                run_e = a_
            else:
                unexplained_spans.append({
                    "section": sec_nm,
                    "start": f"0x{run_s:08x}",
                    "end_exclusive": f"0x{run_e + 1:08x}",
                    "bytes": run_e - run_s + 1,
                    "hex": rb(run_s, run_e - run_s + 1).hex(),
                })
                run_s = run_e = a_
        unexplained_spans.append({
            "section": sec_nm,
            "start": f"0x{run_s:08x}",
            "end_exclusive": f"0x{run_e + 1:08x}",
            "bytes": run_e - run_s + 1,
            "hex": rb(run_s, run_e - run_s + 1).hex(),
        })
    report["byte_accounting"] = {
        "total_loaded_bytes": sum(sec["bytes"] for sec in uc.values()),
        "unexplained_bytes": unexplained,
        "unexplained_by_section": unexplained_by_section,
        "unexplained_spans": unexplained_spans,
        "game_text_unexplained_bytes": report["game_text_verification"]["unexplained_bytes"],
        "funclet_unverified_count": report["funclet_verification"]["unverified"],
        "funclet_mismatched_count": report["funclet_verification"]["mismatched"],
        "eh_stubs_failed_count": report["funclet_verification"]["eh_stubs_failed"],
        "eh_stubs_unpaired_count": report["funclet_verification"]["eh_stubs_unpaired"],
        "resources_equal_rebased": bool(res["image_equal_rebased"]),
        "bss_ours_nonzero_bytes": uc.get(".data", {}).get("categories", {}).get(".bss: ours nonzero", 0),
        "header_diff_bytes": uc.get("headers", {}).get("categories", {}).get("header", 0),
        "displaced_content_bytes": displaced_content,
        "between_items_content_bytes": between_content,
        "content_items_bytes": content_b,
        "third_party_library_delta_bytes": sum(third_party_delta.values()),
        "third_party_library_deltas": third_party_delta,
    }
    b_ = report["bss_split"]
    w("### .bss extent split")
    w("")
    w(f"Retail .bss {b_['retail_bss'][0]}..{b_['retail_bss'][1]} ({b_['retail_bytes']:,} bytes; start estimated), ours "
      f"{b_['our_bss'][0]}..{b_['our_bss'][1]} ({b_['our_bytes']:,}): **{b_['difference']:+,}**. Per object ({b_['objects']} objects, "
      f"{b_['points']:,} operand points, game and library): spans of neighbours that are neighbours in both images differ by "
      f"{b_['size_net']:+,} (size); the rest, {b_['order_net']:+,}, sits where the next object differs (order). Head before the "
      f"first object: retail {b_['head'][0]:,}, ours {b_['head'][1]:,}. Size items are listed below (`.bss object size`); "
      "the unreferenced placeholders in notes/link-reconstruction.md account for most of the retail-larger side.")
    w("")
    w("### If .text were aligned")
    w("")
    w("What the data sections compare like once `.text` is inside the window, so every later section starts at its "
      "retail address: each compared at the same offset from its start, our pointers into our own data sections moved "
      "by their section's shift (addresses, and RVAs in the import tables and the resource directory). The remaining "
      "differences are the next layer: code pointers (the code inside `.text` still moved), data pointers (data order "
      "and sizes) and content.")
    w("")
    w("| section | retail bytes | ours | compared | equal | code pointer | data pointer | content | first content difference |")
    w("|---|---:|---:|---:|---:|---:|---:|---:|---|")
    for _n, _v in report["aligned"].items():
        w(f"| {_n} | {_v['retail_bytes']:,} | {_v['our_bytes']:,} | {_v['compared']:,} | {_v['equal']:,} "
          f"({100.0 * _v['equal'] / max(_v['compared'], 1):.2f}%) | {_v['code_pointer']:,} | {_v['data_pointer']:,} | {_v['content']:,} "
          f"| {_v['first_content_difference'] or '-'} |")
    w("")
    w("## 3. Byte Accounting & Remaining Third-Party Library Deltas")
    w("")
    w(f"- **Unexplained retail bytes (no paired item, not alignment padding, not attributed third-party library delta): {unexplained:,}** "
      "(" + ", ".join(f"{sec} {sum(n for k, n in v['categories'].items() if k.startswith('unpaired')):,}"
                      for sec, v in uc.items()) + ").")
    w(f"- **Third-party prebuilt library deltas (explicitly attributed, outside game source): "
      f"{report['byte_accounting']['third_party_library_delta_bytes']:,} bytes** "
      + ("(" + ", ".join(f"{k.split('(', 1)[1].rstrip(')')}: {n:,}" for k, n in sorted(third_party_delta.items(), key=lambda kv: -kv[1])) + ")."
         if third_party_delta else "(none)."))
    w(f"- Unnamed bytes between items that match under neither neighbour's displacement: **{between_content:,}** "
      "(interpolated, not paired; lenient: a byte counts as identical if it matches under either neighbour's displacement).")
    w(f"- Pairing added in v2: {report['v2_pairs']['eh']} EH tables ({report['v2_pairs']['eh_bytes']:,} bytes: FuncInfo, "
      f"unwind, try-block, IP-to-state and handler arrays, from the handler stubs in the paired funclet block) and "
      f"{report['v2_pairs']['content_chunks']} unnamed data chunks ({report['v2_pairs']['content_bytes']:,} bytes) found by "
      "content near their neighbours' displacement.")
    w(f"- Bytes inside paired items that differ in content (not a reference): **{content_b:,}** in "
      f"{len(report['content_items'])} items (mostly data spans that run into neighbouring unnamed data; list in JSON "
      "`content_items`).")
    w("- Classes whose listing was truncated (`large span`) or whose sign mixes order churn with size (abs ≫ |net|).")
    w("")
    w("## 4. Details (top items per class)")
    for k, v in report["root_causes"].items():
        w("")
        w(f"### {k} ({v['items']} items)")
        for x in sorted(v["list"], key=lambda x: -abs(x.get("step", x.get("bytes", 0)) if isinstance(x.get("step", x.get("bytes", 0)), int) else 0))[:8]:
            w("- " + ", ".join(f"{a}: {str(b)[:90]}" for a, b in x.items()))
    w("")
    w("## Rerun")
    w("")
    w("```")
    w("python3 tools/decomp.py check && python3 tools/link.py && python3 tools/inventory.py")
    w("```")
    (OUT / "INVENTORY.md").write_text("\n".join(L) + "\n")

    # unpaired ranges by 16 KB bucket, for the report
    ub = collections.Counter()
    for sec in (".rdata", ".data"):
        lo, hi = rsec[sec]
        for a in range(lo, hi):
            if (RB[a - BASE] != CB[a - BASE] or not CM[a - BASE]) and item_of(a) is None and \
                    not any(x <= a < y for x, y, _l in ranges_known) and interpolated(a)[0] is None and \
                    not (sec == ".data" and a >= init_end):
                ub[(sec, a & ~0x3FFF)] += 1
    runs_ = []
    for sec in (".text", ".rdata", ".data"):
        lo, hi = rsec[sec]
        if sec == ".data":
            hi = init_end
        a = lo
        while a < hi:
            if (RB[a - BASE] != CB[a - BASE] or not CM[a - BASE]) and item_of(a) is None and \
                    not any(x <= a < y for x, y, _l in ranges_known) and interpolated(a)[0] is None:
                b = a
                while b < hi and item_of(b) is None and not any(x <= b < y for x, y, _l in ranges_known) and \
                        interpolated(b)[0] is None:
                    b += 1
                k = bisect.bisect_right(pstarts, a) - 1
                prev_ = pairs[k] if k >= 0 else None
                nxt_ = pairs[k + 1] if k + 1 < len(pairs) else None
                runs_.append({"section": sec, "retail": f"{a:08x}", "bytes": b - a, "region": region_of(a),
                              "after": prev_[3] if prev_ else None, "before": nxt_[3] if nxt_ else None,
                              "preview": rb(a, min(b - a, 48)).hex(),
                              "text": "".join(chr(x) if 32 <= x < 127 else "." for x in rb(a, min(b - a, 48)))})
                a = b
            else:
                a += 1
    report["unpaired_runs"] = sorted(runs_, key=lambda x: -x["bytes"])
    report["unpaired_buckets"] = {f"{s_} {b:08x}": n for (s_, b), n in sorted(ub.items())}
    with (OUT / "inventory.json").open("w") as f:
        json.dump(report, f, indent=1, default=str)
    with open(OUT / "INVENTORY.md", "a") as f:
        f.write("\n## Unpaired bytes by 16 KB bucket (retail address)\n\n")
        f.write("Remaining unpaired bytes after code, relocation-pinned data, EH-table and content-chunk pairing.\n"
                "Large .rdata buckets typically hold unpinned library data (such as DxErr9 strings and d3dx9 tables)\n"
                "whose addresses are not implied by matched game code.\n\n")
        f.write("| bucket | unpaired bytes |\n|---|---:|\n")
        for k, n in sorted(ub.items(), key=lambda kv: -kv[1])[:20]:
            f.write(f"| {k[0]} {k[1]:08x} | {n:,} |\n")

    return report


# Explicit pinned retail boundaries for third-party library data (never shift downward when game items disappear).
RETAIL_LIB_RDATA_LO = 0x005E5AA0   # immediately before CRT type_info vtable at 0x005E5AA4
RETAIL_LIB_DATA_LO = 0x00652000    # LIBCMT initialized data start

# Upper bounds on residual third-party / displaced-content / header buckets so regressions cannot hide inside them.
MAX_THIRD_PARTY_LIBRARY_DELTA_BYTES = 2849
MAX_DISPLACED_CONTENT_BYTES = 174
MAX_BETWEEN_ITEMS_CONTENT_BYTES = 459
MAX_CONTENT_ITEMS_BYTES = 209
MAX_HEADER_DIFF_BYTES = 354

# Exact retail address ranges of small unreferenced constants in .rdata (13 B) and initialized .data (25 B)
# that are never referenced by any matched game code and sit outside our 4-byte-aligned ±256 B local matcher.
# Every unexplained byte outside these exact spans fails check_accounting_gates().
ACCOUNTED_UNREFERENCED_DATA_SPANS: tuple[tuple[str, int, int, str], ...] = (
    (".rdata", 0x005E4A26, 0x005E4A28, "unreferenced const float 39.0f high bytes before VK_BLINK_PERIOD"),
    (".rdata", 0x005E4A2A, 0x005E4A2C, "unreferenced const float 64.0f high bytes before VK_BLINK_PERIOD"),
    (".rdata", 0x005E5A94, 0x005E5A97, "splinebasis.obj unreferenced {5,6,5} dword 0 before CRT type_info COL"),
    (".rdata", 0x005E5A98, 0x005E5A9B, "splinebasis.obj unreferenced {5,6,5} dword 1 before CRT type_info COL"),
    (".rdata", 0x005E5A9C, 0x005E5A9F, "splinebasis.obj unreferenced {5,6,5} dword 2 before CRT type_info COL"),
    (".data",  0x0062C8C5, 0x0062C8C8, "unreferenced bool flags after gRenderImposters"),
    (".data",  0x0062C8C9, 0x0062C8CB, "unreferenced bool flags after gRenderImposters"),
    (".data",  0x0062CBC8, 0x0062CBC9, "unreferenced scalar byte between Array.h and HeightField.cpp strings"),
    (".data",  0x00630134, 0x00630138, "unreferenced -1 sentinel dword after MESH_SURFACE_DETAIL"),
    (".data",  0x0063177C, 0x0063177D, "unreferenced byte after RadarWarningReceiver warning string"),
    (".data",  0x0063219C, 0x0063219D, "unreferenced byte before TREE_MESH_DISTANCE"),
    (".data",  0x00632296, 0x00632299, "unreferenced float 10.0f bytes after CShell string"),
    (".data",  0x0063229A, 0x0063229C, "unreferenced float 60.0f bytes after CShell string"),
    (".data",  0x006508C8, 0x006508C9, "unreferenced color byte after _sBillboard"),
    (".data",  0x006508CA, 0x006508CC, "unreferenced color bytes after _sBillboard"),
    (".data",  0x00650A82, 0x00650A83, "unreferenced WORD index 1 of {0,1,2,3} after _sVerts"),
    (".data",  0x00650A84, 0x00650A88, "unreferenced WORD indices {2,3} of {0,1,2,3} after _sVerts"),
)


def _is_accounted_unreferenced_span(sec: str, start: int, end_excl: int) -> bool:
    for s_sec, s_lo, s_hi, _why in ACCOUNTED_UNREFERENCED_DATA_SPANS:
        if sec == s_sec and s_lo <= start and end_excl <= s_hi:
            return True
    return False


REQUIRED_ACCOUNTING_KEYS: tuple[str, ...] = (
    "game_text_unexplained_bytes",
    "funclet_mismatched_count",
    "funclet_unverified_count",
    "eh_stubs_failed_count",
    "eh_stubs_unpaired_count",
    "resources_equal_rebased",
    "bss_ours_nonzero_bytes",
    "header_diff_bytes",
    "third_party_library_delta_bytes",
    "displaced_content_bytes",
    "between_items_content_bytes",
    "content_items_bytes",
    "unexplained_by_section",
    "unexplained_spans",
)


def check_accounting_gates(report: dict) -> list[str]:
    """Return list of failing accounting gate messages for a completed inventory report."""
    ba = report.get("byte_accounting")
    if not isinstance(ba, dict):
        return ["missing byte_accounting section in inventory report"]
    problems: list[str] = []
    missing_keys = [k for k in REQUIRED_ACCOUNTING_KEYS if k not in ba]
    if missing_keys:
        problems.append("missing required byte_accounting key(s): " + ", ".join(missing_keys))
    if ba.get("game_text_unexplained_bytes", 0) > 0:
        problems.append(f"{ba['game_text_unexplained_bytes']} unexplained game .text byte(s)")
    if ba.get("funclet_mismatched_count", 0) > 0:
        problems.append(f"{ba['funclet_mismatched_count']} mismatched funclet(s)")
    if ba.get("funclet_unverified_count", 0) > 0:
        problems.append(f"{ba['funclet_unverified_count']} unverified funclet(s)")
    if ba.get("eh_stubs_failed_count", 0) > 0:
        problems.append(f"{ba['eh_stubs_failed_count']} failed EH stub(s)")
    if ba.get("eh_stubs_unpaired_count", 0) > 0:
        problems.append(f"{ba['eh_stubs_unpaired_count']} unpaired EH stub(s)")
    if "resources_equal_rebased" in ba and ba["resources_equal_rebased"] is not True:
        problems.append(".rsrc differs even rebased")
    if ba.get("bss_ours_nonzero_bytes", 0) > 0:
        problems.append(f"{ba['bss_ours_nonzero_bytes']} non-zero candidate .bss byte(s)")
    if ba.get("header_diff_bytes", 0) > MAX_HEADER_DIFF_BYTES:
        problems.append(f"header diff {ba['header_diff_bytes']} B exceeds bound {MAX_HEADER_DIFF_BYTES} B")
    if ba.get("third_party_library_delta_bytes", 0) > MAX_THIRD_PARTY_LIBRARY_DELTA_BYTES:
        problems.append(
            f"third-party library delta {ba['third_party_library_delta_bytes']} B exceeds bound {MAX_THIRD_PARTY_LIBRARY_DELTA_BYTES} B"
        )
    if ba.get("displaced_content_bytes", 0) > MAX_DISPLACED_CONTENT_BYTES:
        problems.append(
            f"displaced content {ba['displaced_content_bytes']} B exceeds bound {MAX_DISPLACED_CONTENT_BYTES} B"
        )
    if ba.get("between_items_content_bytes", 0) > MAX_BETWEEN_ITEMS_CONTENT_BYTES:
        problems.append(
            f"between-items content {ba['between_items_content_bytes']} B exceeds bound {MAX_BETWEEN_ITEMS_CONTENT_BYTES} B"
        )
    if ba.get("content_items_bytes", 0) > MAX_CONTENT_ITEMS_BYTES:
        problems.append(
            f"content items {ba['content_items_bytes']} B exceeds bound {MAX_CONTENT_ITEMS_BYTES} B"
        )
    by_sec = ba.get("unexplained_by_section", {})
    for strict_sec in ("headers", ".text", ".rsrc"):
        if by_sec.get(strict_sec, 0) > 0:
            problems.append(f"{by_sec[strict_sec]} unexplained {strict_sec} byte(s)")
    spans = ba.get("unexplained_spans")
    if spans is not None:
        span_sums: dict[str, int] = collections.Counter()
        unexpected_data = []
        for sp in spans:
            span_sums[sp["section"]] += sp["bytes"]
            if sp["section"] in (".rdata", ".data"):
                lo = int(sp["start"], 16)
                hi = int(sp["end_exclusive"], 16)
                if not _is_accounted_unreferenced_span(sp["section"], lo, hi):
                    unexpected_data.append(f"{sp['section']} {sp['start']}..{sp['end_exclusive']} ({sp['bytes']} B)")
        for sec_nm, count in by_sec.items():
            if count != span_sums.get(sec_nm, 0):
                problems.append(
                    f"unexplained span sum mismatch in {sec_nm}: spans={span_sums.get(sec_nm, 0)} vs counter={count}"
                )
        if unexpected_data:
            problems.append(f"{len(unexpected_data)} unaccounted data span(s): " + ", ".join(unexpected_data[:5]))
    else:
        for data_sec in (".rdata", ".data"):
            if by_sec.get(data_sec, 0) > 0:
                problems.append(f"{by_sec[data_sec]} unexplained {data_sec} byte(s)")
    return problems


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--link", type=Path, default=decomp.ROOT / "local-data/link", help="a tools/link.py output folder")
    ap.add_argument("--out", type=Path, default=decomp.ROOT / "local-data/inventory")
    ap.add_argument("--allow-gaps", action="store_true", help="exit 0 even when unexplained bytes or funclet failures remain")
    a = ap.parse_args(argv)
    report = run(a.link.resolve(), a.out.resolve())
    print(f"{a.out / 'INVENTORY.md'}: {len(report['root_causes'])} root-cause classes, "
          f"bss {report['bss_split']['difference']:+,} bytes")
    if not a.allow_gaps:
        problems = check_accounting_gates(report)
        if problems:
            raise SystemExit("inventory failed: " + ", ".join(problems))


if __name__ == "__main__":
    main()
