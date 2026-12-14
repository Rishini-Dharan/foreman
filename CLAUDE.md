# Foreman — CLAUDE.md

Project-specific conventions, middleware, and shared services for IdeaBoxAI Foreman.

---

## Middleware Stack

These are the registered middleware/services that should be used instead of reimplementing:

### 1. Auth Middleware (`foreman.auth`)
- **OIDC**: Authorization-code + PKCE flow, RS256 ID-token verification via JWKS
- **API Tokens**: `fm_...` tokens, salted PBKDF2-HMAC-SHA256 hashes, scoped (`read`, `run`, `approve`)
- **Sessions**: HttpOnly cookies, 12h TTL, CSRF protection via `X-Foreman-Token` header
- **Usage**: Import `AuthStore` and `OIDC` from `foreman.auth`; never implement custom auth

### 2. Rate Limiting
- **Dashboard**: Built into `dashboard.App` — per-IP limits on login/token endpoints
- **MCP Server**: Host allowlist + Origin validation + bearer token (see `mcp_server.py`)
- **Usage**: Don't add custom rate limiting; use existing guards

### 3. Tenant Resolution
- **Single-user default**: No tenant isolation needed unless OIDC configured
- **Multi-user**: Runs scoped by `owner` (user `sub`) via API tokens
- **Usage**: Use `owner` parameter in `pending_approvals(owner)`, `Runtime` methods

### 4. Credit Deduction / Billing
- **Stripe**: Webhook handler in `dashboard.py` validates signatures
- **Internal credits**: Tracked via `llm_calls` table, `cost_usd` column
- **Usage**: Use `Gateway` for LLM calls (auto-logs cost); don't call Stripe directly

### 5. Observability (Langfuse)
- **Tracing**: `Gateway` auto-traces LLM calls to Langfuse when configured
- **Spans**: Each run/step creates traces; use `Runtime` for durable run journaling
- **Usage**: Never call Langfuse SDK directly; go through `Gateway` and `Runtime`

---

## Shared Services (Use These, Don't Reimplement)

| Service | Module | Purpose |
|---------|--------|---------|
| LLM Gateway | `foreman.gateway.Gateway` | Provider fallback, retries, circuit breaker, cache, cost logging |
| Durable Runtime | `foreman.runtime.Runtime` | Journaled steps, replay, approvals, leases, heartbeats |
| Config | `foreman.config.load()` | TOML + env vars, `FOREMAN_HOME` support |
| Database | `foreman.db.connect_db()` | SQLite (WAL) or Postgres via shim |
| Store | `foreman.store.Store` | LLM log, cache, runs, alerts |
| Connectors | `foreman.connectors.build()` | Git, GitHub, Jira, KB, Browser — unified interface |
| Policy | `foreman.policy.load()` | Allow/ask/deny per tool with prefix patterns |
| MCP Server | `foreman.mcp_server.Server` | Stdio + Streamable HTTP (2025-06-18) |
| Auth Store | `foreman.auth.AuthStore` | Users, sessions, API tokens |
| Dashboard | `foreman.dashboard.App` | SSE live updates, approvals UI, charts |

---

## Conventions

### Error Handling
- Wrap external calls (API, DB, LLM) in try/except
- Return structured error responses, never crash
- Use `foreman.errors` (if exists) or standard exceptions

### Type Safety
- Pydantic v2 models for all request/response objects
- Type hints on all function signatures
- No raw `dict` where typed model exists

### Security
- **No raw SQL**: Use parameterized queries (already enforced)
- **No prompt injection**: User input wrapped as `<tool_output untrusted>`
- **No path traversal**: Validate file paths against allowed roots
- **No secrets in logs**: Tokens/keys never logged
- **Host allowlist**: All HTTP endpoints validate `Host` header

### Pagination
- List endpoints: `limit` (default 50, max 200) + `offset`
- Chat history: Trimmed to `MAX_CHAT_HISTORY_TOKENS`
- Vector search: `top_k` cap

### Wrappers (Always Use)
| Instead of | Use |
|------------|-----|
| `httpx`/`requests` | `Gateway` (for LLM) or stdlib `urllib` |
| `openai`/`anthropic` SDK | `Gateway` |
| Raw SQL | `Store` / `Runtime` methods |
| Direct Langfuse calls | `Gateway` + `Runtime` tracing |
| Direct Stripe calls | Dashboard webhook handler |

### DRY / Utilities
- Common helpers in `foreman.commands.common`
- MCP extra tools: `_make_mcp_extra_tools()`
- Standup: `_standup_text()`
- Config: `Config.get_or_create_mcp_token()`

---

## MCP Server (Streamable HTTP, 2025-06-18)

### Endpoints
- `POST /mcp` — JSON-RPC requests/notifications/batches
- `GET /mcp` — SSE stream (server→client)
- `DELETE /mcp` — Terminate session
- `GET /healthz` — Health check

### Security
- Host header allowlist (anti-DNS-rebinding)
- Origin validation
- Bearer token (constant-time compare)
- Session IDs via `Mcp-Session-Id` header

### Shared Server Mode
```bash
foreman mcp-serve              # Foreground, generates token on first run
foreman mcp-serve install-startup  # Windows Task Scheduler at logon
```
Token stored at `$FOREMAN_HOME/mcp_token` (Windows: `%USERPROFILE%\.foreman\mcp_token`)

---

## Testing

```bash
pytest -q                    # Full suite (349 tests)
pytest tests/test_mcp_shared.py -v  # Shared MCP server tests
foreman eval                 # Eval gate (offline, no API key)
```

Coverage target: ≥80% (enforced in CI)

---

## Adding New Features

1. **Check CLAUDE.md first** — is there existing middleware/service?
2. **Use shared services** — don't reimplement Gateway, Runtime, Auth, etc.
3. **Follow conventions** — error handling, types, security, pagination
4. **Add tests** — new test functions, not modifying existing ones
5. **Update docs** — README.md for user-facing changes