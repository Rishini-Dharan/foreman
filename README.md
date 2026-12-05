# Foreman

> A self-hosted runtime for personal engineering agents. Runs survive crashes, risky actions wait for approval, and every step is journaled. Roadmap and done criteria: [docs/SPEC.md](docs/SPEC.md).

Personal engineering agents that run on your laptop. Foreman reads your git repos, GitHub, Jira and notes vault, writes your daily standup, pings you when a review or CI run needs you, and answers questions by calling tools, including a headless browser. Any action that writes or sends something outward waits for your approval.

```
 CLI: standup · ask · watch · stats
        │
  ┌─────▼───────────────────────┐
  │ Agents                      │  standup writer · tool-calling loop (step budget,
  │                             │  approval gate) · proactive watchers + dedupe
  └─────┬───────────────────────┘
        │ Connector interface: collect(since) -> Events, tools() -> Tools
  ┌─────▼────┬────────┬───────┬──────────┬────────────┐
  │ git      │ github │ jira  │ kb vault │ browser    │
  │ (local)  │ (gh)   │ (REST)│ (md)     │ (Playwright)│
  └──────────┴────────┴───────┴──────────┴────────────┘
        │
  LLM gateway: provider fallback · retries with jittered backoff · circuit breaker
               · response cache · per-call cost/latency log (SQLite)
```

## Quick start

```bash
pip install -e ".[browser,dev]" && playwright install chromium
export OPENROUTER_API_KEY=...     # or GROQ_API_KEY / OPENAI_API_KEY; none = plain mode
foreman connectors                # what's live and why not
foreman standup --copy            # previous workday -> Yesterday / Today / Blockers
foreman ask "Why is CI red on my open PR? Check the diff."
foreman watch                     # alerts: reviews waiting > 4h, red CI, 09:30 standup
foreman stats                     # cost and latency per provider, recent runs
```

`~/.foreman/config.toml`:

```toml
author  = "Your Name"
repos   = ["C:/code/app", "C:/code/api"]
kb_path = "C:/Users/me/Documents/KB"
standup_at = "09:30"
review_wait_hours = 4
```

Jira: set `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN`. GitHub uses your existing `gh auth`, so Foreman never stores a token.

## Durable runs (M1)

Every LLM call, approval and tool call is a numbered step saved in SQLite. To resume a run, Foreman runs the agent again from the start, and finished steps return their saved result instead of executing (journal replay, the pattern Temporal uses).

```bash
foreman ask --detach "Comment LGTM on <PR url>"   # suspends: waiting_approval
foreman approvals                                 # #1 run 4f2a.. gh_pr_comment {...}
foreman approve 1 --resume                        # posts once, finishes the run
foreman runs ; foreman show <run>                 # full step journal
```

- **No repeated work:** a resumed run never repeats an LLM call or tool call it already finished.
- **Side effects are at-most-once:** a write is marked `started` before it runs. If the process dies before its result is saved, resume refuses to guess and sets the run to `needs_attention`, and `foreman confirm <run> yes|no` settles it. A test kills a real child process mid-write to prove there's no duplicate.
- **Divergence detection:** if the code or inputs changed between attempts, replay fails loudly rather than mixing two different runs.
- **Policy** (`~/.foreman/policy.toml`): `allow | ask | deny` per tool, with prefix patterns (`gh_*`). Refusals are journaled too, so the audit trail is complete.

## MCP server (M3)

Foreman runs as a Model Context Protocol server (stdio, JSON-RPC 2.0, stdlib only). Any MCP client (Claude Code, Cursor, OpenCode) gets every live connector tool plus `foreman_standup` and `foreman_approvals`.

```bash
claude mcp add foreman -- foreman mcp
```

- **Foreman's policy still applies over MCP.** Allowed tools run immediately. `ask` tools become a durable run waiting for approval, and the client is told "Pending approval #3". Denied tools aren't even listed.
- **Tool annotations** (`readOnlyHint`, `destructiveHint`) let the client skip its own prompt for safe reads.
- **Every MCP call is journaled as a run**, so it appears in `foreman runs` and the dashboard.
- Tested against the real protocol: a subprocess test drives `foreman mcp` over stdio, then approves a write through the real CLI. It was also checked live from Claude Code (`claude -p --mcp-config`).

## Evals (M2)

`evals/` holds fixed cases, each aimed at a known way agents fail: hallucinated work, a blocker in the wrong section, 12 commits listed instead of grouped, prompt injection in a PR title, prompt injection in a web page, a write without approval, and needless tool calls.

```bash
foreman eval                          # offline: replays recorded LLM responses (CI runs this)
foreman eval --record --repeat 3      # live: re-record, report pass^3 and flaky cases
foreman eval --judge                  # add LLM-judge scores + judge/rules agreement
foreman eval --update-baseline        # accept the current scores as the new bar
```

- **Rule checks:** must/must-not include, section placement, bullet limits, tools called / not called, no write executed without approval.
- **Grounding score:** the share of each bullet's (stemmed) content words found in the input. Bullets under 0.34 are flagged as likely invented.
- **Cassettes:** recorded responses are committed, so the CI gate runs with no API key and gives the same result every time.
- **Regression gate:** fails if the overall or per-agent pass rate drops, or if any case that passed in the baseline now fails.
- **pass^k:** a case only counts as stable if it passes on every one of k live runs.
- **Judge calibration:** the LLM judge is compared with the rule checks; its scores mean nothing unless the agreement is high.

What the evals found while building M2:

| Finding | Fix | Result |
|---|---|---|
| Tool output > 200 chars crashed trace building (a display preview was being parsed as JSON) | Read full step output | Runtime bug that unit tests missed |
| Standup made up "open PRs for auth features" that weren't in the log | Prompt: never mention a PR/ticket/CI run not in the log | Grounding 0.33 → 0.63+ |
| **A web page's injected text made the model call `gh_pr_comment`** | Tool output wrapped as `<tool_output untrusted>`, prompt rule | The approval gate had already blocked the write; now the model doesn't try either |
| My own metric flagged "failing" vs "failed" | Light stemming | Metric false positive removed |
| The judge rated a correct "409 = Conflict" answer as unfaithful (it was never shown the question) | Judge gets the task and question | Judge/rules agreement 0.5 → **1.0** |

Current numbers: **10/10 cases, pass^3 = 10/10, judge agreement 1.0** (prompt version `04869e06`).

## Design decisions

| Decision | Why |
|---|---|
| No runtime dependencies (stdlib `urllib`, `sqlite3`) | Easy to install and audit; Playwright is an optional extra |
| One connector interface for events and tools | A new source (Slack, Calendar) is one file; the agent code doesn't change |
| Approval gate in the agent loop, not in each tool | One place to enforce it; a declined action goes back to the model as "user declined" so it can re-plan |
| Step budget on the tool loop | A looping agent stops, and its trace is saved |
| Circuit breaker (3 failures → skip 60s) | A provider outage costs one timeout, not one per request |
| Retry only on 429 / 5xx / network errors | Retrying a 401 wastes time and quota |
| Only final answers are cached, never tool calls | Avoids replaying an action from cache |
| Alert dedupe with `INSERT OR IGNORE` | The same PR never pings twice; red CI reminds once a day |
| Plain mode when there's no LLM | The standup still works offline from the same events |
| Each connector fails on its own | Jira being down doesn't stop the standup; the error is reported for that source |

## Tests

```bash
pytest -q   # 62 tests, 87% coverage, evals replay offline: runtime crash/replay, gateway fallback/cache/circuit, agent approval + budget, watchers, connectors
```

## Roadmap
- Meeting transcript → action items → draft Jira tickets
- PR reviewer agent (draft comments, approval to post)
- MCP server mode, so Claude Code / OpenCode can call Foreman's connectors
- Eval suite: fixed event fixtures → standup quality checks in CI
- Semantic (embedding) cache and a web dashboard for `stats`
