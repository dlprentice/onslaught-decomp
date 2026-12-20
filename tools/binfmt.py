"""PE image and COFF object readers for the matching harness (i386 only)."""
from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass, field
from pathlib import Path

SCN_CNT_CODE = 0x20
SCN_LNK_COMDAT = 0x1000
SCN_LNK_NRELOC_OVFL = 0x01000000
SCN_MEM_WRITE = 0x80000000
SYM_EXTERNAL, SYM_STATIC, SYM_LABEL, SYM_FUNCTION, SYM_WEAK = 2, 3, 6, 101, 105
REL_DIR32, REL_DIR32NB, REL_SECTION, REL_SECREL, REL_REL32 = 0x06, 0x07, 0x0A, 0x0B, 0x14
REL_WIDTH = {0x06: 4, 0x07: 4, 0x0A: 2, 0x0B: 4, 0x14: 4}


class PeImage:
    """A read-only view of a PE image: sections, virtual-address reads and the import table."""

    def __init__(self, path: Path, sha256: str | None = None) -> None:
        self.data = path.read_bytes()
        if sha256 is not None and hashlib.sha256(self.data).hexdigest() != sha256:
            raise SystemExit(f"{path}: SHA-256 differs from the pinned specimen")
        if len(self.data) < 0x40:
            raise ValueError(f"{path}: truncated DOS header ({len(self.data)} bytes)")
        pe = struct.unpack_from("<I", self.data, 0x3C)[0]
        if pe + 24 > len(self.data) or self.data[pe:pe + 4] != b"PE\0\0":
            raise ValueError(f"{path}: invalid PE header offset {pe:#x}")
        nsec = struct.unpack_from("<H", self.data, pe + 6)[0]
        optsize = struct.unpack_from("<H", self.data, pe + 20)[0]
        if optsize < 112 or pe + 24 + optsize + 40 * nsec > len(self.data):
            raise ValueError(f"{path}: truncated PE optional/section headers")
        self.image_base = struct.unpack_from("<I", self.data, pe + 52)[0]
        self.sections = []
        self.section_chars = []
        for i in range(nsec):
            o = pe + 24 + optsize + 40 * i
            name = self.data[o:o + 8].rstrip(b"\0").decode("latin-1")
            vsize, rva, rsize, rptr = struct.unpack_from("<IIII", self.data, o + 8)
            if rsize and rptr == 0:
                raise ValueError(f"{path}: section {name!r} has rsize={rsize} with zero PointerToRawData")
            if rptr and rptr + rsize > len(self.data):
                raise ValueError(f"{path}: section {name!r} raw data [{rptr}:{rptr + rsize}] exceeds file size {len(self.data)}")
            chars = struct.unpack_from("<I", self.data, o + 36)[0]
            self.sections.append((name, self.image_base + rva, vsize, rptr, rsize))
            self.section_chars.append(chars)
        imp_rva = struct.unpack_from("<I", self.data, pe + 24 + 104)[0]
        self.imports = self._imports(imp_rva) if imp_rva else {}

    def is_writable(self, va: int) -> bool:
        for (_name, base, vsize, _rptr, rsize), chars in zip(self.sections, self.section_chars):
            if base <= va < base + max(vsize, rsize):
                return bool(chars & SCN_MEM_WRITE)
        return False

    def offset(self, va: int) -> int | None:
        for _name, base, vsize, rptr, rsize in self.sections:
            if base <= va < base + max(vsize, rsize):
                return rptr + va - base if va - base < rsize else None
        return None

    def read(self, va: int, n: int) -> bytes | None:
        """Bytes as loaded: a section's tail beyond its raw data is zero-filled (the linker stores no trailing
        zero bytes, so a zero-valued literal such as "" can live there)."""
        if n < 0:
            return None
        for _name, base, vsize, rptr, rsize in self.sections:
            if base <= va and va + n <= base + max(vsize, rsize):
                start = va - base
                if start < rsize:
                    end_raw = min(start + n, rsize)
                    if rptr + end_raw > len(self.data):
                        return None
                    raw = self.data[rptr + start:rptr + end_raw]
                else:
                    raw = b""
                return raw + b"\0" * (n - len(raw))
        return None

    def u32(self, va: int) -> int | None:
        b = self.read(va, 4)
        return None if b is None else struct.unpack("<I", b)[0]

    def cstr(self, va: int, limit: int = 4096) -> bytes | None:
        o = self.offset(va)
        if o is None:
            return b"\0" if self.read(va, 1) == b"\0" else None
        end = self.data.find(b"\0", o, o + limit)
        return None if end < 0 else self.data[o:end + 1]

    def _imports(self, rva: int) -> dict[int, str]:
        """IAT slot address -> 'dll!name' (or 'dll!#ordinal')."""
        out, d = {}, self.image_base + rva
        while True:
            raw_desc = self.read(d, 20)
            if raw_desc is None or len(raw_desc) < 20:
                raise ValueError(f"truncated PE import descriptor at {d:#x}")
            ilt, _ts, _fw, name_rva, iat = struct.unpack("<IIIII", raw_desc)
            if not name_rva:
                return out
            raw_dll = self.cstr(self.image_base + name_rva)
            if raw_dll is None:
                raise ValueError(f"unreadable PE import DLL name at RVA {name_rva:#x}")
            dll = raw_dll.rstrip(b"\0").decode("latin-1")
            k = 0
            while True:
                entry = self.u32(self.image_base + (ilt or iat) + 4 * k)
                if entry is None:
                    raise ValueError(f"truncated PE import lookup table for {dll}")
                if not entry:
                    break
                if entry & 0x80000000:
                    label = f"#{entry & 0xFFFF}"
                else:
                    raw_imp = self.cstr(self.image_base + entry + 2)
                    if raw_imp is None:
                        raise ValueError(f"unreadable PE import name at RVA {entry:#x} for {dll}")
                    label = raw_imp.rstrip(b"\0").decode("latin-1")
                out[self.image_base + iat + 4 * k] = f"{dll}!{label}"
                k += 1
            d += 20


@dataclass
class Symbol:
    index: int
    name: str
    value: int
    section: int        # 1-based; 0 undefined, -1 absolute, -2 debug
    type: int
    storage: int
    aux: bytes


@dataclass
class Section:
    index: int
    name: str
    chars: int
    data: bytes
    relocs: list[tuple[int, int, int]] = field(default_factory=list)    # (offset, symbol index, type)

    @property
    def code(self) -> bool:
        return bool(self.chars & SCN_CNT_CODE)

    @property
    def comdat(self) -> bool:
        return bool(self.chars & SCN_LNK_COMDAT)

    @property
    def align(self) -> int:
        a = (self.chars >> 20) & 0xF
        return 1 << (a - 1) if a else 16


@dataclass
class Coff:
    path: Path
    sections: dict[int, Section]
    symbols: dict[int, Symbol]

    def defined_in(self, secnum: int) -> list[Symbol]:
        return [s for s in self.symbols.values() if s.section == secnum]


def parse_coff(path: Path) -> Coff:
    data = path.read_bytes()
    if len(data) < 20:
        raise ValueError(f"{path}: truncated COFF header ({len(data)} bytes)")
    machine, nsec, _ts, psym, nsym, optsize, _ch = struct.unpack_from("<HHIIIHH", data, 0)
    if machine != 0x14C:
        raise ValueError(f"{path}: not an i386 COFF object")
    if 20 + optsize + 40 * nsec > len(data):
        raise ValueError(f"{path}: truncated COFF section table ({nsec} sections)")
    if nsym and psym + 18 * nsym > len(data):
        raise ValueError(f"{path}: truncated COFF symbol table ({nsym} symbols at {psym:#x})")
    strtab = data[psym + 18 * nsym:] if psym else b""

    def longname(o: int) -> str:
        if o < 4 or o >= len(strtab):
            raise ValueError(f"{path}: COFF string table offset {o} out of bounds ({len(strtab)})")
        end = strtab.find(b"\0", o)
        if end < 0:
            raise ValueError(f"{path}: unterminated COFF string table entry at {o}")
        return strtab[o:end].decode("latin-1")

    sections = {}
    for i in range(nsec):
        raw = data[20 + optsize + 40 * i:20 + optsize + 40 * (i + 1)]
        name = raw[:8].rstrip(b"\0").decode("latin-1")
        if name.startswith("/") and name[1:].isdigit():
            name = longname(int(name[1:]))
        _vs, _va, rsize, rptr, prel, _pl, nrel, _nl, chars = struct.unpack_from("<IIIIIIHHI", raw, 8)
        if rptr:
            if rptr < 20 or rptr + rsize > len(data):
                raise ValueError(f"{path}: section {name!r} raw data [{rptr}:{rptr + rsize}] exceeds file size {len(data)}")
            body = data[rptr:rptr + rsize]
        else:
            if (chars & (SCN_CNT_CODE | 0x40)) and not (chars & 0x80) and rsize > 0:
                raise ValueError(f"{path}: file-backed section {name!r} has rsize={rsize} with zero PointerToRawData")
            body = b"\0" * rsize
        if nrel == 0xFFFF and (chars & SCN_LNK_NRELOC_OVFL):
            if prel < 20 or prel + 10 > len(data):
                raise ValueError(f"{path}: section {name!r} extended relocation count out of bounds")
            total_nrel = struct.unpack_from("<I", data, prel)[0]
            if total_nrel < 1 or prel + 10 * total_nrel > len(data):
                raise ValueError(f"{path}: section {name!r} extended relocation table ({total_nrel}) out of bounds")
            relocs = [struct.unpack_from("<IIH", data, prel + 10 * k) for k in range(1, total_nrel)]
        else:
            if nrel and (prel < 20 or prel + 10 * nrel > len(data)):
                raise ValueError(f"{path}: section {name!r} relocation table ({nrel}) out of bounds")
            relocs = [struct.unpack_from("<IIH", data, prel + 10 * k) for k in range(nrel)]
        sections[i + 1] = Section(i + 1, name, chars, body, relocs)
    symbols = {}
    k = 0
    while k < nsym:
        raw = data[psym + 18 * k:psym + 18 * (k + 1)]
        value, secnum, typ, storage, naux = struct.unpack_from("<IhHBB", raw, 8)
        if k + 1 + naux > nsym:
            raise ValueError(f"{path}: COFF symbol {k} aux count {naux} exceeds nsym={nsym}")
        if secnum < -2 or secnum > nsec:
            raise ValueError(f"{path}: COFF symbol {k} section index {secnum} out of valid range [-2, {nsec}]")
        name = longname(struct.unpack_from("<I", raw, 4)[0]) if raw[:4] == b"\0\0\0\0" else raw[:8].rstrip(b"\0").decode("latin-1")
        symbols[k] = Symbol(k, name, value, secnum, typ, storage, data[psym + 18 * (k + 1):psym + 18 * (k + 1 + naux)])
        k += 1 + naux
    return Coff(path, sections, symbols)
