# Foreman: flagship spec

**One line:** a self-hosted runtime for personal engineering agents. Runs survive crashes, risky actions wait for approval, every run can be replayed and scored, and any MCP client (Claude Code, Cursor, OpenCode) can use its tools.

**Who it's for:** one engineer first (me, daily at work), then small teams.

## What makes it a flagship, not a script

| Question an interviewer asks | Foreman's answer | Milestone |
|---|---|---|
| What if it crashes halfway through a 10-step task? | Durable runs: each step is checkpointed in SQLite; `resume` picks up at the last finished step and never repeats a side effect | M1 |
| How do you stop an agent doing something harmful? | Policy engine: per-tool rules (allow / ask / deny), approvals queue that survives restarts, full audit log | M1 |
| How do you know the agent's output is good? | Eval harness: recorded fixtures, scored by rules + LLM judge, regression gate in CI, scores tracked per prompt/model version | M2 |
| Can other tools use it? | MCP server: every connector is exposed over the Model Context Protocol (stdio and Streamable HTTP) | M3 |
| Can I see it? | Web dashboard: live run timeline (SSE), approvals inbox, cost/latency charts, trace viewer | M4 |
| Does it remember things? | Work memory: embeddings over KB, PRs and tickets; hybrid search (BM25 + vectors); agents cite sources | M5 |
| Is it more than one agent? | Planner splits a goal into steps for specialist agents (reviewer, triager, writer) that share the run's state | M6 |
| Does it run anywhere? | Docker image, `docker compose up`, a demo mode with a sandboxed fake workspace so anyone can try it | M7 |

## Agents shipped (all use the runtime)
- **standup**: done (v0.1)
- **pr-review**: diff → findings with file:line → draft comments → approval → post
- **meeting-to-tickets**: transcript → action items → draft Jira tickets → approval
- **ci-doctor**: red CI → fetch logs → likely cause + suggested fix
- **kb-scribe**: after a solved problem, drafts a KB note with frontmatter

## Numbers to publish (README + résumé)
- Crash-resume: kill -9 during a run, resume, 0 duplicated side effects (tested)
- Eval: task success % per agent, tracked over time
- Gateway: p50/p95 overhead, cache hit rate, $ per run
- Daily use: runs/week, minutes saved per standup

## Non-goals
- Hosted SaaS, multi-user auth (until M7+), training models.

## Milestones and done criteria
- **M1 Durable runtime + policy** ✅ DONE: `Run`/`Step` tables, idempotency key per step, `foreman runs`, `foreman resume <id>`, `foreman approvals`, policy file; crash test passes.
- **M2 Evals** ✅ DONE: `foreman eval <agent>`, fixtures in `evals/`, JSON report, CI gate.
- **M3 MCP server** ✅ DONE: `foreman mcp` (stdio) and `foreman mcp --http` (Streamable HTTP, sessions, SSE stream, optional bearer token), works inside Claude Code; tool list = connectors + agents.
- **M4 Dashboard** ✅ DONE: `foreman serve` → localhost UI; runs, approvals, stats.
- **M5 Memory** ✅ DONE (hybrid BM25 + vectors, RRF, incremental), **M6 Multi-agent** ✅ DONE (planner + least-privilege specialists, nested durable runs), **M7 Packaging + demo mode** ✅ DONE.
