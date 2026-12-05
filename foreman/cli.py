"""foreman CLI.

  foreman connectors                 which connectors are live, and why not
  foreman standup [--days N] [--no-llm] [--copy]
  foreman ask "question" [--yes]     tool-using agent (writes need approval)
  foreman watch [--once]             proactive alerts + daily standup
  foreman stats                      LLM cost/latency per provider, recent runs
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timedelta

from . import agent, config, connectors, proactive, standup
from .events import Tool
from .gateway import Gateway, NoProviderError
from .store import Store


def _setup():
    cfg = config.load()
    store = Store(cfg.db_path)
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


def _standup_text(cfg, gw, conns, days: float | None, use_llm: bool) -> tuple[str, str, dict]:
    now = datetime.now().astimezone()
    since = now - timedelta(days=days) if days else standup.since_default(now)
    events, errors = connectors.gather([c for c in conns if c.name != "kb"], since)
    text, mode = standup.write(events, gw, use_llm)
    return text, mode, errors


def cmd_standup(args) -> int:
    cfg, store, gw, conns = _setup()
    text, mode, errors = _standup_text(cfg, gw, conns, args.days, not args.no_llm)
    print(text)
    for src, err in errors.items():
        print(f"\n(warning: {src} skipped: {err})", file=sys.stderr)
    print(f"\n[{mode} mode]", file=sys.stderr)
    store.log_run("standup", f"days={args.days}", text, [{"errors": errors}], True)
    if args.copy:
        subprocess.run("clip" if sys.platform == "win32" else "pbcopy", input=text.encode(),
                       shell=True, check=False)
        print("(copied to clipboard)", file=sys.stderr)
    return 0


def _ask_approval(tool: Tool, args: dict) -> bool:
    print(f"\n>>> {tool.name} wants to run with:\n{json.dumps(args, indent=2)[:1500]}")
    return input("Approve? [y/N] ").strip().lower() == "y"


def cmd_ask(args) -> int:
    cfg, store, gw, conns = _setup()
    approve = (lambda t, a: True) if args.yes else _ask_approval
    try:
        res = agent.run(args.question, connectors.all_tools(conns), gw, store, approve)
    except NoProviderError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for step in res.trace:
        print(f"  > {step['tool']}({json.dumps(step['args'])[:80]})", file=sys.stderr)
    print(res.answer)
    return 0 if res.ok else 1


def cmd_watch(args) -> int:
    cfg, store, gw, conns = _setup()
    live = [c for c in conns if c.name in ("github", "jira") and c.available()[0]]

    def notify(alert):
        proactive.notify_desktop(alert)
        if alert.title == "Standup ready":
            print(alert.body)

    def cycle():
        now = datetime.now().astimezone()
        events, errors = connectors.gather(live, now - timedelta(days=30))
        for src, err in errors.items():
            print(f"[foreman] {src} skipped: {err}", file=sys.stderr)
        return proactive.tick(events, now, cfg, store,
                              lambda: _standup_text(cfg, gw, conns, None, True)[0], notify)

    if args.once:
        sent = cycle()
        print(f"{len(sent)} new alert(s)")
        return 0
    print(f"watching every {cfg.watch_interval_minutes} min (Ctrl+C to stop)")
    try:
        proactive.watch_forever(cycle, cfg.watch_interval_minutes)
    except KeyboardInterrupt:
        pass
    return 0


def cmd_stats(args) -> int:
    _, store, _, _ = _setup()
    print(f"{'provider':<12}{'calls':>6}{'ok':>5}{'cached':>8}{'avg ms':>9}{'cost $':>10}")
    for prov, n, ok, cached, ms, cost in store.stats():
        print(f"{prov:<12}{n:>6}{ok or 0:>5}{cached or 0:>8}{ms or 0:>9.0f}{cost:>10.5f}")
    print("\nrecent runs:")
    for row in store.recent_runs():
        print("  ", *row)
    return 0


def main(argv: list[str] | None = None) -> int:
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
    a.add_argument("--yes", action="store_true", help="auto-approve write tools")
    a.set_defaults(fn=cmd_ask)
    w = sub.add_parser("watch")
    w.add_argument("--once", action="store_true")
    w.set_defaults(fn=cmd_watch)
    sub.add_parser("stats").set_defaults(fn=cmd_stats)
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
