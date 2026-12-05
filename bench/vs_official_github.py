"""Benchmark: Foreman's PR tools vs GitHub's official MCP server (github-mcp-server).

  python bench/vs_official_github.py --n 16 --reps 2 --out vs_official.json

Same public PRs, same agent and model, same prompt. Only the tool set differs:
  official  read-only PR tools from https://api.githubcopilot.com/mcp/
  foreman   gh_pr_status / gh_pr_view / gh_pr_diff / gh_ci_failures
  both      the union (a realistic setup: both servers connected)
Auth uses the existing `gh` login; the token is never printed or stored.
Scoring allows "pending" (checks still running) in both prompt and ground truth.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from foreman import agent, policy as pol  # noqa: E402
from foreman.connectors.github import GitHubConnector  # noqa: E402
from foreman.events import Tool  # noqa: E402
from foreman.gateway import Gateway  # noqa: E402
from foreman.store import Store  # noqa: E402

REPOS = ["pallets/flask", "psf/requests", "encode/httpx", "pallets/click", "pydantic/pydantic",
         "fastapi/fastapi", "python-poetry/poetry", "pallets/jinja", "astral-sh/ruff", "django/django"]
PROMPT = ("Assess the pull request {url}. Reply with ONLY a JSON object, no prose: "
          '{{"state": "OPEN|MERGED|CLOSED", "checks": "passing|failing|pending|none", '
          '"files_changed": <int>}}')
OFFICIAL_READ = {"pull_request_read", "list_pull_requests", "search_pull_requests"}


class RemoteMCP:
    """Minimal streamable-HTTP MCP client (JSON or SSE responses)."""

    def __init__(self, url: str, token: str):
        self.url, self.sid, self.n = url, None, 0
        self.h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                  "Accept": "application/json, text/event-stream"}
        self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                "clientInfo": {"name": "foreman-bench", "version": "0"}})
        self.rpc("notifications/initialized", None, notify=True)

    def rpc(self, method: str, params, notify: bool = False):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            self.n += 1
            msg["id"] = self.n
        h = dict(self.h)
        if self.sid:
            h["Mcp-Session-Id"] = self.sid
        req = urllib.request.Request(self.url, json.dumps(msg).encode(), h, method="POST")
        with urllib.request.urlopen(req, timeout=90) as r:
            self.sid = r.headers.get("Mcp-Session-Id") or self.sid
            body = r.read().decode("utf-8", "replace")
        if notify or not body.strip():
            return None
        if "data:" in body[:200]:
            body = next(ln[5:].strip() for ln in body.splitlines() if ln.startswith("data:"))
        d = json.loads(body)
        if "error" in d:
            raise RuntimeError(d["error"].get("message"))
        return d["result"]

    def tools(self, allow: set[str]) -> list[Tool]:
        out = []
        for t in self.rpc("tools/list", {})["tools"]:
            if t["name"] not in allow:
                continue
            def fn(_name=t["name"], **args):
                res = self.rpc("tools/call", {"name": _name, "arguments": args})
                return "\n".join(c.get("text", "") for c in res.get("content", []))
            out.append(Tool(t["name"], t.get("description", ""), t.get("inputSchema", {"type": "object"}), fn))
        return out


def gh(*args) -> str:
    return subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8",
                          timeout=90).stdout


def collect(n: int, seed: int = 23) -> list[dict]:
    pool = []
    for repo in REPOS:
        for state in ("merged", "open"):
            pool += json.loads(gh("pr", "list", "--repo", repo, "--state", state, "--limit", "6",
                                  "--json", "url,changedFiles") or "[]")
    rnd = random.Random(seed)
    rnd.shuffle(pool)
    large = [p for p in pool if p["changedFiles"] >= 12][: n // 2]
    small = [p for p in pool if p["changedFiles"] < 12][: n - len(large)]
    picked = large + small
    rnd.shuffle(picked)
    return picked


def truth(url: str) -> dict | None:
    """Ground truth from GitHub; None if GitHub keeps failing (the PR is then skipped)."""
    for attempt in range(3):
        raw = gh("pr", "view", url, "--json", "state,statusCheckRollup,changedFiles")
        if raw.strip():
            break
        time.sleep(5 * (attempt + 1))
    else:
        return None
    d = json.loads(raw)
    roll = d.get("statusCheckRollup") or []
    vals = [(c.get("conclusion") or c.get("state") or c.get("status") or "").upper() for c in roll]
    if not roll:
        checks = "none"
    elif any(v in ("FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED") for v in vals):
        checks = "failing"
    elif any(v in ("", "PENDING", "QUEUED", "IN_PROGRESS", "EXPECTED", "WAITING") for v in vals):
        checks = "pending"
    else:
        checks = "passing"
    return {"state": d["state"], "checks": checks, "files_changed": d["changedFiles"]}


def run(url: str, tools: list[Tool]) -> dict:
    """Retry runs that never reached the model (rate limits); mark them invalid if they persist."""
    for attempt in range(4):
        r = _run_once(url, tools)
        if r["llm_calls"] > 0:
            return r
        time.sleep(10 * (attempt + 1))
    r["invalid"] = True
    return r


def _run_once(url: str, tools: list[Tool]) -> dict:
    with Store() as store:
        t0 = time.time()
        try:
            res = agent.run(PROMPT.format(url=url), tools, Gateway(store), store,
                            approve=agent.deny_all, policy=pol.Policy(), max_steps=8)
            answer, trace = res.answer, [s["tool"] for s in res.trace]
        except Exception as exc:  # noqa: BLE001
            answer, trace = f"error: {exc}", []
        n, pt, ct, cost = store.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(prompt_tokens),0), COALESCE(SUM(completion_tokens),0), "
            "COALESCE(SUM(cost_usd),0) FROM llm_calls WHERE ok=1").fetchone()
    m = re.search(r"\{.*\}", answer or "", re.S)
    try:
        ans = json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:
        ans = {}
    return {"url": url, "answer": ans, "raw": (answer or "")[:300], "llm_calls": n,
            "tokens": pt + ct, "cost": cost, "wall_s": round(time.time() - t0, 1), "tools": trace}


def score(r: dict, t: dict) -> dict:
    a = r["answer"]
    r["truth"] = t
    r["state_ok"] = str(a.get("state", "")).upper() == t["state"]
    r["checks_ok"] = str(a.get("checks", "")).lower() == t["checks"]
    r["files_ok"] = str(a.get("files_changed")) == str(t["files_changed"])
    r["all_ok"] = r["state_ok"] and r["checks_ok"] and r["files_ok"]
    return r


def summary(rows: list[dict], label: str) -> str:
    bad = sum(r.get("invalid", False) for r in rows)
    rows = [r for r in rows if not r.get("invalid")]
    n = len(rows) or 1
    label = f"{label}[n={len(rows)}{', invalid ' + str(bad) if bad else ''}]"
    f = lambda k: sum(r[k] for r in rows) / n  # noqa: E731
    return (f"{label:<22} all {f('all_ok'):.0%} | state {f('state_ok'):.0%} checks {f('checks_ok'):.0%} "
            f"files {f('files_ok'):.0%} | calls {f('llm_calls'):.2f} | tokens {f('tokens'):.0f} | "
            f"${f('cost'):.5f} | {f('wall_s'):.1f}s")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=16)
    ap.add_argument("--reps", type=int, default=2)
    ap.add_argument("--out", default="vs_official.json")
    a = ap.parse_args()
    token = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True).stdout.strip()
    official = RemoteMCP("https://api.githubcopilot.com/mcp/", token).tools(OFFICIAL_READ)
    foreman = [t for t in GitHubConnector().tools() if t.name != "gh_pr_comment"]
    conds = {"official": official, "foreman": foreman, "both": official + foreman}
    print("official tools:", [t.name for t in official], flush=True)
    prs = collect(a.n)
    print(f"{len(prs)} PRs ({sum(p['changedFiles'] >= 12 for p in prs)} large)", flush=True)
    res = {c: [] for c in conds}
    for rep in range(a.reps):
        for i, p in enumerate(prs):
            t = truth(p["url"])
            if t is None:
                print(f"skip {p['url']}: no ground truth from GitHub", flush=True)
                continue
            order = list(conds)
            k = (i + rep) % len(order)
            for cond in order[k:] + order[:k]:          # rotate order to spread cache/drift
                r = score(run(p["url"], conds[cond]), t)
                r["large"], r["rep"] = p["changedFiles"] >= 12, rep
                res[cond].append(r)
                print(f"{cond:<8} {p['url']} files={t['files_changed']} checks={t['checks']} "
                      f"ok={r['all_ok']} tok={r['tokens']} {r['tools']}", flush=True)
            Path(a.out).write_text(json.dumps(res, indent=1), encoding="utf-8")   # incremental
    Path(a.out).write_text(json.dumps(res, indent=1), encoding="utf-8")
    for cond in conds:
        print(summary(res[cond], cond))
        big = [r for r in res[cond] if r["large"]]
        print("   large: " + summary(big, cond))
    both = res["both"]
    used_f = sum(any(x.startswith("gh_") for x in r["tools"]) for r in both)
    used_o = sum(any(x in OFFICIAL_READ for x in r["tools"]) for r in both)
    print(f"both: used foreman tools in {used_f}/{len(both)}, official in {used_o}/{len(both)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
