"""Focused tests for tools/rttiorder.py: order scoring, locator names and the declaration variant. No compiler."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import rttiorder

decomp = rttiorder.decomp


class Order(unittest.TestCase):
    def test_longest_run_counts_items_in_retail_order(self):
        self.assertEqual(rttiorder.longest_run([0, 1, 2, 3]), 4)
        self.assertEqual(rttiorder.longest_run([3, 2, 1, 0]), 1)
        self.assertEqual(rttiorder.longest_run([7, 9, 8, 1, 0, 3, 5, 6, 2, 4, 10]), 5)

    def test_compare_uses_pinned_locators_only(self):
        implied = {"??_R4CA@@6B@": 0x30, "??_R4CB@@6B@": "10", "??_R4CC@@6B@": 0x20}
        r = rttiorder.compare(["??_R4CA@@6B@", "??_R4CX@@6B@", "??_R4CB@@6B@", "??_R4CC@@6B@"], implied)
        self.assertEqual(r["retail"], ["??_R4CB@@6B@", "??_R4CC@@6B@", "??_R4CA@@6B@"])
        self.assertEqual((r["run"], r["n"]), (2, 3))
        self.assertIsNone(rttiorder.compare(["??_R4CA@@6B@"], implied))

    def test_class_of_skips_templates(self):
        self.assertEqual(rttiorder.class_of("??_R4CUnitInitThing@@6B@"), "CUnitInitThing")
        self.assertEqual(rttiorder.class_of("??_R4CRocket@@6BIRenderableThing@@@"), "CRocket")
        self.assertIsNone(rttiorder.class_of("??_R4?$CArray@H@@6B@"))


class Variant(unittest.TestCase):
    TEXT = '#include\t"Common.h"\n#include\t"InitThing.h"\n\nvoid f()\n{\n}\n'

    def test_line_goes_after_the_pch_include_and_absorbs_a_blank_line(self):
        body, kept = rttiorder.variant(self.TEXT, ["CB", "CA"], pch=True)
        self.assertTrue(kept)
        self.assertEqual(body.split("\n")[1], "class CB;class CA;")
        self.assertEqual(len(body.split("\n")), len(self.TEXT.split("\n")))

    def test_no_blank_line_means_the_line_count_changes(self):
        body, kept = rttiorder.variant('#include "common.h"\nvoid f();\n', ["CA"], pch=True)
        self.assertFalse(kept)
        self.assertEqual(body.split("\n")[1], "class CA;")

    def test_without_the_pch_the_line_goes_first(self):
        body, kept = rttiorder.variant('#include "asminstruction.h"\n\nint x;\n', ["CA"], pch=False)
        self.assertEqual(body.split("\n")[0], "class CA;")
        self.assertTrue(kept)


class SelectionAndGuards(unittest.TestCase):
    def test_accepted_variant_always_beats_unaccepted_and_baseline_is_not_replaced_without_gain(self):
        self.assertFalse(rttiorder.better_variant(3, True, 3, False, base_run=3))
        self.assertTrue(rttiorder.better_variant(5, False, 3, False, base_run=3))
        self.assertTrue(rttiorder.better_variant(4, True, 5, False, base_run=3))
        self.assertFalse(rttiorder.better_variant(5, False, 4, True, base_run=3))
        self.assertTrue(rttiorder.better_variant(5, True, 4, True, base_run=3))

    def test_search_does_not_stop_early_on_unaccepted_full_run_and_prefers_accepted(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            src = root / "src/Foo.cpp"
            src.parent.mkdir(parents=True)
            src.write_text('#include "common.h"\n\nvoid f() {}\n')
            obj = root / "build/Foo.obj"
            obj.parent.mkdir(parents=True)
            obj.write_bytes(b"")
            implied = {"??_R4CA@@6B@": 0x10, "??_R4CB@@6B@": 0x20, "??_R4CC@@6B@": 0x30}
            # Baseline has run=1 (CC, CB, CA).
            # Trial 1 (classes[::-1] = [CC, CB, CA]): reaches run=3 but code differs -> unaccepted.
            # Trial 2 (classes = [CA, CB, CC]): reaches run=2 and code matches -> accepted!
            # Greedy trial adds a class and reaches run=3 accepted!
            trial_outcomes = [
                (["??_R4CA@@6B@", "??_R4CB@@6B@", "??_R4CC@@6B@"], {"_f": b"CHANGED"}),  # unaccepted run=3
                (["??_R4CA@@6B@", "??_R4CC@@6B@", "??_R4CB@@6B@"], {"_f": b"ORIG"}),     # accepted run=2
            ]
            seen_trials = []

            def fake_cl(copy, flags, output):
                probe = Path(output[-1][5:].replace("\\", "/"))
                seen_trials.append(copy.read_text().splitlines()[1])
                probe.write_bytes(b"probe")

            def fake_locators(p):
                if p == obj:
                    return ["??_R4CC@@6B@", "??_R4CB@@6B@", "??_R4CA@@6B@"]
                return trial_outcomes[len(seen_trials) - 1][0]

            def fake_code_bytes(p):
                if p == obj:
                    return {"_f": b"ORIG"}
                return trial_outcomes[len(seen_trials) - 1][1]

            with patch.object(decomp, "ROOT", root), patch.object(decomp, "BUILD", root / "build"), \
                    patch.object(decomp, "check_toolchain", return_value=None), \
                    patch.object(decomp, "flags_for", return_value=["/O2", "/Yucommon.h"]), \
                    patch.object(rttiorder.bsscreate, "source_of", return_value=src), \
                    patch.object(rttiorder.bsscreate, "_cl", side_effect=fake_cl), \
                    patch.object(rttiorder, "locators", side_effect=fake_locators), \
                    patch.object(rttiorder, "code_bytes", side_effect=fake_code_bytes):
                res = rttiorder.search(obj, implied, cap=2)
            self.assertEqual(len(seen_trials), 2, "unaccepted run==n must not break before trying classes")
            self.assertTrue(res["accepted"])
            self.assertEqual(res["after"], 2)
            self.assertEqual(res["decls"], ["CA", "CB", "CC"])

    def test_greedy_step_does_not_let_non_improving_accepted_trial_drop_improving_candidate(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            src = root / "src/Foo.cpp"
            src.parent.mkdir(parents=True)
            src.write_text('#include "common.h"\n\nvoid f() {}\n')
            obj = root / "build/Foo.obj"
            obj.parent.mkdir(parents=True)
            obj.write_bytes(b"")
            implied = {"??_R4CA@@6B@": 0x10, "??_R4CB@@6B@": 0x20, "??_R4CC@@6B@": 0x30}
            base_locs = ["??_R4CC@@6B@", "??_R4CB@@6B@", "??_R4CA@@6B@"]          # run=1
            improved_locs = ["??_R4CA@@6B@", "??_R4CC@@6B@", "??_R4CB@@6B@"]      # run=2
            # Initial trials do not improve (run=1, accepted). In greedy step:
            # ["CA"] improves to run=2 (unaccepted), while ["CB"] and ["CC"] stay at run=1 (accepted).
            # Non-improving accepted trials must not overwrite ["CA"] and cause greedy search to drop it.
            outcomes = {
                "class CA;": (improved_locs, {"_f": b"CHANGED"}),
            }
            last_line = [""]

            def fake_cl(copy, flags, output):
                probe = Path(output[-1][5:].replace("\\", "/"))
                last_line[0] = copy.read_text().splitlines()[1]
                probe.write_bytes(b"probe")

            def fake_locators(p):
                if p == obj:
                    return base_locs
                return outcomes.get(last_line[0], (base_locs, {"_f": b"ORIG"}))[0]

            def fake_code_bytes(p):
                if p == obj:
                    return {"_f": b"ORIG"}
                return outcomes.get(last_line[0], (base_locs, {"_f": b"ORIG"}))[1]

            with patch.object(decomp, "ROOT", root), patch.object(decomp, "BUILD", root / "build"), \
                    patch.object(decomp, "check_toolchain", return_value=None), \
                    patch.object(decomp, "flags_for", return_value=["/O2", "/Yucommon.h"]), \
                    patch.object(rttiorder.bsscreate, "source_of", return_value=src), \
                    patch.object(rttiorder.bsscreate, "_cl", side_effect=fake_cl), \
                    patch.object(rttiorder, "locators", side_effect=fake_locators), \
                    patch.object(rttiorder, "code_bytes", side_effect=fake_code_bytes):
                res = rttiorder.search(obj, implied, cap=12)
            self.assertEqual(res["after"], 2)
            self.assertEqual(res["decls"], ["CA"])
            self.assertFalse(res["accepted"])

    def test_search_command_checks_toolchain_when_vc6_unset(self):
        with tempfile.TemporaryDirectory() as d:
            exp = Path(d) / "exp.json"
            exp.write_text(json.dumps({"implied": {}}))
            with patch.object(decomp, "VC6", decomp.UNSET / "BEA_VC6"):
                with self.assertRaises(SystemExit) as stopped:
                    rttiorder.main(["search", "Foo", "--expected", str(exp)])
        self.assertIn("BEA_VC6", str(stopped.exception))
        self.assertNotIn("nonexistent-unset", str(stopped.exception))


if __name__ == "__main__":
    unittest.main()
