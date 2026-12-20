"""Focused tests for tools/datacontent.py: the byte classifier and input guards. No link or specimen needed."""
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import datacontent

decomp = datacontent.decomp


class Classify(unittest.TestCase):
    def test_equal(self):
        self.assertEqual(datacontent.classify(b"abcd", b"abcd", set()), (0, 0))

    def test_differences_inside_relocated_fields_are_references(self):
        retail = b"\x00\x10\x40\x00" + b"xy"
        ours = b"\x08\x00\x00\x00" + b"xy"                  # our object holds the addend where retail has the address
        self.assertEqual(datacontent.classify(retail, ours, {0}), (3, 0))

    def test_other_differences_are_content(self):
        self.assertEqual(datacontent.classify(b"\x9a\x99\x59\x3f", b"\x9b\x99\x59\x3f", set()), (0, 1))
        self.assertEqual(datacontent.classify(b"AAAAzz", b"BBBBzq", {0}), (4, 1))


class RunGuards(unittest.TestCase):
    def test_unset_specimen_stops_naming_bea_pristine(self):
        with patch.object(decomp, "SPECIMEN", decomp.UNSET / "BEA_PRISTINE"):
            with self.assertRaises(SystemExit) as stopped:
                datacontent.run()
        self.assertIn("BEA_PRISTINE", str(stopped.exception))
        self.assertNotIn("nonexistent-unset", str(stopped.exception))

    def test_run_does_not_open_link_exe_and_handles_unreadable_retail_slices(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "src").mkdir()
            (root / "build").mkdir()
            (root / "src/a.cpp").write_text("")
            (root / "build/a.obj").write_bytes(b"")
            fake_specimen = root / "BEA.exe"
            fake_specimen.write_bytes(b"MZ")
            fake_image = types.SimpleNamespace(
                sections=[(".text", 0x401000, 0x100, 0, 0x100), (".data", 0x622000, 0x100, 0, 0x100)],
                read=lambda va, n: None,
            )
            fake_sym = types.SimpleNamespace(name="_g", section=2, value=0, storage=2, type=0)
            fake_fn = types.SimpleNamespace(name="_f", section=1, value=0, storage=2, type=0x20)
            fake_coff = types.SimpleNamespace(
                sections={
                    1: types.SimpleNamespace(name=".text", code=True, data=b"\x00" * 8, relocs=[(0, 1, 6)]),
                    2: types.SimpleNamespace(name=".data", code=False, data=b"\x01\x02\x03\x04", relocs=[]),
                },
                symbols={0: fake_fn, 1: fake_sym},
                defined_in=lambda n: [fake_fn] if n == 1 else [fake_sym],
            )
            fake_res = types.SimpleNamespace(symbol="_f", source="src/a.cpp", status="match", address=0x401000)
            with patch.object(decomp, "ROOT", root), patch.object(decomp, "BUILD", root / "build"), \
                    patch.object(decomp, "SPECIMEN", fake_specimen), \
                    patch.object(datacontent, "PeImage", return_value=fake_image), \
                    patch.object(datacontent, "parse_coff", return_value=fake_coff), \
                    patch.object(decomp, "check", return_value=([fake_res], None)):
                # Note: missing linkdir / BEA.exe is never touched, and R.read() returning None does not crash.
                out = datacontent.run(root / "no-such-link-dir")
            self.assertEqual(out["pinned"], 0)
            self.assertEqual(out["stats"].get("skipped_unreadable"), 1)
            self.assertEqual(out["content"], [])
            self.assertEqual(out["conflicts"], [])
            self.assertEqual(out["storage_mismatches"], [])
            self.assertEqual(out["invalid_pins"], [])

    def test_empty_build_fails_loudly(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "src").mkdir()
            (root / "build").mkdir()
            fake_specimen = root / "BEA.exe"
            fake_specimen.write_bytes(b"MZ")
            fake_image = types.SimpleNamespace(
                sections=[(".text", 0x401000, 0x100, 0, 0x100), (".data", 0x622000, 0x100, 0, 0x100)],
                read=lambda va, n: b"\0" * n,
            )
            with patch.object(decomp, "ROOT", root), patch.object(decomp, "BUILD", root / "build"), \
                    patch.object(decomp, "SPECIMEN", fake_specimen), \
                    patch.object(datacontent, "PeImage", return_value=fake_image):
                with self.assertRaisesRegex(SystemExit, "no compiled objects"):
                    datacontent.run()

    def test_cross_object_extern_zero_addend_null_reloc_conflicts_and_storage_mismatches(self):
        import struct
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "src").mkdir()
            (root / "build").mkdir()
            for name in ("a", "b"):
                (root / f"src/{name}.cpp").write_text("")
                (root / f"build/{name}.obj").write_bytes(b"")
            fake_specimen = root / "BEA.exe"
            fake_specimen.write_bytes(b"MZ")

            # Retail memory:
            # 0x401000: func _f referencing _ext_good (0x622010), _null_ptr_tbl (0x622020), _our_bss (0x622030), _our_init_in_bss (0x622110), _conflict (0x622040 & 0x622050)
            mem = {}
            def put(va, b):
                for i, x in enumerate(b):
                    mem[va + i] = x
            put(0x401000, struct.pack("<IIIIII", 0x622010, 0x622020, 0x622030, 0x622110, 0x622040, 0x622050))
            put(0x622010, b"\xDE\xAD\xBE\xEF")      # _ext_good differs from ours (\xDE\xAD\xBE\x00)
            put(0x622020, b"\x00\x00\x00\x00")      # _null_ptr_tbl: retail NULL vs ours relocated pointer to _f (0x401000) with addend 0!
            put(0x622030, b"\x01\x00\x00\x00")      # _our_bss: retail non-zero!
            put(0x622040, b"\x11\x11\x11\x11")
            put(0x622050, b"\x11\x11\x11\x11")
            fake_image = types.SimpleNamespace(
                sections=[(".text", 0x401000, 0x100, 0, 0x100), (".data", 0x622000, 0x200, 0, 0x100)],
                read=lambda va, n: bytes(mem.get(va + i, 0) for i in range(n)),
            )

            # a.obj references cross-object _ext_good + local symbols
            fn_a = types.SimpleNamespace(name="_f", section=1, value=0, storage=2, type=0x20)
            ref_ext = types.SimpleNamespace(name="_ext_good", section=0, value=0, storage=2, type=0)
            sym_null = types.SimpleNamespace(name="_null_ptr_tbl", section=2, value=0, storage=2, type=0)
            sym_bss = types.SimpleNamespace(name="_our_bss", section=3, value=0, storage=2, type=0)
            sym_init_in_bss = types.SimpleNamespace(name="_our_init_in_bss", section=4, value=0, storage=2, type=0)
            sym_conflict = types.SimpleNamespace(name="_conflict", section=5, value=0, storage=2, type=0)
            coff_a = types.SimpleNamespace(
                sections={
                    1: types.SimpleNamespace(name=".text", code=True, data=b"\0" * 24,
                                             relocs=[(0, 1, 6), (4, 2, 6), (8, 3, 6), (12, 4, 6), (16, 5, 6), (20, 5, 6)]),
                    2: types.SimpleNamespace(name=".data", code=False, data=b"\0\0\0\0", relocs=[(0, 0, 6)]),
                    3: types.SimpleNamespace(name=".bss", code=False, data=b"\0\0\0\0", relocs=[]),
                    4: types.SimpleNamespace(name=".data", code=False, data=b"\x99\0\0\0", relocs=[]),
                    5: types.SimpleNamespace(name=".data", code=False, data=b"\x11\x11\x11\x11", relocs=[]),
                },
                symbols={0: fn_a, 1: ref_ext, 2: sym_null, 3: sym_bss, 4: sym_init_in_bss, 5: sym_conflict},
                defined_in=lambda n: [s for s in (fn_a, sym_null, sym_bss, sym_init_in_bss, sym_conflict) if s.section == n],
            )
            # b.obj defines _ext_good with a 1-byte content diff
            sym_ext_def = types.SimpleNamespace(name="_ext_good", section=1, value=0, storage=2, type=0)
            coff_b = types.SimpleNamespace(
                sections={1: types.SimpleNamespace(name=".data", code=False, data=b"\xDE\xAD\xBE\x00", relocs=[])},
                symbols={0: sym_ext_def},
                defined_in=lambda n: [sym_ext_def] if n == 1 else [],
            )
            fake_res = types.SimpleNamespace(symbol="_f", source="src/a.cpp", status="match", address=0x401000)
            with patch.object(decomp, "ROOT", root), patch.object(decomp, "BUILD", root / "build"), \
                    patch.object(decomp, "SPECIMEN", fake_specimen), \
                    patch.object(datacontent, "PeImage", return_value=fake_image), \
                    patch.object(datacontent, "parse_coff", side_effect=lambda p: coff_a if p.name == "a.obj" else coff_b), \
                    patch.object(decomp, "check", return_value=([fake_res], None)):
                out = datacontent.run()

            # 1. Cross-object _ext_good content diff caught!
            self.assertTrue(any(c["symbol"] == "_ext_good" and c.get("content_bytes") == 1 for c in out["content"]), out)
            # 2. Zero-addend reloc against retail NULL caught even though retail == ours!
            self.assertTrue(any(c["symbol"] == "_null_ptr_tbl" and c.get("wrong_reference_at") == 0 for c in out["content"]), out)
            # 3. Conflicting pins reported instead of hidden!
            self.assertTrue(any(c["symbol"] == "_conflict" for c in out["conflicts"]), out)
            # 4. Both storage mismatch directions caught!
            kinds = {(m["symbol"], m["kind"]) for m in out["storage_mismatches"]}
            self.assertIn(("_our_bss", "ours .bss vs retail non-zero initialized"), kinds)
            self.assertIn(("_our_init_in_bss", "ours non-zero initialized vs retail .bss"), kinds)

    def test_null_self_inference_static_leak_bss_1byte_unreadable_and_bad_relocs(self):
        import struct
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "src").mkdir()
            (root / "build").mkdir()
            for name in ("a", "b"):
                (root / f"src/{name}.cpp").write_text("")
                (root / f"build/{name}.obj").write_bytes(b"")
            fake_specimen = root / "BEA.exe"
            fake_specimen.write_bytes(b"MZ")

            # Retail memory:
            # 0x401000 (_f in a.obj): references _tbl_null (0x622010), _tbl_static_leak (0x622020), _bss1 (0x622030), _badrel (0x622040)
            mem = {}
            def put(va, b):
                for i, x in enumerate(b):
                    mem[va + i] = x
            put(0x401000, struct.pack("<IIII", 0x622010, 0x622020, 0x622030, 0x622040))
            put(0x622010, b"\x00\x00\x00\x00")      # retail NULL for DIR32 reloc -> _ext_data in b.obj (must NOT self-pin at 0!)
            put(0x622020, struct.pack("<I", 0x401050))  # retail points to 0x401050 (which is static _local_fn in b.obj!)
            put(0x622030, b"\x00\xFF\xFF\xFF")      # 1-byte terminal .bss is 0x00, adjacent byte is 0xFF (must NOT false-mismatch!)
            put(0x622040, b"\x00\x00\x00\x00")
            fake_image = types.SimpleNamespace(
                sections=[(".text", 0x401000, 0x100, 0, 0x100), (".data", 0x622000, 0x200, 0, 0x100)],
                read=lambda va, n: bytes(mem.get(va + i, 0) for i in range(n)),
            )

            fn_a = types.SimpleNamespace(name="_f", section=1, value=0, storage=2, type=0x20)
            sym_tbl_null = types.SimpleNamespace(name="_tbl_null", section=2, value=0, storage=2, type=0)
            sym_tbl_leak = types.SimpleNamespace(name="_tbl_static_leak", section=3, value=0, storage=2, type=0)
            sym_bss1 = types.SimpleNamespace(name="_bss1", section=4, value=0, storage=2, type=0)
            sym_badrel = types.SimpleNamespace(name="_badrel", section=5, value=0, storage=2, type=0)
            ref_ext_data = types.SimpleNamespace(name="_ext_data", section=0, value=0, storage=2, type=0)
            ref_ext_fn = types.SimpleNamespace(name="_local_fn", section=0, value=0, storage=2, type=0)
            coff_a = types.SimpleNamespace(
                sections={
                    1: types.SimpleNamespace(name=".text", code=True, data=b"\0" * 16,
                                             relocs=[(0, 1, 6), (4, 2, 6), (8, 3, 6), (12, 4, 6)]),
                    2: types.SimpleNamespace(name=".data", code=False, data=b"\0\0\0\0", relocs=[(0, 5, 6)]),
                    3: types.SimpleNamespace(name=".data", code=False, data=b"\0\0\0\0", relocs=[(0, 6, 6)]),
                    4: types.SimpleNamespace(name=".bss", code=False, data=b"\0", relocs=[]),  # 1-byte terminal .bss!
                    5: types.SimpleNamespace(name=".data", code=False, data=b"\0\0\0\0", relocs=[(0, 5, 6), (0, 5, 6)]),  # duplicate reloc!
                },
                symbols={0: fn_a, 1: sym_tbl_null, 2: sym_tbl_leak, 3: sym_bss1, 4: sym_badrel, 5: ref_ext_data, 6: ref_ext_fn},
                defined_in=lambda n: [s for s in (fn_a, sym_tbl_null, sym_tbl_leak, sym_bss1, sym_badrel) if s.section == n],
            )
            fn_b_static = types.SimpleNamespace(name="_local_fn", section=1, value=0, storage=3, type=0x20)
            sym_b_ext = types.SimpleNamespace(name="_ext_data", section=2, value=0, storage=2, type=0)
            coff_b = types.SimpleNamespace(
                sections={
                    1: types.SimpleNamespace(name=".text", code=True, data=b"\xc3", relocs=[]),
                    2: types.SimpleNamespace(name=".data", code=False, data=b"\x01\x02\x03\x04", relocs=[]),
                },
                symbols={0: fn_b_static, 1: sym_b_ext},
                defined_in=lambda n: [fn_b_static] if n == 1 else [sym_b_ext],
            )
            res_a = types.SimpleNamespace(symbol="_f", source="src/a.cpp", status="match", address=0x401000)
            res_b = types.SimpleNamespace(symbol="_local_fn", source="src/b.cpp", status="match", address=0x401050)
            with patch.object(decomp, "ROOT", root), patch.object(decomp, "BUILD", root / "build"), \
                    patch.object(decomp, "SPECIMEN", fake_specimen), \
                    patch.object(datacontent, "PeImage", return_value=fake_image), \
                    patch.object(datacontent, "parse_coff", side_effect=lambda p: coff_a if p.name == "a.obj" else coff_b), \
                    patch.object(decomp, "check", return_value=([res_a, res_b], None)):
                out = datacontent.run()

            # 1. NULL self-inference MUST be rejected as invalid pin AND wrong reference (never "references right"!)
            self.assertTrue(any(p["symbol"] == "_ext_data" and p["retail"] == "00000000" for p in out["invalid_pins"]), out)
            self.assertEqual(out["stats"].get("references right", 0), 0)
            self.assertTrue(any(c.get("symbol") == "_tbl_null" and c.get("wrong_reference_at") == 0 for c in out["content"]), out)
            # 2. Static _local_fn in b.obj MUST NOT resolve external reloc in a.obj!
            self.assertEqual(out["stats"].get("references into unpinned targets", 0), 1)
            # 3. 1-byte terminal .bss reads ONLY 1 byte (0x00), not adjacent 0xFF!
            self.assertEqual(out["stats"].get("bss_checked_zero", 0), 1)
            self.assertEqual(out["storage_mismatches"], [])
            # 4. Duplicate data relocation rejected!
            self.assertGreaterEqual(out["stats"].get("invalid_relocations", 0), 1)

    def test_negative_addend_on_retail_null_and_trailing_section_reloc_rejected(self):
        import struct
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "src").mkdir()
            (root / "build").mkdir()
            (root / "src/a.cpp").write_text("")
            (root / "build/a.obj").write_bytes(b"")
            fake_specimen = root / "BEA.exe"
            fake_specimen.write_bytes(b"MZ")
            # Retail at 0x401000 holds 0x00000000 (NULL), while COFF addend is -0x622010 (0xFF9DDFF0):
            # (0 - 0xFF9DDFF0) & 0xFFFFFFFF == 0x622010 (valid data VA!), which MUST be rejected BEFORE subtracting addend!
            # Also an unpinned data reloc with retail NULL + negative addend MUST be rejected as wrong reference!
            # Also a relocation at offset == len(sec.data) (4) in _tail_rel must be rejected by whole-section validation!
            mem = {}
            for i, b in enumerate(struct.pack("<III", 0x00000000, 0x622020, 0x622030)):
                mem[0x401000 + i] = b
            for i, b in enumerate(b"\x01\x02\x03\x04"):
                mem[0x622020 + i] = b
            for i, b in enumerate(b"\x00\x00\x00\x00"):
                mem[0x622030 + i] = b
            fake_image = types.SimpleNamespace(
                sections=[(".text", 0x401000, 0x100, 0, 0x100), (".data", 0x622000, 0x200, 0, 0x100)],
                read=lambda va, n: bytes(mem.get(va + i, 0) for i in range(n)),
            )
            neg_addend = (-0x622010) & 0xFFFFFFFF
            fn_a = types.SimpleNamespace(name="_f", section=1, value=0, storage=2, type=0x20)
            sym_neg = types.SimpleNamespace(name="_neg_target", section=2, value=0, storage=2, type=0)
            sym_tail = types.SimpleNamespace(name="_tail_rel", section=3, value=0, storage=2, type=0)
            sym_unpinned_null = types.SimpleNamespace(name="_unpinned_null", section=4, value=0, storage=2, type=0)
            ref_unknown = types.SimpleNamespace(name="_unknown_ext", section=0, value=0, storage=2, type=0)
            coff_a = types.SimpleNamespace(
                sections={
                    1: types.SimpleNamespace(name=".text", code=True, data=struct.pack("<III", neg_addend, 0, 0),
                                             relocs=[(0, 1, 6), (4, 2, 6), (8, 3, 6)]),
                    2: types.SimpleNamespace(name=".data", code=False, data=b"\x01\x02\x03\x04", relocs=[]),
                    3: types.SimpleNamespace(name=".data", code=False, data=b"\x01\x02\x03\x04", relocs=[(4, 1, 6)]),
                    4: types.SimpleNamespace(name=".data", code=False, data=struct.pack("<I", neg_addend), relocs=[(0, 4, 6)]),
                },
                symbols={0: fn_a, 1: sym_neg, 2: sym_tail, 3: sym_unpinned_null, 4: ref_unknown},
                defined_in=lambda n: [s for s in (fn_a, sym_neg, sym_tail, sym_unpinned_null) if s.section == n],
            )
            res_a = types.SimpleNamespace(symbol="_f", source="src/a.cpp", status="match", address=0x401000)
            with patch.object(decomp, "ROOT", root), patch.object(decomp, "BUILD", root / "build"), \
                    patch.object(decomp, "SPECIMEN", fake_specimen), \
                    patch.object(datacontent, "PeImage", return_value=fake_image), \
                    patch.object(datacontent, "parse_coff", return_value=coff_a), \
                    patch.object(decomp, "check", return_value=([res_a], None)):
                out = datacontent.run()
            self.assertTrue(any(p["symbol"] == "_neg_target" and p["retail"] == "00000000" for p in out["invalid_pins"]), out)
            self.assertGreaterEqual(out["stats"].get("invalid_relocations", 0), 1)
            self.assertEqual(out["stats"].get("references into unpinned targets", 0), 0)
            self.assertTrue(any(c.get("symbol") == "_unpinned_null" and c.get("wrong_reference_at") == 0 for c in out["content"]), out)

    def test_partial_build_and_unreadable_bss_fail_loudly(self):
        import struct
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "src").mkdir()
            (root / "build").mkdir()
            (root / "src/a.cpp").write_text("")
            (root / "src/b.cpp").write_text("")
            (root / "build/a.obj").write_bytes(b"")
            fake_specimen = root / "BEA.exe"
            fake_specimen.write_bytes(b"MZ")
            fake_image = types.SimpleNamespace(
                sections=[(".text", 0x401000, 0x100, 0, 0x100), (".data", 0x622000, 0x200, 0, 0x100)],
                read=lambda va, n: struct.pack("<I", 0x622010) if va == 0x401000 else None,
            )
            fn_a = types.SimpleNamespace(name="_f", section=1, value=0, storage=2, type=0x20)
            sym_bss = types.SimpleNamespace(name="_bss", section=2, value=0, storage=2, type=0)
            coff_a = types.SimpleNamespace(
                sections={
                    1: types.SimpleNamespace(name=".text", code=True, data=b"\0" * 4, relocs=[(0, 1, 6)]),
                    2: types.SimpleNamespace(name=".bss", code=False, data=b"\0\0\0\0", relocs=[]),
                },
                symbols={0: fn_a, 1: sym_bss},
                defined_in=lambda n: [fn_a] if n == 1 else [sym_bss],
            )
            res_a = types.SimpleNamespace(symbol="_f", source="src/a.cpp", status="match", address=0x401000)
            with patch.object(decomp, "ROOT", root), patch.object(decomp, "BUILD", root / "build"), \
                    patch.object(decomp, "SPECIMEN", fake_specimen), \
                    patch.object(datacontent, "PeImage", return_value=fake_image), \
                    patch.object(datacontent, "parse_coff", return_value=coff_a), \
                    patch.object(decomp, "check", return_value=([res_a], None)):
                with self.assertRaisesRegex(SystemExit, "missing 1 compiled object"):
                    datacontent.run()
                out = datacontent.run(allow_partial=True)
            self.assertEqual(out["stats"].get("bss_checked_zero", 0), 0)
            self.assertEqual(out["stats"].get("skipped_unreadable", 0), 1)
            self.assertEqual(len(out["storage_mismatches"]), 1)


if __name__ == "__main__":
    unittest.main()
