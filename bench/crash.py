"""Crash benchmark: kill a working agent at a random moment, resume it, count the damage.

  python bench/crash.py                         # about a minute, no API key
  python bench/crash.py --trials 300 --json out.json

One task: three rounds of "ask the model, then send a message". Each trial starts it in a
real process, kills that process at a random moment (SIGKILL, TerminateProcess on Windows),
starts it again until it finishes, and compares what reached the outside world with what
should have. Three ways of recovering run the same task:

  restart     no saved state: start the task again
  checkpoint  save each result after its step, on resume run every step without a result
  foreman     Runtime.execute; when it stops and asks, the answer is what a person would
              find by looking at the outside world (`foreman confirm <run> yes|retry`)

Model calls and messages are stand-ins: a wait, one line appended to a file, a wait. The
wait before the line is the request on its way, the wait after it is the reply. A crash
during the reply is the hard case: the message was sent and nobody knows.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from foreman.db import connect_db  # noqa: E402
from foreman.runtime import ATTENTION, DONE, Runtime  # noqa: E402

STRATEGIES = ("restart", "checkpoint", "foreman")
ROUNDS = 3
LLM_WAIT, SEND_WAIT, REPLY_WAIT = 0.04, 0.02, 0.02  # seconds
WORK = ROUNDS * (LLM_WAIT + SEND_WAIT + REPLY_WAIT)
MESSAGES = [f"send-{i}" for i in range(ROUNDS)]
RUN = "bench"


class BenchRuntime(Runtime):
    # A killed process keeps its lease until this runs out. The default (30 s) only makes
    # the benchmark wait longer.
    LEASE_TTL = 1.0


# --- the task, in the process that gets killed -----------------------------------------


def _log(folder: Path, line: str) -> None:
    fd = os.open(folder / "world.log", os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    try:
        os.write(fd, (line + "\n").encode())
    finally:
        os.close(fd)


def _think(folder: Path, i: int) -> str:
    time.sleep(LLM_WAIT)
    _log(folder, f"llm-{i}")
    return f"text {i}"


def _send(folder: Path, i: int) -> str:
    time.sleep(SEND_WAIT)
    _log(folder, f"send-{i}")
    time.sleep(REPLY_WAIT)
    return "sent"


def _task(folder: Path, step) -> str:
    for i in range(ROUNDS):
        text = step("llm", f"think-{i}", {}, lambda i=i: _think(folder, i))
        step("tool", f"send-{i}", {"text": text}, lambda i=i: _send(folder, i), side_effect=True)
    return "finished"


def _checkpointed(folder: Path):
    path = folder / "checkpoint.json"
    saved = json.loads(path.read_text()) if path.exists() else {}

    def step(kind, name, input, fn, side_effect=False):
        if name not in saved:
            saved[name] = fn()
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(saved))
            os.replace(tmp, path)
        return saved[name]

    return step


def child(strategy: str, folder: Path) -> None:
    if strategy == "foreman":
        rt = BenchRuntime(connect_db(folder / "foreman.db"))
        print("ready", flush=True)
        print(rt.execute(RUN, lambda ctx: _task(folder, ctx.step)).status)
        return
    step = _checkpointed(folder) if strategy == "checkpoint" else lambda k, n, i, fn, **_: fn()
    print("ready", flush=True)
    _task(folder, step)
    print(DONE)


# --- one trial -------------------------------------------------------------------------


def _start(strategy: str, folder: Path) -> subprocess.Popen:
    cmd = [sys.executable, str(Path(__file__).resolve()), "--child", strategy, str(folder)]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)


def _world(folder: Path) -> Counter:
    path = folder / "world.log"
    return Counter(path.read_text().split()) if path.exists() else Counter()


def _answer(folder: Path) -> None:
    """Do what a person does: look whether the message arrived, then settle the write."""
    db = connect_db(folder / "foreman.db")
    try:
        rt = BenchRuntime(db)
        name = next(s[2] for s in rt.steps(RUN) if s[3] == "started")
        if _world(folder)[name]:
            rt.confirm_unknown(RUN, happened=True)
        else:
            rt.retry_unknown(RUN)
    finally:
        db.close()


def trial(strategy: str, kill_after: float, folder: Path) -> dict:
    if strategy == "foreman":
        db = connect_db(folder / "foreman.db")
        BenchRuntime(db).create("bench", "", rid=RUN)
        db.close()
    proc = _start(strategy, folder)
    proc.stdout.readline()  # imports are done, the task starts now
    time.sleep(kill_after)
    killed = proc.poll() is None
    proc.kill()
    proc.communicate()

    asked, status = 0, ""
    for _ in range(4):
        out, _ = _start(strategy, folder).communicate(timeout=60)
        status = out.split()[-1]
        if status != ATTENTION:
            break
        asked += 1
        _answer(folder)
    world = _world(folder)
    return {
        "strategy": strategy,
        "kill_after": round(kill_after, 4),
        "killed": killed,
        "finished": status == DONE,
        "asked": asked,
        "duplicates": sum(max(world[m] - 1, 0) for m in MESSAGES),
        "missing": sum(world[m] == 0 for m in MESSAGES),
        "extra_llm": sum(max(world[f"llm-{i}"] - 1, 0) for i in range(ROUNDS)),
    }


def run(trials: int, strategies=STRATEGIES, seed: int = 0, jobs: int | None = None) -> list[dict]:
    """Every strategy gets the same kill moments. Trials whose process had already
    finished when the kill arrived are kept out of the results."""
    rng = random.Random(seed)
    moments = [rng.uniform(0, WORK) for _ in range(trials)]
    jobs = jobs or min(8, max(2, (os.cpu_count() or 4) // 2))
    with tempfile.TemporaryDirectory(prefix="foreman-crash-") as tmp:

        def one(job):
            n, strategy, moment = job
            folder = Path(tmp) / f"{strategy}-{n}"
            folder.mkdir()
            return trial(strategy, moment, folder)

        work = [(n, s, m) for n, m in enumerate(moments) for s in strategies]
        with ThreadPoolExecutor(jobs) as pool:
            return [r for r in pool.map(one, work) if r["killed"]]


def report(results: list[dict]) -> str:
    lines = [
        "| Recovery | Runs killed | Finished | Runs with a duplicate message | "
        "Messages lost | Model calls repeated | Asked a person |",
        "|---|---|---|---|---|---|---|",
    ]
    for s in STRATEGIES:
        rows = [r for r in results if r["strategy"] == s]
        if not rows:
            continue
        n = len(rows)
        dup = sum(r["duplicates"] > 0 for r in rows)
        lines.append(
            f"| {s} | {n} | {sum(r['finished'] for r in rows)} | {dup} ({dup / n:.0%}) | "
            f"{sum(r['missing'] for r in rows)} | {sum(r['extra_llm'] for r in rows)} | "
            f"{sum(r['asked'] > 0 for r in rows)} |"
        )
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--trials", type=int, default=100, help="kills per strategy")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--jobs", type=int, help="trials at the same time")
    ap.add_argument("--json", type=Path, help="also write every trial to this file")
    ap.add_argument("--child", nargs=2, help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.child:
        child(args.child[0], Path(args.child[1]))
        return 0
    results = run(args.trials, seed=args.seed, jobs=args.jobs)
    print(report(results))
    if args.json:
        args.json.write_text(json.dumps(results, indent=1), encoding="utf-8")
    ours = [r for r in results if r["strategy"] == "foreman"]
    broken = [r for r in ours if r["duplicates"] or r["missing"] or not r["finished"]]
    for r in broken:
        print("BROKEN", r)
    return 1 if broken or not ours else 0


if __name__ == "__main__":
    raise SystemExit(main())
