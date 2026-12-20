#!/usr/bin/env python3
"""Enforce the closed STAND-IN taxonomy across src/ and linklib/ and report
the honest natural-only vs explicit stand-in breakdown of matched game functions.

Usage:
  python3 tools/standin_lint.py [--root DIR] [--json] [--list]
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Closed taxonomy of allowed STAND-IN tags. Every uppercase STAND-IN marker in
# src/ and linklib/ must carry one of these exact parenthesised tags.
CLOSED_TAGS: tuple[str, ...] = (
    "compiler-ids",
    "operand-order",
    "inline-budget",
    "scheduling",
    "frame-layout",
    "control-flow",
    "link-layout",
    "rtti-order",
)
CLOSED_TAG_SET: frozenset[str] = frozenset(CLOSED_TAGS)

TAG_DESCRIPTIONS: dict[str, str] = {
    "compiler-ids": "VC6 symbol/temporary/CSE ID placement (dead locals, zero-trip loops, disabled if (0) blocks)",
    "operand-order": "expression grouping, (double) rank casts, late-zero, or local math copies for x87/commutative order",
    "inline-budget": "file-local wrappers, accessor views, or forced/deferred inlines controlling VC6 inline-expansion budget",
    "scheduling": "statement ordering, register-allocation, or scheduling-region/cross-jump boundaries",
    "frame-layout": "stack frame slot allocation, local scoping, or unreachable address escapes preserving frame layout",
    "control-flow": "control-flow structuring (goto, duplicate arms, redundant tests, branch shape)",
    "link-layout": "unreferenced .bss layout padding arrays and link-time data-layout declarations",
    "rtti-order": "forward class declarations controlling VC6 end-stage RTTI descriptor emission order",
}

STANDIN_TOKEN_RE = re.compile(r"\bSTAND-IN[A-Za-z0-9_]*\b")
STANDIN_TAGGED_RE = re.compile(r"STAND-IN \(([a-z-]+)\)(?![A-Za-z0-9_])")
FORBIDDEN_MARKER_PHRASES = (
    re.compile(r"\breview\s+[A-H]\b", re.I),
    re.compile(r"entering\s+main\s+only\s+with", re.I),
    re.compile(r"admitted\s+only\s+with\s+a\s+complete\s+match", re.I),
)

FUNC_ANN_RE = re.compile(r"//\s*FUNCTION:\s*0x([0-9a-fA-F]{8})(?:\s+(\S+))?")
DECORATED_SPEC_RE = re.compile(r"^(?:\?[A-Za-z0-9_?$]+@[A-Za-z0-9_?$@]+|_[A-Za-z0-9_$]+(?:@\d+)?)$")
INCLUDE_RE = re.compile(r'^\s*#\s*include\s+"([^"]+)"')
DEFINE_RE = re.compile(r"^\s*#\s*define\s+([A-Za-z_]\w*)\b")
IFDEF_RE = re.compile(r"^\s*#\s*ifdef\s+([A-Za-z_]\w*)\b")
IF_DEFINED_RE = re.compile(r"^\s*#\s*if\s+defined\s*\(\s*([A-Za-z_]\w*)\s*\)")
AUTO_INLINE_OFF_RE = re.compile(r"^\s*#\s*pragma\s+auto_inline\s*\(\s*off\s*\)")
AUTO_INLINE_ON_RE = re.compile(r"^\s*#\s*pragma\s+auto_inline\s*\(\s*on\s*\)")
OP_DECL_RE = re.compile(r"\boperator\s*(\^\=?|\+\=?|-\=?|\*\=?|/\=?|==|!=|<=|>=|<|>|\[\]|\(\))\s*\(")
DECL_NAME_RE = re.compile(
    r"^\s*(?:#\s*define\s+([A-Za-z_]\w*)"
    r"|(?:static\s+)?(?:struct|class)\s+([A-Za-z_]\w*)"
    r"|(?:static\s+)?(?:(?:__forceinline|inline|const|unsigned|signed|volatile|virtual)\s+)*"
    r"[A-Za-z_]\w*(?:\s*[*&]+|\s+)+(?:[A-Za-z_]\w*::)?([A-Za-z_]\w*)\s*(?:\(|\[|=|;))"
)
FUNC_SIG_RE = re.compile(r"(?:([A-Za-z_]\w*)::)?([A-Za-z_~]\w*)\s*\(")
SKIP_DECL_NAMES = frozenset({
    "if", "for", "while", "switch", "return", "else", "do", "case", "goto",
    "void", "int", "float", "double", "char", "bool", "BOOL", "SINT", "UINT",
    "DWORD", "WORD", "UBYTE", "ULONG", "SLONG", "FVector", "FMatrix", "const",
    "static", "inline", "__forceinline", "struct", "class", "extern", "virtual",
})
IMPORT_THUNK_BASE = 0x0055D5E0
INLINE_ELIGIBLE_MAX_BYTES = 300


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    reason: str
    text: str


@dataclass(frozen=True)
class Marker:
    path: str
    line: int
    tag: str
    text: str


@dataclass(frozen=True)
class FunctionSpan:
    path: str
    address: int
    start_line: int       # 1-based, including leading comment/#pragma block
    ann_line: int         # 1-based line of // FUNCTION:
    end_line: int         # 1-based inclusive end of body
    body_text: str
    code_text: str = ""
    class_name: str | None = None
    method_name: str | None = None


@dataclass(frozen=True)
class HelperSpan:
    path: str
    name: str
    start_line: int
    end_line: int
    body_text: str
    code_text: str = ""
    ifdef_guard: str | None = None
    is_operator: bool = False
    ctor_arity: int | None = None
    ctor_float_only: bool = False


def source_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for sub in ("src", "linklib"):
        base = root / sub
        if not base.exists():
            continue
        for p in sorted(base.rglob("*")):
            if p.is_file() and p.suffix in {".h", ".c", ".cpp"}:
                files.append(p)
    return files


def lint_lines(rel_path: str, lines: list[str]) -> tuple[list[Marker], list[Violation]]:
    """Validate every uppercase STAND-IN occurrence in one file's lines."""
    markers: list[Marker] = []
    violations: list[Violation] = []
    for lineno, line in enumerate(lines, 1):
        if "STAND-IN" not in line:
            continue
        for m in STANDIN_TOKEN_RE.finditer(line):
            tok = m.group(0)
            after = line[m.start():]
            if tok != "STAND-IN":
                violations.append(Violation(
                    rel_path, lineno,
                    f"non-canonical token {tok!r} (use lowercase 'stand-ins' in prose or 'STAND-IN (<tag>)' for markers)",
                    line.strip(),
                ))
                continue
            tm = STANDIN_TAGGED_RE.match(after)
            if not tm:
                violations.append(Violation(
                    rel_path, lineno,
                    f"untagged or malformed STAND-IN (must be 'STAND-IN (<tag>)' with tag in {', '.join(CLOSED_TAGS)})",
                    line.strip(),
                ))
                continue
            tag = tm.group(1)
            if tag not in CLOSED_TAG_SET:
                violations.append(Violation(
                    rel_path, lineno,
                    f"unknown STAND-IN tag {tag!r} (allowed: {', '.join(CLOSED_TAGS)})",
                    line.strip(),
                ))
                continue
            for pat in FORBIDDEN_MARKER_PHRASES:
                if pat.search(line):
                    violations.append(Violation(
                        rel_path, lineno,
                        f"internal process wording matching {pat.pattern!r} on STAND-IN line",
                        line.strip(),
                    ))
                    break
            else:
                markers.append(Marker(rel_path, lineno, tag, line.strip()))
    return markers, violations


def lint_tree(root: Path) -> tuple[list[Marker], list[Violation]]:
    all_markers: list[Marker] = []
    all_violations: list[Violation] = []
    for p in source_files(root):
        rel = p.relative_to(root).as_posix()
        lines = p.read_text(errors="replace").splitlines()
        ms, vs = lint_lines(rel, lines)
        all_markers.extend(ms)
        all_violations.extend(vs)
    return all_markers, all_violations


def _strip_line_comment(line: str) -> str:
    idx = line.find("//")
    return line[:idx] if idx >= 0 else line


def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    return "\n".join(_strip_line_comment(l) for l in text.splitlines())


def _strip_strings(code: str) -> str:
    return re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', "", code)


def _brace_delta(code: str) -> int:
    # Remove double/single quoted string literals so braces inside strings don't count.
    cleaned = _strip_strings(code)
    return cleaned.count("{") - cleaned.count("}")


def _extract_decl_name(code: str, enclosing_class: str | None = None) -> tuple[str | None, bool, int | None, bool]:
    """Return (symbol_name, is_operator, ctor_arity, ctor_float_only) for a declaration line."""
    om = OP_DECL_RE.search(code)
    if om:
        return f"operator{om.group(1)}", True, None, False
    if enclosing_class:
        cm = re.match(rf"^\s*(?:inline\s+|__forceinline\s+|explicit\s+)?{re.escape(enclosing_class)}\s*\(([^)]*)\)", code)
        if cm:
            params = [p.strip() for p in cm.group(1).split(",") if p.strip() and p.strip() != "void"]
            if params:
                float_only = all(re.search(r"\b(?:float|double)\b", p) and "*" not in p and "&" not in p for p in params)
                return enclosing_class, False, len(params), float_only
    m = DECL_NAME_RE.match(code)
    if m:
        name = next((g for g in m.groups() if g), None)
        if name and name not in SKIP_DECL_NAMES:
            return name, False, None, False
    return None, False, None, False


def _active_ifdef_stack(lines: list[str]) -> list[str | None]:
    """For each 0-based line index, return the innermost active #ifdef GUARD name (if any)."""
    stack: list[tuple[str | None, bool]] = []  # (guard_name_if_positive_branch, in_else)
    out: list[str | None] = []
    for line in lines:
        s = line.strip()
        m_ifd = IFDEF_RE.match(s) or IF_DEFINED_RE.match(s)
        if m_ifd:
            stack.append((m_ifd.group(1), False))
        elif re.match(r"^#\s*if\b", s) or re.match(r"^#\s*ifndef\b", s):
            stack.append((None, False))
        elif re.match(r"^#\s*else\b", s) or re.match(r"^#\s*elif\b", s):
            if stack:
                stack[-1] = (None, True)
        elif re.match(r"^#\s*endif\b", s):
            if stack:
                stack.pop()
        guard = next((g for g, in_else in reversed(stack) if g and not in_else), None)
        out.append(guard)
    return out


def _auto_inline_off_lines(lines: list[str]) -> set[int]:
    """Return 1-based line numbers inside an active #pragma auto_inline(off) .. #pragma auto_inline(on) region."""
    active = False
    out: set[int] = set()
    for idx, line in enumerate(lines, 1):
        if AUTO_INLINE_OFF_RE.match(line):
            active = True
        if active:
            out.add(idx)
        if AUTO_INLINE_ON_RE.match(line):
            active = False
    return out


def _split_code_and_comment(line: str, in_block: bool) -> tuple[str, str, bool]:
    """Return `(code_without_comments, trailing_line_comment, next_in_block)` for one source line."""
    i = 0
    n = len(line)
    in_str: str | None = None
    bc = in_block
    code_chars: list[str] = []
    while i < n:
        ch = line[i]
        if bc:
            end = line.find("*/", i)
            if end < 0:
                return "".join(code_chars), "", True
            code_chars.append(" ")
            bc = False
            i = end + 2
        elif in_str:
            if ch == "\\" and i + 1 < n:
                code_chars.append(line[i:i + 2])
                i += 2
                continue
            code_chars.append(ch)
            if ch == in_str:
                in_str = None
            i += 1
        elif ch in ('"', "'"):
            code_chars.append(ch)
            in_str = ch
            i += 1
        elif ch == "/" and i + 1 < n and line[i + 1] == "*":
            end = line.find("*/", i + 2)
            if end < 0:
                return "".join(code_chars), "", True
            code_chars.append(" ")
            i = end + 2
        elif ch == "/" and i + 1 < n and line[i + 1] == "/":
            return "".join(code_chars), line[i:], False
        else:
            code_chars.append(ch)
            i += 1
    return "".join(code_chars), "", bc


def parse_function_spans(rel_path: str, lines: list[str]) -> list[FunctionSpan]:
    """Locate each // FUNCTION: 0xADDRESS span (ignoring annotations/braces inside /* ... */ block comments, and
    requiring bare annotations without an explicit symbol/initializer tag to attach to an actual definition body)."""
    spans: list[FunctionSpan] = []
    n = len(lines)
    code_lines: list[str] = []
    comment_lines: list[str] = []
    in_bc = False
    for line in lines:
        code_part, comment_part, in_bc = _split_code_and_comment(line, in_bc)
        code_lines.append(code_part)
        comment_lines.append(comment_part)

    for i, line in enumerate(lines):
        comment_part = comment_lines[i]
        m = FUNC_ANN_RE.search(comment_part) if comment_part else None
        if not m:
            continue
        addr = int(m.group(1), 16)
        spec = (m.group(2) or "").strip()
        ann_line = i + 1
        # Standalone compiler-initializer or explicit-mangled stub line with no body immediately following
        if spec.startswith(("init:", "exit:", "initbody:", "initorder:", "localexit:")):
            spans.append(FunctionSpan(rel_path, addr, ann_line, ann_line, ann_line, line))
            continue

        # Walk upwards over contiguous comment block, #line, and #pragma auto_inline(off) immediately preceding ann_line
        start = ann_line
        j = i - 1
        while j >= 0:
            s = lines[j].lstrip()
            if s.startswith("//") or s.startswith("#line") or AUTO_INLINE_OFF_RE.match(lines[j]):
                start = j + 1
            elif s == "":
                if start != ann_line:
                    break
            else:
                break
            j -= 1

        # Find opening brace of the function body starting at ann_line (within 40 lines for long ctor init lists),
        # scanning comment-stripped and string-stripped code so braces inside /* ... */ or strings never satisfy attachment.
        depth = 0
        opened = False
        end = ann_line
        k = i
        scan_limit = min(n, i + 40)
        while k < n:
            code = code_lines[k]
            if not opened:
                if "{" in _strip_strings(code):
                    opened = True
                    depth += _brace_delta(code)
                    end = k + 1
                    if depth <= 0:
                        break
                elif k >= scan_limit:
                    end = ann_line
                    break
                elif k > i and FUNC_ANN_RE.search(comment_lines[k]):
                    end = ann_line
                    break
            else:
                depth += _brace_delta(code)
                end = k + 1
                if depth <= 0:
                    break
            k += 1

        # Require an attached definition body unless a syntactically valid decorated symbol (?Mangled / _sym) is given.
        if not opened and not DECORATED_SPEC_RE.match(spec):
            continue

        sig_text = " ".join(code_lines[x] for x in range(i, min(n, i + 3)))
        sm = FUNC_SIG_RE.search(sig_text)
        cls_nm = sm.group(1) if sm else None
        meth_nm = sm.group(2) if sm else None
        if meth_nm in SKIP_DECL_NAMES:
            cls_nm, meth_nm = None, None
        body_text = "\n".join(lines[start - 1:end])
        code_text = _strip_comments("\n".join(lines[ann_line - 1:end]))
        spans.append(FunctionSpan(rel_path, addr, start, ann_line, end, body_text, code_text, cls_nm, meth_nm))
    return spans


def parse_unannotated_helpers(rel_path: str, lines: list[str], fn_spans: list[FunctionSpan]) -> list[HelperSpan]:
    """Locate unannotated helper functions, inline methods, constructors, structs, and operator overloads."""
    ann_lines = set()
    for sp in fn_spans:
        if sp.end_line > sp.ann_line:
            ann_lines.update(range(sp.ann_line, sp.end_line + 1))
    ifdefs = _active_ifdef_stack(lines)
    helpers: list[HelperSpan] = []
    n = len(lines)
    # Track enclosing class/struct name by brace depth so inline constructors (e.g. FMatrix(yaw, pitch, roll)) are recognized.
    cls_stack: list[tuple[str, int]] = []
    cur_depth = 0
    i = 0
    while i < n:
        lineno = i + 1
        raw = lines[i]
        code = _strip_line_comment(raw)
        cm_cls = re.match(r"^\s*(?:class|struct)\s+([A-Za-z_]\w*)\b", code)
        if cm_cls and ";" not in code:
            cls_stack.append((cm_cls.group(1), cur_depth))
        enclosing_cls = cls_stack[-1][0] if cls_stack else None
        if lineno in ann_lines or not code.strip() or FUNC_ANN_RE.search(raw):
            cur_depth += _brace_delta(code)
            while cls_stack and cur_depth <= cls_stack[-1][1] and "}" in code:
                cls_stack.pop()
            i += 1
            continue
        name, is_op, ctor_arity, ctor_float_only = _extract_decl_name(code, enclosing_cls)
        if not name:
            cur_depth += _brace_delta(code)
            while cls_stack and cur_depth <= cls_stack[-1][1] and "}" in code:
                cls_stack.pop()
            i += 1
            continue
        if code.lstrip().startswith("#define") or code.lstrip().startswith("# define"):
            helpers.append(HelperSpan(rel_path, name, lineno, lineno, raw, _strip_comments(raw), ifdefs[i], False, None, False))
            i += 1
            continue
        k = i
        opened = False
        depth = 0
        end = lineno
        while k < min(n, i + 4) and not opened:
            c2 = _strip_line_comment(lines[k])
            if FUNC_ANN_RE.search(lines[k]):
                break
            if "{" in c2:
                opened = True
                depth += _brace_delta(c2)
                end = k + 1
                break
            if ";" in c2:
                break
            k += 1
        if not opened:
            cur_depth += _brace_delta(code)
            while cls_stack and cur_depth <= cls_stack[-1][1] and "}" in code:
                cls_stack.pop()
            i += 1
            continue
        k += 1
        while k < n and depth > 0:
            depth += _brace_delta(_strip_line_comment(lines[k]))
            end = k + 1
            k += 1
        # Exclude enclosing class bodies (> 40 lines) so we step inside to inspect their inline methods/constructors.
        if not is_op and ctor_arity is None and (code.lstrip().startswith(("class ", "struct ")) and (end - lineno) > 40):
            cur_depth += _brace_delta(code)
            i += 1
            continue
        start = lineno
        j = i - 1
        while j >= 0 and (lines[j].lstrip().startswith("//") or lines[j].lstrip().startswith("#ifdef")
                          or AUTO_INLINE_OFF_RE.match(lines[j])):
            start = j + 1
            j -= 1
        body = "\n".join(lines[start - 1:end])
        code_body = _strip_comments("\n".join(lines[lineno - 1:end]))
        helpers.append(HelperSpan(rel_path, name, start, end, body, code_body, ifdefs[i], is_op, ctor_arity, ctor_float_only))
        for x in range(i, end):
            cx = _strip_line_comment(lines[x])
            cur_depth += _brace_delta(cx)
            while cls_stack and cur_depth <= cls_stack[-1][1] and "}" in cx:
                cls_stack.pop()
        i = max(i + 1, end)
    return helpers


def load_active_public_exclusions(root: Path) -> set[int]:
    """Return excluded retail game function addresses ONLY when ALL declared sources in
    config/public-exclusions.json are absent from `root` (a public onslaught-decomp export).
    Fails loudly on a partial missing subset instead of silently shrinking the denominator."""
    manifest = root / "config" / "public-exclusions.json"
    if not manifest.exists():
        return set()
    data = json.loads(manifest.read_text())
    sources_list = data.get("sources", [])
    missing_sources = {s for s in sources_list if not (root / s).exists()}
    if not missing_sources:
        return set()
    if len(missing_sources) != len(sources_list):
        raise SystemExit(
            f"incomplete public-exclusion source set ({len(missing_sources)}/{len(sources_list)} missing: "
            f"{sorted(missing_sources)}); expected all present (full tree) or all absent (public export)"
        )
    return {
        int(item["address"], 16)
        for item in data.get("functions", [])
        if item.get("source") in missing_sources
    }


def load_game_functions(root: Path) -> dict[int, tuple[int, str]]:
    """Return {address: (bytes, name)} for all retail game functions (same rules as tools/decomp.py)."""
    funcs: dict[int, tuple[int, str]] = {}
    with (root / "config" / "functions.tsv").open() as f:
        for r in csv.DictReader(f, delimiter="\t"):
            a = int(r["address"], 16)
            funcs[a] = (int(r["bytes"]), r["name"])
    corr_path = root / "config" / "function-corrections.tsv"
    if corr_path.exists():
        with corr_path.open() as f:
            for r in csv.DictReader(f, delimiter="\t"):
                a = int(r["address"], 16)
                b = int(r["bytes"])
                if b == 0:
                    funcs.pop(a, None)
                else:
                    old_name = funcs[a][1] if a in funcs else f"fn_{a:08x}"
                    funcs[a] = (b, old_name)
    thunks: set[int] = set()
    thunk_path = root / "config" / "link-thunks.txt"
    if thunk_path.exists():
        for line in thunk_path.read_text().splitlines():
            s = line.split("#", 1)[0].strip()
            if s:
                tok = s.split()[0]
                if tok.startswith("0x"):
                    thunks.add(int(tok, 16))
    game_end = IMPORT_THUNK_BASE
    try:
        sys.path.insert(0, str(root))
        from tools import decomp as _decomp
        game_end = getattr(_decomp, "LIBRARY_START", IMPORT_THUNK_BASE)
    except Exception:
        pass
    return {a: v for a, v in funcs.items() if a < game_end and a not in thunks}


def _find_helper_symbol(lines: list[str], marker_line: int) -> tuple[str | None, bool, int | None, bool, str | None]:
    """For a file-scope STAND-IN comment (or marker inside an unannotated helper), return
    (helper_name, is_operator, ctor_arity, ctor_float_only, ifdef_guard)."""
    ifdefs = _active_ifdef_stack(lines)
    code_here = _strip_line_comment(lines[marker_line - 1])
    if code_here.strip():
        nm, is_op, arity, flt = _extract_decl_name(code_here)
        if nm:
            return nm, is_op, arity, flt, ifdefs[marker_line - 1]
    guard = ifdefs[marker_line - 1]
    for idx in range(marker_line, min(len(lines), marker_line + 18)):
        raw = lines[idx]
        s = raw.strip()
        if not s or s.startswith("//") or s.startswith(("#ifdef", "#if ", "#ifndef", "#line", "#pragma")):
            m_ifd = IFDEF_RE.match(s) or IF_DEFINED_RE.match(s)
            if m_ifd:
                guard = m_ifd.group(1)
            continue
        if FUNC_ANN_RE.search(raw):
            return None, False, None, False, None
        code = _strip_line_comment(raw)
        nm, is_op, arity, flt = _extract_decl_name(code)
        if nm:
            return nm, is_op, arity, flt, guard or ifdefs[idx]
        break
    for idx in range(marker_line - 2, max(-1, marker_line - 40), -1):
        raw = lines[idx]
        if FUNC_ANN_RE.search(raw):
            return None, False, None, False, None
        code = _strip_line_comment(raw)
        if code and not code[0].isspace():
            nm, is_op, arity, flt = _extract_decl_name(code)
            if nm:
                return nm, is_op, arity, flt, ifdefs[idx]
            if code.strip() == "}":
                return None, False, None, False, None
    return None, False, None, False, None


_CTOR_PAT_CACHE: dict[str, re.Pattern] = {}


def _matches_ctor_call(text: str, cls_name: str, arity: int, float_only: bool = False) -> bool:
    """Match either `ClassName(a1, ..., aN)` or `ClassName var(a1, ..., aN)` with balanced parentheses."""
    if cls_name not in text:
        return False
    pat = _CTOR_PAT_CACHE.get(cls_name)
    if pat is None:
        pat = re.compile(rf"\b{re.escape(cls_name)}(?:\s+[A-Za-z_]\w*)?\s*\(")
        _CTOR_PAT_CACHE[cls_name] = pat
    for m in pat.finditer(text):
        pos = m.end()
        depth = 1
        args: list[str] = []
        cur_start = pos
        while pos < len(text) and depth > 0:
            ch = text[pos]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    args.append(text[cur_start:pos].strip())
            elif ch == "," and depth == 1:
                args.append(text[cur_start:pos].strip())
                cur_start = pos + 1
            elif ch in ";{}":
                depth = -1
                break
            pos += 1
        if depth == 0 and len(args) == arity and all(args):
            if float_only:
                # Reject obvious vector-row constructor calls like FMatrix(FVector(...), ...) or FMatrix(Row[0], ...).
                if any(a.startswith(("FVector", "Row[")) or "FVector(" in a for a in args):
                    continue
                # Reject parameter-list declarations like `FMatrix(const FVector &a, ...)` inside headers.
                if any(re.match(r"^(?:const\s+)?(?:FVector|FMatrix|float|double|int|SINT)\b", a) for a in args):
                    continue
            return True
    return False


_HELPER_RX_CACHE: dict[tuple[str, bool], re.Pattern] = {}


def _helper_matches_text(sym: str, is_operator: bool, ctor_arity: int | None, ctor_float_only: bool, text: str) -> bool:
    if ctor_arity is not None:
        return _matches_ctor_call(text, sym, ctor_arity, ctor_float_only)
    if not is_operator and sym not in text:
        return False
    key = (sym, is_operator)
    rx = _HELPER_RX_CACHE.get(key)
    if rx is None:
        rx = _helper_usage_regex(sym, is_operator)
        _HELPER_RX_CACHE[key] = rx
    return bool(rx.search(text))


def _helper_usage_regex(sym: str, is_operator: bool) -> re.Pattern:
    if is_operator:
        op = sym[len("operator"):]
        if op == "^":
            return re.compile(r"(?<![<>!=])\^(?!=)")
        if op == "[]":
            return re.compile(r"\[[^\]]+\]")
        if op == "()":
            return re.compile(r"\(")
        return re.compile(re.escape(op))
    return re.compile(rf"\b{re.escape(sym)}\b")


def analyze_breakdown(root: Path) -> dict:
    """Lint all STAND-IN markers and compute the honest natural-only vs explicit stand-in breakdown
    (with transitive helper-to-helper, operator, #pragma auto_inline(off), and inlined-callee propagation)."""
    markers, violations = lint_tree(root)
    files = source_files(root)

    file_lines: dict[str, list[str]] = {}
    file_spans: dict[str, list[FunctionSpan]] = {}
    file_helpers: dict[str, list[HelperSpan]] = {}
    file_includes: dict[str, set[str]] = defaultdict(set)
    file_defines: dict[str, set[str]] = defaultdict(set)
    file_auto_inline_off: dict[str, set[int]] = {}
    all_spans: list[FunctionSpan] = []

    for p in files:
        rel = p.relative_to(root).as_posix()
        lines = p.read_text(errors="replace").splitlines()
        file_lines[rel] = lines
        spans = parse_function_spans(rel, lines)
        file_spans[rel] = spans
        file_helpers[rel] = parse_unannotated_helpers(rel, lines, spans)
        file_auto_inline_off[rel] = _auto_inline_off_lines(lines)
        all_spans.extend(spans)
        for line in lines:
            im = INCLUDE_RE.match(line)
            if im:
                inc_name = im.group(1).replace("\\", "/").rsplit("/", 1)[-1].lower()
                file_includes[rel].add(inc_name)
            dm = DEFINE_RE.match(line)
            if dm:
                file_defines[rel].add(dm.group(1))

    # Build transitive header include map: header_basename.lower() -> set of .c/.cpp rel paths
    header_parents: dict[str, set[str]] = defaultdict(set)
    for rel, incs in file_includes.items():
        for inc in incs:
            header_parents[inc].add(rel)

    def tu_includers(header_rel: str) -> set[str]:
        seen = {header_rel}
        stack = [Path(header_rel).name.lower()]
        includers: set[str] = set()
        while stack:
            hname = stack.pop()
            for user in header_parents.get(hname, ()):
                if user in seen:
                    continue
                seen.add(user)
                includers.add(user)
                if user.endswith(".h"):
                    stack.append(Path(user).name.lower())
        return includers

    def scope_files(src_rel: str, ifdef_guard: str | None) -> list[str]:
        cands = [src_rel]
        if src_rel.endswith(".h"):
            cands.extend(sorted(tu_includers(src_rel)))
        if ifdef_guard:
            # Restrict guarded header stand-ins (e.g. #ifdef DROPSHIPGUIDE_CPP) to files defining that guard
            cands = [cf for cf in cands if ifdef_guard in file_defines.get(cf, set()) or cf == src_rel]
        return cands

    # 1. Attribute direct markers to FunctionSpans, HelperSpans, or TU/link-level markers.
    func_tags: dict[int, set[str]] = defaultdict(set)
    # Seeded helper tags: (file, helper_name, is_operator, ctor_arity, ctor_float_only, ifdef_guard) -> set[tag]
    helper_tags: dict[tuple[str, str, bool, int | None, bool, str | None], set[str]] = defaultdict(set)
    tu_level_markers: list[Marker] = []
    marker_helper_refs: list[tuple[Marker, tuple[str, str, bool, int | None, bool, str | None]]] = []

    # Credit every function inside a #pragma auto_inline(off) region with inline-budget
    for rel, off_lines in file_auto_inline_off.items():
        if not off_lines:
            continue
        for sp in file_spans.get(rel, []):
            if sp.ann_line in off_lines:
                func_tags[sp.address].add("inline-budget")

    for mk in markers:
        if mk.tag in ("link-layout", "rtti-order"):
            tu_level_markers.append(mk)
            continue
        spans = file_spans.get(mk.path, [])
        owners = [sp for sp in spans if sp.start_line <= mk.line <= sp.end_line]
        if owners:
            for sp in owners:
                func_tags[sp.address].add(mk.tag)
            continue
        # Check enclosing or immediately following unannotated helper/struct/operator/constructor
        h_owners = [hs for hs in file_helpers.get(mk.path, []) if hs.start_line <= mk.line <= hs.end_line]
        if h_owners:
            for hs in h_owners:
                hkey = (mk.path, hs.name, hs.is_operator, hs.ctor_arity, hs.ctor_float_only, hs.ifdef_guard)
                helper_tags[hkey].add(mk.tag)
                marker_helper_refs.append((mk, hkey))
            continue
        sym, is_op, arity, flt, guard = _find_helper_symbol(file_lines[mk.path], mk.line)
        if sym:
            hkey = (mk.path, sym, is_op, arity, flt, guard)
            helper_tags[hkey].add(mk.tag)
            marker_helper_refs.append((mk, hkey))
        else:
            tu_level_markers.append(mk)

    # 2. Unified fixed-point propagation across headers, helpers, and inline-eligible annotated functions
    #    (handles header -> header -> func, helper -> helper -> func, and inline -> helper -> func chains).
    game_funcs = load_game_functions(root)
    helper_hit_counts: dict[tuple[str, str, bool, int | None, bool, str | None], set[int]] = defaultdict(set)
    changed = True
    while changed:
        changed = False
        # 2a. helper -> helper (including across headers that include headers)
        for (hpath, hsym, h_op, h_arity, h_flt, h_guard), tags in list(helper_tags.items()):
            for cf in scope_files(hpath, h_guard):
                for hs in file_helpers.get(cf, []):
                    if (cf, hs.name, hs.ctor_arity) == (hpath, hsym, h_arity):
                        continue
                    if hs.is_operator and hs.name in ("operator*", "operator+", "operator-", "operator/", "operator="):
                        continue
                    if _helper_matches_text(hsym, h_op, h_arity, h_flt, hs.code_text):
                        dst_key = (cf, hs.name, hs.is_operator, hs.ctor_arity, hs.ctor_float_only, hs.ifdef_guard)
                        before = len(helper_tags[dst_key])
                        helper_tags[dst_key].update(tags)
                        if len(helper_tags[dst_key]) > before:
                            changed = True
        # 2b. helper -> annotated FunctionSpan
        for hkey, tags in list(helper_tags.items()):
            hpath, hsym, h_op, h_arity, h_flt, h_guard = hkey
            for cf in scope_files(hpath, h_guard):
                for sp in file_spans.get(cf, []):
                    if _helper_matches_text(hsym, h_op, h_arity, h_flt, sp.code_text):
                        before = len(func_tags[sp.address])
                        func_tags[sp.address].update(tags)
                        helper_hit_counts[hkey].add(sp.address)
                        if len(func_tags[sp.address]) > before:
                            changed = True
        # 2c. inline-eligible annotated FunctionSpan -> both helpers AND callers in scope
        for rel, spans in file_spans.items():
            off_lines = file_auto_inline_off.get(rel, set())
            for sp in spans:
                tags = func_tags.get(sp.address)
                if not tags or not sp.method_name or sp.method_name.startswith("~"):
                    continue
                if sp.ann_line in off_lines:
                    continue
                retail_sz = game_funcs.get(sp.address, (0, ""))[0]
                is_header = rel.endswith(".h")
                if not is_header and (retail_sz == 0 or retail_sz > INLINE_ELIGIBLE_MAX_BYTES):
                    continue
                call_rx = re.compile(rf"(?<!\.)(?<!->)\b{re.escape(sp.method_name)}\s*\(")
                cands = [rel] + (sorted(tu_includers(rel)) if is_header else [])
                for cf in cands:
                    for hs in file_helpers.get(cf, []):
                        if hs.is_operator and hs.name in ("operator*", "operator+", "operator-", "operator/", "operator="):
                            continue
                        if call_rx.search(hs.code_text):
                            dst_key = (cf, hs.name, hs.is_operator, hs.ctor_arity, hs.ctor_float_only, hs.ifdef_guard)
                            before = len(helper_tags[dst_key])
                            helper_tags[dst_key].update(tags)
                            if len(helper_tags[dst_key]) > before:
                                changed = True
                    for caller in file_spans.get(cf, []):
                        if caller.address == sp.address:
                            continue
                        if sp.class_name and caller.class_name and caller.class_name != sp.class_name:
                            continue
                        if call_rx.search(caller.code_text):
                            before = len(func_tags[caller.address])
                            func_tags[caller.address].update(tags)
                            if len(func_tags[caller.address]) > before:
                                changed = True

    for mk, hkey in marker_helper_refs:
        if len(helper_hit_counts.get(hkey, ())) == 0:
            tu_level_markers.append(mk)

    # 5. Enforce exact denominator against config/functions.tsv minus active public exclusions
    annotated_addrs = {sp.address for sp in all_spans}
    excl_funcs = load_active_public_exclusions(root)
    expected_funcs = {a: v for a, v in game_funcs.items() if a not in excl_funcs}
    missing_annotated = sorted(set(expected_funcs) - annotated_addrs)
    if missing_annotated:
        sample = ", ".join(f"0x{a:08x}" for a in missing_annotated[:5])
        violations.append(Violation(
            "config/functions.tsv", 0,
            f"{len(missing_annotated)} required retail game function(s) missing // FUNCTION: annotation (first: {sample})",
            f"expected {len(expected_funcs)}, annotated {len(annotated_addrs & set(expected_funcs))}",
        ))
    active_funcs = expected_funcs

    total_funcs = len(active_funcs)
    total_bytes = sum(b for b, _ in active_funcs.values())

    standin_addrs = sorted(a for a in active_funcs if func_tags.get(a))
    natural_addrs = sorted(a for a in active_funcs if not func_tags.get(a))

    standin_bytes = sum(active_funcs[a][0] for a in standin_addrs)
    natural_bytes = sum(active_funcs[a][0] for a in natural_addrs)

    marker_by_tag = Counter(mk.tag for mk in markers)
    tu_by_tag = Counter(mk.tag for mk in tu_level_markers)
    fn_by_tag: dict[str, dict[str, int]] = {}
    for tag in CLOSED_TAGS:
        addrs = [a for a in active_funcs if tag in func_tags.get(a, ())]
        fn_by_tag[tag] = {
            "functions": len(addrs),
            "bytes": sum(active_funcs[a][0] for a in addrs),
        }

    return {
        "ok": len(violations) == 0,
        "violations": [
            {"path": v.path, "line": v.line, "reason": v.reason, "text": v.text}
            for v in violations
        ],
        "markers": {
            "total": len(markers),
            "files": len({mk.path for mk in markers}),
            "byTag": {t: marker_by_tag[t] for t in CLOSED_TAGS},
            "tuOrLinkLevelTotal": len(tu_level_markers),
            "tuOrLinkLevelByTag": {t: tu_by_tag[t] for t in CLOSED_TAGS if tu_by_tag[t]},
        },
        "functions": {
            "total": total_funcs,
            "totalBytes": total_bytes,
            "excludedPublicFunctions": len(excl_funcs),
            "naturalOnly": len(natural_addrs),
            "naturalOnlyBytes": natural_bytes,
            "naturalOnlyPct": round(100.0 * len(natural_addrs) / total_funcs, 2) if total_funcs else 0.0,
            "naturalOnlyBytesPct": round(100.0 * natural_bytes / total_bytes, 2) if total_bytes else 0.0,
            "explicitStandIn": len(standin_addrs),
            "explicitStandInBytes": standin_bytes,
            "explicitStandInPct": round(100.0 * len(standin_addrs) / total_funcs, 2) if total_funcs else 0.0,
            "explicitStandInBytesPct": round(100.0 * standin_bytes / total_bytes, 2) if total_bytes else 0.0,
            "byTag": fn_by_tag,
        },
        "standInFunctions": [
            {
                "address": f"0x{a:08x}",
                "bytes": active_funcs[a][0],
                "name": active_funcs[a][1],
                "tags": sorted(func_tags[a]),
            }
            for a in standin_addrs
        ],
    }


def format_report(data: dict, show_list: bool = False) -> str:
    out: list[str] = []
    if data["violations"]:
        out.append(f"STAND-IN taxonomy violations: {len(data['violations'])}")
        for v in data["violations"][:50]:
            out.append(f"  {v['path']}:{v['line']}: {v['reason']}")
        if len(data["violations"]) > 50:
            out.append(f"  ... +{len(data['violations']) - 50} more")
        out.append("")

    m = data["markers"]
    fn = data["functions"]
    out.append(f"STAND-IN taxonomy lint: {'PASS' if data['ok'] else 'FAIL'} ({m['total']} markers across {m['files']} files, {len(data['violations'])} violations)")
    out.append("")
    out.append("Game function breakdown (annotated retail game functions):")
    out.append(
        f"  Natural-only:     {fn['naturalOnly']:5d} / {fn['total']} ({fn['naturalOnlyPct']:6.2f}%)  "
        f"{fn['naturalOnlyBytes']:9,d} / {fn['totalBytes']:,d} B ({fn['naturalOnlyBytesPct']:6.2f}%)"
    )
    out.append(
        f"  Explicit stand-in:{fn['explicitStandIn']:5d} / {fn['total']} ({fn['explicitStandInPct']:6.2f}%)  "
        f"{fn['explicitStandInBytes']:9,d} / {fn['totalBytes']:,d} B ({fn['explicitStandInBytesPct']:6.2f}%)"
    )
    out.append(
        f"  TU/Link/Group markers (outside function bodies, e.g. link-layout/rtti-order/TU-scoped): "
        f"{m['tuOrLinkLevelTotal']} marker(s)"
    )
    out.append("")
    out.append(f"{'Tag':16s} {'Markers':>8s} {'Functions':>10s} {'Bytes':>11s}  {'TU/Link':>8s}")
    out.append("-" * 60)
    for tag in CLOSED_TAGS:
        cnt = m["byTag"][tag]
        ft = fn["byTag"][tag]
        tu = m["tuOrLinkLevelByTag"].get(tag, 0)
        out.append(f"{tag:16s} {cnt:8d} {ft['functions']:10d} {ft['bytes']:11,d}  {tu:8d}")

    if show_list:
        out.append("")
        out.append(f"Functions with explicit STAND-IN ({len(data['standInFunctions'])}):")
        for item in data["standInFunctions"]:
            out.append(f"  {item['address']} {item['bytes']:6d}B  {item['name']:48s}  [{', '.join(item['tags'])}]")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Lint closed STAND-IN taxonomy and report natural-only vs stand-in breakdown.")
    ap.add_argument("--root", type=Path, default=ROOT, help="Repository root (default: parent of tools/)")
    ap.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    ap.add_argument("--list", action="store_true", help="List every function carrying an explicit STAND-IN")
    args = ap.parse_args(argv)

    data = analyze_breakdown(args.root)
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(format_report(data, show_list=args.list))
    return 0 if data["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
