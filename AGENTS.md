# AGENTS.md

Working notes for anyone (human or agent) changing this repo.

## Layout

- `foreman/` — the package (runtime, gateway, agent, dashboard, MCP server, CLI).
- `tests/` — pytest suite, including real-browser and Postgres e2e when their
  prerequisites are present.
- `evals/` — fixed cases replayed offline by `foreman eval`.
- `bench/` — measurement scripts (`ab.py`, `retrieval_eval.py`) and the demo
  recorder (`record_demo_gif.py`).
- `docs/SPEC.md` — the design; `README.md` — user-facing behavior and guarantees.

## Commands

```bash
pip install -e ".[browser,dev,postgres]"   # dev install (Python >= 3.11)
pytest -q                                  # full suite
pytest tests/test_runtime.py -q            # one file
foreman eval                               # eval gate (offline, no API key)
python bench/record_demo_gif.py --out demo-preview.gif   # re-record the demo GIF
```

CI (`.github/workflows/ci.yml`) runs `pytest -q --cov=foreman --cov-fail-under=80`,
`foreman eval`, and a Docker smoke test on Python 3.11/3.12/3.13. Keep coverage
at or above 80% and the eval gate green.

## Conventions

- Never delete, rename or rewrite an existing test. Add a new test function or a
  new file. If an existing test looks wrong, fix the code or say so in the PR.
  A comment or docstring that no longer matches the code, or dead setup inside a
  test (an unused fixture or variable), may be corrected in place; assertions and
  coverage must not shrink.
- Reproduce a bug with a failing test before fixing it; keep the repro as the
  regression test.
- Durable-run guarantee: a resumed run never repeats a finished LLM or tool call,
  and a write is at-most-once (`needs_attention` when a crash leaves it unknown).
  Changes to `foreman/runtime.py` must preserve both.
- A run lease may only be taken over when it has expired; a live slow holder is
  never stolen. Refresh it as the run makes progress.
- SQL is parameterized; keep it that way. Never commit secrets, tokens or
  absolute home paths (the demo GIF is scanned for them).
