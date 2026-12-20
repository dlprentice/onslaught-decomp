"""Focused tests for tools/alignedeq.py: the three equality counts on synthetic bytes and the pairing/shift logic on a fake map and
fake images. No compiler, no specimen."""
import tempfile
import unittest
from pathlib import Path

from tools import alignedeq

REL32, DIR32 = 0x14, 0x06


class Image:
    """A flat fake image: read(address, size) over a bytearray based at 0x1000."""
    def __init__(self, data: bytes, base: int = 0x1000):
        self.data, self.base = bytes(data), base

    def read(self, addr: int, size: int) -> bytes:
        return self.data[addr - self.base:addr - self.base + size]


class MaskedEqual(unittest.TestCase):
    def test_identical(self):
        self.assertEqual(alignedeq.masked_equal(b"abcdef", b"abcdef", []), (6, 6, 6, 6))

    def test_plain_difference_counts_in_none(self):
        self.assertEqual(alignedeq.masked_equal(b"abcdef", b"abXdef", []), (6, 5, 5, 5))

    def test_rel32_operand_masked_by_both_masks(self):
        ours = b"\xe8\x01\x02\x03\x04\xc3"
        retail = b"\xe8\x99\x99\x99\x99\xc3"
        self.assertEqual(alignedeq.masked_equal(ours, retail, [(1, REL32)]), (6, 2, 6, 6))

    def test_absolute_operand_masked_only_by_all(self):
        ours = b"\xa1\x10\x00\x62\x00\xc3"
        retail = b"\xa1\x20\x00\x62\x00\xc3"
        self.assertEqual(alignedeq.masked_equal(ours, retail, [(1, DIR32)]), (6, 5, 5, 6))

    def test_length_mismatch_is_unequal(self):
        n, raw, r32, every = alignedeq.masked_equal(b"abc", b"abcde", [])
        self.assertEqual((n, raw, r32, every), (5, 3, 3, 3))

    def test_mask_never_reaches_past_the_shorter_string(self):
        self.assertEqual(alignedeq.masked_equal(b"\xe8\x01", b"\xe8\x02\x03\x04\x05", [(1, REL32)]), (5, 1, 2, 2))


class Compare(unittest.TestCase):
    MAP = ("  Address         Publics by Value              Rva+Base     Lib:Object\n\n"
           " 0001:00000000       ?A@@YAXXZ                  00001000 f   a.obj\n"
           " 0001:00000010       ?B@@YAXXZ                  00001010 f   a.obj\n"
           " 0001:00000020       ?C@@YAXXZ                  00001020 f   b.obj\n")

    def test_functions_compared_at_their_own_addresses(self):
        # ours: A at 0x1000, B at 0x1010, C at 0x1020; retail has the same functions shifted by 0x40/0x30 (an unrelated function came first)
        ours = Image(b"A" * 8 + b"\0" * 8 + b"\xe8\x11\x11\x11\x11XYZ\0\0\0" + b"\0" * 5 + b"C" * 4 + b"\0" * 12)
        retail_bytes = bytearray(0x100)
        retail_bytes[0x40:0x48] = b"A" * 8
        retail_bytes[0x50:0x5b] = b"\xe8\x22\x22\x22\x22XYZ\0\0\0"
        retail_bytes[0x70:0x74] = b"C" * 4
        retail = Image(retail_bytes)
        expected = {("?A@@YAXXZ", None): 0x1040, ("?B@@YAXXZ", None): 0x1050, ("?C@@YAXXZ", None): 0x1070}
        relocs = {("?B@@YAXXZ", "a.obj"): [(1, REL32)]}
        sizes = {0x1040: 8, 0x1050: 11, 0x1070: 4}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "BEA.map").write_text(self.MAP)
            res = alignedeq.compare(Path(d), expected, relocs, retail, ours, sizes)
        self.assertEqual(res["functions"], 3)
        self.assertEqual(res["bytes"], 23)
        self.assertEqual(res["raw"], 19)        # B's four operand bytes differ
        self.assertEqual(res["rel32"], 23)
        self.assertEqual(res["all"], 23)

    def test_folded_name_takes_relocations_of_the_name_that_has_a_section(self):
        # B folded onto A's body (same address in the map); only A has an object section with relocations
        fold = ("  Address         Publics by Value              Rva+Base     Lib:Object\n\n"
                " 0001:00000000       ?A@@YAXXZ                  00001000 f   a.obj\n"
                " 0001:00000000       ?B@@YAXXZ                  00001000 f   b.obj\n")
        ours = Image(b"\xe8\x11\x11\x11\x11\xc3")
        retail = Image(b"\xe8\x22\x22\x22\x22\xc3")
        expected = {("?B@@YAXXZ", None): 0x1000}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "BEA.map").write_text(fold)
            res = alignedeq.compare(Path(d), expected, {("?A@@YAXXZ", "a.obj"): [(1, REL32)]}, retail, ours, {0x1000: 6})
        self.assertEqual((res["raw"], res["all"]), (2, 6))

    def test_ambiguous_retail_address_is_skipped(self):
        ours = Image(b"A" * 8 + b"\0" * 8)
        retail = Image(b"A" * 16)
        expected = {("?A@@YAXXZ", None): 0x1000, ("?Other@@YAXXZ", None): 0x1000}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "BEA.map").write_text(self.MAP)
            res = alignedeq.compare(Path(d), expected, {}, retail, ours, {0x1000: 8})
        self.assertEqual(res["functions"], 0)


class Kinds(unittest.TestCase):
    MAP = ("  Address         Publics by Value              Rva+Base     Lib:Object\n\n"
           " 0001:00000000       ?A@@YAXXZ                  00401000 f   a.obj\n"
           " 0001:00000100       ?B@@YAXXZ                  00401100 f   b.obj\n"
           " 0001:00000200       _lib@0                     00401200 f   crt.obj\n"
           " 0001:00000300       _imp@4                     00401300 f   thunks.obj\n")
    SECTIONS = [(".text", 0x401000, 0x400, 0, 0x400), (".data", 0x500000, 0x200, 0, 0x100)]

    def kinds(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "a.map").write_text(self.MAP)
            return alignedeq.TargetKinds(Path(d) / "a.map", {"a.obj", "b.obj"}, self.SECTIONS)

    def test_text_targets(self):
        k = self.kinds()
        self.assertEqual([k.kind(0x401010, "a.obj"), k.kind(0x401110, "a.obj"), k.kind(0x401210, "a.obj"), k.kind(0x401310, "a.obj")],
                         ["same object", "other game object", "library", "import thunk"])

    def test_data_targets(self):
        k = self.kinds()
        self.assertEqual([k.kind(0x500010, "a.obj"), k.kind(0x500180, "a.obj"), k.kind(0x700000, "a.obj")], [".data", ".bss", "outside"])


class DataEvents(unittest.TestCase):
    class K:
        def region(self, a): return ".bss"
        def symbol(self, a): return "sym%x" % a

    def test_chain_steps_and_fill_curve(self):
        # ours - retail: -10 for 3 words, then -30 (a 20-byte shortfall appears), then one outlier reference at +500
        pairs = [(0x100, 0x10A, "a"), (0x100, 0x10A, "a"), (0x104, 0x10E, "a"), (0x200, 0x21E, "b"), (0x300, 0x2FC - 500, "c")]
        res = alignedeq.data_events(pairs, self.K(), None)[".bss"]
        self.assertEqual([e["offset"] for e in res["events"]], [-10, -30])
        self.assertEqual([e["step"] for e in res["events"]], [-10, -20])
        self.assertEqual((res["words"], res["chain_words"]), (5, 4))
        self.assertEqual(res["bytes_to_fill_all_chain_steps"], 30)
        self.assertEqual([c["equal_words"] for c in res["prefix_fill_curve"]], [3, 4])

    def test_first_datum_offset_is_not_the_chains_start(self):
        # the lowest datum is already at offset 0, the heaviest non-increasing run starts later at +32 (3 words), then drops to 0 (1 word)
        pairs = [(0x100, 0x100, "a"), (0x200, 0x1E0, "b"), (0x200, 0x1E0, "b"), (0x200, 0x1E0, "b"), (0x300, 0x300, "c")]
        res = alignedeq.data_events(pairs, self.K(), None)[".bss"]
        self.assertEqual(res["first_datum_offset"], 0)
        self.assertEqual(res["chain_start_excess"], 32)

    def test_main_requires_specimen_when_unset(self):
        from unittest.mock import patch
        with patch.object(alignedeq.decomp, "SPECIMEN", alignedeq.decomp.UNSET / "BEA_PRISTINE"), \
                patch("sys.argv", ["alignedeq.py", "local-data/link"]):
            with self.assertRaises(SystemExit) as stopped:
                alignedeq.main()
        self.assertIn("BEA_PRISTINE", str(stopped.exception))
        self.assertNotIn("nonexistent-unset", str(stopped.exception))


class HardenedAlignedEq(unittest.TestCase):
    def test_unreadable_obj_fails_loudly(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "bad.obj").write_bytes(b"NOT_COFF")
            with self.assertRaisesRegex(SystemExit, "unreadable COFF object"):
                alignedeq.function_relocs(Path(d))

    def test_breakdown_checks_equal_raw_operand_words_that_point_to_wrong_target(self):
        # Both images have identical raw rel32 displacement 0x0000000b (+16 from caller),
        # but our function is at 0x401000 -> 0x401010 (?B) while retail is at 0x401000 -> 0x401010 (?C).
        # Even though raw operand bytes are EQUAL (w == r), wiring MUST catch different target!
        map_text = (
            "  Address         Publics by Value              Rva+Base     Lib:Object\n\n"
            " 0001:00000000       ?A@@YAXXZ                  00401000 f   a.obj\n"
            " 0001:00000010       ?B@@YAXXZ                  00401010 f   a.obj\n"
        )
        raw = b"\xe8\x0b\x00\x00\x00\xc3" + b"\x90" * 10 + b"\xc3" + b"\x90" * 15
        ours = Image(raw, base=0x401000)
        ours.sections = [(".text", 0x401000, len(raw), 0, len(raw))]
        ours.imports = {}
        retail = Image(raw, base=0x401000)
        retail.sections = [(".text", 0x401000, len(raw), 0, len(raw))]
        retail.imports = {}
        # Expected says ?B is at retail 0x401020 (NOT 0x401010!)
        expected = {("?A@@YAXXZ", None): 0x401000, ("?B@@YAXXZ", None): 0x401020}
        relocs = {("?A@@YAXXZ", "a.obj"): [(1, REL32)]}
        sizes = {0x401000: 6, 0x401020: 1}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "BEA.map").write_text(map_text)
            bd = alignedeq.breakdown(Path(d), expected, relocs, retail, ours, sizes, {"a.obj"})
        self.assertEqual(bd["wiring"]["different target"], 1)
        self.assertEqual(bd["wiring_unequal"]["different target"], 0)
        self.assertEqual(len(bd["wiring_issues"]), 1)

    def test_library_target_requires_implied_identity_not_first_byte_match(self):
        import struct
        map_text = (
            "  Address         Publics by Value              Rva+Base     Lib:Object\n\n"
            " 0001:00000000       ?A@@YAXXZ                  00401000 f   a.obj\n"
            " 0001:0015d000       _sprintf                   0055e000 f   sprintf.obj\n"
        )
        # Caller at 0x401000 calls 0x55e000 (our _sprintf). Retail calls 0x55e040 (both start with 0x55 push ebp!).
        o_disp = (0x55e000 - 0x401005) & 0xFFFFFFFF
        r_disp = (0x55e040 - 0x401005) & 0xFFFFFFFF
        code_o = b"\xe8" + struct.pack("<I", o_disp) + b"\xc3"
        code_r = b"\xe8" + struct.pack("<I", r_disp) + b"\xc3"
        class SparseImage:
            def __init__(self, blobs):
                self.blobs = blobs
                self.sections = [(".text", 0x401000, 0x160000, 0, 0x160000)]
                self.imports = {}
            def read(self, va, n):
                for base, b in self.blobs.items():
                    if base <= va and va + n <= base + len(b):
                        return b[va - base:va - base + n]
                return None
        ours = SparseImage({0x401000: code_o, 0x55e000: b"\x55\x8b\xec" + b"\x90" * 13})
        retail = SparseImage({0x401000: code_r, 0x55e040: b"\x55\x33\xc0" + b"\xc3" * 13})
        expected = {("?A@@YAXXZ", "a.obj"): 0x401000}
        relocs = {("?A@@YAXXZ", "a.obj"): [(1, REL32)]}
        sizes = {0x401000: 6}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "BEA.map").write_text(map_text)
            # Without implied proof: MUST NOT pass via 1-byte 0x55 == 0x55!
            bd_no_imp = alignedeq.breakdown(Path(d), expected, relocs, retail, ours, sizes, {"a.obj"})
            self.assertEqual(bd_no_imp["wiring"]["library function"], 0)
            self.assertEqual(bd_no_imp["wiring"]["unclassified"], 1)
            # With wrong implied address: MUST report different target!
            bd_wrong = alignedeq.breakdown(Path(d), expected, relocs, retail, ours, sizes, {"a.obj"},
                                           implied={"_sprintf": 0x55e080})
            self.assertEqual(bd_wrong["wiring"]["different target"], 1)
            # With exact implied address: passes cleanly as library function!
            bd_ok = alignedeq.breakdown(Path(d), expected, relocs, retail, ours, sizes, {"a.obj"},
                                        implied={"_sprintf": 0x55e040})
            self.assertEqual(bd_ok["wiring"]["library function"], 1)
            self.assertEqual(bd_ok["wiring"]["different target"], 0)
            self.assertEqual(bd_ok["wiring"]["unclassified"], 0)

    def test_eh_stub_checks_handler_jump_and_unwind_map_and_bounds_interior_and_out_of_image(self):
        import struct
        # 1. Verify _eh_stub_sig catches wrong handler jump and differing UnwindMap entries
        class MapImg:
            def __init__(self, mem):
                self.mem = mem
            def read(self, va, n):
                out = bytearray()
                for i in range(n):
                    if va + i not in self.mem:
                        return None
                    out.append(self.mem[va + i])
                return bytes(out)
        def put(m, va, b):
            for i, x in enumerate(b):
                m[va + i] = x
        m1, m2 = {}, {}
        handler = 0x55d721
        prologue = b"\x55\x8b\xec\x83\xec\x04\x53\x56\x57\xfc\x89\x45\xfc\x33\xc0\x50"
        stub_va, fi_va, um_va = 0x5d2000, 0x600000, 0x600100
        disp_good = (handler - (stub_va + 10)) & 0xFFFFFFFF
        disp_bad = ((handler + 0x20) - (stub_va + 10)) & 0xFFFFFFFF
        for m, to_state, disp in ((m1, -1, disp_good), (m2, 0, disp_good)):
            put(m, handler, prologue)
            put(m, stub_va, b"\xb8" + struct.pack("<I", fi_va) + b"\xe9" + struct.pack("<I", disp))
            put(m, fi_va, struct.pack("<7I", 0x19930520, 1, um_va, 0, 0, 0, 0))
            put(m, um_va, struct.pack("<iI", to_state, 0x5d2100))
            put(m, 0x5d2100, b"\xc3")
        sig1 = alignedeq._eh_stub_sig(MapImg(m1), stub_va, expected_handler={handler})
        sig2 = alignedeq._eh_stub_sig(MapImg(m2), stub_va, expected_handler={handler})
        self.assertIsNotNone(sig1)
        self.assertIsNotNone(sig2)
        self.assertNotEqual(sig1, sig2)  # Different UnwindMap toState MUST differ!
        # Out-of-image UnwindMap action fails _eh_stub_sig!
        m_bad_act = dict(m1)
        put(m_bad_act, um_va, struct.pack("<iI", -1, 0xdeadbeef))
        self.assertIsNone(alignedeq._eh_stub_sig(MapImg(m_bad_act), stub_va, expected_handler={handler}))
        # Wrong jump target fails expected_handler check
        m3 = dict(m1)
        put(m3, stub_va, b"\xb8" + struct.pack("<I", fi_va) + b"\xe9" + struct.pack("<I", disp_bad))
        self.assertIsNone(alignedeq._eh_stub_sig(MapImg(m3), stub_va, expected_handler={handler}))

        # 2. Verify interior target past function extent (e.g. +0x100 past 6-byte function) does NOT pass as interior,
        # truncated/tail relocation is counted as different target, and contradicted implied local vs global fails!
        map_text = (
            "  Address         Publics by Value              Rva+Base     Lib:Object\n\n"
            " 0001:00000000       ?A@@YAXXZ                  00401000 f   a.obj\n"
        )
        # First reloc jumps +0x100 (still inside .text, past function); second jumps way outside .text (0x700000);
        # third reloc is truncated across end of function (offset len-2).
        raw_past = b"\xe8" + struct.pack("<I", 0x100 - 5) + b"\xe8" + struct.pack("<I", (0x700000 - 0x40100a) & 0xFFFFFFFF) + b"\xc3"
        ours = Image(raw_past + b"\x90" * 0x200, base=0x401000)
        ours.sections = [(".text", 0x401000, len(ours.data), 0, len(ours.data))]
        ours.imports = {}
        retail = Image(raw_past + b"\x90" * 0x200, base=0x401000)
        retail.sections = [(".text", 0x401000, len(retail.data), 0, len(retail.data))]
        retail.imports = {}
        expected = {("?A@@YAXXZ", "a.obj"): 0x401000}
        relocs = {("?A@@YAXXZ", "a.obj"): [(1, REL32), (6, REL32), (len(raw_past) - 2, REL32)]}
        sizes = {0x401000: len(raw_past)}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "BEA.map").write_text(map_text)
            bd = alignedeq.breakdown(Path(d), expected, relocs, retail, ours, sizes, {"a.obj"},
                                     fn_extents={("?A@@YAXXZ", "a.obj"): len(raw_past)})
            kinds = alignedeq.TargetKinds(Path(d) / "BEA.map", {"a.obj"}, ours.sections)
            imp_addr, contradicted = alignedeq._lookup_implied(
                0x401000, kinds, {"a:?A@@YAXXZ": 0x401000, "?A@@YAXXZ": 0x409999}, {}
            )
            self.assertIsNone(imp_addr)
            self.assertTrue(contradicted)
        self.assertEqual(bd["wiring"]["same-function interior"], 0)
        self.assertEqual(bd["wiring"]["unclassified"], 1)       # +0x100 past extent is NOT same-function interior!
        self.assertEqual(bd["wiring"]["different target"], 2)   # 0x700000 out-of-image + truncated tail reloc!

        # 3. Verify caller-specific fn_span (NOT max() over aliases at addr) and off + 4 <= fn_span even when body_len > fn_span!
        alias_map = (
            "  Address         Publics by Value              Rva+Base     Lib:Object\n\n"
            " 0001:00000000       ?Short@@YAXXZ              00401000 f   a.obj\n"
            " 0001:00000000       ?HugeAlias@@YAXXZ          00401000 f   b.obj\n"
        )
        raw_alias = b"\x90" * 8 + b"\xe8" + struct.pack("<I", 0) + b"\xc3" + b"\x90" * 16
        ours2 = Image(raw_alias, base=0x401000)
        ours2.sections = [(".text", 0x401000, len(raw_alias), 0, len(raw_alias))]
        ours2.imports = {}
        retail2 = Image(raw_alias, base=0x401000)
        retail2.sections = [(".text", 0x401000, len(raw_alias), 0, len(raw_alias))]
        retail2.imports = {}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "BEA.map").write_text(alias_map)
            bd2 = alignedeq.breakdown(
                Path(d),
                {("?Short@@YAXXZ", "a.obj"): 0x401000},
                {("?Short@@YAXXZ", "a.obj"): [(9, REL32)]},
                retail2, ours2, {0x401000: 14}, {"a.obj", "b.obj"},
                fn_extents={("?Short@@YAXXZ", "a.obj"): 8, ("?HugeAlias@@YAXXZ", "b.obj"): 200},
            )
        self.assertEqual(bd2["wiring"]["different target"], 1)
        self.assertEqual(bd2["wiring"]["same-function interior"], 0)


if __name__ == "__main__":
    unittest.main()
