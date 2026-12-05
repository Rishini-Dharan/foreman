"""A/B benchmark: does adding Foreman (MCP) make a coding agent measurably better?

Runs every task through Claude Code twice per condition:
  A  baseline: Claude Code with its own tools (Read/Grep/Glob, git, gh)
  B  foreman:  the same, plus Foreman's MCP tools
Both use --strict-mcp-config (no other MCP servers) and the same model.
Scores answers against known facts (deterministic keyword rubric) and records cost,
wall time and turns from `claude -p --output-format json`.

  python bench/ab.py tasks.json --reps 2 --model claude-sonnet-5-5 --out results.jsonl
  python bench/ab.py --report results.jsonl

tasks.json: [{"id", "prompt", "must": ["all of these"], "any": [["one", "of", "these"]]}]
Tasks usually hold private facts: keep them out of the repo.
"""

from __future__ import annotations

import argparse
import json
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

BASE_TOOLS = "Read Grep Glob Bash(git:*) Bash(gh:*)"
# C = B plus the one-line instruction you would add when installing Foreman
HINT = ("For questions about the user's past work, fixes, decisions or notes, call "
        "mcp__foreman__memory_search first; for standups use mcp__foreman__foreman_standup.")
CONDS = {"A": "baseline", "B": "+foreman", "C": "+foreman+hint"}


def score(answer: str, task: dict) -> tuple[bool, list[str]]:
    low = answer.lower()
    missing = [m for m in task.get("must", []) if m.lower() not in low]
    for group in task.get("any", []):
        if not any(g.lower() in low for g in group):
            missing.append("|".join(group))
    return not missing, missing


def run_once(task: dict, cond: str, model: str, mcp_cfg: Path, cwd: Path, timeout: int) -> dict:
    cmd = [shutil.which("claude") or "claude", "-p", task["prompt"],
           "--output-format", "stream-json", "--verbose",
           "--model", model, "--strict-mcp-config", "--max-turns", "20",
           "--allowedTools", BASE_TOOLS + (" mcp__foreman" if cond in ("B", "C") else "")]
    if cond in ("B", "C"):
        cmd += ["--mcp-config", str(mcp_cfg)]
    if cond == "C":
        cmd += ["--append-system-prompt", HINT]
    t0 = time.time()
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                           timeout=timeout)
        events = [json.loads(ln) for ln in p.stdout.splitlines() if ln.strip().startswith("{")]
        d = next(e for e in reversed(events) if e.get("type") == "result")
    except (subprocess.TimeoutExpired, json.JSONDecodeError, StopIteration) as exc:
        return {"task": task["id"], "cond": cond, "ok": False, "error": type(exc).__name__,
                "wall_s": round(time.time() - t0, 1)}
    tools = [c["name"] for e in events if e.get("type") == "assistant"
             for c in e["message"].get("content", []) if c.get("type") == "tool_use"]
    answer = d.get("result") or ""
    ok, missing = score(answer, task)
    u = d.get("usage") or {}
    return {"task": task["id"], "cond": cond, "ok": ok and not d.get("is_error"),
            "missing": missing, "cost": d.get("total_cost_usd", 0),
            "wall_s": round(d.get("duration_ms", 0) / 1000, 1), "turns": d.get("num_turns"),
            "out_tokens": u.get("output_tokens"), "is_error": d.get("is_error"),
            "tools": tools, "foreman_calls": [t for t in tools if t.startswith("mcp__foreman")],
            "answer": answer[:1500]}


def report(rows: list[dict]) -> str:
    out = []
    conds = [c for c in CONDS if any(r["cond"] == c for r in rows)]
    by = {c: [r for r in rows if r["cond"] == c] for c in conds}

    def agg(rs, key):
        vals = [r[key] for r in rs if r.get(key) is not None]
        return statistics.median(vals) if vals else float("nan")

    out.append(f"{'':<16}{'correct':>9}{'cost/task':>11}{'median s':>10}{'turns':>7}{'used foreman':>14}")
    for c in conds:
        rs = by[c]
        acc = sum(r["ok"] for r in rs) / len(rs) if rs else 0
        cost = sum(r.get("cost", 0) for r in rs) / len(rs) if rs else 0
        used = sum(bool(r.get("foreman_calls")) for r in rs)
        out.append(f"{CONDS[c]:<16}{acc:>8.0%} {cost:>9.3f}${agg(rs, 'wall_s'):>9.1f}"
                   f"{agg(rs, 'turns'):>7.1f}{used:>9}/{len(rs)}")
    out.append("")
    out.append("per task: correct  mean$  mean-s   [" + " | ".join(CONDS[c] for c in conds) + "]")
    for t in dict.fromkeys(r["task"] for r in rows):
        cells = []
        for c in conds:
            rs = [r for r in by[c] if r["task"] == t]
            m = lambda k: sum(r.get(k, 0) or 0 for r in rs) / max(len(rs), 1)  # noqa: E731
            cells.append(f"{sum(r['ok'] for r in rs)}/{len(rs)} {m('cost'):.3f} {m('wall_s'):>4.0f}s")
        out.append(f"{t:<16}" + " | ".join(cells))
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("tasks", nargs="?")
    ap.add_argument("--reps", type=int, default=2)
    ap.add_argument("--model", default="claude-sonnet-5-5")
    ap.add_argument("--out", default="ab_results.jsonl")
    ap.add_argument("--foreman", default="foreman", help="foreman executable")
    ap.add_argument("--timeout", type=int, default=420)
    ap.add_argument("--report", help="only print the report for a results file")
    ap.add_argument("--conds", default="AB", help="conditions to run, e.g. ABC")
    a = ap.parse_args()
    if a.report:
        print(report([json.loads(x) for x in Path(a.report).read_text(encoding="utf-8").splitlines() if x]))
        return 0
    tasks = json.loads(Path(a.tasks).read_text(encoding="utf-8"))
    work = Path(a.out).resolve().parent / "ab_cwd"
    work.mkdir(exist_ok=True)                     # neutral cwd: no project files to lean on
    cfg = work / "foreman.mcp.json"
    cfg.write_text(json.dumps({"mcpServers": {"foreman": {
        "type": "stdio", "command": a.foreman, "args": ["mcp"]}}}), encoding="utf-8")
    with open(a.out, "a", encoding="utf-8") as f:
        for rep in range(a.reps):
            for task in tasks:
                order = list(a.conds) if rep % 2 == 0 else list(a.conds)[::-1]  # alternate order
                for cond in order:
                    r = run_once(task, cond, a.model, cfg, work, a.timeout)
                    r["rep"] = rep
                    f.write(json.dumps(r) + "\n")
                    f.flush()
                    print(f"rep{rep} {task['id']:<12} {cond} ok={r['ok']} "
                          f"${r.get('cost', 0):.3f} {r.get('wall_s')}s turns={r.get('turns')}",
                          flush=True)
    print(report([json.loads(x) for x in Path(a.out).read_text(encoding="utf-8").splitlines() if x]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
