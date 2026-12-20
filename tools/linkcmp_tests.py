"""Focused tests for tools/linkcmp.py: map parsing, the loaded view, section and symbol tallies. No specimen needed."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools import linkcmp

decomp = linkcmp.decomp


def image(sections):
    """sections: [(name, va, vsize, raw bytes)] laid out one after another in the file."""
    data, rows = bytearray(), []
    for name, va, vsize, raw in sections:
        rows.append((name, va, vsize, len(data), len(raw)))
        data += raw
    return SimpleNamespace(data=bytes(data), sections=rows)


class MapFile(unittest.TestCase):
    def test_publics_with_object_and_flags(self):
        text = (" Timestamp is 3ed21313 (Mon May 26 09:13:55 2003)\n\n"
                "  Address         Publics by Value              Rva+Base     Lib:Object\n\n"
                " 0001:00000000       ?Set@C@@QAEXXZ             00401000 f   activereader.obj\n"
                " 0002:00000010       ?gValue@@3HA               005d8010     game.obj\n"
                " 0000:00000000       ___ImageBase               00400000     <linker-defined>\n")
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.map"
            p.write_text(text)
            self.assertEqual(linkcmp.read_map(p), {"?Set@C@@QAEXXZ": (0x401000, "activereader.obj"),
                                                   "?gValue@@3HA": (0x5D8010, "game.obj")})


class Sections(unittest.TestCase):
    def test_tail_past_raw_data_reads_as_zero_and_unmapped_bytes_differ(self):
        retail = image([(".data", 0x1000, 8, b"\1\2\0\0")])
        same = image([(".data", 0x1000, 8, b"\1\2")])
        short = image([(".data", 0x1000, 4, b"\1\2\0\0")])
        self.assertEqual(linkcmp.compare_sections(retail, same, 4)[0]["equal"], 8)
        row = linkcmp.compare_sections(retail, short, 4)[0]
        self.assertEqual((row["equal"], row["first_diffs"]), (4, [("00001004", 4)]))

    def test_differing_bytes_are_reported_as_ranges(self):
        retail = image([(".text", 0x401000, 6, b"\x90" * 6)])
        cand = image([(".text", 0x401000, 6, b"\x90\xcc\xcc\x90\x90\xcc")])
        row = linkcmp.compare_sections(retail, cand, 8)[0]
        self.assertEqual((row["equal"], row["first_diffs"]), (3, [("00401001", 2), ("00401005", 1)]))


class Symbols(unittest.TestCase):
    def test_tally_counts_present_matching_and_moved_symbols(self):
        publics = {"a": (0x10, "x.obj"), "b": (0x24, "x.obj")}
        out = linkcmp.compare_symbols(publics, {"a": 0x10, "c": 0x30}, {"b": 0x20})
        self.assertEqual(out["implied_symbols"]["at_retail_address"], 1)
        self.assertEqual(out["implied_symbols"]["in_map"], 1)
        self.assertEqual(out["annotated_functions"]["elsewhere"], [("b", "00000024", "00000020")])


class InputGuards(unittest.TestCase):
    def test_write_expected_requires_specimen_when_unset(self):
        with tempfile.TemporaryDirectory() as d, patch.object(decomp, "SPECIMEN", decomp.UNSET / "BEA_PRISTINE"):
            with self.assertRaises(SystemExit) as stopped:
                linkcmp.write_expected(Path(d) / "exp.json")
        self.assertIn("BEA_PRISTINE", str(stopped.exception))
        self.assertNotIn("nonexistent-unset", str(stopped.exception))


class WholeFileMasked(unittest.TestCase):
    def _minimal_pe(self) -> bytearray:
        buf = bytearray(0x400)
        buf[0:2] = b"MZ"
        buf[0x3C:0x40] = (0x80).to_bytes(4, "little")
        buf[0x40:0x48] = b"DOSSTUB!"
        buf[0x60:0x68] = b"DanSRich"
        buf[0x80:0x84] = b"PE\0\0"
        buf[0x88:0x8C] = (0x3ED21313).to_bytes(4, "little")  # TimeDateStamp at pe + 8..pe + 12
        buf[0x180:0x188] = b".text\0\0\0"
        buf[0x1F0:0x1F4] = b"\x00\x00\x00\x00"  # inter-section raw padding
        buf[0x200:0x204] = b"\x90\x90\x90\xc3"
        buf[0x3F0:0x3F4] = b"OVLY"  # trailing overlay
        return buf

    def test_only_the_four_byte_pe_timestamp_is_masked(self):
        base = bytes(self._minimal_pe())
        ts_only = bytearray(base)
        ts_only[0x88:0x8C] = (0x12345678).to_bytes(4, "little")
        self.assertTrue(linkcmp.whole_file_equal_masked(base, bytes(ts_only)))

        for label, offset in (
            ("dos_stub", 0x42),
            ("rich_header", 0x62),
            ("pe_signature", 0x80),
            ("pe_machine", 0x84),
            ("pe_after_timestamp", 0x8C),
            ("section_header", 0x182),
            ("raw_padding", 0x1F2),
            ("code_body", 0x201),
            ("overlay", 0x3F2),
        ):
            mut = bytearray(base)
            mut[offset] ^= 0xFF
            self.assertFalse(linkcmp.whole_file_equal_masked(base, bytes(mut)), f"{label} mutation must fail")

        self.assertFalse(linkcmp.whole_file_equal_masked(base, base + b"\0"))


    def test_write_expected_keeps_only_matches_and_object_qualified_statics(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "src").mkdir()
            (root / "build").mkdir()
            a_src, b_src = root / "src/a.cpp", root / "src/b.cpp"
            a_obj, b_obj = root / "build/a.obj", root / "build/b.obj"
            for p in (a_src, b_src, a_obj, b_obj):
                p.write_bytes(b"x")
            results = [
                decomp.FunctionResult(0x401000, "_helper", "src/a.cpp", "match", 10),
                decomp.FunctionResult(0x402000, "_helper", "src/b.cpp", "match", 10),
                decomp.FunctionResult(0x403000, "_broken", "src/b.cpp", "bytes", 10),
            ]
            checker = SimpleNamespace(discovered={"_g": {0x500000}})
            out = root / "exp.json"
            with patch.object(decomp, "ROOT", root), patch.object(decomp, "BUILD", root / "build"), \
                    patch.object(decomp, "require_inputs", return_value=None), \
                    patch.object(decomp, "sources", return_value=[a_src, b_src]), \
                    patch.object(decomp, "check", return_value=(results, checker)):
                linkcmp.write_expected(out)
            import json
            from tools import placemap
            data = json.loads(out.read_text())
            self.assertNotIn("_broken", data["functions"])
            self.assertEqual(data["functions_by_object"], {"a.obj::_helper": 0x401000, "b.obj::_helper": 0x402000})
            frozen = placemap.frozen_expected(out)
            self.assertEqual(frozen[("_helper", "a.obj")], 0x401000)
            self.assertEqual(frozen[("_helper", "b.obj")], 0x402000)

    def test_compare_symbols_uses_functions_by_object_for_same_named_statics(self):
        publics = {"_local": (0x402000, "b.obj")}
        p_by_obj = {("a.obj", "_local"): 0x401000, ("b.obj", "_local"): 0x402000}
        out = linkcmp.compare_symbols(
            publics,
            {},
            {},
            functions_by_object={"a.obj::_local": 0x401000, "b.obj::_local": 0x402000},
            publics_by_object=p_by_obj,
            static_functions_by_object={"a.obj::_local", "b.obj::_local"},
        )
        self.assertEqual(out["annotated_functions"]["expected"], 2)
        self.assertEqual(out["annotated_functions"]["in_map"], 2)
        self.assertEqual(out["annotated_functions"]["at_retail_address"], 2)


if __name__ == "__main__":
    unittest.main()
