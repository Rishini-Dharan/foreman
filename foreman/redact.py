"""Shared secret redaction for logs/audit output."""

from __future__ import annotations

import re

# Patterns that must NOT be followed by a word boundary
# (to avoid redacting prose like "token expired").
# We require a separator (=, :, space) or be at end of string after the secret.
_PATTERNS = [
    # OpenAI API keys
    r"sk-[A-Za-z0-9_\-]{20,}",
    # GitHub tokens (classic PAT, fine-grained, OAuth, GitHub App)
    r"gh[pousr]_[A-Za-z0-9]{30,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    # Groq, Google, GitLab and Slack keys
    r"gsk_[A-Za-z0-9]{20,}",
    r"AIza[0-9A-Za-z_\-]{35}",
    r"glpat-[A-Za-z0-9_\-]{20,}",
    r"xox[a-z]-[A-Za-z0-9\-]{10,}",
    # Foreman's own API tokens
    r"fm_[0-9a-f]{12}\.[A-Za-z0-9_\-]{20,}",
    # AWS access key IDs
    r"AKIA[0-9A-Z]{16}",
    # JWTs (three base64url parts separated by dots)
    r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+",
]


def _redact_kv(out: str) -> str:
    """
    Redact key=value, key: value, and key value (whitespace) patterns.
    For whitespace separator, require the value to look like a secret (min length + entropy).
    """

    def repl(m: re.Match[str]) -> str:
        key, sep, quote, secret, end_quote = (
            m.group(1),
            m.group(2),
            m.group(3),
            m.group(4),
            m.group(5),
        )
        if sep[0] in "\"'" and not quote:  # JSON number/null: quote it so the JSON stays valid
            quote = end_quote = sep[0]
        # Check if separator is whitespace (not = or :)
        is_whitespace_sep = sep.strip() == "" and not any(c in sep for c in "=:")
        if is_whitespace_sep and secret.isalpha():
            return m.group(0)  # don't redact prose like "token expired"
        return f"{key}{sep}{quote}[REDACTED]{end_quote}"

    return str(
        re.sub(
            r"(?i)(?<![^\W_])(api[_-]?key|token|secret(?:[_-]access[_-]key)?|password|passwd|pwd)"
            r"([\"']?\s*[:=]\s*|\s+)([\"']?)(?![{\[])([^\"'\s,}]+)([\"']?)",
            repl,
            out,
        )
    )


def redact_secrets(text: str) -> str:
    out = text
    # Authorization: Bearer <token>
    out = str(re.sub(r"(?i)\b(authorization\s*[:=]\s*bearer\s+)[^\s\"']+", r"\1[REDACTED]", out))
    out = str(
        re.sub(
            r"(?i)\b(authorization[\"']?\s*[:=]\s*[\"']?basic\s+)[^\s\"',}]+", r"\1[REDACTED]", out
        )
    )
    # Bearer <token> (standalone)
    out = str(re.sub(r"(?i)\b(bearer\s+)[A-Za-z0-9\-._~+/]+=*", r"\1[REDACTED]", out))
    # api_key, token, secret, password with =, :, or whitespace separator
    out = _redact_kv(out)
    # URL userinfo: //user:pass@host -> //user:[REDACTED]@host
    out = str(re.sub(r"(?i)(://[^/\s:@]+:)[^@\s]+(@)", r"\1[REDACTED]\2", out))
    # Query string tokens: ?access_token=..., ?api_key=..., ?token=...
    out = str(re.sub(r"(?i)([?&](?:access_token|api_key|token)=)[^&\s]+", r"\1[REDACTED]", out))
    # Explicit secret patterns (no separator required)
    for pattern in _PATTERNS:
        out = str(re.sub(pattern, "[REDACTED]", out))
    return out
