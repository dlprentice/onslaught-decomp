#!/usr/bin/env python3
"""witness_scan.py CHECKOUT WITNESS [--k 0-40|0,2,4] [--state-only] [--json OUT]

Header-count witnesses: functions whose bytes depend on how many declarations (symbols) precede them in their translation
unit. For each, report the current state and the window of k extra dead declarations (`void PchProbeDeclN();` x k,
inserted at a fixed point before the witness) at which it still matches. Measurement only: the source file is restored.

WITNESS is one of:
  dds   game.cpp            00470650 CGame::DrawDebugStuff        (anchor: after `extern SINT performing_stress_test;`)
  bdl   d3dapp.cpp          00529350 CD3DApplication::BuildDeviceList (anchor: after the APPMSGTYPE enum line)
  cpd   ParticleDescriptor.cpp  CPDTimeline rows (every row naming CPDTimeline, plus its vtable line) (anchor: after the last #include)
  fgr   FEPGoodies.cpp      0045e0d0 CFEPGoodies::Render           (anchor: after the last #include)
  dmg   damage.cpp          00440c70 CDamageTexture::Load          (anchor: after the last #include)

Findings: DrawDebugStuff and BuildDeviceList are exactly periodic in k with period 64 (one declaration = one
32-id block, 64 x 32 = 2048 ids, the rotl16(id, 5) field-symbol key period); DrawDebugStuff has no margin (k = +1 and -1 fail).

Use --state-only for CDamageTexture::Load (dmg) when checking precompiled header changes. Older sweeps
appended declarations to #include directives. Repeat those sweeps before relying on their reported windows.

Run one instance per checkout. Use --state-only to check the current source without editing it.
Each k passes when the check completes and every reported witness row matches. Exit 0 if any k passes,
1 if none pass, or 2 if the check fails to run or reports no witness function. An error stops the scan.
"""
import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

W = {
    "dds": dict(file="game.cpp", rows=["00470650"], anchor=r"^extern SINT\tperforming_stress_test;"),
    "bdl": dict(file="d3dapp.cpp", rows=["00529350"], anchor=r"^enum APPMSGTYPE \{ MSG_NONE, MSGERR_APPMUSTEXIT, MSGWARN_SWITCHEDTOREF \};"),
    "cpd": dict(file="ParticleDescriptor.cpp", rows=["CPDTimeline"], anchor=None),
    "fgr": dict(file="FEPGoodies.cpp", rows=["0045e0d0"], anchor=None),
    "dmg": dict(file="damage.cpp", rows=["00440c70"], anchor=None),
}


def anchor_line(lines: list[str], spec: dict, where: str = "spec") -> int:
    """Index of the line after which the dead declarations go."""
    if where == "spec" and spec["anchor"]:
        hits = [i for i, l in enumerate(lines) if re.match(spec["anchor"], l)]
        if len(hits) != 1:
            raise SystemExit(f"anchor for {spec['file']} matches {len(hits)} lines")
        return hits[0]
    inc = [i for i, l in enumerate(lines) if re.match(r"\s*#\s*include", l)]
    if not inc:
        raise SystemExit(f"no #include in {spec['file']}")
    return inc[0] if where == "first" else inc[-1]


def probe_offset(original: bytes, spec: dict, where: str) -> int:
    """Find a byte offset that keeps the line numbers and the original line endings."""
    # Latin-1 maps each input byte to one character, so indices are byte offsets.
    lines = original.decode("latin-1").splitlines(keepends=True)
    at = anchor_line(lines, spec, where)
    if where == "spec" and spec["anchor"]:
        return sum(map(len, lines[:at])) + re.match(spec["anchor"], lines[at]).end()
    # Anything appended to #include belongs to the directive or its trailing comment.
    if at + 1 >= len(lines) or lines[at + 1].lstrip().startswith("#"):
        raise ValueError(f"{spec['file']}:{at + 1}: no room after #include without moving source lines")
    return sum(map(len, lines[:at + 1]))


def parse_range(s: str) -> list[int]:
    out = []
    for part in s.split(","):
        if "-" in part:
            a, b = part.split("-")
            out += list(range(int(a), int(b) + 1))
        elif part:
            out.append(int(part))
    return out


def judge(stdout: str, stderr: str, spec: dict) -> dict:
    """State of the witness rows in one `decomp.py check` output."""
    status = {}
    failed = "compile failed" in stdout or "compile failed" in stderr
    for line in stdout.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        if parts[0] == "vtable" and "CPDTimeline" in spec["rows"]:
            name, _, verdict = line.split(None, 1)[1].partition(": ")
            if "CPDTimeline" not in name:
                continue
            key = f"vtable:{name}:"
        elif re.fullmatch(r"[0-9a-f]{8}", parts[1]) and any(
                parts[1] == k or (k in line and not re.fullmatch(r"[0-9a-f]{8}", k)) for k in spec["rows"]):
            key, verdict = parts[1], parts[0]
        else:
            continue
        # Several symbols can share an address. Keep the first mismatch even if a later alias matches.
        if status.get(key, "match") == "match":
            status[key] = verdict
    result = {"compile_failed": failed, "rows": status, "pass": False}
    if failed:
        result["error"] = "compile failed"
    elif not any(not key.startswith("vtable:") for key in status):
        result["error"] = "no witness function reported"
    else:
        result["pass"] = all(v == "match" for v in status.values())
    return result


def check(wt: Path, spec: dict) -> dict:
    try:
        r = subprocess.run([sys.executable, "-B", "tools/decomp.py", "check", "--allow-mismatch", f"src/{spec['file']}"],
                           cwd=wt, capture_output=True, text=True, timeout=3000)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(exc, file=sys.stderr)
        return {"compile_failed": False, "rows": {}, "pass": False, "error": "could not complete decomp.py check"}
    result = judge(r.stdout, r.stderr, spec)
    if r.returncode:
        # Diagnostics can contain local paths. Keep them out of the JSON report.
        print((r.stderr or r.stdout).rstrip(), file=sys.stderr)
        result["error"] = f"decomp.py check exited with status {r.returncode}"
        result["pass"] = False
    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("checkout", type=Path)
    ap.add_argument("witness", choices=W)
    ap.add_argument("--k", type=parse_range, default="0-40")
    ap.add_argument("--state-only", action="store_true")
    ap.add_argument("--where", choices=("spec", "first", "last"), default="spec", help="insertion point: the witness anchor, after the first #include (common.h), or after the last")
    ap.add_argument("--json", type=Path)
    a = ap.parse_args(argv)
    wt, spec = a.checkout.resolve(), W[a.witness]
    path = wt / "src" / spec["file"]
    ks = [0] if a.state_only else a.k
    if not ks:
        ap.error("--k must select at least one value")
    orig_bytes = None
    dirty = False
    if any(ks):
        try:
            orig_bytes = path.read_bytes()
            offset = probe_offset(orig_bytes, spec, a.where)
        except (OSError, ValueError, SystemExit) as exc:
            ap.error(str(exc))
    results = {}
    try:
        for k in ks:
            if k:
                decl = "".join(f" void PchProbeDecl{i}();" for i in range(k)).encode("ascii")
                dirty = True
                path.write_bytes(orig_bytes[:offset] + decl + orig_bytes[offset:])
            elif dirty and orig_bytes is not None:
                path.write_bytes(orig_bytes)
                dirty = False
            t0 = time.time()
            res = check(wt, spec)
            results[k] = res
            if "error" in res:
                print(f"{a.witness} k={k} ERROR: {res['error']}", file=sys.stderr)
                break
            print(f"{a.witness} k={k:<3} {'PASS' if res['pass'] else 'FAIL'} {res['rows']} {time.time()-t0:.0f}s", flush=True)
    finally:
        if dirty and orig_bytes is not None:
            path.write_bytes(orig_bytes)
    passing = [k for k, v in results.items() if v["pass"]]
    if a.json:
        a.json.write_text(json.dumps({"witness": a.witness, "results": results, "passing": passing}, indent=1))
    if any("error" in result for result in results.values()):
        return 2
    print(f"{a.witness}: passing k = {passing}")
    return 0 if passing else 1


if __name__ == "__main__":
    sys.exit(main())
