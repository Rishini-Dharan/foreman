"""Deterministic shaping of large tool outputs: structure first, detail within a budget.

Blind truncation (`text[:15000]`) silently drops facts the agent needs: on large PRs it
cut off files, so agents miscounted changed files. These functions keep the facts that
are cheap and exact (file list, counts, first error) and spend the remaining budget on
detail. Pure code: no LLM calls.
"""

from __future__ import annotations

import re

ERROR_RX = re.compile(
    r"(Traceback \(most recent call last\)|\bFAILED\b|\bERROR\b|\bError:|\berror(\[\w+\])?:|"
    r"AssertionError|Exception:|\bfatal:|npm ERR!|exit code [1-9]|"
    r"Process completed with exit code [1-9])"
)


def shape_diff(diff: str, budget: int = 12000) -> str:
    """Exact per-file summary of a unified diff, then hunks until the budget is spent."""
    files: list[tuple[str, int, int, str]] = []
    for part in re.split(r"(?m)^(?=diff --git )", diff):
        if not part.startswith("diff --git "):
            continue
        m = re.match(r"diff --git a/(\S+) b/(\S+)", part)
        path = m.group(2) if m else "?"
        adds = sum(1 for ln in part.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
        dels = sum(1 for ln in part.splitlines() if ln.startswith("-") and not ln.startswith("---"))
        files.append((path, adds, dels, part))
    if not files:
        return diff[:budget]
    total_a, total_d = sum(f[1] for f in files), sum(f[2] for f in files)
    head = [f"{len(files)} files changed, +{total_a} -{total_d}"]
    head += [f"  {p}  +{a} -{d}" for p, a, d, _ in files]
    out, used, omitted = ["\n".join(head), ""], 0, []
    for path, _, _, part in files:
        if used + len(part) <= budget:
            out.append(part.rstrip())
            used += len(part)
        else:
            omitted.append(path)
    if omitted:
        out.append(
            f"\n[hunks omitted for {len(omitted)} file(s) to stay within budget: "
            + ", ".join(omitted[:20])
            + (" ..." if len(omitted) > 20 else "")
            + "]"
        )
    return "\n".join(out)


def error_excerpt(log: str, context: int = 12, tail: int = 25, budget: int = 6000) -> str:
    """First real error with context (the cause), then the tail (the final status).
    The tail alone usually shows only the cascade, not the cause."""
    lines = log.splitlines()
    first = next((i for i, ln in enumerate(lines) if ERROR_RX.search(ln)), None)
    parts = []
    if first is not None:
        lo, hi = max(0, first - context), min(len(lines), first + context + 1)
        parts.append(f"--- first error (line {first + 1}) ---\n" + "\n".join(lines[lo:hi]))
    if first is None or first + context + 1 < len(lines) - tail:
        parts.append("--- end of log ---\n" + "\n".join(lines[-tail:]))
    return "\n\n".join(parts)[:budget]
