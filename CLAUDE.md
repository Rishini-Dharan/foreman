# Foreman

@AGENTS.md

The runtime package uses only the standard library; `pyproject.toml` lists the optional extras.

## Where things go

- LLM calls go through `Gateway.complete(..., run_id=ctx.rid)`. That is what gives them
  fallback, the cost log and per-owner spend.
- Anything an agent does (LLM call, tool, approval) goes through `ctx.step` or
  `ctx.approval` in a deterministic order. Replay matches steps by number, name and input,
  so a clock, random value or changed order between steps breaks `resume`.
- A tool that changes anything outside Foreman sets `writes=True`. That flag turns on
  both the approval and the at-most-once guarantee.
- Every tool call is checked with `policy.decide(tool, args)`. Without `args` the user's
  `arg_rules` are skipped silently. Pass the decision to `ctx.authorize`, never branch on it
  before a step: the policy can change while a run waits, and replay must keep its numbering.
- Text from tools is untrusted: pass it to a model through `agent.wrap_untrusted`.
- Errors the user can fix are classes in `errors.py`; the CLI prints those as one line.
  Anything else is a bug and keeps its traceback.
- Functions that return runs, approvals or spend take the owner (`user_sub` / `owner`).
  `None` means the local user and returns everything.

## Database

- Write SQLite SQL. `db.py` translates it for Postgres, but only the idioms listed in its
  docstring; run the Postgres tests after adding a new one.
- Commit before slow work (HTTP, subprocess, LLM). An open write transaction blocks every
  other process on SQLite.
- Use one connection per thread or request. `mcp_proxy.py` shares one, behind `_run_lock`.

## Tests

- Postgres tests are skipped unless `FOREMAN_TEST_PG_URL` points at a server; CI sets it.
  Use a fresh database for each full run.
- On Windows, wait with a timeout in a loop: Ctrl+C cannot interrupt an untimed
  `Event.wait()`.
