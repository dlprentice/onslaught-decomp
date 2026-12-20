# Security

Status: active
Last updated: 2026-12-14
Summary: how to report a security problem in the tools, and what they read and write.

## Reporting a problem

Please report security problems privately through GitHub's **Report a vulnerability** form on this repository's
Security tab, not in a public issue. Describe what you found, how to reproduce it, and which commit and system you
used. A maintainer reads reports there; no response time is promised.

## What the tools touch

The matching tools run locally. They read your game and toolchain, check pinned inputs and run the compiler and
linker under Wine. Their usual write locations are the ignored `build/`, `src/data/` and `local-data/` folders,
the Wine prefix (including links to the compiler and SDK), and temporary storage. Some commands also write to a
destination you specify, such as `witness_scan.py --json`.

Review the [commands that change tracked files](tools/README.md) before running them. Use `--state-only` for a
witness check that leaves the source untouched. Report unexpected writes or changes to read-only inputs.
