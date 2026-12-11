"""foreman CLI.

foreman connectors                 which connectors are live, and why not
foreman standup [--days N] [--no-llm] [--copy]
foreman ask "question" [--yes|--detach|--queue]  durable tool-using agent run
foreman do "goal" [--agent X] [--file F] [--queue]  multi-agent: planner + specialists
foreman worker [--once] [--concurrency N]  execute queued runs (ask/do --queue)
foreman queue                              show queued runs
foreman runs | show <id> | resume <id>     inspect / continue runs
foreman approvals | approve <n> [--resume] | deny <n>
foreman confirm <run> yes|no               resolve a write interrupted by a crash
foreman watch [--once]             proactive alerts + daily standup
foreman stats                      LLM cost/latency per provider, recent runs
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

from . import agent, config, connectors, policy, proactive, runtime, service, standup
from .db import display_target
from .events import Tool
from .gateway import Gateway
from .store import Store

_OPEN: list[Store] = []


def _setup():
    cfg = config.load()
    store = Store(cfg.db_target)
    _OPEN.append(store)
    return cfg, store, Gateway(store), connectors.build(cfg)


def cmd_connectors(args) -> int:
    cfg, store, gw, conns = _setup()
    for c in conns:
        ok, why = c.available()
        tools = ", ".join(t.name + ("*" if t.writes else "") for t in c.tools()) if ok else ""
        print(f"{'ON ' if ok else 'off'}  {c.name:<8} {tools or why}")
    print(f"LLM providers: {', '.join(p.name for p in gw.available()) or 'none (plain mode)'}")
    print("(* = writes, asks for approval)")
    return 0


def _standup_text(
    cfg, gw, conns, days: float | None, use_llm: bool, store: Store | None = None
) -> tuple[str, str, dict]:
    """Collect + write, as a journaled run when a store is given (so it shows in the
    dashboard with a step timeline)."""
    now = datetime.now().astimezone()
    since = now - timedelta(days=days) if days else standup.since_default(now)
    state: dict = {}

    def body(ctx) -> str:
        def collect():
            events, errors = connectors.gather([c for c in conns if c.name != "kb"], since)
            state.update(events=events, errors=errors)
            return {"events": [e.line() for e in events], "errors": errors}

        ctx.step("collect", "connectors", {"since": since.isoformat()}, collect)

        def write():
            text, mode = standup.write(state.get("events", []), gw, use_llm)
            state["mode"] = mode
            return text

        return ctx.step("llm" if use_llm else "render", "standup", {"use_llm": use_llm}, write)

    if store is None:
        import sqlite3

        with closing(sqlite3.connect(":memory:")) as mem:
            rt = runtime.Runtime(mem)
            info = rt.execute(rt.create("standup", f"since {since:%Y-%m-%d %H:%M}"), body)
    else:
        rt = runtime.Runtime(store.db)
        info = rt.execute(rt.create("standup", f"since {since:%Y-%m-%d %H:%M}"), body)
    if info.status != runtime.DONE:
        raise RuntimeError(info.error)
    return str(info.output or ""), str(state.get("mode", "plain")), dict(state.get("errors", {}))


def cmd_standup(args) -> int:
    cfg, store, gw, conns = _setup()
    text, mode, errors = _standup_text(cfg, gw, conns, args.days, not args.no_llm, store)
    print(text)
    for src, err in errors.items():
        print(f"\n(warning: {src} skipped: {err})", file=sys.stderr)
    print(f"\n[{mode} mode]", file=sys.stderr)
    if args.copy:
        if _copy_to_clipboard(text):
            print("(copied to clipboard)", file=sys.stderr)
        else:
            print("(clipboard copy failed)", file=sys.stderr)
    return 0


def _copy_to_clipboard(text: str) -> bool:
    """Copy via argv list, never a shell string (L6). False if the tool is missing."""
    cmd = ["clip"] if sys.platform == "win32" else ["pbcopy"]
    try:
        subprocess.run(cmd, input=text.encode(), check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def _auto_approve_allowed() -> bool:
    """--yes needs an explicit opt-in so a stray flag in CI cannot auto-approve writes (M6)."""
    return os.environ.get("FOREMAN_ALLOW_AUTO_APPROVE") == "1"


def _yes_refused(args) -> bool:
    if getattr(args, "yes", False) and not _auto_approve_allowed():
        print(
            "error: --yes auto-approves write tools; set FOREMAN_ALLOW_AUTO_APPROVE=1 to allow it",
            file=sys.stderr,
        )
        return True
    return False


def _ask_approval(tool: Tool, args: dict) -> bool:
    print(f"\n>>> {tool.name} wants to run with:\n{json.dumps(args, indent=2)[:1500]}")
    return input("Approve? [y/N] ").strip().lower() == "y"


def _memory(store: Store):
    from .memory import Memory, default_embedder

    return Memory(store.db, default_embedder())


def _tools(store: Store, conns) -> list[Tool]:
    """Connector tools + memory search (when anything is indexed)."""
    tools = connectors.all_tools(conns)
    mem = _memory(store)
    if mem.stats()["chunks"]:
        tools.append(mem.tool())
    return tools


def _policy():
    return policy.load(config.home() / "policy.toml")


def _print_result(res) -> int:
    for step in res.trace:
        print(f"  > {step['tool']}({json.dumps(step['args'])[:80]})", file=sys.stderr)
    print(res.answer)
    print(f"[run {res.run_id}: {res.status}]", file=sys.stderr)
    if res.status == runtime.WAITING:
        print("  see `foreman approvals`, then `foreman approve <id> --resume`", file=sys.stderr)
    return 0 if res.ok or res.status == runtime.WAITING else 1


def cmd_ask(args) -> int:
    if _yes_refused(args):
        return 2
    cfg, store, gw, conns = _setup()
    if getattr(args, "queue", False):
        # Enqueue only: the LLM key is checked when a worker executes the run.
        rt = runtime.Runtime(store.db)
        rid = rt.create("ask", args.question, queued=True)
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
    res = agent.run(args.question, _tools(store, conns), gw, store, approve, policy=_policy())
    return _print_result(res)


def cmd_do(args) -> int:
    if _yes_refused(args):
        return 2
    from . import team

    cfg, store, gw, conns = _setup()
    goal = args.goal
    if args.file:
        goal += "\n\n--- attached ---\n" + Path(args.file).read_text(encoding="utf-8")[:20000]
    if getattr(args, "queue", False):
        rt = runtime.Runtime(store.db)
        rid = rt.create("plan", json.dumps({"goal": goal, "agent": args.agent}), queued=True)
        rt.enqueue(rid)
        print(rid)
        return 0
    if not gw.available():
        print("error: no LLM key set", file=sys.stderr)
        return 2
    approve = (lambda t, a: True) if args.yes else (None if args.detach else _ask_approval)
    rt = runtime.Runtime(store.db)
    rid = team.run(goal, _tools(store, conns), gw, rt, _policy(), approve, args.agent)
    _print_plan(rt, rid)
    return _print_result(agent._result(rt, rid))


def _print_plan(rt, rid: str) -> None:
    for seq, kind, name, status, _out in rt.steps(rid):
        if kind == "agent":
            child = rt.db.execute(
                "SELECT input FROM steps WHERE run_id=? AND seq=?", (rid, seq)
            ).fetchone()[0]
            cid = json.loads(child)["child"]
            print(f"  [{status}] {name} (run {cid})", file=sys.stderr)
            for t in agent._result(rt, cid).trace:
                print(f"      > {t['tool']}({json.dumps(t['args'])[:70]})", file=sys.stderr)


def cmd_resume(args) -> int:
    cfg, store, gw, conns = _setup()
    res = service.resume_run(
        args.run_id,
        _tools(store, conns),
        gw,
        store,
        _policy(),
        None if args.detach else _ask_approval,
    )
    return _print_result(res)


def cmd_worker(args) -> int:
    """Execute queued runs (`foreman ask/do --queue`) from a thread pool."""
    from . import worker as worker_mod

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
                res = service.resume_run(rid, tools, gw, store, _policy())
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


def cmd_queue(args) -> int:
    cfg, store, _, _ = _setup()
    rt = runtime.Runtime(store.db)
    rows = rt.queue_list()
    if not rows:
        print("queue empty")
        return 0
    for rid, status, _enqueued, claimed_by in rows:
        info = rt.get(rid) if rt.exists(rid) else None
        agent_name = info.agent if info else "?"
        run_status = info.status if info else "?"
        print(
            f"{rid:<12} {agent_name:<10} queue={status:<8} run={run_status:<10} "
            f"claimed_by={claimed_by or '-'}"
        )
    return 0


def _start_dashboard(cfg, on_approved, *, bind: str, port: int):
    from . import auth, dashboard

    app = dashboard.App(cfg.db_target, config.home(), on_approved, oidc=auth.OIDC.from_env(cfg))
    if bind not in ("127.0.0.1", "localhost"):
        print(
            f"warning: listening on {bind}; the API is still guarded by the Host "
            f"allowlist and the per-launch token",
            file=sys.stderr,
        )
    httpd = dashboard.serve(app, port, bind)
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    if app.oidc:
        print(
            f"Foreman dashboard: {url}  (OIDC login via {app.oidc.issuer}; Ctrl+C to stop)",
            file=sys.stderr,
        )
    else:
        print(f"Foreman dashboard: {url}  (Ctrl+C to stop)", file=sys.stderr)
    return app, httpd, url


def cmd_serve(args) -> int:
    cfg = config.load()

    def on_approved(rid: str) -> None:
        # Background resume on its own connection; the request thread returns at once.
        with Store(cfg.db_target) as store:
            if getattr(args, "demo", False):  # keyless demo: same tools it was seeded with
                from . import demo

                tools = demo.demo_tools(store, Path(cfg.kb_path))
                gw: Any = demo.DemoLLM()
            else:
                tools, gw = _tools(store, connectors.build(cfg)), Gateway(store)
            try:
                res = service.resume_run(rid, tools, gw, store, _policy())
                print(f"[foreman] run {rid} -> {res.status}", file=sys.stderr)
            except Exception as exc:  # noqa: BLE001 - report, keep serving
                print(f"[foreman] resume {rid} failed: {exc}", file=sys.stderr)

    _app, httpd, url = _start_dashboard(cfg, on_approved, bind=args.bind, port=args.port)
    if args.open:
        import webbrowser

        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def cmd_demo(args) -> int:
    """Sandboxed, keyless demo: seeds a throwaway home via the real code paths, then serves."""
    import os

    from . import demo

    home = Path(args.home).expanduser().resolve()
    real = (Path.home() / ".foreman").resolve()
    if home == real:
        print("refusing to build the demo over your real ~/.foreman", file=sys.stderr)
        return 2
    paths = demo.build(home)
    os.environ["FOREMAN_HOME"] = str(home)
    print(f"demo sandbox: {paths['home']}  (your real ~/.foreman is untouched)")
    if args.no_serve:
        return 0
    args.demo = True
    return cmd_serve(args)


def cmd_mcp(args) -> int:
    """MCP server: stdio by default, or Streamable HTTP with --http."""
    from . import auth
    from .mcp_server import Server, serve_http

    cfg, store, gw, conns = _setup()
    rt = runtime.Runtime(store.db)

    def standup_tool(a: dict, owner: str | None = None) -> str:
        return _standup_text(cfg, gw, conns, a.get("days"), True, store)[0]

    def approvals_tool(a: dict, owner: str | None = None) -> str:
        rows = rt.pending_approvals(owner)
        return (
            "\n".join(f"#{i} run {r} {t} {x}" for i, r, t, x, _ in rows) or "no pending approvals"
        )

    extra = {
        "foreman_standup": (
            {
                "name": "foreman_standup",
                "description": "Draft the user's daily standup from git, GitHub "
                "and Jira activity (Yesterday/Today/Blockers).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "days": {
                            "type": "number",
                            "description": "look back N days; default previous workday",
                        }
                    },
                },
                "annotations": {"readOnlyHint": True},
            },
            standup_tool,
        ),
        "foreman_approvals": (
            {
                "name": "foreman_approvals",
                "description": "List actions waiting for the user's approval.",
                "inputSchema": {"type": "object", "properties": {}},
                "annotations": {"readOnlyHint": True},
            },
            approvals_tool,
        ),
    }
    tools = _tools(store, conns)
    srv = Server(tools, rt, _policy(), cast(Any, extra))
    if not getattr(args, "http", False):
        print(f"foreman mcp: {len(tools)} connector tools", file=sys.stderr)
        srv.serve()
        return 0
    import os

    token = args.token or os.environ.get("FOREMAN_MCP_TOKEN") or None
    loopback = args.bind in ("127.0.0.1", "localhost", "::1")
    if not loopback and not token and not args.allow_unauthenticated:
        print(
            "error: --http on a non-loopback bind needs --token (or FOREMAN_MCP_TOKEN); "
            "pass --allow-unauthenticated to waive",
            file=sys.stderr,
        )
        return 2
    auth.AuthStore.ensure_schema(store.db)
    httpd = serve_http(srv, args.bind, args.port, token, auth.AuthStore(store.db))
    print(
        f"foreman mcp-http: http://{args.bind}:{httpd.server_address[1]}/mcp "
        f"({len(tools)} connector tools{', token required' if token else ''})",
        file=sys.stderr,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def cmd_proxy(args) -> int:
    """Wrap a downstream stdio MCP server behind Foreman policy/approvals.

    The downstream command (after --) is operator-supplied, runs directly
    without a shell at this process's privileges, and is logged to stderr
    only -- never to the audit log (CLI args may embed secrets).
    """
    from .mcp_proxy import ProxyServer, StdioMCPClient

    cfg = config.load()
    downstream_cmd = list(getattr(args, "downstream", []) or [])
    if downstream_cmd and downstream_cmd[0] == "--":
        downstream_cmd = downstream_cmd[1:]
    if not downstream_cmd:
        print(
            "error: provide a downstream command after --, "
            "e.g. foreman proxy -- npx -y @mcp/server-filesystem /tmp",
            file=sys.stderr,
        )
        return 2
    policy_path = Path(args.policy).expanduser() if args.policy else config.home() / "policy.toml"
    loaded_policy = policy.load(policy_path)
    audit_path = (
        Path(args.audit_log).expanduser()
        if getattr(args, "audit_log", None)
        else (config.home() / "logs" / "mcp-proxy.jsonl")
    )
    output_limit = getattr(args, "output_limit", 64 * 1024)
    response_timeout = getattr(args, "response_timeout", 300.0)
    if response_timeout is not None and response_timeout <= 0:
        response_timeout = None
    store = Store(cfg.db_target)
    _OPEN.append(store)
    rt = runtime.Runtime(store.db)
    downstream = StdioMCPClient(downstream_cmd, response_timeout=response_timeout)
    downstream.start()
    proxy = ProxyServer(
        downstream, rt, loaded_policy, output_limit=output_limit, audit_path=audit_path
    )

    httpd = None
    if getattr(args, "dashboard", False):

        def on_approved(rid: str) -> None:
            try:
                # proxy runs are resumed by the proxy process (owns downstream stdio)
                info = rt.get(rid)
                if info.agent == "mcp_proxy_tool":
                    proxy.resume_run(rid)
                else:
                    with Store(cfg.db_target) as store2:
                        tools, gw = _tools(store2, connectors.build(cfg)), Gateway(store2)
                        service.resume_run(rid, tools, gw, store2, loaded_policy)
            except Exception as exc:  # noqa: BLE001
                print(f"[foreman-proxy] resume {rid} failed: {exc}", file=sys.stderr)

        _app, httpd, _url = _start_dashboard(cfg, on_approved, bind=args.bind, port=args.port)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

    print(f"foreman proxy: wrapping {' '.join(downstream_cmd)}", file=sys.stderr)
    try:
        proxy.serve()
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        proxy.stop_watcher()
        if httpd is not None:
            httpd.server_close()
        downstream.close()


def cmd_runs(args) -> int:
    _, store, _, _ = _setup()
    rt = runtime.Runtime(store.db)
    for r in rt.list(args.n):
        when = datetime.fromtimestamp(r.created).strftime("%m-%d %H:%M")
        print(
            f"{r.id:<12}  {when}  {r.agent:<13} {r.status:<17} {r.input[:60].replace(chr(10), ' ')}"
        )
    return 0


def cmd_show(args) -> int:
    _, store, _, _ = _setup()
    rt = runtime.Runtime(store.db)
    r = rt.get(args.run_id)
    print(f"run {r.id} [{r.agent}] {r.status}")
    print(f"input: {r.input}")
    for seq, kind, name, status, out in rt.steps(r.id):
        print(f"  {seq:>3} {kind:<9} {name:<18} {status:<8} {(out or '')[:90]}")
    if r.output or r.error:
        print()
        print(r.output or r.error)
    return 0


def cmd_approvals(args) -> int:
    _, store, _, _ = _setup()
    rows = runtime.Runtime(store.db).pending_approvals()
    for aid, rid, tool, a, when in rows:
        print(f"#{aid}  run {rid}  {when}  {tool}")
        print(f"     {a[:300]}")
    if not rows:
        print("no pending approvals")
    return 0


def cmd_decide(args) -> int:
    _, store, _, _ = _setup()
    rid = runtime.Runtime(store.db).decide(args.approval_id, args.cmd == "approve")
    print(f"{'approved' if args.cmd == 'approve' else 'denied'} #{args.approval_id} (run {rid})")
    if args.resume:
        args.run_id, args.detach = rid, True
        return cmd_resume(args)
    return 0


def cmd_confirm(args) -> int:
    _, store, _, _ = _setup()
    runtime.Runtime(store.db).confirm_unknown(args.run_id, args.happened == "yes")
    print(f"recorded; resume with `foreman resume {args.run_id}`")
    return 0


def cmd_watch(args) -> int:
    cfg, store, gw, conns = _setup()
    live = [c for c in conns if c.name in ("github", "jira") and c.available()[0]]

    def notify(alert):
        proactive.notify_desktop(alert)
        if alert.title == "Standup ready":
            print(alert.body)

    def cycle():
        now = datetime.now().astimezone()
        if cfg.kb_path:
            try:
                _memory(store).index_vault(Path(cfg.kb_path))
                _memory(store).index_runs()
            except Exception as exc:  # noqa: BLE001 - memory must not break alerts
                print(f"[foreman] memory index skipped: {exc}", file=sys.stderr)
        events, errors = connectors.gather(live, now - timedelta(days=30))
        for src, err in errors.items():
            print(f"[foreman] {src} skipped: {err}", file=sys.stderr)
        return proactive.tick(
            events,
            now,
            cfg,
            store,
            lambda: _standup_text(cfg, gw, conns, None, True, store)[0],
            notify,
        )

    if args.once:
        sent = cycle()
        print(f"{len(sent)} new alert(s)")
        return 0
    print(f"watching every {cfg.watch_interval_minutes} min (Ctrl+C to stop)")
    with contextlib.suppress(KeyboardInterrupt):
        proactive.watch_forever(cycle, cfg.watch_interval_minutes)
    return 0


def cmd_eval(args) -> int:
    from pathlib import Path

    from . import evals

    cfg = config.load()
    root = Path(args.dir)
    cases = evals.load_cases(root, args.agent)
    if not cases:
        print(f"no eval cases under {root}", file=sys.stderr)
        return 2
    mode = "record" if args.record else ("auto" if args.live else "replay")
    if args.repeat > 1 and mode != "record":
        print("--repeat needs --record (replay is deterministic)", file=sys.stderr)
        return 2
    reports = []
    with Store(cfg.db_target) as store:
        for _ in range(args.repeat):
            tape = evals.Cassette(
                root / "cassette.json", mode, Gateway(store) if mode != "replay" else None
            )
            reports.append(evals.run_suite(cases, tape, use_judge=args.judge))
            tape.save()  # the tape kept is the last run's
    report = reports[-1]
    if args.repeat > 1:
        flaky = evals.flakiness(reports)
        stable = sum(v.split("/")[0] == v.split("/")[1] for v in flaky.values())
        print(f"pass^{args.repeat}: {stable}/{len(flaky)} cases passed every run")
        for case, kn in flaky.items():
            if kn.split("/")[0] != kn.split("/")[1]:
                print(f"  flaky: {case} {kn}")
        report["flakiness"] = flaky
    if args.judge:
        report["judge_agreement"] = evals.judge_agreement(report)
        print(f"judge/rules agreement: {report['judge_agreement']}")
    for c in report["cases"]:
        mark = "PASS" if c["passed"] else "FAIL"
        extra = " ".join(f"{k}={v}" for k, v in c["metrics"].items() if k != "judge")
        print(f"{mark}  {c['agent']:<8} {c['case']:<32} {extra}")
        for ch in c["checks"]:
            if not ch["passed"]:
                print(f"        x {ch['name']}: {ch['detail']}")
        if c["error"]:
            print(f"        ! {c['error']}")
    print()
    print(
        f"pass rate {report['pass_rate']:.0%}  per agent {report['per_agent']}  "
        f"prompt {report['prompt_version']}"
    )
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=1), encoding="utf-8")
    with (config.home() / "eval_history.jsonl").open("a", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "ts": datetime.now().isoformat(timespec="seconds"),
                    "pass_rate": report["pass_rate"],
                    "per_agent": report["per_agent"],
                    "prompt": report["prompt_version"],
                }
            )
            + chr(10)
        )
    baseline = root / "baseline.json"
    if args.update_baseline:
        baseline.write_text(json.dumps(report, indent=1), encoding="utf-8")
        print(f"baseline updated: {baseline}")
        return 0
    if baseline.exists():
        reasons = evals.gate(report, json.loads(baseline.read_text(encoding="utf-8")))
        if reasons:
            print("REGRESSION:")
            for r in reasons:
                print(f"  {r}")
            return 1
        print("no regression vs baseline")
    return 0


def cmd_memory(args) -> int:
    cfg, store, _, _ = _setup()
    mem = _memory(store)
    if args.action == "index":
        if not cfg.kb_path:
            print("set kb_path in config.toml", file=sys.stderr)
            return 2
        t0 = time.perf_counter()
        r = mem.index_vault(Path(cfg.kb_path))
        r["runs"] = mem.index_runs()
        print(
            f"indexed {r} in {time.perf_counter() - t0:.1f}s; "
            f"vectors {'on' if mem.embed else 'off (BM25 only: no embedding key)'}"
        )
    elif args.action == "search":
        for h in mem.search(" ".join(args.query), args.k):
            print(f"{h.score:.4f} [{h.via:<6}] {h.ref} > {h.title}")
            print(f"         {h.snippet}")
    print(mem.stats(), file=sys.stderr)
    return 0


def cmd_token(args) -> int:
    """Personal API tokens for agents/CI: hashed at rest, scoped, revocable."""
    from . import auth

    _, store, _, _ = _setup()
    auth.AuthStore.ensure_schema(store.db)
    tokens = auth.AuthStore(store.db)
    if args.token_cmd == "create":
        scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
        try:
            value, rec = tokens.token_create(
                args.sub,
                args.name,
                scopes,
                args.expires_days * 86400 if args.expires_days else None,
            )
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        print(f"token {rec['id']} for {args.sub}  scopes={','.join(sorted(rec['scopes']))}")
        print(value)
        print("shown once: only its hash is stored", file=sys.stderr)
        return 0
    if args.token_cmd == "list":
        rows = tokens.token_list(args.sub)
        for r in rows:
            used = (
                datetime.fromtimestamp(r["last_used"]).strftime("%Y-%m-%d %H:%M")
                if r["last_used"]
                else "-"
            )
            expires = (
                datetime.fromtimestamp(r["expires"]).strftime("%Y-%m-%d")
                if r["expires"]
                else "never"
            )
            print(
                f"{r['id']:<14} {r['sub']:<20} {r['name']:<16} "
                f"{','.join(r['scopes']):<18} last={used:<16} expires={expires}"
            )
        if not rows:
            print("no tokens")
        return 0
    if args.token_cmd == "revoke":
        if tokens.token_revoke(args.id):
            print(f"revoked {args.id}")
            return 0
        print(f"no token {args.id}", file=sys.stderr)
        return 1
    return 2


def cmd_stats(args) -> int:
    _, store, _, _ = _setup()
    print(f"{'provider':<12}{'calls':>6}{'ok':>5}{'cached':>8}{'avg ms':>9}{'cost $':>10}")
    for prov, n, ok, cached, ms, cost in store.stats():
        print(f"{prov:<12}{n:>6}{ok or 0:>5}{cached or 0:>8}{ms or 0:>9.0f}{cost:>10.5f}")
    print("\nrecent runs:")
    for r in runtime.Runtime(store.db).list(10):
        when = datetime.fromtimestamp(r.created).strftime("%m-%d %H:%M")
        print(f"   {r.id}  {when}  {r.agent:<9} {r.status:<17} {r.input[:50]}")
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(prog="foreman", description="Personal engineering agents.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("connectors").set_defaults(fn=cmd_connectors)
    s = sub.add_parser("standup")
    s.add_argument("--days", type=float, help="look back N days (default: previous workday)")
    s.add_argument("--no-llm", action="store_true")
    s.add_argument("--copy", action="store_true")
    s.set_defaults(fn=cmd_standup)
    a = sub.add_parser("ask")
    a.add_argument("question")
    a.add_argument(
        "--yes",
        action="store_true",
        help="auto-approve write tools (requires FOREMAN_ALLOW_AUTO_APPROVE=1)",
    )
    a.add_argument(
        "--detach", action="store_true", help="don't prompt: suspend the run on approvals"
    )
    a.add_argument(
        "--queue",
        action="store_true",
        help="enqueue the run and exit; `foreman worker` executes it",
    )
    a.set_defaults(fn=cmd_ask)
    from .team import SPECIALISTS

    do = sub.add_parser("do", help="multi-agent: plan a goal across specialist agents")
    do.add_argument("goal")
    do.add_argument("--agent", choices=sorted(SPECIALISTS), help="skip the planner")
    do.add_argument("--file", help="attach a file (e.g. meeting transcript)")
    do.add_argument(
        "--yes",
        action="store_true",
        help="auto-approve write tools (requires FOREMAN_ALLOW_AUTO_APPROVE=1)",
    )
    do.add_argument("--detach", action="store_true")
    do.add_argument(
        "--queue",
        action="store_true",
        help="enqueue the run and exit; `foreman worker` executes it",
    )
    do.set_defaults(fn=cmd_do)
    wk = sub.add_parser("worker", help="execute queued runs (ask/do --queue) from a thread pool")
    wk.add_argument("--once", action="store_true", help="drain the queue, then exit")
    wk.add_argument("--concurrency", type=int, default=1)
    wk.add_argument("--poll", type=float, default=0.5, help="idle poll interval in seconds")
    wk.set_defaults(fn=cmd_worker)
    sub.add_parser("queue", help="show queued runs").set_defaults(fn=cmd_queue)
    r = sub.add_parser("resume")
    r.add_argument("run_id")
    r.add_argument("--detach", action="store_true")
    r.set_defaults(fn=cmd_resume)
    rs = sub.add_parser("runs")
    rs.add_argument("-n", type=int, default=20)
    rs.set_defaults(fn=cmd_runs)
    sh = sub.add_parser("show")
    sh.add_argument("run_id")
    sh.set_defaults(fn=cmd_show)
    sub.add_parser("approvals").set_defaults(fn=cmd_approvals)
    for name in ("approve", "deny"):
        d = sub.add_parser(name)
        d.add_argument("approval_id", type=int)
        d.add_argument("--resume", action="store_true")
        d.set_defaults(fn=cmd_decide)
    cf = sub.add_parser("confirm")
    cf.add_argument("run_id")
    cf.add_argument("happened", choices=["yes", "no"])
    cf.set_defaults(fn=cmd_confirm)
    w = sub.add_parser("watch")
    w.add_argument("--once", action="store_true")
    w.set_defaults(fn=cmd_watch)
    sub.add_parser("stats").set_defaults(fn=cmd_stats)
    tk = sub.add_parser("token", help="create/list/revoke API tokens (hashed at rest)")
    tks = tk.add_subparsers(dest="token_cmd", required=True)
    tc = tks.add_parser("create")
    tc.add_argument("--name", required=True)
    tc.add_argument("--sub", default="local", help="user id the token acts for")
    tc.add_argument("--scopes", default="read,run,approve")
    tc.add_argument("--expires-days", type=float, default=None)
    tl = tks.add_parser("list")
    tl.add_argument("--sub")
    tr = tks.add_parser("revoke")
    tr.add_argument("id")
    tk.set_defaults(fn=cmd_token)
    mcp = sub.add_parser("mcp", help="run as an MCP server (stdio; --http for Streamable HTTP)")
    mcp.add_argument("--http", action="store_true", help="serve over HTTP instead of stdio")
    mcp.add_argument("--port", type=int, default=8766)
    mcp.add_argument("--bind", default="127.0.0.1", help="0.0.0.0 inside Docker only")
    mcp.add_argument("--token", default=None, help="bearer token (default: $FOREMAN_MCP_TOKEN)")
    mcp.add_argument(
        "--allow-unauthenticated",
        action="store_true",
        help="waive the token requirement for non-loopback binds",
    )
    mcp.set_defaults(fn=cmd_mcp)
    px = sub.add_parser(
        "proxy", help="wrap a downstream stdio MCP server behind Foreman policy/approvals"
    )
    px.add_argument("--policy", help="path to policy.toml (default: $FOREMAN_HOME/policy.toml)")
    px.add_argument("--dashboard", action="store_true", help="start local approval dashboard")
    px.add_argument("--port", type=int, default=8765)
    px.add_argument("--bind", default="127.0.0.1", help="dashboard bind (default: 127.0.0.1)")
    px.add_argument(
        "--audit-log", help="JSONL audit log path (default: $FOREMAN_HOME/logs/mcp-proxy.jsonl)"
    )
    px.add_argument(
        "--output-limit",
        type=int,
        default=64 * 1024,
        help="max chars for proxied tool output (default: 65536)",
    )
    px.add_argument(
        "--response-timeout",
        type=float,
        default=300.0,
        help="seconds to wait for each downstream response (default: 300; 0 disables)",
    )
    px.add_argument(
        "downstream", nargs=argparse.REMAINDER, help="downstream MCP server command (after --)"
    )
    px.set_defaults(fn=cmd_proxy)
    mm = sub.add_parser("memory", help="hybrid search over notes and past runs")
    mm.add_argument("action", choices=["index", "search", "stats"])
    mm.add_argument("query", nargs="*")
    mm.add_argument("-k", type=int, default=6)
    mm.set_defaults(fn=cmd_memory)
    sv = sub.add_parser("serve", help="local dashboard")
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--open", action="store_true")
    sv.add_argument("--bind", default="127.0.0.1", help="0.0.0.0 inside Docker only")
    sv.set_defaults(fn=cmd_serve)
    dm = sub.add_parser("demo", help="sandboxed demo with sample data; no keys needed")
    dm.add_argument("--home", default=str(Path.home() / ".foreman-demo"))
    dm.add_argument("--port", type=int, default=8765)
    dm.add_argument("--bind", default="127.0.0.1")
    dm.add_argument("--open", action="store_true")
    dm.add_argument("--no-serve", action="store_true", help="only build the sandbox")
    dm.set_defaults(fn=cmd_demo)
    ev = sub.add_parser("eval", help="run eval cases; offline replay by default")
    ev.add_argument("--agent", choices=["standup", "ask"])
    ev.add_argument("--dir", default="evals")
    ev.add_argument("--record", action="store_true", help="call the real LLM, overwrite tape")
    ev.add_argument("--live", action="store_true", help="replay, record only what's missing")
    ev.add_argument("--judge", action="store_true", help="add LLM-judge scores")
    ev.add_argument("--json", help="write full report here")
    ev.add_argument("--update-baseline", action="store_true")
    ev.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="with --record: run N times, report per-case k/N (pass^N)",
    )
    ev.set_defaults(fn=cmd_eval)
    args = p.parse_args(argv)
    try:
        return args.fn(args)
    finally:
        while _OPEN:
            _OPEN.pop().close()


if __name__ == "__main__":
    raise SystemExit(main())
