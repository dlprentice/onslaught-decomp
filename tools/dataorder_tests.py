"""Focused tests for tools/dataorder.py: map key parsing and --section filtering (no link or specimen needed)."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from tools import dataorder


class ReadMap(unittest.TestCase):
    def test_strips_obj_suffix_only_and_keeps_non_obj_names_intact(self):
        sample = (
            " 0002:00000010       _gHudVal               005d8010     Hud.obj\n"
            " 0003:00000020       _gLibSym               00622020     libcustom\n"
            " 0003:00000030       _gNoObj                00622030     \n"
        )
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "BEA.map"
            p.write_text(sample)
            got = dataorder.read_map(p)
        self.assertEqual(got["_gHudVal"], (0x005D8010, "hud.obj"))
        self.assertEqual(got["hud:_gHudVal"], (0x005D8010, "hud.obj"))
        self.assertEqual(got["_gLibSym"], (0x00622020, "libcustom"))
        self.assertEqual(got["libcustom:_gLibSym"], (0x00622020, "libcustom"))
        self.assertNotIn("libcu:_gLibSym", got)
        self.assertEqual(got["_gNoObj"], (0x00622030, ""))
        self.assertNotIn(":_gNoObj", got)


class SectionFilter(unittest.TestCase):
    def test_section_flag_filters_measured_output_and_json(self):
        sample_map = (
            " 0002:00000010       _rSym                  005d8010     a.obj\n"
            " 0003:00000020       _dSym                  00622020     b.obj\n"
        )
        expected = {"implied": {"_rSym": 0x005D8010, "_dSym": 0x00622020}}
        with tempfile.TemporaryDirectory() as d:
            m = Path(d) / "BEA.map"
            e = Path(d) / "expected.json"
            j_all = Path(d) / "all.json"
            j_data = Path(d) / "data.json"
            m.write_text(sample_map)
            e.write_text(json.dumps(expected))
            with contextlib.redirect_stdout(io.StringIO()):
                dataorder.main([str(m), str(e), "--json", str(j_all)])
                dataorder.main([str(m), str(e), "--section", ".data", "--json", str(j_data)])
            self.assertEqual(sorted(json.loads(j_all.read_text())), [".data", ".rdata"])
            self.assertEqual(sorted(json.loads(j_data.read_text())), [".data"])


if __name__ == "__main__":
    unittest.main()
