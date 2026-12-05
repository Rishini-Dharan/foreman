"""Benchmark: shaped tool outputs + one-call gh_pr_status vs the old GitHub tools.

  python bench/pr_tools_experiment.py --n 16 --out pr_tools_results.json

Same public PRs, same model, same prompt; only the tool layer differs:
  old  gh_pr_view / gh_pr_diff (first 15k chars) / gh_ci_failures (last 6k chars)
  new  + gh_pr_status (one call), structured diff summary, first-error log excerpts
Scored against GitHub metadata. Records which tools each run actually called.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from foreman import agent, policy as pol  # noqa: E402
from foreman.connectors.github import GitHubConnector  # noqa: E402
from foreman.gateway import Gateway  # noqa: E402
from foreman.store import Store  # noqa: E402

REPOS = ["pallets/flask", "psf/requests", "encode/httpx", "pallets/click", "pydantic/pydantic",
         "fastapi/fastapi", "python-poetry/poetry", "pallets/jinja", "astral-sh/ruff", "django/django"]
PROMPT = ("Assess the pull request {url}. Reply with ONLY a JSON object, no prose: "
          '{{"state": "OPEN|MERGED|CLOSED", "checks": "passing|failing|none", "files_changed": <int>}}')


def gh(*args) -> str:
    return subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8",
                          timeout=90).stdout


def collect(n: int, seed: int = 11) -> list[dict]:
    """Half large PRs (>= 12 files: where truncation used to bite), half ordinary."""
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


def truth(url: str) -> dict:
    d = json.loads(gh("pr", "view", url, "--json", "state,statusCheckRollup,changedFiles"))
    roll = d.get("statusCheckRollup") or []
    concl = {(c.get("conclusion") or c.get("state") or "").upper() for c in roll}
    checks = "none" if not roll else ("failing" if concl & {"FAILURE", "ERROR", "TIMED_OUT"} else "passing")
    return {"state": d["state"], "checks": checks, "files_changed": d["changedFiles"]}


def run(url: str, shaped: bool) -> dict:
    tools = [t for t in GitHubConnector(shaped=shaped).tools() if t.name != "gh_pr_comment"]
    with Store() as store:
        t0 = time.time()
        res = agent.run(PROMPT.format(url=url), tools, Gateway(store), store,
                        approve=agent.deny_all, policy=pol.Policy(), max_steps=8)
        n, pt, ct, cost = store.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(prompt_tokens),0), COALESCE(SUM(completion_tokens),0), "
            "COALESCE(SUM(cost_usd),0) FROM llm_calls WHERE ok=1").fetchone()
    m = re.search(r"\{.*\}", res.answer or "", re.S)
    try:
        ans = json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:
        ans = {}
    return {"url": url, "answer": ans, "llm_calls": n, "tokens": pt + ct, "cost": cost,
            "wall_s": round(time.time() - t0, 1), "tools": [s["tool"] for s in res.trace]}


def score(r: dict, t: dict) -> dict:
    a = r["answer"]
    r["truth"] = t
    r["state_ok"] = str(a.get("state", "")).upper() == t["state"]
    r["checks_ok"] = str(a.get("checks", "")).lower() == t["checks"]
    r["files_ok"] = str(a.get("files_changed")) == str(t["files_changed"])
    r["all_ok"] = r["state_ok"] and r["checks_ok"] and r["files_ok"]
    return r


def summary(rows: list[dict], label: str) -> str:
    n = len(rows)
    f = lambda k: sum(r[k] for r in rows) / n  # noqa: E731
    return (f"{label:<5} all {f('all_ok'):.0%} | state {f('state_ok'):.0%} checks {f('checks_ok'):.0%} "
            f"files {f('files_ok'):.0%} | calls {f('llm_calls'):.2f} | tokens {f('tokens'):.0f} | "
            f"${f('cost'):.5f} | {f('wall_s'):.1f}s")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=16)
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--out", default="pr_tools_results.json")
    a = ap.parse_args()
    prs = collect(a.n)
    print(f"{len(prs)} PRs ({sum(p['changedFiles'] >= 12 for p in prs)} large)", flush=True)
    res = {"old": [], "new": []}
    for rep in range(a.reps):
        for i, p in enumerate(prs):
            t = truth(p["url"])
            order = [("old", False), ("new", True)]
            for cond, shaped in (order if (i + rep) % 2 == 0 else order[::-1]):
                r = score(run(p["url"], shaped), t)
                r["large"], r["rep"] = p["changedFiles"] >= 12, rep
                res[cond].append(r)
                print(f"{cond} {p['url']} files={t['files_changed']} ok={r['all_ok']} "
                      f"calls={r['llm_calls']} tok={r['tokens']} {r['tools']}", flush=True)
    Path(a.out).write_text(json.dumps(res, indent=1), encoding="utf-8")
    for cond in ("old", "new"):
        print(summary(res[cond], cond))
        big = [r for r in res[cond] if r["large"]]
        if big:
            print("  large PRs only: " + summary(big, cond))
    used = sum("gh_pr_status" in r["tools"] for r in res["new"])
    print(f"new: gh_pr_status used in {used}/{len(res['new'])} runs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
