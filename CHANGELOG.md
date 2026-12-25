# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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
