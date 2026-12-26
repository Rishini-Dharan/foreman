# Security Policy

## Supported Versions

| Version | Supported          |
| ------- | ------------------ |
| 0.4.x   | :white_check_mark: |
| < 0.4   | :x:                |

## Reporting a Vulnerability

We take security vulnerabilities seriously. Foreman is a security gate for AI agents, so we prioritize fixing issues that could undermine its safety guarantees.

**Please report vulnerabilities privately via GitHub Security Advisories:**

1. Go to the [Security tab](https://github.com/Rishini-Dharan/foreman/security) of this repository.
2. Click **"Report a vulnerability"**.
3. Fill in the details and submit.

Alternatively, you can email **rishini443@gmail.com** with the subject line `[SECURITY] Foreman vulnerability`.

### What to include

- A description of the vulnerability and its impact
- Steps to reproduce (or a proof-of-concept)
- The version(s) affected
- Any suggested fix or mitigation

### Response timeline

- **Acknowledgment:** Within 2 business days
- **Initial assessment:** Within 5 business days
- **Fix timeline:** Depends on severity; we aim to patch Critical/High within 7 days, Medium within 30 days

## Security Model (Summary)

Foreman's security architecture includes:

- **Strict CSP:** `script-src 'self'` on the dashboard — no inline scripts, no `eval`
- **Host-header allow-listing:** Protects against DNS rebinding
- **Constant-time token comparison:** `secrets.compare_digest` on byte strings
- **CSRF protection:** Every write needs a token in a request header; a cookie alone can only read
- **Scoped, hashed tokens:** PBKDF2 with bounded iteration count; scopes limit blast radius
- **Approval binding:** Each approval is tied to a SHA-256 digest of the exact tool call
- **Secret redaction:** Shared `redact_secrets()` for audit logs (continuously improved)
- **Zero runtime dependencies:** Minimal supply-chain surface

## Out of Scope

- Issues in third-party services (GitHub, Jira, OpenRouter, etc.) — report to those vendors
- Social engineering or phishing — not a code vulnerability
- Vulnerabilities in dependencies that don't affect Foreman's code paths

## Acknowledgments

We credit reporters who follow coordinated disclosure. If you prefer anonymity, let us know.