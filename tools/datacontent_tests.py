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
            self.assertEqual(out, {"pinned": 0, "stats": {}, "content": []})


if __name__ == "__main__":
    unittest.main()
