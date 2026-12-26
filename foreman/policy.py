"""Per-tool policy: allow | ask | deny.

$FOREMAN_HOME/policy.toml:

    default_read  = "allow"
    default_write = "ask"
    [tools]
    kb_save       = "allow"     # I trust it to write notes
    gh_pr_comment = "ask"
    jira_comment  = "deny"      # never from an agent

Patterns: exact name, or prefix ending in "*" ("gh_*"). Exact beats prefix; longer prefix wins.

Opening a web page sends its URL to that server, and a manipulated agent could put private
text in it. So browse_* tools ask first, except for the hosts listed here. An entry for them
under [tools] overrides this. A redirect to another site is not followed; the agent has to ask
for the new URL. A listed page can still load images, scripts and frames from anywhere.

    browse_domains = ["docs.python.org", "*.example.com"]   # "*." covers subdomains only

People who sign in (see "Multi-user auth" in the README) work with the operator's accounts and
notes. Give them fewer tools; the stricter rule wins, and the operator (`owner` in
config.toml) is not affected:

    [user_tools]
    "*" = "deny"
    "gh_pr_*" = "allow"

Optional argument-level rules (backward-compatible):

    [[arg_rules]]
    tool = "git_push"          # exact name or prefix pattern like "git_*"
    key = "branch"             # top-level argument key
    kind = "regex"             # "regex" or "substring" (default: substring)
    pattern = "^(main|master)$"
    decision = "deny"          # "deny" or "ask"
"""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

from .errors import BadFile
from .events import Tool

ALLOW, ASK, DENY = "allow", "ask", "deny"
_VALID = {ALLOW, ASK, DENY}

# ReDoS protection: reject risky patterns and cap evaluation time. The value itself is never
# truncated: a rule that only saw a prefix could be bypassed by padding the argument.
_MAX_REGEX_PATTERN_LEN = 256
_REGEX_TIMEOUT_S = 2.0  # seconds, including the start of the Python process
_INLINE_VALUE_LEN = 4096  # one repeat over this much text takes milliseconds at worst
# Simple heuristic: detect nested quantifiers like (a+)+, (a*)*, (a?)+
_NESTED_QUANTIFIER_RE = re.compile(r"\([^)]*[+*]\)[+*]")
# Broad nested/repeated-group guard: ( ... <quantified> ... ) followed by quantifier
_REPEATED_GROUP_RE = re.compile(r"\((?:[^()\\]|\\.)+[+*?](?:[^()\\]|\\.)*\)[+*{]")
# Alternation inside a repeated group can also backtrack catastrophically, e.g. (a|aa)+
_ALTERNATION_GROUP_RE = re.compile(r"\((?:[^()\\]|\\.)*\|(?:[^()\\]|\\.)*\)[+*{]")


def _regex_search_with_timeout(
    pattern: str, value: str, timeout_s: float = _REGEX_TIMEOUT_S
) -> bool:
    """Run regex in a subprocess so catastrophic backtracking can be killed."""
    # The value travels on stdin: argv has a length limit and cannot carry a null byte.
    code = (
        "import re,sys; v=sys.stdin.buffer.read().decode('utf-8','surrogatepass'); "
        "sys.exit(0 if re.search(sys.argv[1],v) else 1)"
    )
    try:
        r = subprocess.run(
            [sys.executable, "-I", "-S", "-c", code, pattern],
            input=value.encode("utf-8", "surrogatepass"),
            capture_output=True,
            timeout=timeout_s,
        )
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return True  # fail closed
    # rc 0 = matched, rc 1 = no match, anything else = fail closed
    return r.returncode != 1


def _runs_inline(pattern: str, value: str) -> bool:
    """Backtracking needs several repeats, so a pattern with at most one is safe to run here.
    Starting a Python process costs about 100 ms, and most rules look like `^(main|master)$`."""
    bare = re.sub(r"\\.", "x", pattern)
    bare = re.sub(r"\[\^?\]?[^\]]*\]", "x", bare)
    repeats = len(re.findall(r"[+*?{]", bare.replace("(?", "(")))
    return repeats == 0 or (repeats == 1 and len(value) <= _INLINE_VALUE_LEN)


def _validate_regex_pattern(pattern: str) -> None:
    """Validate regex pattern for ReDoS risk. Raises ValueError if pattern is dangerous."""
    if len(pattern) > _MAX_REGEX_PATTERN_LEN:
        raise ValueError(f"Regex pattern too long ({len(pattern)} > {_MAX_REGEX_PATTERN_LEN})")
    # Reject nested/repeated quantifiers and alternation inside repeated groups.
    if (
        _NESTED_QUANTIFIER_RE.search(pattern)
        or _REPEATED_GROUP_RE.search(pattern)
        or _ALTERNATION_GROUP_RE.search(pattern)
    ):
        raise ValueError(
            "Regex pattern contains nested/repeated quantifiers "
            f"(catastrophic backtracking risk): {pattern!r}"
        )
    # Basic compile check
    try:
        re.compile(pattern)
    except re.error as e:
        raise ValueError(f"Invalid regex pattern: {e}") from e


_DOMAIN_RE = re.compile(r"(\*\.)?[a-z0-9_-]+(\.[a-z0-9_-]+)*")


def _url_host(url: object) -> str | None:
    """The host a browser would open, or None when parsers could disagree about it."""
    if not isinstance(url, str) or not re.fullmatch(r"[!-~]+", url) or "\\" in url:
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return None
    return host.removesuffix(".") if host and parts.scheme in ("http", "https") else None


@dataclass
class ArgRule:
    tool: str
    key: str
    pattern: str
    decision: str
    kind: str = "substring"
    _compiled: re.Pattern | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.decision not in {ASK, DENY}:
            raise ValueError(f"arg rule decision must be ask|deny, got {self.decision!r}")
        if self.kind not in {"substring", "regex"}:
            raise ValueError(f"arg rule kind must be substring|regex, got {self.kind!r}")
        if self.kind == "regex":
            _validate_regex_pattern(self.pattern)
            self._compiled = re.compile(self.pattern)

    def matches(self, tool_name: str, args: dict | None) -> bool:
        if not _tool_match(self.tool, tool_name):
            return False
        if not isinstance(args, dict) or self.key not in args:
            return False
        value = args[self.key]
        if not isinstance(value, str):
            value = str(value)
        if self.kind == "regex":
            if self._compiled is not None and _runs_inline(self.pattern, value):
                return self._compiled.search(value) is not None
            return _regex_search_with_timeout(self.pattern, value)
        return self.pattern in value


@dataclass
class Policy:
    default_read: str = ALLOW
    default_write: str = ASK
    tools: dict[str, str] = field(default_factory=dict)
    arg_rules: list[ArgRule] = field(default_factory=list)
    browse_domains: list[str] = field(default_factory=list)
    # Extra limits for signed-in users other than the operator, whose accounts the tools use.
    user_tools: dict[str, str] = field(default_factory=dict)
    operator: str = ""  # `owner` in config.toml
    limits: dict[str, str] = field(default_factory=dict)  # `user_tools` in force; see for_owner

    def __post_init__(self) -> None:
        if not isinstance(self.browse_domains, list):
            raise ValueError("browse_domains must be a list of host names")
        for d in self.browse_domains:
            if not isinstance(d, str) or not _DOMAIN_RE.fullmatch(d.lower()):
                raise ValueError(f"browse_domains: {d!r} is not a host name or '*.' + host name")
        self.browse_domains = [d.lower() for d in self.browse_domains]
        for k, v in [
            ("default_read", self.default_read),
            ("default_write", self.default_write),
            *self.tools.items(),
            *self.user_tools.items(),
        ]:
            if v not in _VALID:
                raise ValueError(f"policy {k!r}: {v!r} is not one of {sorted(_VALID)}")
        normalized = []
        for r in self.arg_rules:
            if isinstance(r, dict):
                r = ArgRule(**r)
            normalized.append(r)
        self.arg_rules = normalized

    def for_owner(self, owner: str | None) -> Policy:
        """The policy for calls of this run owner (None = the person at this computer)."""
        if owner is None or owner == self.operator or not self.user_tools:
            return self
        return replace(self, limits=self.user_tools)

    def limit(self, name: str) -> str:
        """What `user_tools` allows for this tool; `allow` when it does not apply."""
        return _rule_for(self.limits, name) or ALLOW

    def decide(self, tool: Tool, args: dict | None = None) -> str:
        base = self._base_decide(tool.name, tool.writes)
        if (
            tool.egress
            and args is not None
            and base == ALLOW
            and not any(_tool_match(p, tool.name) for p in self.tools)
            and not (isinstance(args, dict) and self._listed(args.get(tool.egress)))
        ):
            base = ASK
        return self._strictest(tool.name, self._apply_arg_rules(tool.name, base, args))

    def decide_call(self, name: str, writes: bool, args: dict | None = None) -> str:
        base = self._base_decide(name, writes)
        return self._strictest(name, self._apply_arg_rules(name, base, args))

    def _strictest(self, name: str, decision: str) -> str:
        return max(decision, self.limit(name), key=(ALLOW, ASK, DENY).index)

    def unmatched(self, names: list[str]) -> list[str]:
        """Rules that apply to none of these tools: a typo, or a connector that is off."""
        rules = [*self.tools, *self.user_tools, *(r.tool for r in self.arg_rules)]
        return [p for p in dict.fromkeys(rules) if not any(_tool_match(p, n) for n in names)]

    def _listed(self, url: object) -> bool:
        host = _url_host(url)
        return host is not None and any(
            host.endswith(d[1:]) if d.startswith("*.") else host == d for d in self.browse_domains
        )

    def _base_decide(self, name: str, writes: bool) -> str:
        return _rule_for(self.tools, name) or (self.default_write if writes else self.default_read)

    def _apply_arg_rules(self, name: str, base: str, args: dict | None) -> str:
        if args is None or not self.arg_rules:
            return base
        decision = base
        for rule in self.arg_rules:
            if rule.matches(name, args):
                if rule.decision == DENY:
                    return DENY
                if rule.decision == ASK and decision == ALLOW:
                    decision = ASK
        return decision


def _rule_for(rules: dict[str, str], name: str) -> str | None:
    """The exact rule for a tool, else the longest matching prefix rule."""
    if name in rules:
        return rules[name]
    prefixes = [p for p in rules if p.endswith("*") and name.startswith(p[:-1])]
    return rules[max(prefixes, key=len)] if prefixes else None


def _tool_match(pattern: str, name: str) -> bool:
    if pattern == name:
        return True
    return pattern.endswith("*") and name.startswith(pattern[:-1])


def load(path: Path) -> Policy:
    if not path.exists():
        return Policy()
    try:
        return _parse(path)
    except (ValueError, TypeError) as e:  # bad TOML, a bad value, or an unknown rule key
        raise BadFile(f"{path}: {e}") from e


def _parse(path: Path) -> Policy:
    parsed = tomllib.loads(path.read_text(encoding="utf-8"))
    known = ("default_read", "default_write", "tools", "arg_rules", "browse_domains", "user_tools")
    if unknown := [k for k in parsed if k not in known]:
        # Ignoring it would leave a tool allowed that the user believes is denied.
        raise ValueError(f"unknown key {unknown[0]!r}; expected one of: {', '.join(known)}")
    arg_rules = [ArgRule(**r) for r in parsed.get("arg_rules", [])]
    return Policy(
        parsed.get("default_read", ALLOW),
        parsed.get("default_write", ASK),
        dict(parsed.get("tools", {})),
        arg_rules,
        parsed.get("browse_domains", []),
        dict(parsed.get("user_tools", {})),
    )
