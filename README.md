# Foreman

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
pytest -q   # gateway fallback/cache/circuit, agent approval + budget, watchers, connectors
```

## Roadmap
- Meeting transcript → action items → draft Jira tickets
- PR reviewer agent (draft comments, approval to post)
- MCP server mode, so Claude Code / OpenCode can call Foreman's connectors
- Eval suite: fixed event fixtures → standup quality checks in CI
- Semantic (embedding) cache and a web dashboard for `stats`
