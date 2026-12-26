# Foreman

[![ci](https://github.com/Rishini-Dharan/foreman/actions/workflows/ci.yml/badge.svg)](https://github.com/Rishini-Dharan/foreman/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)
![deps](https://img.shields.io/badge/runtime%20deps-0-brightgreen)

**A self-hosted runtime for personal engineering agents.** Runs survive crashes, risky actions wait for your approval, every step is journaled and replayable, the agents are scored by an eval suite in CI, and any MCP client (Claude Code, Cursor) can use its tools.

I use it every day: it writes my standup from git, GitHub and Jira, alerts me when a review or a CI run needs me, answers "how did I fix X?" from my notes, and runs a team of specialist agents (PR review, CI diagnosis, tickets).

![Foreman dashboard](docs/img/dashboard.png)

**[Open the live demo](https://foreman-demo.onrender.com)**: sample data, your own private copy, no sign-up. The free server sleeps when idle, so the first visit can take a minute.

## Try it in one command (no API key, sample data, sandboxed)

```bash
pip install foreman-ai && foreman demo --open
# or
docker compose up demo                     # then open http://localhost:8765
```

The demo builds a throwaway workspace (git repo, notes, database) and fills it by running the **real** code paths against a scripted model: a cited answer from memory, an MCP call, a multi-agent plan that diagnoses CI and then waits for your approval to open a ticket. One comment was cut off by a crash and waits for your answer. Click **Approve** and watch the plan finish. Your real `~/.foreman` is never touched.

![The keyless demo: settle a comment that a crash cut off, approve the waiting writes, then open the finished plan run](docs/demo.gif)

## What happens when it crashes?

[`bench/crash.py`](bench/crash.py) gives an agent three messages to send, kills its process at a random moment, resumes it, and counts what arrived. 300 kills per row, each a real process:

| Recovery | Runs with a duplicate message | Messages lost | Model calls repeated | Asked a person |
|---|---|---|---|---|
| Start again | 215 (72%) | 0 | 437 | 0 |
| Save a checkpoint after each step | 55 (18%) | 0 | 15 | 0 |
| **Foreman** | **0** | **0** | 3 | 104 |

A checkpoint cannot tell whether the message it was sending arrived. Foreman stops and asks in that case, and only then. The messages and model calls are timed stand-ins and half the task is spent sending, so the percentages describe this task, not yours. Run it yourself in about a minute, without an API key: `python bench/crash.py`.

Why it works this way, and what it costs: [docs/DESIGN.md](docs/DESIGN.md).

## By the numbers

| | |
|---|---|
| Tests | **500+**, run in CI on three Python versions with SQLite and Postgres, incl. a process killed mid-write, real Chromium driving the dashboard, OIDC login against a local provider, scoped API tokens (CLI and dashboard account UI), MCP stdio and HTTP end-to-end tests, a queued-run worker end-to-end test, and a keyless demo end-to-end test |
| Eval suite | **16 cases**, **pass^3 = 16/16**, judge/rules agreement 1.0 on the last live judge run, replayed offline as a CI gate |
| Crash safety | **0 duplicated and 0 lost messages in 300 random kills**; resume never repeats a finished step, and a write cut off by a crash is never retried blind |
| Memory | 66-note vault: cold index 65.8s; unchanged re-index **0.1s, 0 re-embeds** |
| Dependencies | **zero** at runtime (stdlib only); Playwright optional |

## Does it actually help? (benchmark)

I measured Foreman against plain Claude Code on my own work: **98 `claude -p` sessions** (Sonnet 5.5), the same tasks with and without Foreman's MCP tools, answers scored against known facts, and every run logging whether Foreman's tools were actually called. Harnesses: [`bench/ab.py`](bench/ab.py) and [`bench/retrieval_eval.py`](bench/retrieval_eval.py). The task sets stay private because they contain my notes.

| Task | Plain Claude Code | + Foreman | Verdict |
|---|---|---|---|
| **Standup** from commits, PRs and reviews | 0/2: missed a failing-CI blocker both times | **4/4** | ✅ Foreman's standup checks CI every time. **−52% cost**, 23s → 14s |
| Recalling facts from my notes (21 tasks) | ≈ same | ≈ same | ➖ No accuracy gain. Claude Code already greps a small notes folder well. When it used Foreman memory (n=4), it was 23% cheaper |
| Foreman's own memory retrieval (12 held-out questions) | R@1 0.33 / MRR 0.50 | **R@1 0.75 / MRR 0.75** | ✅ after adding note context to each chunk and switching to bullet-aware 500-char chunks |

What the benchmark taught me:
- **The first round measured nothing.** Claude Code connected to Foreman but never called it. Outcome numbers without logging tool usage are misleading, so every run now records which tools it used.
- **Most of an apparent 67% → 100% jump was noise.** The winning runs had used Grep, not Foreman. Only gains that come from runs which actually used Foreman are claimed above.
- **The memory test set comes from note *bodies*, the dev set from summaries.** Since the fix indexes summaries, testing on summary-based questions would have flattered it by construction.

## Architecture

```
  CLI · dashboard (SSE) · MCP server (stdio + HTTP JSON-RPC)
                 │
  ┌──────────────▼───────────────────────────────────────────────┐
  │ Durable runtime: journaled steps · replay · approvals queue  │
  │ policy (allow/ask/deny) · at-most-once side effects          │
  └──────┬─────────────────────┬──────────────────────┬──────────┘
         │                     │                      │
   planner + specialists    tool agent            standup / watchers
   (least-privilege tools)  (step budget)         (proactive alerts)
         │                     │                      │
  ┌──────▼─────────────────────▼──────────────────────▼──────────┐
  │ Connectors: git · GitHub (gh) · Jira · notes vault ·         │
  │ Playwright browser · hybrid memory (BM25 + vectors, RRF)     │
  └──────────────────────────────┬───────────────────────────────┘
                                 │
  LLM gateway: provider fallback · jittered retries · circuit breaker · cache · cost log
```

| Milestone | What it answers | |
|---|---|---|
| M1 [Durable runtime](#durable-runs-m1) | What if it crashes mid-task? How do you stop harmful actions? | ✅ |
| M2 [Evals](#evals-m2) | How do you know the agent is right? | ✅ |
| M3 [MCP server](#mcp-server-m3) | Can other tools use it? | ✅ |
| M4 [Dashboard](#dashboard-m4) | Can I see it working? | ✅ |
| M5 [Work memory](#work-memory-m5) | Does it remember? | ✅ |
| M6 [Multi-agent](#multi-agent-m6) | Is it more than one agent? | ✅ |
| M7 [Packaging](#packaging-m7) | Can anyone try it? | ✅ |

Spec and done criteria: [docs/SPEC.md](docs/SPEC.md).

## Quick start (your own workspace)

```bash
pip install -e ".[browser,dev]" && playwright install chromium
export OPENROUTER_API_KEY=...     # or GROQ_API_KEY / OPENAI_API_KEY; none = plain mode
foreman connectors                # what's live and why not
foreman standup --copy            # previous workday -> Yesterday / Today / Blockers
foreman ask "Why is CI red on my open PR? Check the diff."
foreman watch                     # alerts: reviews waiting > 4h, red CI, 09:30 standup
foreman stats                     # cost and latency per provider, recent runs
foreman prune --days 90 --dry-run # old finished runs and cache entries to delete
```

`~/.foreman/config.toml`:

```toml
author  = "Your Name"
repos   = ["C:/code/app", "C:/code/api"]
kb_path = "C:/Users/me/Documents/KB"
standup_at = "09:30"
review_wait_hours = 4
max_steps = 8               # model turns before a run stops; --max-steps overrides it
```

LLM: set `GROQ_API_KEY`, `OPENROUTER_API_KEY` or `OPENAI_API_KEY`. For any other OpenAI-compatible server, set `FOREMAN_LLM_BASE_URL` and `FOREMAN_LLM_MODEL`, for example `http://localhost:11434/v1` for Ollama. It is tried first, and `FOREMAN_LLM_API_KEY` is optional. An answer may be 8192 tokens long; `FOREMAN_MAX_TOKENS` changes that, and `0` leaves the limit to the provider, for models that refuse the setting. When a conversation passes 300,000 characters, the model gets only the start of the oldest tool results; `FOREMAN_MAX_CONTEXT_CHARS` changes that, and `0` turns it off.

Alerts: `foreman watch` shows desktop notifications. Set `FOREMAN_NOTIFY_WEBHOOK` to a Slack-compatible webhook URL to get them there too. They cover waiting reviews, failed CI, the standup, pending approvals and runs that need attention.

Jira: set `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN`. GitHub uses your existing `gh auth`, so Foreman never stores a token. For GitHub Enterprise, add the host to `github_hosts` in config.toml.

Database: SQLite at `~/.foreman/foreman.db` by default. For Postgres instead, set
`db_url = "postgresql://user:pass@host:5432/db"` in config.toml or the `FOREMAN_DB_URL`
env var (wins over both), after `pip install 'foreman-ai[postgres]'` (Postgres 12 or
newer). Memory search uses SQLite FTS5 or Postgres full-text search to match.

## Durable runs (M1)

Every LLM call, approval and tool call is a numbered step saved in the database (SQLite by default, Postgres via `FOREMAN_DB_URL`). To resume a run, Foreman runs the agent again from the start, and finished steps return their saved result instead of executing (journal replay, the pattern Temporal uses).

```bash
foreman ask --detach "Comment LGTM on <PR url>"   # suspends: waiting_approval
foreman approvals                                 # #1 run 4f2a.. gh_pr_comment {...}
foreman approve 1 --resume                        # posts once, finishes the run
foreman runs ; foreman show <run>                 # full step journal
```

- **No repeated work:** a resumed run never repeats an LLM call or tool call it already finished.
- **Side effects are at-most-once:** a write is marked `started` before it runs. If the process dies or the reply gets lost before its result is saved, resume refuses to guess and sets the run to `needs_attention`, and `foreman confirm <run> yes|no|retry` settles it: it happened, skip it, or send it now. The dashboard asks the same question. A test kills a real child process mid-write to prove there's no duplicate.
- **Divergence detection:** if the code or inputs changed between attempts, replay fails loudly rather than mixing two different runs.
- **Policy** (`~/.foreman/policy.toml`): `allow | ask | deny` per tool, with prefix patterns (`gh_*`). Refusals are journaled too, so the audit trail is complete.
- **Browsing asks first:** a URL can carry private text out, so `browse_*` needs approval unless the host is in `browse_domains = ["docs.python.org", "*.example.com"]` in `policy.toml`. To open any site without asking, set `"browse_*" = "allow"` under `[tools]`. A redirect to another site is not followed: the agent gets the new URL and has to ask for it. A listed page can still load images, scripts and frames from other sites.

## Packaging (M7)

- `foreman demo`: a keyless sandbox seeded by the real code paths (see above). It refuses to build over your real `~/.foreman`.
- `foreman demo --public` hosts the demo as a website. Each visitor gets a private copy, so nobody uses up the approvals for the next person. Set `FOREMAN_ALLOWED_HOSTS` to the public host name.
- **Docker:** a slim image running as a non-root user, with a `HEALTHCHECK` on `/healthz` and published to the host's loopback only (`127.0.0.1:8765`). Inside a container the server must bind `0.0.0.0`. That has to be requested explicitly (`--bind`) and prints a warning, and the Host allowlist plus the per-launch token still guard the API.
- `docker compose up demo` for the demo; `docker compose --profile real up dashboard watch` runs the dashboard and `watch` against your mounted `~/.foreman`, in an image that also has `gh` and Chromium. Set `FOREMAN_WORKSPACE`, `FOREMAN_REPOS` and `GH_TOKEN` first; `docker-compose.yml` explains them.
- CI builds the image and smoke-tests the running container: health check, token on the page, **403** without the token, **421** for a foreign Host header.
- A bug the demo test caught: running `foreman demo` a second time crashed on Windows, because git object files are read-only and `rmtree` refuses them. Fixed, with a regression test.

![Run detail: journaled steps of a specialist agent](docs/img/run-detail.png)

## Multi-agent (M6)

```bash
foreman do "CI is red on <PR url>. Find out why and open a Jira ticket for the fix."
foreman do "Review <PR url>" --agent pr_reviewer        # skip the planner
foreman do "Turn these notes into tickets" --file standup-notes.txt
```

- A **planner** returns a JSON plan, and every agent name is checked against a registry (unknown agents are dropped, at most 4 steps, back-to-back duplicates merged).
- **Specialists with least privilege:** `pr_reviewer`, `ci_doctor`, `ticket_writer`, `meeting` and `researcher`, each with its own role prompt and a tool **allowlist**. The CI doctor never even sees the Jira or comment tools.
- **Nested durable runs:** each step is a child run `<parent>.<n>`. When a child hits an approval, the parent suspends too. Approving resumes the root, which replays its journal (no repeated LLM calls; a test asserts exactly one new call) and resumes the child, so the write executes once.
- New tools: `gh_ci_failures` (a PR's failing checks → failed-step logs) and `jira_create_issue` (a write, so it needs approval).
- Live on a real PR, the CI doctor correctly reported that the failing checks were Vercel deployments with no readable logs, instead of inventing a cause.

**What the planner evals found:** the planner **over-planned every time (0/3)**. It added a CI diagnosis to a plain review, and a ticket writer (a *write* agent) to a simple question. A prompt rule ("plan only what the goal explicitly asks for") fixed it, and the planner now passes 5/5 on every run. The evals also showed that answers from memory skipped their citation 1–3 times in 5. An explicit `Sources:` line format fixed it: **5/5**. Suite: **16 cases, pass^3 = 16/16.**

## Work memory (M5)

```bash
foreman memory index                       # notes vault + finished agent answers
foreman memory search "deploy keeps failing"
foreman ask "How did I fix the Render env var problem?"   # agent calls memory_search
```

- **Hybrid retrieval:** BM25 (SQLite FTS5, porter stemming) for exact terms, plus embeddings (`text-embedding-3-small` through OpenRouter or OpenAI) for paraphrase, merged with **Reciprocal Rank Fusion** (`Σ 1/(60+rank)`), so neither score scale has to be tuned. With no embedding key it falls back to BM25 alone instead of pretending.
- **Incremental indexing:** chunks are keyed by content hash. On a real 66-note vault (689 chunks), a cold index took 65.8s and an unchanged re-index takes **0.1s with 0 re-embeds**.
- **Query embedding cache:** search queries are embedded once and cached on disk (`embed_cache`), so repeat searches — the common agent pattern — cost zero embedding calls. Chunk vectors with a stale dimension (after a model switch) are skipped rather than scored wrong.
- **Similarity floor, set from measurements:** without it, vector search always returns its top-k, even for nonsense. On the real vault, related queries score 0.32–0.47 cosine and off-topic ones 0.175, so the floor is 0.25 (`FOREMAN_MIN_SIM`).
- **Embeddings from your own server:** set `FOREMAN_EMBED_BASE_URL` and `FOREMAN_EMBED_MODEL` (and `FOREMAN_EMBED_API_KEY` if it needs one).
- **Passages for agents, snippets for people:** in a live test, retrieval ranked the right note but a 220-char display snippet cut off the actual fix, and the model gave a vague answer. The agent tool now returns a ~900-char passage centred on the window with the most query terms, and the answer became exact.
- `foreman watch` re-indexes every cycle, so memory stays current.

## Queue + workers

`foreman ask`/`foreman do` accept `--queue`: the run is created in `queued` status and
exits immediately. A worker pool executes queued runs (approvals suspend like `--detach`):

```bash
foreman ask "review PR 42" --queue        # prints the run id, exits at once
foreman queue                             # pending/claimed runs
foreman worker --concurrency 4            # execute queued runs (Ctrl+C to stop)
foreman worker --once                     # drain the queue, then exit
```

Claims are atomic (two workers can never take the same run), and a claim left by a
crashed worker is reclaimed after 60s. Execution goes through the same leased,
journaled resume path as the CLI and dashboard.

## Dashboard (M4)

```bash
foreman serve --open        # http://127.0.0.1:8765
```

![Foreman dashboard: approvals inbox, spend, runs](docs/img/dashboard.png)

- **Approvals inbox:** approve or deny with the exact arguments in view. Approving resumes the run on a background thread.
- **Interrupted by a crash:** a write that may or may not have gone out is shown with three answers: it arrived, send it now, or skip it.
- **Live:** Server-Sent Events push a change notice the moment a run, step or approval changes (`foreman ask` in a terminal shows up within a second).
- **Runs** from every source (agent, standup, MCP client) with a step timeline: kind, input, output, timing.
- **Tiles + chart:** runs, pending approvals, 7-day spend, LLM p50/p95, latest eval pass rate. The spend chart has hover tooltips, a table view, and labels that stay readable on a phone.
- **Security** (a localhost page that can approve actions is an attack surface): binds 127.0.0.1 only; Host-header check against DNS rebinding; a per-launch token on every API call against CSRF; POST accepts JSON only; strict CSP; no CORS headers. All untrusted text (PR titles, web pages) is rendered with `textContent`, and a test plants an XSS payload in a run to prove it stays inert.
- **Team login (optional):** set an OIDC issuer and client id and the page asks you to sign in instead of embedding the launch token; a signed-in user sees who they are, can sign out, and can create or revoke their own scoped API tokens in the page — see [Multi-user auth](#multi-user-auth-teams).
- Light and dark themes (dark is a chosen palette, not an inversion); every text colour meets WCAG AA.
- Stdlib `http.server`, one static page, no build step, no dependencies.

## Multi-user auth (teams)

Foreman is single-user by default and stays exactly that way until you configure a
provider. With OIDC set, people log in through your identity provider, browser sessions
are HttpOnly cookies, and runs created through MCP with an API token are attributed to
that user — so a shared dashboard only shows your own runs and approvals.

```bash
export FOREMAN_OIDC_ISSUER=https://accounts.example.com
export FOREMAN_OIDC_CLIENT_ID=foreman
export FOREMAN_OIDC_CLIENT_SECRET=...          # only for confidential clients
export FOREMAN_OIDC_REDIRECT_URI=https://foreman.example.com/auth/callback
export FOREMAN_OIDC_ALLOWED=me@example.com,@example.com   # who may sign in: emails, @domain, sub:<id>, or *
foreman serve --bind 0.0.0.0                    # behind your reverse proxy
```

- **Only listed people get in.** An email counts only if the provider says it is verified.
  Runs you start in the terminal have no owner, so set `owner = "<your sub>"` in
  config.toml to see them when signed in.
- **To remove someone,** take them off the list and restart the dashboard and the MCP server.
  Their session and their `fm_` tokens stop working. `foreman mcp` and `foreman mcp-serve`
  need the same OIDC settings as the dashboard for that. Tokens you create with
  `foreman token create --sub <name>` for a name that never signed in stay valid until you
  revoke them or they expire.
- **Everybody works with your accounts.** Runs and answers are private to each user, but the
  tools use the operator's repos, notes, GitHub and Jira login: a comment that a user approves
  is posted as you. Give users fewer tools in `policy.toml`. The stricter rule wins, and
  `owner` in config.toml is not affected:

  ```toml
  [user_tools]
  "*" = "deny"
  "gh_pr_*" = "allow"
  "gh_pr_comment" = "deny"
  "memory_search" = "allow"
  ```

- **Authorization-code flow with PKCE**, discovery from the issuer, and RS256 ID-token
  verification against the provider's JWKS. No dependency and no stored session secret;
  the pinned algorithm is a documented limitation (no ECDSA or EdDSA providers yet).
- **Sessions** live 12 hours, are stored hashed, and every write also needs the session's
  CSRF value in `X-Foreman-Token` — the page supplies it; a bare cookie can only read.
- **API tokens** for agents and CI are `fm_...`, stored as salted PBKDF2 hashes
  (older SHA-256 tokens still verify), scoped (`read`, `run`, `approve`) and revocable:

  ```bash
  foreman token create --name ci --sub alice --scopes read,run --expires-days 30   # shown once; default 90, 0 = never
  foreman token list --sub alice
  foreman token revoke <id>
  ```

- **Account UI:** a signed-in user sees their name in the header, can sign out, and has an
  *Account & API tokens* card that lists their tokens, creates one (name, scopes, optional
  expiry) and revokes one. The value is shown once and only its hash is stored; the list
  never returns it. Managing tokens needs a browser session — the launch token and a
  `fm_` token cannot mint more tokens. New tokens default to `read`+`run`; `approve` is
  opt-in because it lets a script decide approvals.

- The dashboard accepts `read` for GET and `approve` for POST; an MCP API token needs
  `run`. The shared `--token` for `foreman mcp` keeps working and runs stay unowned.
- Unconfigured Foreman is unchanged: launch token, no owners, same tests.

## MCP server (M3)

Foreman runs as a Model Context Protocol server (stdio, JSON-RPC 2.0, stdlib only). Any MCP client (Claude Code, Cursor, OpenCode) gets every live connector tool plus `foreman_standup` and `foreman_approvals`.

### Stdio (one server per session)

```bash
claude mcp add foreman -- foreman mcp
```

### Shared HTTP server (one server per machine)

Run a single Foreman MCP server that all your sessions (Claude Code, Cursor, OpenCode, multiple terminals) connect to. This saves memory — instead of 5× Python processes, you have one.

```bash
# Start the shared server (generates a token on first run, stores it in ~/.foreman/mcp_token)
foreman mcp-serve

# Or install it to run at Windows logon
foreman mcp-serve install-startup
```

Then configure your MCP client to use HTTP with the token:

**Claude Code (`~/.claude.json`):**
```json
{
  "mcpServers": {
    "foreman": {
      "type": "http",
      "url": "http://127.0.0.1:8766/mcp",
      "headers": {
        "Authorization": "Bearer <token from ~/.foreman/mcp_token>"
      }
    }
  }
}
```

**Cursor (`.cursor/mcp.json`):**
```json
{
  "mcpServers": {
    "foreman": {
      "url": "http://127.0.0.1:8766/mcp",
      "headers": {
        "Authorization": "Bearer <token from ~/.foreman/mcp_token>"
      }
    }
  }
}
```

**OpenCode (`.config/opencode/mcp.json`):**
```json
{
  "mcpServers": {
    "foreman": {
      "type": "http",
      "url": "http://127.0.0.1:8766/mcp",
      "headers": {
        "Authorization": "Bearer <token from ~/.foreman/mcp_token>"
      }
    }
  }
}
```

**Token location:**
- Linux/macOS: `~/.foreman/mcp_token`
- Windows: `%USERPROFILE%\.foreman\mcp_token` (e.g., `C:\Users\you\.foreman\mcp_token`)

**Test with curl:**
```bash
# Get token
TOKEN=$(cat ~/.foreman/mcp_token)

# Health check
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8766/healthz
# {"status":"ok"}

# Initialize session
curl -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}' \
  http://127.0.0.1:8766/mcp

# List tools (use Mcp-Session-Id from initialize response)
curl -H "Authorization: Bearer $TOKEN" \
  -H "Mcp-Session-Id: <session-id>" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
  http://127.0.0.1:8766/mcp
```

### Ad-hoc HTTP (one-off, per-session)

```bash
foreman mcp --http --port 8766                  # loopback; pair with a remote client
foreman mcp --http --bind 0.0.0.0 --token "$FOREMAN_MCP_TOKEN"   # beyond loopback needs a token
claude mcp add --transport http foreman http://127.0.0.1:8766/mcp
```

Same security model for all transports: Host allowlist (anti DNS-rebinding), Origin
validation, and an optional `Authorization: Bearer` token (constant-time compared).
Approval flow is identical over both transports.

- **Foreman's policy still applies over MCP.** Allowed tools run immediately. `ask` tools become a durable run waiting for approval, and the client is told "Pending approval #3". Denied tools aren't even listed. The client gets the outcome later from `foreman_run_result`.
- **Protocol versions:** 2026-07-28 (every request stands alone) and the handshake versions up to 2025-06-18, on both transports.
- **Tool annotations** (`readOnlyHint`, `destructiveHint`) let the client skip its own prompt for safe reads.
- **Wrapping another MCP server:** `foreman proxy -- <command>` puts the policy and approvals in front of it. A tool counts as a read when that server says so (`readOnlyHint`). If you don't trust its word, set `default_read = "ask"` in `policy.toml`.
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

Current numbers: **16/16 cases, pass^3 = 16/16** (prompt version `412c83f5`). Judge scores are calibrated separately with `foreman eval --judge`, which needs an API key.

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
pytest -q   # Postgres tests are skipped without FOREMAN_TEST_PG_URL; incl. real-browser dashboard + OIDC login e2e + scoped API tokens + dashboard account/token UI + MCP stdio/HTTP e2e + worker queue e2e + Postgres backend (FOREMAN_TEST_PG_URL); evals replay offline: runtime crash/replay, gateway fallback/cache/circuit, agent approval + budget, watchers, connectors
```
