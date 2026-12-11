# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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