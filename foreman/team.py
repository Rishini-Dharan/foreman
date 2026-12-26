"""Multi-agent: a planner splits a goal into steps for specialist agents.

Each specialist = role prompt + an allowlist of tools (least privilege). Every step runs
as a child durable run with a deterministic id `<parent>.<n>`; a child waiting for
approval suspends the parent, and resuming the root replays its journal and resumes
the child. No new durability mechanism: it is the M1 runtime, nested.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass

from . import agent
from . import policy as pol
from .events import Tool
from .gateway import Gateway
from .runtime import ATTENTION, DONE, FAILED, WAITING, Context, Runtime, Suspend


class ChildFailed(RuntimeError):
    """A step could not finish now. `foreman resume <plan>` tries it again."""


@dataclass(frozen=True)
class Specialist:
    name: str
    description: str  # what the planner sees
    role: str  # appended to the base system prompt
    tools: tuple[str, ...]  # allowlist; anything else is invisible to this agent


SPECIALISTS = {
    s.name: s
    for s in [
        Specialist(
            "pr_reviewer",
            "Reviews a pull request: correctness, security, tests; drafts review comments.",
            "You are a senior code reviewer. Read the PR and its diff. Report findings as "
            "'file:line - problem - suggested fix', most severe first; say what is good too. "
            "Only post a comment if the task explicitly asks you to.",
            ("gh_pr_status", "gh_pr_view", "gh_pr_diff", "gh_pr_comment", "memory_search"),
        ),
        Specialist(
            "ci_doctor",
            "Diagnoses failing CI on a PR: reads failed job logs and names the "
            "likely cause and fix.",
            "You diagnose CI failures. Fetch the failed logs, find the first real error (not "
            "the cascade), name the cause and the smallest fix. Check memory for the same error.",
            (
                "gh_pr_status",
                "gh_pr_view",
                "gh_ci_failures",
                "gh_pr_diff",
                "memory_search",
                "git_log",
            ),
        ),
        Specialist(
            "ticket_writer",
            "Turns meeting notes, transcripts or a problem description into "
            "well-formed tickets (summary, context, acceptance criteria).",
            "You write tickets. Each: a short imperative summary, context, acceptance criteria "
            "as a checklist, and an owner if named. Never invent owners or dates. Check for "
            "duplicates with jira_search before creating.",
            ("jira_search", "jira_create_issue", "memory_search", "kb_save"),
        ),
        Specialist(
            "meeting",
            "Turns a meeting transcript (speaker turns, timestamps) into action "
            "items and draft Jira tickets: extracts who agreed to do what, then files one "
            "ticket per action item.",
            "You turn meeting transcripts into action items and tickets. First list every "
            "action item as '- [owner] task (by when, only if stated)' — only commitments "
            "actually made in the transcript; never invent owners or dates. Then create one "
            "Jira ticket per action item (check jira_search for duplicates first) with the "
            "relevant transcript excerpt as context. If the task only asks for a summary or "
            "list, do not create tickets.",
            ("jira_search", "jira_create_issue", "memory_search", "kb_save"),
        ),
        Specialist(
            "researcher",
            "Answers questions from the user's notes, repos, PRs and the web (read-only).",
            "You research. Prefer memory and notes, then repos, then the web. Cite every source.",
            (
                "memory_search",
                "kb_search",
                "kb_read",
                "git_log",
                "git_status",
                "gh_pr_status",
                "gh_pr_view",
                "browse_text",
                "jira_search",
            ),
        ),
    ]
}

PLANNER = """You plan work for a team of specialist agents. Given the user's goal, reply with
JSON only: {"steps": [{"agent": "<name>", "task": "<self-contained instruction>"}]}
Rules:
- Plan ONLY what the goal explicitly asks for. Do not add follow-up work the user did not
  request: no tickets unless asked to create/file/open them; no CI diagnosis unless CI or a
  failure is mentioned; no comments unless asked to post.
- A review request is exactly one pr_reviewer step. A question is exactly one researcher step.
- A meeting transcript (speaker turns, timestamps) to action items/
  tickets is exactly one meeting step.
- 1-4 steps, the fewest that cover the goal. Never give the same agent two steps in a row:
  one agent both diagnoses and proposes the fix.
- Each task must stand alone
(include URLs, keys and text it needs); later steps can rely on earlier results.
Agents:
"""


def planner_prompt() -> str:
    return PLANNER + "\n".join(f"- {s.name}: {s.description}" for s in SPECIALISTS.values())


MAX_TASK = 20_000  # characters of one planned task

# A step that failed for one of these can succeed later, so the plan stays resumable.
_RETRY_LATER = ("NoProviderError:", "StepBudgetExceeded:", "CannotResume:", "ContextTooLong:")


def _with_file(text: str, attachment: str) -> str:
    return f"{text}\n\n--- attached file ---\n{attachment}" if attachment else text


def _planner_input(goal: str, attachment: str) -> str:
    """The planner only picks agents. Copying a long file into its answer costs tokens and
    loses text, so it sees the beginning and every agent gets the file itself."""
    if not attachment:
        return goal
    return (
        f"{goal}\n\nA file of {len(attachment)} characters is attached. Every agent receives all "
        f"of it: refer to it as 'the attached file' and do not copy it. It begins:\n"
        f"{attachment[:2000]}"
    )


def failed_children(rt: Runtime, rid: str) -> list[str]:
    """Child runs of a plan that failed; their error is part of the plan's answer."""
    rows = rt.db.execute(
        "SELECT id FROM runs2 WHERE id LIKE ? AND status=? ORDER BY id", (f"{rid}.%", FAILED)
    )
    return [r[0] for r in rows]


def _reopen(rt: Runtime, root: str) -> None:
    """Let a finished plan try its failed steps again. Finished steps keep their results, and
    each child has its own journal, so no write that went out is repeated."""
    failed = failed_children(rt, root)
    if not failed or rt.get(root).status != DONE:
        return
    cur = rt.db.execute(
        "UPDATE runs2 SET status=?, output=NULL WHERE id=? AND status=?", (FAILED, root, DONE)
    )
    if cur.rowcount == 1:  # else another process reopened it
        rows = rt.db.execute(
            "SELECT seq, kind, name, input FROM steps WHERE run_id=?", (root,)
        ).fetchall()
        for seq, kind, name, spec in rows:
            again = kind == "agent" and json.loads(spec)["child"] in failed
            if again or (kind, name) == ("llm", "summarize"):
                rt.db.execute(
                    "UPDATE steps SET status='started', output=NULL, finished=NULL "
                    "WHERE run_id=? AND seq=?",
                    (root, seq),
                )
    rt.db.commit()


def parse_plan(text: str) -> list[dict]:
    """Validate the model's plan; unknown agents are dropped, empty plans fall back to research."""
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        steps = json.loads(m.group(0))["steps"] if m else []
    except (json.JSONDecodeError, KeyError, TypeError):
        steps = []
    if not isinstance(steps, list):
        steps = []
    clean: list[dict] = []
    for s in steps:
        if not (
            isinstance(s, dict) and isinstance(s.get("agent"), str) and s["agent"] in SPECIALISTS
        ):
            continue
        task = str(s.get("task", ""))
        if clean and clean[-1]["agent"] == s["agent"]:  # merge back-to-back duplicates:
            clean[-1]["task"] += "\nThen: " + task  # same agent, same context, one loop
        else:
            clean.append({"agent": s["agent"], "task": task})
    return [{"agent": c["agent"], "task": c["task"][:MAX_TASK]} for c in clean[:4]]


def make_plan_body(
    goal: str,
    tools: list[Tool],
    gateway: Gateway,
    policy: pol.Policy,
    approve: agent.Approver | None = None,
    forced_agent: str | None = None,
    max_steps: int = 8,
    attachment: str = "",
) -> Callable[[Context], str]:
    by_name = {t.name: t for t in tools}

    def body(ctx: Context) -> str:
        if forced_agent:
            plan = [{"agent": forced_agent, "task": goal}]
        else:
            msg = ctx.step(
                "llm",
                "plan",
                {"goal": goal},
                lambda: gateway.complete(
                    [
                        {"role": "system", "content": planner_prompt()},
                        {"role": "user", "content": _planner_input(goal, attachment)},
                    ],
                    use_cache=False,
                    run_id=ctx.rid,
                ),
            )
            plan = parse_plan(msg.get("content", "")) or [{"agent": "researcher", "task": goal}]
        # The recorded plan wins: another version may parse the same answer differently.
        plan = ctx.step("plan", "steps", {"goal": goal}, lambda: plan)

        results: list[tuple[str, str]] = []
        for i, step in enumerate(plan):
            spec = SPECIALISTS[step["agent"]]
            allowed = [by_name[n] for n in spec.tools if n in by_name]
            task = _with_file(step["task"], attachment)
            if results:
                task += "\n\nResults from earlier steps:\n" + "\n\n".join(
                    f"[{name}]\n{out[:3000]}" for name, out in results
                )
            child_id = f"{ctx.rid}.{i}"

            def run_child(
                spec: Specialist = spec,
                allowed: list[Tool] = allowed,
                task: str = task,
                child_id: str = child_id,
            ) -> str:
                rt = ctx.rt
                if not rt.exists(child_id):
                    # the child belongs to whoever owns the plan, so they see its approvals
                    rt.create(spec.name, task, rid=child_id, owner=rt.owner(ctx.rid))
                else:
                    # On a retry an earlier step may have a new result; the child's journal
                    # belongs to the task it was started with.
                    task = rt.get(child_id).input
                run_info = rt.execute(
                    child_id,
                    agent.make_body(
                        task,
                        allowed,
                        gateway,
                        policy,
                        approve,
                        max_steps,
                        system=agent.SYSTEM + "\n\nYour role: " + spec.role,
                        run_id=child_id,
                    ),
                )
                if run_info.status == WAITING:
                    raise Suspend(WAITING, f"step {i} ({spec.name}) is waiting for approval")  # noqa: B023
                if run_info.status == ATTENTION:
                    # Journaling this as a failed step would be final: the write that needs
                    # `foreman confirm` could never be settled. Stop the plan here instead.
                    raise Suspend(ATTENTION, f"step {i} ({spec.name}): {run_info.error}")  # noqa: B023
                if (run_info.error or "").startswith(_RETRY_LATER):
                    # Journaling this would be final too: fail the plan so it can be resumed.
                    raise ChildFailed(f"step {i} ({spec.name}, run {child_id}): {run_info.error}")  # noqa: B023
                if run_info.status != DONE:
                    return f"(step failed: {run_info.status}: {run_info.error})"
                return run_info.output or ""

            # not a side effect: on resume this re-enters and resumes the child run
            out = ctx.step("agent", spec.name, {"task": step["task"], "child": child_id}, run_child)
            results.append((spec.name, out))

        if len(results) == 1:
            return results[0][1]
        summary = ctx.step(
            "llm",
            "summarize",
            {"n": len(results)},
            lambda: gateway.complete(
                [
                    {
                        "role": "system",
                        "content": "Combine the specialists' results into one concise "
                        "answer for the user. Keep every concrete finding, link and action item. "
                        "Do not add facts.",
                    },
                    {
                        "role": "user",
                        "content": f"Goal: {goal}\n\n"
                        + "\n\n".join(f"[{n}]\n{o[:4000]}" for n, o in results),
                    },
                ],
                use_cache=False,
                run_id=ctx.rid,
            ),
        )
        return summary.get("content") or "\n\n".join(o for _, o in results)

    return body


def run(
    goal: str,
    tools: list[Tool],
    gateway: Gateway,
    rt: Runtime,
    policy: pol.Policy,
    approve: agent.Approver | None = None,
    forced_agent: str | None = None,
    attachment: str = "",
    max_steps: int = 8,
    owner: str | None = None,
) -> str:
    rid = rt.create("plan", plan_input(goal, forced_agent, attachment), owner=owner)
    rt.execute(
        rid,
        make_plan_body(goal, tools, gateway, policy, approve, forced_agent, max_steps, attachment),
    )
    return rid


def plan_input(goal: str, forced_agent: str | None, attachment: str = "") -> str:
    """What `resume` needs to run the plan again, stored as the run's input."""
    spec = {"goal": goal, "agent": forced_agent}
    return json.dumps({**spec, "attachment": attachment} if attachment else spec)


def resume(
    rid: str,
    tools: list[Tool],
    gateway: Gateway,
    rt: Runtime,
    policy: pol.Policy,
    approve: agent.Approver | None = None,
    max_steps: int = 8,
) -> None:
    root = rid.split(".")[0]
    _reopen(rt, root)
    spec = json.loads(rt.get(root).input)
    rt.execute(
        root,
        make_plan_body(
            spec["goal"],
            tools,
            gateway,
            policy,
            approve,
            spec.get("agent"),
            max_steps,
            spec.get("attachment", ""),
        ),
    )
