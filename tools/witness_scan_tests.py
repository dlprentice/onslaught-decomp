"""Unit tests for tools/witness_scan.py (no compiles): `python3 -m unittest tools.witness_scan_tests`."""
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import witness_scan as ws  # noqa: E402


class Ranges(unittest.TestCase):
    def test_ranges_and_lists(self):
        self.assertEqual(ws.parse_range("0-3,7,9-10"), [0, 1, 2, 3, 7, 9, 10])


class Anchors(unittest.TestCase):
    LINES = ['#include "common.h"', '#include "a.h"', "int x;", "extern SINT\tperforming_stress_test;"]

    def test_first_and_last_include(self):
        self.assertEqual(ws.anchor_line(self.LINES, ws.W["fgr"], "first"), 0)
        self.assertEqual(ws.anchor_line(self.LINES, ws.W["fgr"], "last"), 1)
        self.assertEqual(ws.anchor_line(self.LINES, ws.W["fgr"]), 1)

    def test_spec_anchor_must_match_once(self):
        self.assertEqual(ws.anchor_line(self.LINES, ws.W["dds"]), 3)
        with self.assertRaises(SystemExit):
            ws.anchor_line(self.LINES[:3], ws.W["dds"])

    def test_probe_stays_before_trailing_comments_and_refuses_consecutive_directives(self):
        original = b"// \xe9\r\nextern SINT\tperforming_stress_test; // anchor\r\n"
        at = ws.probe_offset(original, ws.W["dds"], "spec")
        self.assertEqual(original[at:], b" // anchor\r\n")
        with self.assertRaisesRegex(ValueError, "no room"):
            ws.probe_offset(b'#include "a.h"\n#include "b.h"\n', ws.W["fgr"], "first")


class Judge(unittest.TestCase):
    def test_pass_and_fail(self):
        ok = "match        00470650 CGame__DrawDebugStuff     src/game.cpp\nmatch 00470660 Other src/game.cpp\n"
        bad = "bytes        00470650 CGame__DrawDebugStuff     src/game.cpp  (1 bytes differ)\n"
        self.assertTrue(ws.judge(ok, "", ws.W["dds"])["pass"])
        self.assertFalse(ws.judge(bad, "", ws.W["dds"])["pass"])
        self.assertFalse(ws.judge("", "", ws.W["dds"])["pass"])
        self.assertFalse(ws.judge(ok + "src/game.cpp: compile failed\n", "", ws.W["dds"])["pass"])

    def test_dmg_row(self):
        ok = "match        00440c70 CDamage__LoadDamageTexture   src/damage.cpp\n"
        bad = "bytes        00440c70 CDamage__LoadDamageTexture   src/damage.cpp  (219 bytes differ)\n"
        self.assertTrue(ws.judge(ok, "", ws.W["dmg"])["pass"])
        self.assertFalse(ws.judge(bad, "", ws.W["dmg"])["pass"])

    def test_cpd_rows_all_must_match(self):
        a = "match 004c24c0 CPDTimeline__VFunc_6 src/ParticleDescriptor.cpp\nmatch 004c25c0 CPDTimeline__VFunc_7 src/p.cpp\n"
        b = a + "size  004c2620 CPDTimeline__VFunc_9 src/p.cpp (4 bytes differ)\n"
        self.assertTrue(ws.judge(a, "", ws.W["cpd"])["pass"])
        self.assertFalse(ws.judge(b, "", ws.W["cpd"])["pass"])

    def test_vtable_cannot_replace_a_function_or_hide_a_table_mismatch(self):
        table = "vtable       CPDTimeline @ 00500000: "
        function = "match 004c24c0 CPDTimeline__VFunc_6 src/ParticleDescriptor.cpp\n"
        self.assertIn("error", ws.judge(table + "match\n", "", ws.W["cpd"]))
        self.assertTrue(ws.judge(function + table + "match\n", "", ws.W["cpd"])["pass"])
        rows = function + table + "slot 1: differs\n" + table + "match\n"
        self.assertFalse(ws.judge(rows, "", ws.W["cpd"])["pass"])

    def test_a_later_match_at_the_same_address_cannot_hide_a_mismatch(self):
        rows = "bytes 00470650 First src/game.cpp\nmatch 00470650 Second src/game.cpp\n"
        self.assertFalse(ws.judge(rows, "", ws.W["dds"])["pass"])


class StateOnly(unittest.TestCase):
    def test_checker_error_overrides_partial_output_and_preserves_the_diagnostic(self):
        child = subprocess.CompletedProcess([], 7, "match 00470650 Draw src/game.cpp\n", "missing input\n")
        with tempfile.TemporaryDirectory() as d, patch.object(ws.subprocess, "run", return_value=child), \
                contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as err:
            report = Path(d) / "result.json"
            code = ws.main([d, "dds", "--state-only", "--json", str(report)])
            self.assertEqual(code, 2)
            self.assertIn("missing input", err.getvalue())
            self.assertIn("7", err.getvalue())
            self.assertNotIn("PASS", output.getvalue())
            self.assertNotIn("missing input", report.read_text())
            data = json.loads(report.read_text())
            self.assertIn("status 7", data["results"]["0"]["error"])
            self.assertFalse(data["results"]["0"]["pass"])
            self.assertEqual(data["passing"], [])

    def test_completed_comparison_distinguishes_mismatch_from_absent_witness(self):
        for rows, expected in (("match 00470650 Draw src/game.cpp\n", 0),
                               ("bytes 00470650 Draw src/game.cpp\n", 1),
                               ("match 00470660 Other src/game.cpp\n", 2)):
            child = subprocess.CompletedProcess([], 0, rows, "")
            with self.subTest(rows=rows), patch.object(ws.subprocess, "run", return_value=child), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(ws.main([".", "dds", "--state-only"]), expected)

    def test_state_only_never_rewrites_tracked_source_file(self):
        with tempfile.TemporaryDirectory() as d:
            wt = Path(d)
            src = wt / "src/damage.cpp"
            src.parent.mkdir(parents=True)
            content = '#include "common.h"\nint x;\n'
            src.write_text(content)
            src.chmod(0o444)
            mtime_before = src.stat().st_mtime_ns
            try:
                with patch.object(ws, "check", return_value={"compile_failed": False, "rows": {"00440c70": "match"}, "pass": True}), \
                        contextlib.redirect_stdout(io.StringIO()):
                    ws.main([str(wt), "dmg", "--state-only"])
                self.assertEqual(src.read_text(), content)
                self.assertEqual(src.stat().st_mtime_ns, mtime_before)
            finally:
                src.chmod(0o644)


class Sweep(unittest.TestCase):
    def test_include_probe_preserves_the_directive_and_line_numbers(self):
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / "src/FEPGoodies.cpp"
            source.parent.mkdir()
            original = b'#include "fixture.h" // last include\n// next line\nint x;\n'
            source.write_bytes(original)

            def observe(*args):
                lines = source.read_bytes().splitlines()
                self.assertEqual(lines[0], original.splitlines()[0])
                self.assertTrue(lines[1].lstrip().startswith(b"void PchProbeDecl0();"))
                self.assertEqual(lines[2:], [b"int x;"])
                return {"pass": True, "rows": {"0045e0d0": "match"}}

            with patch.object(ws, "check", side_effect=observe), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(ws.main([d, "fgr", "--k", "1"]), 0)
            self.assertEqual(source.read_bytes(), original)

    def test_mixed_results_and_interrupted_sweep_restore_source(self):
        match = subprocess.CompletedProcess([], 0, "match 0045e0d0 Render src/FEPGoodies.cpp\n", "")
        mismatch = subprocess.CompletedProcess([], 0, "bytes 0045e0d0 Render src/FEPGoodies.cpp\n", "")
        error = subprocess.CompletedProcess([], 1, "", "compile failed\n")
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / "src/FEPGoodies.cpp"
            source.parent.mkdir()
            original = b'#include "fixture.h"\r\nint x;\r\n'
            source.write_bytes(original)
            for children, expected in (([match, mismatch, match], 0), ([match, error], 2)):
                with self.subTest(expected=expected), patch.object(ws.subprocess, "run", side_effect=children), \
                        contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(ws.main([d, "fgr", "--k", "0-2"]), expected)
                    self.assertEqual(source.read_bytes(), original)
                    if expected == 0:
                        self.assertIn("passing k = [0, 2]", out.getvalue())
                    else:
                        self.assertNotIn("passing k", out.getvalue())


    def test_check_passes_allow_mismatch_to_decomp(self):
        seen = []

        def fake_run(cmd, **kwargs):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "bytes 00470650 Draw src/game.cpp\n", "")

        with patch.object(ws.subprocess, "run", side_effect=fake_run):
            res = ws.check(Path("."), ws.W["dds"])
        self.assertIn("--allow-mismatch", seen[0])
        self.assertFalse(res["pass"])
        self.assertNotIn("error", res)


if __name__ == "__main__":
    unittest.main()
