# ruff: noqa: F401,F403,F405
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path

from .. import agent, config, connectors, policy, proactive, runtime, service, standup
from ..db import display_target
from ..errors import UserError
from ..events import Tool
from ..gateway import Gateway
from ..store import Store
from .common import (
    _OPEN,
    _ask_approval,
    _auto_approve_allowed,
    _copy_to_clipboard,
    _memory,
    _policy,
    _print_plan,
    _print_result,
    _setup,
    _standup_text,
    _start_dashboard,
    _tools,
    _yes_refused,
)

MAX_ATTACHMENT = 200_000  # characters; about 50,000 tokens, sent to every agent of the plan


def _max_steps(args: argparse.Namespace, cfg: config.Config) -> int:
    return getattr(args, "max_steps", None) or cfg.max_steps or 8


def cmd_ask(args: argparse.Namespace) -> int:
    if _yes_refused(args):
        return 2
    cfg, store, gw, conns = _setup()
    if getattr(args, "queue", False):
        # Enqueue only: the LLM key is checked when a worker executes the run.
        rt = runtime.Runtime(store.db)
        rid = rt.create("ask", args.question, queued=True, owner=cfg.owner or None)
        rt.enqueue(rid)
        print(rid)
        return 0
    if not gw.available():
        print(
            "error: no LLM key set (GROQ_API_KEY / OPENROUTER_API_KEY / OPENAI_API_KEY)",
            file=sys.stderr,
        )
        return 2
    approve = (lambda t, a: True) if args.yes else (None if args.detach else _ask_approval)
    res = agent.run(
        args.question,
        _tools(store, conns),
        gw,
        store,
        approve,
        _max_steps(args, cfg),
        _policy(),
        cfg.owner or None,
    )
    return _print_result(res)


def cmd_do(args: argparse.Namespace) -> int:
    if _yes_refused(args):
        return 2
    from .. import team

    cfg, store, gw, conns = _setup()
    goal, attached = args.goal, ""
    if args.file:
        try:
            attached = Path(args.file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            raise UserError(f"cannot read {args.file}: {e}") from e
        if len(attached) > MAX_ATTACHMENT:
            raise UserError(
                f"{args.file} has {len(attached)} characters; the limit is {MAX_ATTACHMENT}. "
                "Split it, so that nothing is left out."
            )
    if getattr(args, "queue", False):
        rt = runtime.Runtime(store.db)
        spec = team.plan_input(goal, args.agent, attached)
        rid = rt.create("plan", spec, queued=True, owner=cfg.owner or None)
        rt.enqueue(rid)
        print(rid)
        return 0
    if not gw.available():
        print("error: no LLM key set", file=sys.stderr)
        return 2
    approve = (lambda t, a: True) if args.yes else (None if args.detach else _ask_approval)
    rt = runtime.Runtime(store.db)
    rid = team.run(
        goal,
        _tools(store, conns),
        gw,
        rt,
        _policy(),
        approve,
        args.agent,
        attached,
        _max_steps(args, cfg),
        cfg.owner or None,
    )
    _print_plan(rt, rid)
    return _print_plan_result(rt, agent._result(rt, rid))


def _print_plan_result(rt: runtime.Runtime, res: agent.AgentResult) -> int:
    """A plan can finish with an answer although a step failed; exit 1 then."""
    from .. import team

    code = _print_result(res)
    if failed := team.failed_children(rt, res.run_id):
        print(
            f"  step(s) failed: {', '.join(failed)} (see `foreman show <id>`); "
            f"try them again with `foreman resume {res.run_id}`",
            file=sys.stderr,
        )
        return 1
    return code


def cmd_resume(args: argparse.Namespace) -> int:
    cfg, store, gw, conns = _setup()
    res = service.resume_run(
        args.run_id,
        _tools(store, conns),
        gw,
        store,
        _policy(),
        None if args.detach else _ask_approval,
        _max_steps(args, cfg),
    )
    return _print_plan_result(runtime.Runtime(store.db), res)


def cmd_worker(args: argparse.Namespace) -> int:
    """Execute queued runs (`foreman ask/do --queue`) from a thread pool."""
    from .. import worker as worker_mod

    if args.concurrency < 1:
        print("error: --concurrency must be >= 1", file=sys.stderr)
        return 2
    cfg = config.load()
    wid = f"worker-{os.getpid()}"

    def run_one(rid: str) -> str:
        # Own Store/tools per job, like the dashboard's background resume.
        with Store(cfg.db_target) as store:
            tools, gw = _tools(store, connectors.build(cfg)), Gateway(store)
            try:
                res = service.resume_run(rid, tools, gw, store, _policy(), max_steps=cfg.max_steps)
                print(f"[foreman-worker] run {rid} -> {res.status}", file=sys.stderr)
                return res.status
            except Exception as exc:  # noqa: BLE001 - record on the run, keep serving
                runtime.Runtime(store.db)._set(
                    rid, runtime.FAILED, error=f"{type(exc).__name__}: {exc}"
                )
                print(f"[foreman-worker] run {rid} failed: {exc}", file=sys.stderr)
                return runtime.FAILED

    print(
        f"foreman worker {wid}: concurrency={args.concurrency} "
        f"db={display_target(cfg.db_target)}"
        f"{' (once)' if args.once else ''}",
        file=sys.stderr,
    )
    try:
        n = worker_mod.serve(
            cfg.db_target,
            run_one,
            concurrency=args.concurrency,
            poll=args.poll,
            once=args.once,
            worker_id=wid,
        )
    except KeyboardInterrupt:
        print("foreman worker: stopping", file=sys.stderr)
        return 0
    if args.once:
        print(f"foreman worker: processed {n} run(s)", file=sys.stderr)
    return 0


def cmd_queue(args: argparse.Namespace) -> int:
    cfg, store, _, _ = _setup()
    rt = runtime.Runtime(store.db)
    rows = rt.queue_list()
    if not rows:
        print("queue empty")
        return 0
    for rid, status, _enqueued, claimed_by in rows:
        run_info = rt.get(rid) if rt.exists(rid) else None
        agent_name = run_info.agent if run_info else "?"
        run_status = run_info.status if run_info else "?"
        print(
            f"{rid:<12} {agent_name:<10} queue={status:<8} run={run_status:<10} "
            f"claimed_by={claimed_by or '-'}"
        )
    return 0


def cmd_runs(args: argparse.Namespace) -> int:
    _, store, _, _ = _setup()
    rt = runtime.Runtime(store.db)
    rt.mark_stalled()
    for r in rt.list(args.n):
        when = datetime.fromtimestamp(r.created).strftime("%m-%d %H:%M")
        print(
            f"{r.id:<12}  {when}  {r.agent:<13} {r.status:<17} {r.input[:60].replace(chr(10), ' ')}"
        )
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    _, store, _, _ = _setup()
    rt = runtime.Runtime(store.db)
    rt.mark_stalled()
    r = rt.get(args.run_id)
    print(f"run {r.id} [{r.agent}] {r.status}")
    print(f"input: {r.input}")
    for seq, kind, name, status, out in rt.steps(r.id):
        print(f"  {seq:>3} {kind:<9} {name:<18} {status:<8} {(out or '')[:90]}")
    if r.output or r.error:
        print()
        print(r.output or r.error)
    return 0


def cmd_approvals(args: argparse.Namespace) -> int:
    _, store, _, _ = _setup()
    rows = runtime.Runtime(store.db).pending_approvals()
    for aid, rid, tool, a, when in rows:
        print(f"#{aid}  run {rid}  {when}  {tool}")
        print(f"     {a}")
    if not rows:
        print("no pending approvals")
    return 0


def cmd_decide(args: argparse.Namespace) -> int:
    _, store, _, _ = _setup()
    rid = runtime.Runtime(store.db).decide(args.approval_id, args.cmd == "approve")
    print(f"{'approved' if args.cmd == 'approve' else 'denied'} #{args.approval_id} (run {rid})")
    if args.resume:
        args.run_id, args.detach = rid, True
        return cmd_resume(args)
    if runtime.Runtime(store.db).get(rid).agent == "mcp_proxy_tool":
        print("the `foreman proxy` process continues it")
    else:
        print(f"continue it with `foreman resume {rid}`, or pass --resume next time")
    return 0


def cmd_confirm(args: argparse.Namespace) -> int:
    _, store, _, _ = _setup()
    rt = runtime.Runtime(store.db)
    rt.mark_stalled()
    unfinished = store.db.execute(
        "SELECT 1 FROM steps WHERE run_id=? AND kind='tool' AND status='started'", (args.run_id,)
    ).fetchone()
    if args.happened != "retry" and not unfinished:
        print(
            f"nothing recorded: run {args.run_id} has no interrupted write "
            f"(`foreman runs` lists runs, `foreman resume <run>` continues one)"
        )
        return 0
    rt.settle(args.run_id, args.happened)  # refused while the write may still be running
    if getattr(args, "resume", False):
        args.detach = True
        return cmd_resume(args)
    print(f"recorded; resume with `foreman resume {args.run_id}`")
    return 0
