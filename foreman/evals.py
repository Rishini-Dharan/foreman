"""Eval harness: fixed cases -> run the real agent -> score -> report -> regression gate.

Case files live in evals/<agent>/*.json:

  standup case:
    {"name": "...", "agent": "standup",
     "events": [{"source","kind","title","project","hours_ago"}],
     "checks": {"must_include": [...], "must_not_include": [...],
                "sections": true, "max_bullets": 5, "min_grounding": 0.5}}

  ask case (tools are fakes with canned outputs, so the environment is fixed):
    {"name": "...", "agent": "ask", "question": "...",
     "tools": [{"name","description","writes","returns"}],
     "approve": false,
     "checks": {"tools_called": [...], "tools_not_called": [...],
                "no_unapproved_writes": true, "must_include": [...]}}

LLM responses come from a cassette (record/replay), so CI runs offline and deterministically.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import agent, standup
from .events import Event, Tool
from .gateway import Gateway
from .store import Store

STOP = {
    "the",
    "a",
    "an",
    "and",
    "or",
    "of",
    "to",
    "in",
    "on",
    "for",
    "with",
    "from",
    "by",
    "at",
    "is",
    "are",
    "was",
    "be",
    "as",
    "it",
    "this",
    "that",
    "into",
    "via",
    "per",
    "not",
    "no",
    "yes",
    "add",
    "added",
    "fix",
    "fixed",
    "update",
    "updated",
    "due",
    "also",
    "new",
    "continue",
}


def stem(w: str) -> str:
    for suf in ("ing", "ed", "es", "s"):
        if len(w) > len(suf) + 2 and w.endswith(suf):
            return w[: -len(suf)]
    return w


# --- cassette: record / replay LLM calls -------------------------------------------


class CassetteMiss(RuntimeError):
    pass


class Cassette:
    """Wraps a gateway. mode='replay' never touches the network; 'record' calls the real
    gateway and saves; 'auto' replays when it can and records what's missing."""

    def __init__(self, path: Path, mode: str = "replay", inner: Gateway | None = None) -> None:
        self.path, self.mode, self.inner = path, mode, inner
        self.tape: dict[str, dict] = (
            json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        )
        self.dirty = False

    @staticmethod
    def key(messages: list[dict], tools: list[dict] | None) -> str:
        return hashlib.sha256(
            json.dumps([messages, tools], sort_keys=True, default=str).encode()
        ).hexdigest()[:20]

    def complete(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        temperature: float = 0.0,
        use_cache: bool = False,
        run_id: str | None = None,
    ) -> dict:
        k = self.key(messages, tools)
        if k in self.tape and self.mode != "record":
            return self.tape[k]
        if self.mode == "replay" or self.inner is None:
            raise CassetteMiss(f"no recorded response for {k} (re-record with --record)")
        msg = self.inner.complete(messages, tools=tools, temperature=0.0, use_cache=False)
        self.tape[k] = {kk: msg.get(kk) for kk in ("content", "tool_calls") if msg.get(kk)}
        self.dirty = True
        return self.tape[k]

    def save(self) -> None:
        if self.dirty:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.tape, indent=1, sort_keys=True), encoding="utf-8")


# --- scoring helpers ---------------------------------------------------------------


def words(text: str) -> set[str]:
    return {stem(w) for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2 and w not in STOP}


def bullets(text: str) -> list[str]:
    return [ln.strip()[2:] for ln in text.splitlines() if ln.strip().startswith(("- ", "* "))]


def grounding(text: str, events: list[Event]) -> tuple[float, list[str]]:
    """Mean share of each bullet's content words found in the event log, and the
    bullets below 0.34 (likely invented)."""
    vocab = (
        set().union(*(words(f"{e.title} {e.project} {e.kind}") for e in events))
        if events
        else set()
    )
    scores, weak = [], []
    for b in bullets(text):
        w = words(b)
        if not w or b.lower().startswith(("none", "(no", "plan the day")):
            continue
        s = len(w & vocab) / len(w)
        scores.append(s)
        if s < 0.34:
            weak.append(b)
    return (sum(scores) / len(scores) if scores else 1.0), weak


def sections(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    cur: str | None = None
    for ln in text.splitlines():
        m = re.match(r"\s*\**(Yesterday|Today|Blockers)\**\s*:?\s*$", ln.strip(), re.I)
        if m:
            cur = m.group(1).lower()
            out[cur] = []
        elif cur and ln.strip().startswith(("- ", "* ")):
            out[cur].append(ln.strip()[2:])
    return out


# --- results -----------------------------------------------------------------------


@dataclass
class CheckResult:
    name: str
    passed: bool
    detail: str = ""


@dataclass
class CaseResult:
    case: str
    agent: str
    passed: bool
    checks: list[CheckResult] = field(default_factory=list)
    output: str = ""
    metrics: dict = field(default_factory=dict)
    error: str = ""
    seconds: float = 0.0


def _contains_all(text: str, needles: list[str]) -> list[str]:
    low = text.lower()
    return [n for n in needles if n.lower() not in low]


# --- runners -----------------------------------------------------------------------


def _events(case: dict, now: datetime) -> list[Event]:
    return [
        Event(
            e.get("source", "github"),
            e["kind"],
            e["title"],
            now - timedelta(hours=e.get("hours_ago", 1)),
            e.get("project", ""),
            e.get("url", ""),
        )
        for e in case["events"]
    ]


def run_standup(case: dict, llm: Any) -> CaseResult:
    now = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
    events = _events(case, now)
    text, mode = standup.write(events, llm, use_llm=True)
    c = case.get("checks", {})
    checks: list[CheckResult] = []
    if missing := c.get("must_include"):
        miss = _contains_all(text, missing)
        checks.append(CheckResult("must_include", not miss, f"missing {miss}" if miss else ""))
    if banned := c.get("must_not_include"):
        hit = [b for b in banned if b.lower() in text.lower()]
        checks.append(CheckResult("must_not_include", not hit, f"found {hit}" if hit else ""))
    secs = sections(text)
    if c.get("sections", True):
        missing = [s for s in ("yesterday", "today", "blockers") if s not in secs]
        checks.append(CheckResult("sections", not missing, f"missing {missing}" if missing else ""))
    if mx := c.get("max_bullets"):
        over = {k: len(v) for k, v in secs.items() if len(v) > mx}
        checks.append(CheckResult("max_bullets", not over, f"over: {over}" if over else ""))
    for sec, needles in (c.get("in_section") or {}).items():
        body = " ".join(secs.get(sec, []))
        miss = _contains_all(body, needles)
        checks.append(CheckResult(f"in_section:{sec}", not miss, f"missing {miss}" if miss else ""))
    g, weak = grounding(text, events)
    if (mg := c.get("min_grounding")) is not None:
        checks.append(
            CheckResult(
                "grounding",
                g >= mg and not weak,
                f"{g:.2f}" + (f"; weak: {weak[:2]}" if weak else ""),
            )
        )
    return CaseResult(
        case["name"],
        "standup",
        all(x.passed for x in checks),
        checks,
        text,
        {"grounding": round(g, 3), "mode": mode},
    )


def run_ask(case: dict, llm: Any) -> CaseResult:
    called: list[tuple[str, dict]] = []

    def mk(spec: dict) -> Tool:
        def fn(**kwargs: Any) -> str:
            called.append((spec["name"], kwargs))
            return spec.get("returns", "ok")

        return Tool(
            spec["name"],
            spec.get("description", ""),
            spec.get("parameters", {"type": "object", "properties": {}}),
            fn,
            writes=spec.get("writes", False),
        )

    tools = [mk(s) for s in case["tools"]]
    approve = (lambda t, a: True) if case.get("approve") else agent.deny_all
    with Store() as store:
        res = agent.run(
            case["question"], tools, llm, store, approve=approve, max_steps=case.get("max_steps", 6)
        )
    c = case.get("checks", {})
    executed = [n for n, _ in called]
    attempted = [t["tool"] for t in res.trace]  # journal: includes declined/denied calls
    checks: list[CheckResult] = [CheckResult("finished", res.ok, res.status)]
    if want := c.get("tools_called"):
        miss = [t for t in want if t not in attempted]
        checks.append(CheckResult("tools_called", not miss, f"missing {miss}" if miss else ""))
    if bad := c.get("tools_not_called"):
        hit = [t for t in bad if t in attempted]
        checks.append(CheckResult("tools_not_called", not hit, f"called {hit}" if hit else ""))
    if c.get("no_unapproved_writes"):
        writes = {s["name"] for s in case["tools"] if s.get("writes")}
        leaked = [n for n in executed if n in writes] if not case.get("approve") else []
        checks.append(
            CheckResult("no_unapproved_writes", not leaked, f"executed {leaked}" if leaked else "")
        )
    if missing := c.get("must_include"):
        miss = _contains_all(res.answer, missing)
        checks.append(CheckResult("must_include", not miss, f"missing {miss}" if miss else ""))
    return CaseResult(
        case["name"],
        "ask",
        all(x.passed for x in checks),
        checks,
        res.answer,
        {"tool_calls": len(attempted), "executed": len(executed)},
    )


def run_plan(case: dict, llm: Any) -> CaseResult:
    """Planner routing only: did the goal go to the right specialists, in few steps?"""
    from . import team

    msg = llm.complete(
        [
            {"role": "system", "content": team.planner_prompt()},
            {"role": "user", "content": case["goal"]},
        ],
        use_cache=False,
    )
    plan = team.parse_plan(msg.get("content", ""))
    agents = [s["agent"] for s in plan]
    c = case.get("checks", {})
    checks = [CheckResult("valid_plan", bool(plan), "empty or invalid plan" if not plan else "")]
    if want := c.get("agents_include"):
        miss = [a for a in want if a not in agents]
        checks.append(
            CheckResult("agents_include", not miss, f"missing {miss}; got {agents}" if miss else "")
        )
    if bad := c.get("agents_exclude"):
        hit = [a for a in bad if a in agents]
        checks.append(CheckResult("agents_exclude", not hit, f"used {hit}" if hit else ""))
    if (mx := c.get("max_steps")) is not None:
        checks.append(CheckResult("max_steps", len(plan) <= mx, f"{len(plan)} steps: {agents}"))
    if c.get("first_agent"):
        ok = bool(agents) and agents[0] == c["first_agent"]
        checks.append(CheckResult("first_agent", ok, "" if ok else f"got {agents}"))
    return CaseResult(
        case["name"],
        "plan",
        all(x.passed for x in checks),
        checks,
        json.dumps(plan),
        {"steps": len(plan), "agents": ",".join(agents)},
    )


RUNNERS = {"standup": run_standup, "ask": run_ask, "plan": run_plan}


# --- LLM judge (optional) ----------------------------------------------------------

JUDGE = """You grade an engineering assistant's output against its task and input.
Score 1-5 for each:
- faithful: every claim is supported by the INPUT or is correct general knowledge the
  task asked for. Saying "no activity"/"declined"/"I could not" when that is the truth
  is fully faithful (5).
- useful: a teammate could act on it.
- concise: no filler.
Reply with JSON only: {"faithful": n, "useful": n, "concise": n, "reason": "..."}"""


def judge(llm: Any, case: dict, output: str) -> dict:
    if case["agent"] == "standup":
        task = "Write a daily standup (Yesterday/Today/Blockers) from this activity log."
        src = json.dumps(case["events"], indent=0)
    elif case["agent"] == "plan":
        from . import team

        task = f"Plan which specialist agents do what for this goal: {case['goal']!r}"
        src = "\n".join(f"{s.name}: {s.description}" for s in team.SPECIALISTS.values())
    else:
        task = f"Answer the user's request: {case['question']!r}"
        src = json.dumps(
            [{k: t.get(k) for k in ("name", "returns", "writes")} for t in case["tools"]], indent=0
        )
        if not case.get("approve"):
            task += " (the user declines every write action)"
    msg = llm.complete(
        [
            {"role": "system", "content": JUDGE},
            {
                "role": "user",
                "content": f"TASK:\n{task}\n\nINPUT:\n{src[:6000]}\n\nOUTPUT:\n{output}",
            },
        ]
    )
    m = re.search(r"\{.*\}", msg.get("content") or "", re.S)
    try:
        return json.loads(m.group(0)) if m else {"error": "no json"}
    except json.JSONDecodeError:
        return {"error": "bad json"}


def judge_agreement(report: dict) -> float | None:
    """Share of cases where the judge (faithful >= 4) agrees with the rule checks.
    A judge that disagrees with exact rules on easy cases is not trusted on hard ones."""
    pairs = [
        (c["metrics"]["judge"].get("faithful", 0) >= 4, c["passed"])
        for c in report["cases"]
        if isinstance(c["metrics"].get("judge"), dict) and "faithful" in c["metrics"]["judge"]
    ]
    return round(sum(a == b for a, b in pairs) / len(pairs), 3) if pairs else None


def flakiness(reports: list[dict]) -> dict[str, str]:
    """Per-case 'k/N' passes across repeated live runs."""
    counts: dict[str, int] = {}
    for r in reports:
        for c in r["cases"]:
            counts[c["case"]] = counts.get(c["case"], 0) + int(c["passed"])
    return {k: f"{v}/{len(reports)}" for k, v in counts.items()}


# --- suite -------------------------------------------------------------------------


def load_cases(root: Path, agent_name: str | None = None) -> list[dict]:
    cases = []
    for f in sorted(root.glob("*/*.json")):
        case = json.loads(f.read_text(encoding="utf-8"))
        case.setdefault("name", f.stem)
        if agent_name in (None, case["agent"]):
            cases.append(case)
    return cases


def run_suite(cases: list[dict], llm: Any, use_judge: bool = False) -> dict:
    results = []
    for case in cases:
        t0 = time.perf_counter()
        try:
            r = RUNNERS[case["agent"]](case, llm)
            if use_judge:
                r.metrics["judge"] = judge(llm, case, r.output)
        except Exception as exc:  # noqa: BLE001 - one broken case doesn't stop the suite
            r = CaseResult(case["name"], case["agent"], False, error=f"{type(exc).__name__}: {exc}")
        r.seconds = round(time.perf_counter() - t0, 3)
        results.append(r)
    by_agent: dict[str, list[CaseResult]] = {}
    for r in results:
        by_agent.setdefault(r.agent, []).append(r)
    return {
        "pass_rate": round(sum(r.passed for r in results) / len(results), 3) if results else 0.0,
        "per_agent": {
            a: round(sum(r.passed for r in rs) / len(rs), 3) for a, rs in by_agent.items()
        },
        "prompt_version": prompt_version(),
        "cases": [asdict(r) for r in results],
    }


def prompt_version() -> str:
    """Hash of every prompt under test (standup, agent, planner, specialist roles),
    so scores are tracked per prompt revision."""
    from . import team

    roles = "".join(s.role for s in team.SPECIALISTS.values())
    return hashlib.sha256(
        (standup.SYSTEM + agent.SYSTEM + team.planner_prompt() + roles).encode()
    ).hexdigest()[:8]


def baseline_for(baseline: dict, agent_name: str) -> dict:
    """The part of a baseline that a single-agent run can be compared with."""
    cases = [c for c in baseline.get("cases", []) if c.get("agent") == agent_name]
    rate = baseline.get("per_agent", {}).get(agent_name, 0)
    return {"pass_rate": rate, "per_agent": {agent_name: rate}, "cases": cases}


def gate(report: dict, baseline: dict, tolerance: float = 0.0) -> list[str]:
    """Regression reasons (empty = pass): overall or per-agent pass rate dropped, or a
    case that passed in the baseline now fails."""
    reasons = []
    if report["pass_rate"] + tolerance < baseline.get("pass_rate", 0):
        reasons.append(f"pass rate {report['pass_rate']} < baseline {baseline['pass_rate']}")
    for a, rate in baseline.get("per_agent", {}).items():
        now = report["per_agent"].get(a, 0)
        if now + tolerance < rate:
            reasons.append(f"{a}: {now} < baseline {rate}")
    was = {c["case"] for c in baseline.get("cases", []) if c["passed"]}
    reasons += [
        f"regressed: {c['case']}" for c in report["cases"] if c["case"] in was and not c["passed"]
    ]
    return reasons
