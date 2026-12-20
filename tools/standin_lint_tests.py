"""Unit tests for tools/standin_lint.py (closed STAND-IN taxonomy and breakdown)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tools import standin_lint as sl


class StandInLintRuleTests(unittest.TestCase):
    def test_accepts_every_closed_tag(self):
        lines = [f"// STAND-IN ({tag}): rationale" for tag in sl.CLOSED_TAGS]
        markers, violations = sl.lint_lines("src/sample.cpp", lines)
        self.assertEqual(violations, [])
        self.assertEqual([m.tag for m in markers], list(sl.CLOSED_TAGS))

    def test_rejects_untagged_standin(self):
        _, violations = sl.lint_lines("src/sample.cpp", ["// STAND-IN: missing category tag"])
        self.assertEqual(len(violations), 1)
        self.assertIn("untagged", violations[0].reason)

    def test_rejects_unknown_tag(self):
        _, violations = sl.lint_lines("src/sample.cpp", ["// STAND-IN (made-up-tag): bad"])
        self.assertEqual(len(violations), 1)
        self.assertIn("unknown STAND-IN tag", violations[0].reason)

    def test_rejects_plural_and_malformed_tokens_and_trailing_chars(self):
        for bad in (
            "// Two STAND-INs here",
            "// STAND-IN2 (scheduling): numeric suffix",
            "// STAND-IN_foo (scheduling): underscore suffix",
            "// STAND-IN (scheduling)extra: glued suffix",
        ):
            with self.subTest(bad=bad):
                _, violations = sl.lint_lines("src/sample.cpp", [bad])
                self.assertEqual(len(violations), 1, bad)

    def test_scans_c_files_for_violations(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "src").mkdir()
            (root / "src" / "bad.c").write_text("/* STAND-IN (bad-tag): oops */\n")
            _, violations = sl.lint_tree(root)
            self.assertEqual(len(violations), 1)
            self.assertEqual(violations[0].path, "src/bad.c")

    def test_allows_lowercase_prose_stand_ins(self):
        markers, violations = sl.lint_lines("src/sample.cpp", ["// Matched with two labelled stand-ins below."])
        self.assertEqual(markers, [])
        self.assertEqual(violations, [])

    def test_rejects_internal_process_wording_on_marker(self):
        bad_note = "// STAND-IN (scheduling): " + "review" + " " + "F 2026-10-15 measured against plain"
        _, violations = sl.lint_lines("src/sample.cpp", [bad_note])
        self.assertEqual(len(violations), 1)
        self.assertIn("internal process wording", violations[0].reason)


class BreakdownAttributionTests(unittest.TestCase):
    def _make_tree(self, tmp: Path) -> None:
        (tmp / "config").mkdir(parents=True)
        (tmp / "src").mkdir(parents=True)
        (tmp / "linklib").mkdir(parents=True)
        (tmp / "config" / "functions.tsv").write_text(
            "address\tbytes\tname\n"
            "0x00401000\t100\tCFoo__Natural\n"
            "0x00401100\t200\tCFoo__DirectStandIn\n"
            "0x00401200\t300\tCFoo__HelperStandIn\n"
            "0x00401300\t400\tCFoo__HeaderHelperStandIn\n"
        )
        (tmp / "config" / "function-corrections.tsv").write_text("address\tbytes\tkind\treason\n")
        (tmp / "src" / "helper.h").write_text(
            "// STAND-IN (inline-budget): header wrapper\n"
            "static inline int HeaderWrap(int x) { return x; }\n"
        )
        (tmp / "src" / "foo.cpp").write_text(
            '#include "helper.h"\n'
            "// STAND-IN (rtti-order): forward decls\n"
            "class A; class B;\n"
            "\n"
            "// STAND-IN (operand-order): local product helper\n"
            "static inline int LocalMul(int a, int b) { return a * b; }\n"
            "\n"
            "void CFoo::Natural() // FUNCTION: 0x00401000\n"
            "{\n"
            "    int x = 1;\n"
            "}\n"
            "\n"
            "// STAND-IN (control-flow): leading comment above #line\n"
            "#line 50\n"
            "void CFoo::DirectStandIn() // FUNCTION: 0x00401100\n"
            "{\n"
            "    return;\n"
            "}\n"
            "\n"
            "void CFoo::HelperStandIn() // FUNCTION: 0x00401200\n"
            "{\n"
            "    int y = LocalMul(2, 3);\n"
            "}\n"
            "\n"
            "void CFoo::HeaderHelperStandIn() // FUNCTION: 0x00401300\n"
            "{\n"
            "    int z = HeaderWrap(4);\n"
            "}\n"
        )
        (tmp / "linklib" / "provisional.cpp").write_text(
            "// STAND-IN (link-layout): unreferenced .bss tail\n"
            "char gLinkBss_provisional[16] = { 0 };\n"
        )

    def test_synthetic_tree_attribution(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_tree(root)
            data = sl.analyze_breakdown(root)
            self.assertTrue(data["ok"], data["violations"])
            fn = data["functions"]
            self.assertEqual(fn["total"], 4)
            self.assertEqual(fn["totalBytes"], 1000)
            self.assertEqual(fn["naturalOnly"], 1)
            self.assertEqual(fn["naturalOnlyBytes"], 100)
            self.assertEqual(fn["explicitStandIn"], 3)
            self.assertEqual(fn["explicitStandInBytes"], 900)
            self.assertEqual(fn["byTag"]["control-flow"]["functions"], 1)
            self.assertEqual(fn["byTag"]["operand-order"]["functions"], 1)
            self.assertEqual(fn["byTag"]["inline-budget"]["functions"], 1)
            self.assertEqual(data["markers"]["tuOrLinkLevelByTag"]["link-layout"], 1)
            self.assertEqual(data["markers"]["tuOrLinkLevelByTag"]["rtti-order"], 1)

    def test_transitive_helpers_operators_inlined_callees_auto_inline_and_missing_annotation_fail(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config").mkdir()
            (root / "src").mkdir()
            (root / "config" / "functions.tsv").write_text(
                "address\tbytes\tname\n"
                "0x00401000\t100\tCFoo__Natural\n"
                "0x00401100\t100\tCFoo__ChainCaller\n"
                "0x00401200\t100\tCFoo__OpCaller\n"
                "0x00401300\t80\tCFoo__InlinedCallee\n"
                "0x00401400\t120\tCFoo__InlinedCaller\n"
                "0x00401500\t60\tCFoo__NoInline\n"
            )
            (root / "config" / "function-corrections.tsv").write_text("address\tbytes\tkind\treason\n")
            (root / "src" / "op.h").write_text(
                "struct Vec {\n"
                "// STAND-IN (scheduling): guarded operator\n"
                "#ifdef USE_GUARDED_OP\n"
                "    Vec operator^(const Vec &o) const { return o; }\n"
                "#else\n"
                "    Vec operator^(const Vec &o) const { return o; }\n"
                "#endif\n"
                "};\n"
            )
            (root / "src" / "a.cpp").write_text(
                '#define USE_GUARDED_OP\n'
                '#include "op.h"\n'
                "// STAND-IN (inline-budget): leaf view\n"
                "struct LeafView { int x; };\n"
                "static inline int MidHelper(LeafView *v) { return v->x; }\n"
                "void CFoo::Natural() // FUNCTION: 0x00401000\n"
                "{\n"
                "    int k = 1;\n"
                "}\n"
                "void CFoo::ChainCaller() // FUNCTION: 0x00401100\n"
                "{\n"
                "    LeafView v; MidHelper(&v);\n"
                "}\n"
                "void CFoo::OpCaller() // FUNCTION: 0x00401200\n"
                "{\n"
                "    Vec a, b; Vec c = a ^ b;\n"
                "}\n"
                "// STAND-IN (compiler-ids): small inlineable callee\n"
                "int CFoo::InlinedCallee() // FUNCTION: 0x00401300\n"
                "{\n"
                "    return 7;\n"
                "}\n"
                "int CFoo::InlinedCaller() // FUNCTION: 0x00401400\n"
                "{\n"
                "    return InlinedCallee();\n"
                "}\n"
                "#pragma auto_inline(off) // STAND-IN (inline-budget): force out of line\n"
                "void CFoo::NoInline() // FUNCTION: 0x00401500\n"
                "{\n"
                "}\n"
                "#pragma auto_inline(on)\n"
            )
            data = sl.analyze_breakdown(root)
            self.assertTrue(data["ok"], data["violations"])
            by_a = {x["address"]: x["tags"] for x in data["standInFunctions"]}
            self.assertNotIn("0x00401000", by_a)
            self.assertEqual(by_a["0x00401100"], ["inline-budget"])     # transitive helper-to-helper!
            self.assertEqual(by_a["0x00401200"], ["scheduling"])        # guarded operator^!
            self.assertEqual(by_a["0x00401300"], ["compiler-ids"])
            self.assertEqual(by_a["0x00401400"], ["compiler-ids"])      # propagated from small inlined callee!
            self.assertEqual(by_a["0x00401500"], ["inline-budget"])     # pragma auto_inline(off)!
            # Deleting a // FUNCTION: annotation MUST fail instead of silently shrinking the denominator!
            txt = (root / "src" / "a.cpp").read_text().replace("// FUNCTION: 0x00401000", "")
            (root / "src" / "a.cpp").write_text(txt)
            bad = sl.analyze_breakdown(root)
            self.assertFalse(bad["ok"])
            self.assertTrue(any("missing // FUNCTION: annotation" in v["reason"] for v in bad["violations"]), bad["violations"])
            # Spoofing // FUNCTION: inside a /* ... */ block comment, with braces inside /* ... */ or strings,
            # without an attached body, or with malformed decorated spec (`?` / `_` / `?no_at`) MUST still fail!
            spoofs = (
                "\n/* // FUNCTION: 0x00401000 */\n"
                "// FUNCTION: 0x00401000\nint x = 1;\n"
                "// FUNCTION: 0x00401000\n/* { } */\nint y = 2;\n"
                "// FUNCTION: 0x00401000\nconst char *s = \"{ }\";\n"
                "// FUNCTION: 0x00401000 ?\n"
                "// FUNCTION: 0x00401000 _\n"
                "// FUNCTION: 0x00401000 ?no_at_symbol\n"
            )
            (root / "src" / "a.cpp").write_text(txt + spoofs)
            bad2 = sl.analyze_breakdown(root)
            self.assertFalse(bad2["ok"])
            self.assertTrue(any("missing // FUNCTION: annotation" in v["reason"] for v in bad2["violations"]), bad2["violations"])
            # Syntactically valid MSVC/C standalone decorated symbols (e.g. ??3@YAXPAX@Z, _c_fn@4) remain accepted
            self.assertEqual(len(sl.parse_function_spans("src/x.cpp", [
                "// FUNCTION: 0x00401000 ??3@YAXPAX@Z",
                "// FUNCTION: 0x00401010 ??_H@YGXPAXIHP6EX0@Z@Z",
                "// FUNCTION: 0x00401020 _plain_c@4",
            ])), 3)

    def test_unified_fixed_point_header_to_header_and_inline_to_helper_and_partial_exclusion(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "src").mkdir()
            (root / "linklib").mkdir()
            (root / "config").mkdir()
            (root / "config" / "functions.tsv").write_text(
                "address\tbytes\tname\n"
                "0x00401000\t40\tCFoo__InlineSrc\n"
                "0x00401100\t100\tCFoo__EndCaller\n"
                "0x00401200\t100\tCFoo__HeaderChainCaller\n"
            )
            (root / "config" / "function-corrections.tsv").write_text("address\tbytes\tkind\treason\n")
            (root / "src" / "h1.h").write_text(
                "// STAND-IN (scheduling): base header helper\n"
                "static inline int H1Helper() { return 1; }\n"
            )
            (root / "src" / "h2.h").write_text(
                '#include "h1.h"\n'
                "static inline int H2Helper() { return H1Helper(); }\n"
            )
            (root / "src" / "u.cpp").write_text(
                '#include "h2.h"\n'
                "// STAND-IN (compiler-ids): inlineable annotated func\n"
                "int CFoo::InlineSrc() // FUNCTION: 0x00401000\n"
                "{ return 3; }\n"
                "static inline int BridgeHelper() { return InlineSrc(); }\n"
                "int CFoo::EndCaller() // FUNCTION: 0x00401100\n"
                "{ return BridgeHelper(); }\n"
                "int CFoo::HeaderChainCaller() // FUNCTION: 0x00401200\n"
                "{ return H2Helper(); }\n"
            )
            data = sl.analyze_breakdown(root)
            self.assertTrue(data["ok"], data["violations"])
            by_a = {x["address"]: x["tags"] for x in data["standInFunctions"]}
            self.assertEqual(by_a["0x00401100"], ["compiler-ids"])  # inline -> helper -> func!
            self.assertEqual(by_a["0x00401200"], ["scheduling"])    # header -> header -> func!
            # Partial public-exclusion tree MUST fail loudly!
            (root / "config" / "public-exclusions.json").write_text(
                '{"sources": ["src/u.cpp", "src/missing.cpp"], "functions": [], "vtables": []}\n'
            )
            with self.assertRaisesRegex(SystemExit, "incomplete public-exclusion"):
                sl.load_active_public_exclusions(root)

    def test_real_repository_passes_closed_taxonomy(self):
        data = sl.analyze_breakdown(sl.ROOT)
        self.assertTrue(data["ok"], data["violations"][:10])
        excl = sl.load_active_public_exclusions(sl.ROOT)
        if not excl:
            self.assertEqual(data["functions"]["total"], 5482)
            self.assertEqual(data["functions"]["totalBytes"], 1367287)
        else:
            self.assertEqual(len(excl), 33)
            self.assertEqual(data["functions"]["total"], 5449)
            self.assertEqual(data["functions"]["totalBytes"], 1359136)
        self.assertEqual(
            data["functions"]["naturalOnly"] + data["functions"]["explicitStandIn"],
            data["functions"]["total"],
        )
        self.assertEqual(
            data["functions"]["naturalOnlyBytes"] + data["functions"]["explicitStandInBytes"],
            data["functions"]["totalBytes"],
        )

    def test_materialized_public_export_tree_passes_lint_and_decomp_exclusions(self):
        import importlib
        import importlib.util
        import json
        from tools import decomp
        manifest_path = sl.ROOT / "config" / "public-exclusions.json"
        if not manifest_path.exists():
            self.skipTest("config/public-exclusions.json not present")
        if importlib.util.find_spec("tools.export_decomp") is None:
            self.skipTest("already running inside an exported public tree")
        if not (sl.ROOT / ".git").exists():
            self.skipTest("not a git checkout; export_decomp.build() requires .git")
        manifest = json.loads(manifest_path.read_text())
        excluded = set(manifest["sources"])
        if not all((sl.ROOT / s).exists() for s in excluded):
            self.skipTest("already running inside an exported public tree")
        export_decomp = importlib.import_module("tools.export_decomp")
        files, _oce = export_decomp.build("HEAD")
        with tempfile.TemporaryDirectory() as td:
            pub = Path(td)
            for rel, blob in files.items():
                dest = pub / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(blob)
            # 1. standin_lint must PASS with exact public totals (5,449 funcs / 1,359,136 B)
            pub_data = sl.analyze_breakdown(pub)
            self.assertTrue(pub_data["ok"], pub_data["violations"][:10])
            self.assertEqual(pub_data["functions"]["total"], 5449)
            self.assertEqual(pub_data["functions"]["totalBytes"], 1359136)
            self.assertEqual(pub_data["functions"]["excludedPublicFunctions"], 33)
            # 2. decomp.active_public_exclusions must match the exact same 33 funcs & 2 vtables
            ef, ev = decomp.active_public_exclusions(pub)
            self.assertEqual(len(ef), 33)
            self.assertEqual(ev, {("CDXBitmapFont", 0), ("CWaveSoundRead", 0)})


if __name__ == "__main__":
    unittest.main()
