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


def clip(text: str, limit: int, hint: str = "") -> str:
    """Cut long output and say so: the model must not take a part for the whole."""
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n[cut: {len(text) - limit} more characters{hint and '; ' + hint}]"


def whole_number(value: object, name: str, low: int, high: int) -> int:
    """A number a client or a model sent, kept within what the caller can handle."""
    try:
        number = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError, OverflowError) as e:
        raise ValueError(f"{name} must be a whole number, not {value!r}") from e
    return max(low, min(number, high))


def _file_stats(part: str) -> tuple[str, int, int]:
    """Path and +/- counts of one file's diff. `---`/`+++` are headers only before the
    first hunk; inside one they are changed lines (a removed SQL `-- comment`)."""
    header, _, hunks = part.partition("\n@@")
    m = re.search(r"^\+\+\+ b/(.+?)\t?$", header, re.M) or re.match(
        r"diff --git a/.+ b/(.+)", header
    )
    lines = hunks.splitlines()[1:]  # the rest of the first @@ line is not content
    adds = sum(ln.startswith("+") for ln in lines)
    dels = sum(ln.startswith("-") for ln in lines)
    return (m.group(1) if m else "?"), adds, dels


MAX_FILES = 200  # paths listed for one diff; the totals always count every file


def shape_diff(diff: str, budget: int = 12000) -> str:
    """Exact per-file summary of a unified diff, then hunks until the budget is spent."""
    files: list[tuple[str, int, int, str]] = []
    for part in re.split(r"(?m)^(?=diff --git )", diff):
        if not part.startswith("diff --git "):
            continue
        path, adds, dels = _file_stats(part)
        files.append((path, adds, dels, part))
    if not files:
        return diff[:budget]
    total_a, total_d = sum(f[1] for f in files), sum(f[2] for f in files)
    head = [f"{len(files)} files changed, +{total_a} -{total_d}"]
    head += [f"  {p}  +{a} -{d}" for p, a, d, _ in files[:MAX_FILES]]
    if len(files) > MAX_FILES:
        head.append(f"  ... and {len(files) - MAX_FILES} more files")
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
