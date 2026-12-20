"""Focused tests for tools/inventory.py's helpers. No link needed; the specimen check skips without the specimen."""
import struct
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import decomp, inventory


def fake_pe_with_rich(entries, key=0x1234ABCD):
    """MZ header whose e_lfanew points past a Rich header holding ENTRIES [(product, build, count)]."""
    data = bytearray(0x200)
    data[0:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 0x100)
    words = [0x536E6144 ^ key, key, key, key]            # "DanS" and three zero words, XORed
    for prod, build, count in entries:
        words += [((prod << 16) | build) ^ key, count ^ key]
    for i, w in enumerate(words):
        struct.pack_into("<I", data, 0x80 + 4 * i, w)
    end = 0x80 + 4 * len(words)
    data[end:end + 4] = b"Rich"
    struct.pack_into("<I", data, end + 4, key)
    return types.SimpleNamespace(data=bytes(data))


class Rich(unittest.TestCase):
    def test_entries_are_decoded_with_the_key(self):
        entries = [(11, 8966, 464), (0x13, 8034, 19), (1, 0, 253)]
        self.assertEqual(inventory.rich(fake_pe_with_rich(entries)), entries)

    def test_no_rich_header(self):
        data = bytearray(0x200)
        struct.pack_into("<I", data, 0x3C, 0x100)
        self.assertEqual(inventory.rich(types.SimpleNamespace(data=bytes(data))), [])

    def test_specimen_lists_the_game_objects_compiler(self):
        if not decomp.SPECIMEN.exists():
            self.skipTest("specimen not present")
        r = inventory.rich(inventory.PeImage(decomp.SPECIMEN, decomp.SPECIMEN_SHA256))
        self.assertTrue(any(p == 11 and b == 8966 for p, b, _n in r))


class Masks(unittest.TestCase):
    def test_address_like_words_and_call_displacements_are_masked(self):
        code = bytes.fromhex("b8" "00104000" "e8" "11223344" "90")      # mov eax, 00401000; call rel32; nop
        m = inventory.addr_mask(code)
        self.assertEqual(list(m[1:5]), [1, 1, 1, 1])                       # the address
        self.assertEqual(list(m[6:10]), [1, 1, 1, 1])                      # the call's displacement
        self.assertEqual(m[10], 0)
        self.assertEqual(inventory.masked(code)[1:5], b"\0\0\0\0")

    def test_tolerant_find_ignores_masked_fields_on_either_side(self):
        needle = bytes.fromhex("55" "b8" "00104000" "c3")
        hay = bytes.fromhex("90909090" "55" "b8" "00205000" "c3" "90")
        self.assertEqual(inventory.tolerant_find(needle, hay, 0, len(hay)), 4)
        self.assertEqual(inventory.tolerant_find(bytes.fromhex("55b80010400090"), hay, 0, len(hay)), -1)

    def test_next_after_and_section_end(self):
        self.assertEqual(inventory.next_after([0x10, 0x20, 0x30], 0x10, 0x100), 0x20)
        self.assertEqual(inventory.next_after([0x10, 0x20], 0x20, 0x28), 0x28)
        table = {".text": (0x401000, 0x402000), ".data": (0x500000, 0x501000)}
        self.assertEqual(inventory.section_end(table, 0x500010), 0x501000)
        self.assertEqual(inventory.section_end(table, 0x600000), 0x600000)


class References(unittest.TestCase):
    in_image = staticmethod(lambda v: 0x400000 <= v < 0x500000)

    def test_absolute_reference_with_corresponding_targets(self):
        translate = lambda r: r + 0x100
        self.assertEqual(inventory.reference_kind(0x401000, 0x401100, 0x402000, 0x402100, translate, self.in_image), 1)

    def test_rel32_reference_with_corresponding_targets(self):
        translate = lambda r: r + 0x100 if r == 0x403000 else None
        # retail call at site 0x402000 to 0x403000: displacement 0x403000 - 0x402004; ours from 0x402010 to 0x403100
        vr, vo = 0x403000 - 0x402004, 0x403100 - 0x402014
        self.assertEqual(inventory.reference_kind(vr, vo, 0x402000, 0x402010, translate, self.in_image), 1)

    def test_targets_that_do_not_correspond(self):
        self.assertEqual(inventory.reference_kind(0x401000, 0x401200, 0x402000, 0x402100,
                                                  lambda r: r + 0x100, self.in_image), 4)
        self.assertEqual(inventory.reference_kind(0x401000, 0x401200, 0x402000, 0x402100,
                                                  lambda r: None, self.in_image), 3)
        self.assertEqual(inventory.reference_kind(0x12345678, 0x9abcdef0, 0x402000, 0x402100,
                                                  lambda r: r, self.in_image), 2)


class ObjectSpans(unittest.TestCase):
    def test_comparable_size_difference_and_order(self):
        points = [(0x1000, 0x2000, "a"), (0x1010, 0x2008, "b"), (0x1020, 0x2018, "c"), (0x1030, 0x2028, "d")]
        spans = {x["object"]: x for x in inventory.object_spans(points, 0x1040, 0x2038)}
        self.assertEqual(spans["a"]["delta"], -8)                 # retail's a is 8 bytes larger
        self.assertTrue(spans["a"]["comparable"])
        self.assertNotIn("b", spans)                             # same span in both
        self.assertNotIn("d", spans)

    def test_objects_in_another_order_are_not_comparable(self):
        points = [(0x1000, 0x2000, "a"), (0x1010, 0x2020, "b"), (0x1020, 0x2018, "c")]
        spans = {x["object"]: x for x in inventory.object_spans(points, 0x1030, 0x2030)}
        self.assertFalse(spans["a"]["comparable"])               # next is b in retail, c in ours


class CoffExtent(unittest.TestCase):
    def test_exact_size_and_relocations_inside_the_symbol(self):
        data = bytes(range(16)) + struct.pack("<I", 8) + bytes(4)
        sec = types.SimpleNamespace(name=".data", data=data, relocs=[(16, 7, 6), (2, 7, 6)])
        sym = lambda name, value: types.SimpleNamespace(name=name, section=1, value=value, storage=2)
        c = types.SimpleNamespace(sections={1: sec}, symbols={0: sym("A", 0), 1: sym("B", 12), 2: sym("C", 16)})
        self.assertEqual(inventory.coff_extent(c, c.symbols[0]), (12, [(2, 7, struct.unpack("<I", data[2:6])[0])]))
        self.assertEqual(inventory.coff_extent(c, c.symbols[2]), (8, [(0, 7, 8)]))

    def test_bss_has_no_extent(self):
        sec = types.SimpleNamespace(name=".bss", data=b"", relocs=[])
        s = types.SimpleNamespace(name="X", section=1, value=0, storage=2)
        self.assertIsNone(inventory.coff_extent(types.SimpleNamespace(sections={1: sec}, symbols={0: s}), s))


def fake_image(layout, base=0x400000):
    """LAYOUT: [(name, va, bytes)]: a PE-like object with those sections laid out one after another in its data."""
    data, sections, off = bytearray(0x400), [], 0x400
    for name, va, body in layout:
        sections.append((name, va, len(body), off, len(body)))
        data += body
        off += len(body)
    return types.SimpleNamespace(image_base=base, sections=sections, data=bytes(data))


class Aligned(unittest.TestCase):
    def test_data_pointers_rebase_and_code_pointers_remain(self):
        w = lambda *v: b"".join(struct.pack("<I", x) for x in v)
        retail = fake_image([(".text", 0x401000, bytes(0x100)),
                             (".rdata", 0x402000, w(0x403010, 0x401020) + b"abcd"),
                             (".data", 0x403000, bytes(0x20))])
        ours = fake_image([(".text", 0x401000, bytes(0x200)),
                           (".rdata", 0x404000, w(0x405010, 0x401030) + b"abcd"),
                           (".data", 0x405000, bytes(0x20))])
        r = inventory.aligned_compare(retail, ours)[".rdata"]
        self.assertEqual(r["compared"], 12)
        self.assertEqual(r["data_pointer"], 0)                   # 0x405010 moved by .data's shift to 0x403010
        self.assertEqual(r["code_pointer"], 1)                   # 0x401020 vs 0x401030: the code still moved
        self.assertEqual(r["content"], 0)
        self.assertEqual(r["equal"], 11)

    def test_rvas_rebase_only_inside_the_given_regions(self):
        w = lambda *v: b"".join(struct.pack("<I", x) for x in v)
        retail = fake_image([(".text", 0x401000, bytes(0x100)), (".rdata", 0x402000, w(0x2008, 0x2008, 0))])
        ours = fake_image([(".text", 0x401000, bytes(0x200)), (".rdata", 0x404000, w(0x4008, 0x4008, 0))])
        r = inventory.aligned_compare(retail, ours, [(0x404000, 0x404004)])[".rdata"]
        self.assertEqual(r["equal"], 12 - 1)                     # the first word is an RVA (rebased); the second is not


class OwnersAndSanitization(unittest.TestCase):
    def test_v3_bss_classes_map_to_specific_owners(self):
        self.assertEqual(inventory.owner_of(".bss object size: retail larger")[0], "link data + missing objects")
        self.assertEqual(inventory.owner_of(".bss object size: ours larger")[1],
                         "source: our declared .bss size or extra symbols")
        self.assertEqual(inventory.owner_of(".bss object order (span not comparable: next object differs)")[1],
                         "source (link object order / .bss placement)")

    def test_display_path_never_leaks_local_absolute_prefix(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "repo"
            inner = root / "local-data/link"
            outer = Path(d) / "other/my-link"
            self.assertEqual(inventory.display_path(inner, root), "local-data/link")
            self.assertEqual(inventory.display_path(root, root), ".")
            self.assertEqual(inventory.display_path(outer, root), "my-link")
            self.assertFalse(inventory.display_path(outer, root).startswith("/"))

    def test_run_requires_specimen_when_unset(self):
        with tempfile.TemporaryDirectory() as d, \
                patch.object(inventory.decomp, "SPECIMEN", inventory.decomp.UNSET / "BEA_PRISTINE"):
            with self.assertRaises(SystemExit) as stopped:
                inventory.run(Path(d) / "link", Path(d) / "out")
        self.assertIn("BEA_PRISTINE", str(stopped.exception))
        self.assertNotIn("nonexistent-unset", str(stopped.exception))


class ExactCoffComparisonAndAlignment(unittest.TestCase):
    def test_compare_coff_item_never_reclassifies_non_relocated_opcode_diff_as_ref(self):
        # mov eax, 0x00401000 (b8 00 10 40 00) vs mov ecx, 0x00401000 (b9 00 10 40 00) with relocation at offset 1..5.
        # Byte 0 (opcode) is NOT inside any COFF relocation so it MUST remain content (2), never reclassified as ref!
        rr = bytes.fromhex("b800104000c3")
        oo = bytes.fromhex("b900204000c3")
        exact_relocs = [(1, 4, 6)]
        mask = inventory.compare_coff_item(
            rr, oo, 0x401000, 0x402000, exact_relocs,
            translate=lambda r: r + 0x1000 if r == 0x401000 else None,
            in_image=lambda v: 0x400000 <= v < 0x500000,
        )
        self.assertEqual(mask[0], 2)         # opcode diff -> content
        self.assertEqual(mask[2], 1)         # relocated byte pointing to corresponding target -> ref
        self.assertEqual(mask[5], 0)         # identical ret -> 0

    def test_pure_alignment_gap_rejects_code_with_embedded_zeros(self):
        self.assertTrue(inventory.is_pure_alignment_gap(b"\x90\x90\x90\x90"))
        self.assertTrue(inventory.is_pure_alignment_gap(b"\xcc\x00\x90"))
        self.assertFalse(inventory.is_pure_alignment_gap(b"\x8b\x0d\x00\x00"))
        self.assertFalse(inventory.is_pure_alignment_gap(b"\x90" * 16))
        self.assertFalse(inventory.is_pure_alignment_gap(b""))

    def test_coff_extent_rejects_unknown_and_overlapping_data_relocs(self):
        sym = types.SimpleNamespace(name="A", section=1, value=0, storage=2)
        sec_unk = types.SimpleNamespace(name=".data", data=b"\0" * 8, relocs=[(0, 0, 999)])
        with self.assertRaisesRegex(ValueError, "unsupported data relocation"):
            inventory.coff_extent(types.SimpleNamespace(sections={1: sec_unk}, symbols={0: sym}), sym)
        sec_dup = types.SimpleNamespace(name=".data", data=b"\0" * 8, relocs=[(0, 0, 6), (2, 0, 6)])
        with self.assertRaisesRegex(ValueError, "duplicate or overlapping"):
            inventory.coff_extent(types.SimpleNamespace(sections={1: sec_dup}, symbols={0: sym}), sym)

    def test_verify_funclet_coff_rejects_unknown_reloc_and_wrong_destructor_target(self):
        # jmp rel32 to destructor at 0x401200 from retail_va 0x5d2000: disp = 0x401200 - 0x5d2005
        dtor_sym = types.SimpleNamespace(name="??1CFoo@@QAE@XZ", section=0, value=0, storage=2)
        disp_right = (0x401200 - 0x5d2005) & 0xFFFFFFFF
        disp_wrong = (0x401300 - 0x5d2005) & 0xFFFFFFFF
        ret_right = b"\xe9" + struct.pack("<I", disp_right)
        ret_wrong = b"\xe9" + struct.pack("<I", disp_wrong)
        check_target = lambda c, s, rt, va, ao: (rt == 0x401200, f"expected 0x401200, got 0x{rt:08x}")
        # 1. Valid reloc + right destructor passes
        sec_ok = types.SimpleNamespace(name=".text$x", data=b"\xe9\0\0\0\0", relocs=[(1, 0, 0x14)])
        coff = types.SimpleNamespace(path=Path("foo.obj"), sections={1: sec_ok}, symbols={0: dtor_sym})
        ok, res = inventory.verify_funclet_coff(coff, sec_ok, 0, 5, 0x5d2000, ret_right, check_target)
        self.assertTrue(ok, res)
        # 2. Wrong destructor target MUST FAIL even though opcode bytes match!
        ok_w, reason_w = inventory.verify_funclet_coff(coff, sec_ok, 0, 5, 0x5d2000, ret_wrong, check_target)
        self.assertFalse(ok_w)
        self.assertIn("0x401200", reason_w)
        # 3. Unknown relocation type 999 MUST FAIL!
        sec_bad_typ = types.SimpleNamespace(name=".text$x", data=b"\xe9\0\0\0\0", relocs=[(1, 0, 999)])
        ok_u, reason_u = inventory.verify_funclet_coff(coff, sec_bad_typ, 0, 5, 0x5d2000, ret_right, check_target)
        self.assertFalse(ok_u)
        self.assertIn("unsupported funclet relocation", reason_u)

    def test_verify_eh_stub_pair_rejects_bad_candidate_opcode_magic_handler_and_unwind_map(self):
        mem = {}
        def put(va, b):
            for i, x in enumerate(b):
                mem[va + i] = x
        rb = lambda va, n: bytes(mem.get(va + i, 0) for i in range(n))
        in_img = lambda va: 0x400000 <= va < 0x700000
        handler = 0x55d721
        prologue = b"\x55\x8b\xec\x83\xec\x04\x53\x56\x57\xfc\x89\x45\xfc\x33\xc0\x50"
        put(handler, prologue)
        r_stub, o_stub = 0x5d2000, 0x5d2020
        r_fi, o_fi = 0x600000, 0x600100
        r_um, o_um = 0x600200, 0x600300
        r_disp = (handler - (r_stub + 10)) & 0xFFFFFFFF
        o_disp = (handler - (o_stub + 10)) & 0xFFFFFFFF
        r_bytes = b"\xb8" + struct.pack("<I", r_fi) + b"\xe9" + struct.pack("<I", r_disp)
        o_bytes = b"\xb8" + struct.pack("<I", o_fi) + b"\xe9" + struct.pack("<I", o_disp)
        put(r_fi, struct.pack("<7I", 0x19930520, 1, r_um, 0, 0, 0, 0))
        put(o_fi, struct.pack("<7I", 0x19930520, 1, o_um, 0, 0, 0, 0))
        put(r_um, struct.pack("<iI", -1, 0x5d2100))
        put(o_um, struct.pack("<iI", -1, 0x5d2200))
        # Valid pair passes
        ok, *_ = inventory.verify_eh_stub_pair(r_stub, o_stub, r_bytes, o_bytes, rb, rb, in_img, {handler}, prologue)
        self.assertTrue(ok)
        # Bad candidate opcode fails
        ok_op, *_ = inventory.verify_eh_stub_pair(r_stub, o_stub, r_bytes, b"\x90" * 10, rb, rb, in_img, {handler}, prologue)
        self.assertFalse(ok_op)
        # Bad candidate FuncInfo magic fails
        put(o_fi, struct.pack("<7I", 0xDEADBEEF, 1, o_um, 0, 0, 0, 0))
        ok_m, *_ = inventory.verify_eh_stub_pair(r_stub, o_stub, r_bytes, o_bytes, rb, rb, in_img, {handler}, prologue)
        self.assertFalse(ok_m)
        # Mismatched UnwindMap toState fails
        put(o_fi, struct.pack("<7I", 0x19930520, 1, o_um, 0, 0, 0, 0))
        put(o_um, struct.pack("<iI", 0, 0x5d2200))
        ok_u, *_ = inventory.verify_eh_stub_pair(r_stub, o_stub, r_bytes, o_bytes, rb, rb, in_img, {handler}, prologue)
        self.assertFalse(ok_u)
        # Empty our_cxx_handlers fails (never skips handler check)
        put(o_um, struct.pack("<iI", -1, 0x5d2200))
        ok_empty, *_ = inventory.verify_eh_stub_pair(r_stub, o_stub, r_bytes, o_bytes, rb, rb, in_img, set(), prologue)
        self.assertFalse(ok_empty)
        # Mismatched nIPMapEntries fails
        put(o_fi, struct.pack("<7I", 0x19930520, 1, o_um, 0, 0, 2, 0))
        ok_ip, *_ = inventory.verify_eh_stub_pair(r_stub, o_stub, r_bytes, o_bytes, rb, rb, in_img, {handler}, prologue)
        self.assertFalse(ok_ip)
        # Out-of-image UnwindMap action fails
        put(o_fi, struct.pack("<7I", 0x19930520, 1, o_um, 0, 0, 0, 0))
        put(o_um, struct.pack("<iI", -1, 0xDEADBEEF))
        ok_act, *_ = inventory.verify_eh_stub_pair(r_stub, o_stub, r_bytes, o_bytes, rb, rb, in_img, {handler}, prologue)
        self.assertFalse(ok_act)

    def test_main_exits_nonzero_on_unexplained_bytes_or_funclet_failure_unless_allow_gaps(self):
        bad_report = {
            "root_causes": {},
            "bss_split": {"difference": 0},
            "byte_accounting": {
                "game_text_unexplained_bytes": 16,
                "funclet_mismatched_count": 1,
                "funclet_unverified_count": 0,
                "unexplained_by_section": {".text": 16, ".rdata": 0, ".data": 0},
            },
        }
        with tempfile.TemporaryDirectory() as d, patch.object(inventory, "run", return_value=bad_report):
            with self.assertRaisesRegex(SystemExit, "inventory failed"):
                inventory.main(["--link", d, "--out", d])
            inventory.main(["--link", d, "--out", d, "--allow-gaps"])
        # Unaccounted .rdata/.data span outside ACCOUNTED_UNREFERENCED_DATA_SPANS must also fail!
        bad_data_report = {
            "root_causes": {},
            "bss_split": {"difference": 0},
            "byte_accounting": {
                "game_text_unexplained_bytes": 0,
                "funclet_mismatched_count": 0,
                "funclet_unverified_count": 0,
                "unexplained_by_section": {".text": 0, ".rdata": 4, ".data": 0},
                "unexplained_spans": [{"section": ".rdata", "start": "0x005d9000", "end_exclusive": "0x005d9004", "bytes": 4}],
            },
        }
        with tempfile.TemporaryDirectory() as d, patch.object(inventory, "run", return_value=bad_data_report):
            with self.assertRaisesRegex(SystemExit, "unaccounted data span"):
                inventory.main(["--link", d, "--out", d])

    def test_accounting_gates_catch_rsrc_bss_eh_span_sum_and_bucket_regressions(self):
        base_ba = {
            "game_text_unexplained_bytes": 0,
            "funclet_mismatched_count": 0,
            "funclet_unverified_count": 0,
            "eh_stubs_failed_count": 0,
            "eh_stubs_unpaired_count": 0,
            "resources_equal_rebased": True,
            "bss_ours_nonzero_bytes": 0,
            "header_diff_bytes": 354,
            "third_party_library_delta_bytes": 2849,
            "displaced_content_bytes": 174,
            "between_items_content_bytes": 459,
            "content_items_bytes": 209,
            "unexplained_by_section": {"headers": 0, ".text": 0, ".rdata": 0, ".data": 0, ".rsrc": 0},
            "unexplained_spans": [],
        }
        self.assertEqual(inventory.check_accounting_gates({"byte_accounting": base_ba}), [])
        for key, val, needle in (
            ("resources_equal_rebased", False, ".rsrc differs"),
            ("bss_ours_nonzero_bytes", 4, "non-zero candidate .bss"),
            ("eh_stubs_failed_count", 1, "failed EH stub"),
            ("eh_stubs_unpaired_count", 1, "unpaired EH stub"),
            ("header_diff_bytes", 355, "header diff"),
            ("third_party_library_delta_bytes", 2850, "third-party library delta"),
            ("displaced_content_bytes", 175, "displaced content"),
            ("between_items_content_bytes", 460, "between-items content"),
            ("content_items_bytes", 210, "content items"),
        ):
            mut = dict(base_ba, **{key: val})
            probs = inventory.check_accounting_gates({"byte_accounting": mut})
            self.assertTrue(any(needle in p for p in probs), (key, probs))
        # Span sum mismatch against section counter MUST fail!
        mut_sum = dict(base_ba, unexplained_by_section={"headers": 0, ".text": 0, ".rdata": 4, ".data": 0, ".rsrc": 0},
                       unexplained_spans=[])
        probs_sum = inventory.check_accounting_gates({"byte_accounting": mut_sum})
        self.assertTrue(any("span sum mismatch" in p for p in probs_sum), probs_sum)
        # Missing byte_accounting or missing required key MUST fail loudly instead of defaulting to pass!
        self.assertTrue(inventory.check_accounting_gates({}))
        mut_missing = dict(base_ba)
        del mut_missing["resources_equal_rebased"]
        probs_miss = inventory.check_accounting_gates({"byte_accounting": mut_missing})
        self.assertTrue(any("missing required byte_accounting key" in p for p in probs_miss), probs_miss)


if __name__ == "__main__":
    unittest.main()
