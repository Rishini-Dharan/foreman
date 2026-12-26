# ruff: noqa: F401,F403,F405
from __future__ import annotations

import argparse
import contextlib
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


def cmd_connectors(args: argparse.Namespace) -> int:
    cfg, store, gw, conns = _setup()
    for c in conns:
        ok, why = c.available()
        tools = ", ".join(t.name + ("*" if t.writes else "") for t in c.tools()) if ok else ""
        print(f"{'ON ' if ok else 'off'}  {c.name:<8} {tools or why}")
    print(f"LLM providers: {', '.join(p.name for p in gw.available()) or 'none (plain mode)'}")
    print("(* = writes, asks for approval)")
    if unmatched := _policy().unmatched([t.name for t in _tools(store, conns)]):
        print(
            f"note: no live tool matches these policy.toml rules: {', '.join(unmatched)} "
            "(misspelled, or for a connector that is off or a wrapped server)"
        )
    return 0


def cmd_standup(args: argparse.Namespace) -> int:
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


def cmd_watch(args: argparse.Namespace) -> int:
    cfg, store, gw, conns = _setup()
    live = [c for c in conns if c.name == "github" and c.available()[0]]  # what alerts use

    webhook = os.environ.get("FOREMAN_NOTIFY_WEBHOOK", "").strip()

    drafts: dict = {}

    def draft() -> str:
        """Written once a day, also when a webhook that is down makes the alert due again."""
        day = datetime.now().date()
        if day not in drafts:
            text = _standup_text(cfg, gw, conns, None, True, store)[0]
            drafts.clear()
            drafts[day] = text
        return str(drafts[day])

    def notify(alert: proactive.Alert) -> bool | None:
        # A webhook that is down brings the alert back every cycle; show it here only once.
        if store.alert_is_new(f"shown:{alert.key}", alert.title):
            proactive.notify_desktop(alert)
            if alert.title == "Standup ready":
                print(alert.body)
        return proactive.notify_webhook(alert, webhook) if webhook else True

    def cycle() -> list:
        now = datetime.now().astimezone()
        if cfg.kb_path:
            try:
                _memory(store).index_vault(Path(cfg.kb_path))
                _memory(store).index_runs()
            except Exception as exc:  # noqa: BLE001 - memory must not break alerts
                print(f"[foreman] memory index skipped: {exc}", file=sys.stderr)
        events, errors = connectors.gather(live, now - timedelta(days=30), alerts_only=True)
        for src, err in errors.items():
            print(f"[foreman] {src} skipped: {err}", file=sys.stderr)
        return proactive.tick(
            events,
            now,
            cfg,
            store,
            draft,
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


def cmd_eval(args: argparse.Namespace) -> int:
    from pathlib import Path

    from .. import evals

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
    if args.agent and args.update_baseline:
        print("--update-baseline needs every agent; drop --agent", file=sys.stderr)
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
                    **({"sub": cfg.owner} if cfg.owner else {}),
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
        base = json.loads(baseline.read_text(encoding="utf-8"))
        reasons = evals.gate(report, evals.baseline_for(base, args.agent) if args.agent else base)
        if reasons:
            print("REGRESSION:")
            for r in reasons:
                print(f"  {r}")
            return 1
        print("no regression vs baseline")
    return 0


def cmd_memory(args: argparse.Namespace) -> int:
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


def cmd_token(args: argparse.Namespace) -> int:
    """Personal API tokens for agents/CI: hashed at rest, scoped, revocable."""
    from .. import auth

    cfg, store, _, _ = _setup()
    auth.AuthStore.ensure_schema(store.db)
    tokens = auth.AuthStore(store.db)
    if args.token_cmd == "create":
        sub = args.sub or cfg.owner or "local"
        scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
        try:
            value, rec = tokens.token_create(
                sub,
                args.name,
                scopes,
                args.expires_days * 86400 if args.expires_days else None,
            )
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        print(f"token {rec['id']} for {sub}  scopes={','.join(sorted(rec['scopes']))}")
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


def cmd_prune(args: argparse.Namespace) -> int:
    from ..maintenance import prune

    _, store, _, _ = _setup()
    counts = prune(store.db, args.days, dry_run=args.dry_run)
    print(
        ("would delete " if args.dry_run else "deleted ")
        + " ".join(f"{k}={n}" for k, n in counts.items())
    )
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    _, store, _, _ = _setup()
    print(f"{'provider':<12}{'calls':>6}{'ok':>5}{'cached':>8}{'avg ms':>9}{'cost $':>10}")
    for prov, n, ok, cached, ms, cost in store.stats():
        print(f"{prov:<12}{n:>6}{ok or 0:>5}{cached or 0:>8}{ms or 0:>9.0f}{cost:>10.5f}")
    print("\nrecent runs:")
    for r in runtime.Runtime(store.db).list(10):
        when = datetime.fromtimestamp(r.created).strftime("%m-%d %H:%M")
        print(f"   {r.id}  {when}  {r.agent:<9} {r.status:<17} {r.input[:50]}")
    return 0
