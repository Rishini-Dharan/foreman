"""Proactive mode: watchers turn events into alerts; the daemon schedules, dedupes, notifies.

Built-in watchers:
  - review_waiting: someone requested your review and it has waited > N hours
  - ci_failed:      CI is red on one of your open PRs
  - daily_standup:  at `standup_at`, draft today's standup and notify once per day
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
import time
import urllib.error
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urljoin, urlsplit

from .config import Config
from .events import Event
from .fetch import send
from .runtime import ATTENTION, Runtime
from .store import Store

WEBHOOK_TIMEOUT = 15.0  # seconds


@dataclass(frozen=True)
class Alert:
    key: str  # dedupe key: same key never alerts twice
    title: str
    body: str = ""
    url: str = ""


def review_waiting(events: list[Event], now: datetime, hours: float) -> list[Alert]:
    out = []
    for e in events:
        if e.kind == "review_requested" and now - e.when >= timedelta(hours=hours):
            waited = int((now - e.when).total_seconds() // 3600)
            asked = e.meta.get("requested_at")  # asked again later: alert again
            key = f"review:{e.url}" + (f":{asked}" if asked else "")
            out.append(Alert(key, f"Review waiting {waited}h: {e.title}", e.project, e.url))
    return out


def ci_failed(events: list[Event], now: datetime) -> list[Alert]:
    # key includes the day: if it's still red tomorrow, remind again
    return [
        Alert(f"ci:{e.url}:{now.date()}", f"CI failing: {e.title}", e.project, e.url)
        for e in events
        if e.kind == "ci_failed"
    ]


def needs_you(rt: Runtime) -> list[Alert]:
    """Runs that wait for a person. Arguments stay out of the alert: it may go to a webhook."""
    rt.mark_stalled()
    out = [
        Alert(f"approval:{aid}", f"Approval waiting: {tool}", f"run {rid}: foreman approve {aid}")
        for aid, rid, tool, *_ in rt.pending_approvals()
    ]
    stuck = rt.db.execute(
        "SELECT id, agent, updated FROM runs2 WHERE status=?", (ATTENTION,)
    ).fetchall()
    out += [
        Alert(f"attention:{rid}:{at}", f"Run needs attention: {agent}", f"foreman show {rid}")
        for rid, agent, at in stuck
    ]
    return out


def standup_due(now: datetime, at: str) -> bool:
    hh, mm = (int(x) for x in at.split(":"))
    return (now.hour, now.minute) >= (hh, mm)


# --- delivery ------------------------------------------------------------------------


def notify_desktop(alert: Alert) -> None:
    """Best-effort native toast; always also prints."""
    print(f"\a[foreman] {alert.title}" + (f"\n  {alert.url}" if alert.url else ""))
    system = platform.system()
    title, body = alert.title[:120], (alert.body or "")[:200]
    try:
        if system == "Windows":
            # title/body travel in the environment, never interpolated into the
            # PowerShell command, so quotes or $(...) in an event title cannot
            # break out (M2; mirrors the macOS argv pattern below).
            ps = (
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications,"
                "ContentType=WindowsRuntime] > $null;"
                "$t=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent(1);"
                "$x=$t.GetElementsByTagName('text');"
                "$x.Item(0).AppendChild($t.CreateTextNode($env:FOREMAN_TOAST_TITLE)) > $null;"
                "$x.Item(1).AppendChild($t.CreateTextNode($env:FOREMAN_TOAST_BODY)) > $null;"
                "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
                "'Foreman').Show([Windows.UI.Notifications.ToastNotification]::new($t))"
            )
            env = {**os.environ, "FOREMAN_TOAST_TITLE": title, "FOREMAN_TOAST_BODY": body}
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                capture_output=True,
                timeout=15,
                env=env,
            )
        elif system == "Darwin":
            # title/body are passed as argv (after --), never interpolated into the
            # AppleScript source, so a quote or `do shell script` in an event title
            # cannot inject commands.
            script = (
                "on run argv\n"
                "  display notification (item 2 of argv) with title (item 1 of argv)\n"
                "end run"
            )
            subprocess.run(
                ["osascript", "-e", script, "--", title, body], capture_output=True, timeout=15
            )
        else:
            subprocess.run(["notify-send", title, body], capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        pass


def _took_it(exc: urllib.error.HTTPError, url: str) -> bool:
    """Some services (Google Apps Script) take the message and answer 302 to a page with the
    result. Calling that a failure would send the alert again every cycle. A redirect to the
    same path is different: the hook itself has another address."""
    if exc.code != 302:
        return False
    to = urlsplit(urljoin(url, exc.headers.get("Location") or ""))
    return to.path.rstrip("/") != urlsplit(url).path.rstrip("/")


def notify_webhook(alert: Alert, url: str) -> bool:
    """POST the alert as a Slack-style message. The URL is a secret, so it is never printed."""
    text = "\n".join(part for part in (alert.title, alert.body, alert.url) if part)
    # Slack's own escapes: a PR title must not be able to ping a whole channel.
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    try:
        send(
            url,
            method="POST",
            data=json.dumps({"text": text}).encode(),
            headers={"Content-Type": "application/json"},
            timeout=WEBHOOK_TIMEOUT,
        )
        return True
    except Exception as exc:  # noqa: BLE001 - an alert channel must not stop the watcher
        if isinstance(exc, urllib.error.HTTPError) and _took_it(exc, url):
            print("[foreman] webhook answered 302: probably delivered, so not sent again")
            return True
        code = f" {exc.code}" if isinstance(exc, urllib.error.HTTPError) else ""
        moved = " (the address has moved)" if code in (" 301", " 302") else ""
        print(f"[foreman] webhook alert failed: {type(exc).__name__}{code}{moved}")
        return False


# --- daemon --------------------------------------------------------------------------


def tick(
    events: list[Event],
    now: datetime,
    cfg: Config,
    store: Store,
    make_standup: Callable[[], str],
    notify: Callable[[Alert], bool | None],
) -> list[Alert]:
    """One watch cycle. Returns the alerts actually delivered (new ones only).

    `notify` returns False when an alert did not get through; it is due again next cycle.

    A standup that fails is raised after the other alerts went out, and is due again on
    the next cycle."""
    candidates = review_waiting(events, now, cfg.review_wait_hours) + ci_failed(events, now)
    candidates += needs_you(Runtime(store.db))
    failure: Exception | None = None
    if standup_due(now, cfg.standup_at):
        key = f"standup:{now.date()}"
        if store.alert_is_new(key, "standup"):
            try:
                candidates.append(Alert(key + ":sent", "Standup ready", make_standup()))
            except Exception as exc:  # noqa: BLE001 - re-raised below
                store.alert_forget(key)
                failure = exc
    sent = []
    for a in candidates:
        if a.key.startswith("standup:") or store.alert_is_new(a.key, a.title):
            if notify(a) is False:
                store.alert_forget(a.key.removesuffix(":sent"))
            else:
                sent.append(a)
    if failure is not None:
        raise failure
    return sent


def watch_forever(cycle: Callable[[], list[Alert]], interval_minutes: float) -> None:
    while True:
        try:
            cycle()
        except Exception as exc:  # noqa: BLE001 - daemon must survive a bad cycle
            print(f"[foreman] watch cycle failed: {type(exc).__name__}: {exc}")
        time.sleep(interval_minutes * 60)
