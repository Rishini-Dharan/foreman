# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Security
- **Behaviour change:** sign-in needs a list of people. `oidc_allowed` in `config.toml` or `FOREMAN_OIDC_ALLOWED` takes emails, `@domain`, `sub:<id>` or `*`. Anyone the provider signed in could approve writes before, and with a public provider that is anyone. The dashboard does not start with OIDC and no list.
- The approve endpoint accepts only `true` or `false`. The text `"false"` counted as approval.
- `gh_pr_*` tools accept only pull request URLs on github.com and on the hosts in `github_hosts`. `gh` connects to whatever host a URL names.
- `browse_*` tools refuse local and private addresses, names that resolve to one, and frames that load one.
- `memory_search` no longer shows a signed-in user the saved answers of other users.
- **Behaviour change:** taking someone off `oidc_allowed` also ends their session and their API tokens. Before, only their next sign-in failed.
- **Behaviour change:** `foreman token create` makes tokens that expire after 90 days. `--expires-days 0` makes one that does not. Existing tokens are unchanged.
- **Behaviour change:** an API token in a URL (`?t=`) is refused, because proxies log URLs. Send it in `X-Foreman-Token`.
- **Behaviour change:** an MCP server without a shared token refuses a request whose token is wrong. It used to run it without an owner.
- API keys no longer follow a redirect to another server.
- A page opened with `browse_*` cannot reach local and private addresses through images, scripts, sockets or popups either.
- A redirect to anything but `http` or `https` is refused, and `jira_comment` accepts only an issue key such as `ABC-123`.
- After `foreman prune`, saved answers still belong to the user who asked. **Behaviour change:** where an older version already deleted the owner, only the terminal finds the answer, also for the operator.
- `foreman proxy --dashboard` no longer applies `[user_tools]` to the operator. `foreman token create` without `--sub` makes a token for the `owner` in `config.toml`.
- The dashboard and the MCP server drop clients that stay silent for 30 seconds and limit open event streams.
- The audit log hides Groq, Google, GitLab and Slack keys and Foreman's own tokens also when no name stands in front of them.
- A warning when the MCP token file could not be protected from other users of the computer.
- `mcp-serve install-startup` creates a task without administrator rights, for your own logon only, and works from a normal terminal. The server has no window that someone could close, and is no longer stopped on battery or after three days. To change an existing task, run `uninstall-startup` in an administrator terminal and install again.
- `foreman token create` no longer includes `approve` unless you ask for it.
- Output of a wrapped MCP server no longer goes into memory search. Entries that are already there are removed.
- A misspelled key in `policy.toml` is an error. It used to be ignored, so a rule could silently not apply. `foreman connectors` lists rules that match no tool.
- A popup of a page opened with `browse_*` loads nothing. It could reach local and private addresses through a redirect.
- Error texts in the logs hide secrets with longer names too, such as `access_token`, `clientSecret`, `JIRA_API_TOKEN` and `Authorization: Basic`, and private keys.
- Sessions end when the dashboard starts without a sign-in provider. They used to stay valid for up to 12 hours.

### Added
- The dashboard, `runs`, `show`, `watch` and `proxy` find runs whose process died and say what to do. They used to stay `running` forever. The dashboard has a Resume button.
- `foreman watch` alerts when a run waits for an approval or needs attention.
- `--max-steps` on `ask`, `do` and `resume`, and `max_steps` in `config.toml`. A run that used up its steps can be continued.
- `foreman confirm <run> <answer> --resume`.
- `FOREMAN_LLM_BASE_URL`, `FOREMAN_LLM_MODEL` and `FOREMAN_LLM_API_KEY` for any OpenAI-compatible server, for example a local one. `FOREMAN_GROQ_MODEL` and `FOREMAN_OPENAI_MODEL` pick another model.
- `owner` in `config.toml`: runs started in the terminal belong to that signed-in user.
- `kb_read` takes an `offset`, for long notes.
- `[user_tools]` in `policy.toml` limits which tools signed-in users may call. Tools use the operator's accounts.
- `FOREMAN_MAX_TOKENS` limits the length of an answer (default 8192). An answer that was cut off says so and is not cached.
- `FOREMAN_EMBED_BASE_URL` and `FOREMAN_EMBED_API_KEY` for embeddings from any OpenAI-compatible server.
- `FOREMAN_MAX_CONTEXT_CHARS` (default 300,000): in a longer conversation the model gets only the start of the oldest tool results.
- `docker-compose.yml` passes on the settings for sign-in, other LLM servers, embeddings and limits.
- `n` and `offset` for `/api/approvals` and `/api/interrupted`, which return at most 200 rows.

### Changed
- **Behaviour change:** a plan whose step failed for a temporary reason (no provider, out of steps) is `failed` and can be resumed. `foreman do` exits with 1 when any step failed, and `foreman resume <plan>` or the Resume button tries only the failed steps again.
- `foreman do --file` gives the whole file to every agent, up to 200,000 characters. It used to cut the text at 20,000 and the planner's copy at 4,000 without a word.
- `foreman confirm` exits with 1 for an unknown run, no longer says "recorded" when there was nothing to settle, and is refused while the write is still running.
- API tokens are hashed once per process instead of on every request, and simple `regex` rules no longer start a Python process.
- Database tables are changed only when a column is missing, not on every request.
- Unknown settings in `config.toml` are reported.
- **Behaviour change:** a setting of the wrong kind is an error. `github = "false"` used to leave GitHub on.
- Memory search over many notes and the page of a signed-in user with many runs are much faster.

### Fixed
- **Behaviour change:** a POST that is answered with a 301 or 302 redirect fails and names the new address. It was repeated without its content, so a Jira comment or webhook alert could be reported as sent although nothing was. A webhook that answers 302 with another page, as Google Apps Script does, counts as delivered.
- `git_diff` and the `gh_*` tools read text that is not UTF-8. On Windows they returned the word `None`.
- **Behaviour change:** `config.toml` refuses numbers out of range, and `FOREMAN_MCP_PORT` wins over `mcp_port`. An empty `FOREMAN_HOME` counts as not set.
- **Behaviour change:** `FOREMAN_MAX_CONTEXT_CHARS` counts tool arguments too. When the newest results are too long together they are shortened as well, and a run whose text still does not fit stops and says so.
- A run continues when the database was busy at the moment it was resumed. It stayed as it was, without a message.
- The dashboard and the MCP server read a request before they refuse it, for 2 seconds at most, so the client gets the answer and not a broken connection.
- `foreman worker` keeps a run in the queue when the database is busy. The run was lost.
- On Windows a second dashboard or MCP server on the same port is refused, also when one listens on `127.0.0.1` and the other on `0.0.0.0`. Both used to run and share the connections.
- An API token is accepted while another process writes to the database. Its last use is saved once a minute at most.
- `foreman eval --judge` grades plans. Every plan case failed.
- `foreman mcp --http` uses `mcp_port` or `FOREMAN_MCP_PORT` when `--port` is not given.
- `foreman proxy` starts commands such as `npx` on Windows.
- `foreman proxy` continues the other runs when one cannot be resumed. Its dashboard respects `max_steps`.
- Standups and `foreman watch` say when Jira or GitHub had more than was read, and `jira_search` when it shows only the first issues.
- Wrong arguments for `foreman_standup`, `foreman_approvals` and `foreman_run_result` are reported as such.
- Tool calls without an id, folders named like notes, notes that change during a search, and impossible numbers on the command line no longer cause crashes.
- The cost of an empty reply is logged, and spend on Postgres is shown on the local day.
- A write that timed out was reported to the model as an error, and the model could send it again. The run now stops and asks, as after a crash.
- `foreman proxy`: a timeout ended the wrapped server for good, and took as long as the server did. It is now stopped at once and started again for the next call.
- `foreman proxy`: all pages of the tool list are read, only tools are advertised, questions from the server get an answer, and two proxies on one database no longer run each other's calls.
- A standup that stopped after collecting could not be resumed.
- `foreman watch` measured the waiting time of a review from the day the pull request was opened. It now uses the review request.
- An alert that the webhook did not accept is sent again in the next cycle.
- A notes folder that is missing or suddenly empty no longer empties the index.
- `git stash` entries no longer appear in the standup, and one missing repository no longer hides the others.
- Jira: the search goes back as far as the standup does. After a weekend it missed Friday.
- `foreman worker` reports a lost database connection and connects again. It used to look like an empty queue.
- The dashboard on Postgres missed updates.
- The MCP server refused every user token after a restart of Postgres until it was restarted too. A database that is busy or down now gets a 503 answer.
- `standup_at = 09:30:00` without quotes works. A time that cannot be read stopped every alert of `foreman watch`.
- When a provider refuses a request, the message says why.
- An empty reply from the model is asked for again. The run used to end as `done` without an answer.
- Tool arguments that are not an object no longer end the run; the model gets an error it can correct.
- An MCP request no longer reads the whole memory index first, which took 0.3 seconds with 10,000 entries.
- The dashboard says when it shows only the first 200 approvals.
- Cut tool output says that it was cut.
- The standup lists a merged pull request and its commit once.
- One unreadable line in `eval_history.jsonl` made the dashboard drop the connection. Unexpected errors now get an answer.
- An approval that was decided at once made the MCP call fail with `StopIteration`.
- After a change of model, the cache could return the old model's answer.
- The file list of a very large diff is cut at 200 files, and `git_log` at 200 commits.
- `[::1]` works as an address of the dashboard.
- The sign-in redirect accepts only `http` and `https` from `X-Forwarded-Proto`.
- A number that cannot be read in an environment variable gives an error message instead of a traceback.

## [0.4.1] - 2026-12-25

### Added
- `foreman confirm <run> retry` sends a write that a crash stopped before it went out. `no` could only skip it. Refused while the run is still executing.
- The dashboard shows writes that a crash cut off and lets you settle them.
- `foreman demo --public` hosts the demo as a website, with a private copy for each visitor. The demo now includes a write cut off by a crash.
- `bench/crash.py` kills an agent at random moments and compares Foreman with restarting and with checkpoints.
- `docs/DESIGN.md`: the main design choices, their costs and the known limits.

## [0.4.0] - 2026-12-25

### Added
- The MCP server speaks protocol 2026-07-28 (no handshake or sessions, `server/discover`) over stdio and HTTP. Older clients work as before. `foreman proxy` still speaks the version of the server it wraps.
- `foreman_run_result` MCP tool. A client told "pending approval" can now find out what happened.
- `foreman prune --days N [--dry-run]` deletes old finished runs and stale cache entries. Runs waiting for a person, the cost log and memory are kept.
- `foreman watch` also sends alerts to a Slack-compatible webhook when `FOREMAN_NOTIFY_WEBHOOK` is set.
- `FOREMAN_REPOS` and `FOREMAN_KB_PATH` override the paths in `config.toml`, for containers.
- Keyword search on Postgres. Memory search only used vectors there, so it found nothing without an embedding key. Existing indexes are upgraded in place; needs Postgres 12 or newer.

### Changed
- **Behaviour change:** `browse_*` tools ask for approval unless the host is listed in `browse_domains` in `policy.toml`. A manipulated agent could otherwise send private text out inside a URL. `"browse_*" = "allow"` under `[tools]` restores the old behaviour.
- `browse_*` tools no longer follow a redirect to another site. They return the new URL, and opening it is a separate call that the policy checks.
- Vector search is about four times faster on Python 3.12 and newer, and twice as fast on 3.11.
- The MCP HTTP server runs requests in parallel, up to 8 tool calls at once, each on its own database connection. One slow tool used to block every session.
- The CLI prints one line instead of a traceback for unknown ids, approvals already decided, broken `config.toml` or `policy.toml`, a missing `--file`, and an unreachable Postgres.

### Security
- An OIDC sign-in can only be finished in the browser that started it. A callback link could sign someone in to the attacker's account.
- `arg_rules` are now enforced for `foreman ask`, `foreman do` and queued runs. Only MCP calls checked them before.
- Argument rules look at the whole value. Text past the first 1000 characters used to be ignored, so padding bypassed a rule.
- A blank `mcp_token` file no longer turns authentication off; a new token is generated.
- `/api/summary` shows a signed-in user only their own spend, latency and evals.
- Tool output can no longer close its `<tool_output untrusted>` fence.
- Secret redaction covers JSON (`"password": "..."`), and `mcp-serve` no longer prints the database password when the database is down.

### Fixed
- The Docker `real` profile can use your repos, notes, `gh` and the browser. Its image had neither tool, and the paths in `config.toml` did not exist in the container.
- Requests a provider refuses (HTTP 400, 413, 422) no longer block that provider for 60 seconds.
- LLM cost uses the amount the provider reports. With `FOREMAN_OPENROUTER_MODEL` set, it was calculated with gpt-4o-mini's prices.
- `foreman proxy` tells the user to run `foreman approve <n>`. The `--resume` it suggested before is an error for proxied calls.
- A finished write no longer runs again when `policy.toml` changes, or a tool becomes unavailable, while its run waits for another approval. Such a run now resumes normally. A pending approval still needs an answer after its tool is set to `allow`; setting it to `deny` closes the approval.
- Queued runs longer than 60s were handed to a second worker while still running, and on Postgres two workers could claim the same run.
- Two people deciding the same approval at once: the second now gets an error instead of overwriting the first.
- A multi-agent plan stops with `needs_attention` when a specialist's write was cut off by a crash. It used to record a failed step and finish, so `foreman confirm` had no effect. `confirm` only settles writes, not LLM or child-run steps.
- The LLM gateway falls back to the next provider on dropped connections and null replies.
- Memory indexing no longer holds the database write lock during embedding calls. A failing embedding API falls back to BM25, and missing vectors are filled in by a later index.
- Memory works on Postgres (vector search); every command that builds the tool list crashed there.
- `foreman mcp-serve` stops on Ctrl+C on Windows, and `foreman mcp --http` runs one accept loop instead of two.
- The stdio MCP server and the proxy answer malformed messages instead of exiting, and accept batches. The proxy no longer uses one database connection from two threads at once.
- PR diffs count changed lines that start with `--` or `++`, and show paths with spaces. `gh_ci_failures` reports timed-out, cancelled and startup failures.
- A standup that fails is retried on the next cycle instead of being skipped for the day.
- `foreman eval --agent X` no longer reports the other agents as regressions, accepts `plan`, and refuses to overwrite the full baseline.
- Dashboard: failed approvals show the reason, bad requests get a 400, and scripts are revalidated after an upgrade.
- Connections that open memory while its index is first being created no longer drop each other's tables.
- Processes that start together on an empty Postgres database no longer fail while creating the tables, and parallel `browse_screenshot` calls no longer share a file name.
- An expired MCP session gets its 404 reliably. The connection could be reset first, so clients did not know to start a new session.
- Install hints name `foreman-ai`; `foreman` on PyPI is a different project.

## [0.3.0] - 2026-12-12

### Added
- **Shared MCP HTTP server** (`foreman mcp-serve`) — runs one server per machine, all sessions connect via HTTP instead of spawning separate stdio processes
- Per-install bearer token generation (stored in `~/.foreman/mcp_token`, Windows: `%USERPROFILE%\.foreman\mcp_token`)
- Windows Task Scheduler integration (`foreman mcp-serve install-startup` / `uninstall-startup`) for auto-start at logon
- Idempotent port checking with server verification via `/healthz`
- Pagination support for approvals (`limit`/`offset` parameters, max 200)
- `FOREMAN_MCP_PORT` environment variable for container deployments
- CLAUDE.md documenting middleware stack, shared services, and conventions
- Comprehensive test suite for shared server (14 new tests: concurrent clients, bad token/host/origin rejection, stdio compatibility, approval flow, SSE stream, healthz, session management, batch requests, oversized body rejection)

### Changed
- Refactored MCP extra tools (`foreman_standup`, `foreman_approvals`) into shared helper `_make_mcp_extra_tools()` in `commands/common.py`
- Renamed internal SQLite lock from `lock` to `db_lock` for clarity
- `Runtime.pending_approvals()` now accepts `limit` and `offset` parameters
- `Config.mcp_port` now reads from `FOREMAN_MCP_PORT` env var (default 8766)
- Foreground HTTP server mode with graceful shutdown (`serve_http(foreground=True)`)
- Token file permissions: Unix `chmod 600`, Windows `icacls` ACLs via `getpass.getuser()`

### Security
- Fixed command injection risk in Windows Task Scheduler command construction (uses `shlex.quote()`)
- Windows token file now restricted to current user via `icacls` (was best-effort `chmod` only)
- Port check now verifies it's actually a Foreman server before exiting idempotently

### Fixed
- Foreground server shutdown race condition (conditional `server_close()` call)
- `wait_for_port()` now handles `socket.timeout` and `InterruptedError`
- `Config.get_or_create_mcp_token()` uses `getpass.getuser()` instead of `USERNAME` env var

## [0.3.1] - 2026-12-12

### Changed
- **Package renamed** from `foreman` to `foreman-ai` (name conflict on PyPI)

## [0.2.0] - 2026-12-11

### Added
- MIT License (LICENSE)
- SECURITY.md with vulnerability reporting process
- ReDoS protection for regex argument rules in policy engine
- Secret redaction enhancements:
  - OpenAI API keys (`sk-...`)
  - GitHub tokens (`ghp_`, `gho_`, `github_pat_`)
  - AWS access key IDs (`AKIA...`)
  - JWT tokens
  - Database URLs with passwords (`postgresql://user:pass@host`)
  - Query string tokens (`?access_token=`, `?api_key=`, `?token=`)
- .gitattributes to prevent UTF-8 BOM issues
- Dependabot configuration for pip and GitHub Actions
- CodeQL workflow for static analysis
- Ruff and mypy configuration in pyproject.toml
- CI lint job with ruff and mypy checks

### Changed
- Improved `redact_secrets()` to avoid over-redacting prose (e.g., "token expired")
- Pre-compiled regex patterns in `ArgRule` for performance
- Input length limiting (1000 chars) for regex matching to prevent ReDoS
- CI workflow now includes a dedicated lint job

### Fixed
- Stripped UTF-8 BOM from 6 Python files
- Policy validation now rejects catastrophic regex patterns like `(a+)+` and `(a*)*`

### Security
- Regex argument rules are now protected against ReDoS attacks
- Secret redaction covers more common credential formats
- All entry points validated for fail-closed behavior on malformed policy.toml (B5)

## [0.1.0] - 2026-12-05

### Added
- Initial release
- Durable, journaled and replayable runs
- Approval gate for risky actions
- MCP server (stdio and HTTP)
- MCP safety proxy
- Live dashboard
- Hybrid memory (BM25 + vectors)
- Multi-agent plans
- OIDC auth with scoped tokens
- CI-gated evals
- Zero runtime dependencies
