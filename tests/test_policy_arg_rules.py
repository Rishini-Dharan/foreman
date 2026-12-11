from foreman import policy as pol
from foreman.events import Tool


def test_arg_rules_can_deny_or_escalate_to_ask():
    p = pol.Policy(
        default_read="allow",
        default_write="allow",
        arg_rules=[
            {
                "tool": "git_push",
                "key": "branch",
                "kind": "regex",
                "pattern": r"^(main|master)$",
                "decision": "deny",
            },
            {
                "tool": "deploy_*",
                "key": "env",
                "kind": "substring",
                "pattern": "prod",
                "decision": "ask",
            },
        ],
    )
    t = Tool("git_push", "push", {"type": "object"}, lambda: None, writes=True)
    assert p.decide(t, {"branch": "main"}) == "deny"
    assert p.decide(t, {"branch": "feature/x"}) == "allow"
    assert p.decide_call("deploy_service", True, {"env": "prod-us"}) == "ask"
    assert p.decide_call("deploy_service", True, {"env": "staging"}) == "allow"
    # no args => base decision
    assert p.decide(t) == "allow"


def test_arg_rules_backward_compatible_loading(tmp_path):
    policy_file = tmp_path / "policy.toml"
    policy_file.write_text(
        'default_read = "allow"\n'
        'default_write = "ask"\n'
        "[tools]\n"
        'kb_save = "allow"\n'
        "\n"
        "[[arg_rules]]\n"
        'tool = "shell_run"\n'
        'key = "cmd"\n'
        'kind = "substring"\n'
        'pattern = "rm -rf"\n'
        'decision = "deny"\n',
        encoding="utf-8",
    )
    p = pol.load(policy_file)
    assert p.decide_call("kb_save", True) == "allow"
    assert p.decide_call("shell_run", True, {"cmd": "rm -rf /"}) == "deny"
    assert p.decide_call("shell_run", True, {"cmd": "echo hi"}) == "ask"
