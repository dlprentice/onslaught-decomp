"""Focused tests for tools/objmap.py: note-column preservation, --help, and input guards (no specimen needed)."""
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import objmap

decomp = objmap.decomp


class ObjectsTsvNotes(unittest.TestCase):
    def test_preserves_sixth_note_column_and_omits_when_absent(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "objects.tsv"
            note = 'not in this tree: Microsoft DirectX SDK sample code (README, "What is left out")'
            quoted_note = '"quoted" note with "internal quotes"'
            path.write_text(
                "first\tlast\tfile\tfunctions\tnextInitializer\tnote\n"
                f"0x00505210\t0x00505210\twavread.cpp\t1\t0x005056c0\t{note}\n"
                f"0x0053fb00\t0x0053fb00\tDXFont.cpp\t1\t0x00540a40\t{quoted_note}\n"
                "0x00402ad0\t0x00402ad0\tAirUnit.cpp\t1\t0x00403c40\t\n"
            )
            has_note, notes = objmap.existing_notes(path)
            self.assertTrue(has_note)
            self.assertEqual(notes, {"wavread.cpp": note, "DXFont.cpp": quoted_note, "AirUnit.cpp": ""})

            rows = [
                (0x00402AD0, 0x00402AD0, "AirUnit.cpp", 1, 0x00403C40),
                (0x00505210, 0x00505210, "wavread.cpp", 1, 0x005056C0),
                (0x0053FB00, 0x0053FB00, "DXFont.cpp", 1, 0x00540A40),
                (0x00540B00, 0x00540B00, "NewFile.cpp", 2, None),
            ]
            objmap.write_objects_tsv(path, rows, has_note, notes)
            lines = path.read_text().splitlines()
            self.assertEqual(lines[0], "first\tlast\tfile\tfunctions\tnextInitializer\tnote")
            self.assertEqual(lines[1], "0x00402ad0\t0x00402ad0\tAirUnit.cpp\t1\t0x00403c40\t")
            self.assertEqual(lines[2], f"0x00505210\t0x00505210\twavread.cpp\t1\t0x005056c0\t{note}")
            self.assertEqual(lines[3], f"0x0053fb00\t0x0053fb00\tDXFont.cpp\t1\t0x00540a40\t{quoted_note}")
            self.assertEqual(lines[4], "0x00540b00\t0x00540b00\tNewFile.cpp\t2\t\t")

            plain = Path(d) / "plain.tsv"
            plain.write_text("first\tlast\tfile\tfunctions\tnextInitializer\n0x1\t0x1\ta.cpp\t1\t0x2\n")
            has_plain_note, plain_notes = objmap.existing_notes(plain)
            self.assertFalse(has_plain_note)
            self.assertEqual(plain_notes, {})
            objmap.write_objects_tsv(plain, [(1, 1, "a.cpp", 1, 2)], has_plain_note, plain_notes)
            self.assertEqual(plain.read_text().splitlines(),
                             ["first\tlast\tfile\tfunctions\tnextInitializer", "0x00000001\t0x00000001\ta.cpp\t1\t0x00000002"])


class CliAndGuards(unittest.TestCase):
    def test_help_exits_zero_without_touching_objects_tsv(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d)
            target = cfg / "objects.tsv"
            target.write_text("untouched\n")
            buf = io.StringIO()
            with patch.object(decomp, "CONFIG", cfg), contextlib.redirect_stdout(buf):
                with self.assertRaises(SystemExit) as stopped:
                    objmap.main(["--help"])
            self.assertEqual(stopped.exception.code, 0)
            self.assertIn("usage:", buf.getvalue())
            self.assertEqual(target.read_text(), "untouched\n")

    def test_unset_specimen_stops_naming_bea_pristine(self):
        with patch.object(decomp, "SPECIMEN", decomp.UNSET / "BEA_PRISTINE"):
            with self.assertRaises(SystemExit) as stopped:
                objmap.main([])
        self.assertIn("BEA_PRISTINE", str(stopped.exception))
        self.assertNotIn("nonexistent-unset", str(stopped.exception))

    def test_rtti_help_and_unset_specimen_guard(self):
        from tools import rtti
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as stopped:
                rtti.main(["--help"])
        self.assertEqual(stopped.exception.code, 0)
        self.assertIn("usage:", buf.getvalue())
        with patch.object(rtti.decomp, "SPECIMEN", rtti.decomp.UNSET / "BEA_PRISTINE"):
            with self.assertRaises(SystemExit) as stopped:
                rtti.main([])
        self.assertIn("BEA_PRISTINE", str(stopped.exception))
        self.assertNotIn("nonexistent-unset", str(stopped.exception))


if __name__ == "__main__":
    unittest.main()
