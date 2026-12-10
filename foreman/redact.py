"""Shared secret redaction for logs/audit output."""

from __future__ import annotations

import re


def redact_secrets(text: str) -> str:
    out = text
    out = re.sub(r"(?i)\b(authorization\s*[:=]\s*bearer\s+)[^\s\"']+", r"\1[REDACTED]", out)
    out = re.sub(r"(?i)\b(bearer\s+)[A-Za-z0-9\-._~+/]+=*", r"\1[REDACTED]", out)
    out = re.sub(
        r"(?i)\b(api[_-]?key|token|secret|password|passwd|pwd)(\s*[:=]\s*)([\"']?)([^\"'\s,}]+)([\"']?)",
        lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}[REDACTED]{m.group(5)}",
        out,
    )
    return out
