import json
from types import SimpleNamespace

from foreman.connectors.github import GitHubConnector
from foreman.shaping import error_excerpt, shape_diff


def diff_file(path, n_add, n_del, pad=0):
    body = "\n".join(["+added"] * n_add + ["-removed"] * n_del + [" ctx" * pad])
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n{body}\n"


def test_shape_diff_counts_every_file_even_when_hunks_are_cut():
    d = "".join(diff_file(f"src/f{i}.py", 3, 1, pad=400) for i in range(40))
    out = shape_diff(d, budget=5000)
    assert out.startswith("40 files changed, +120 -40")
    assert all(f"src/f{i}.py  +3 -1" in out for i in range(40))  # exact, despite budget
    assert "hunks omitted for" in out and len(out) < 9000
    assert len(d[:15000].split("diff --git")) - 1 < 40  # old truncation lost files


def test_shape_diff_passthrough_for_non_diff():
    assert shape_diff("not a diff", 100) == "not a diff"


def test_error_excerpt_finds_cause_not_cascade():
    log = "\n".join(
        ["setup ok"] * 300
        + ["E   AssertionError: charge created twice"]
        + [f"cleanup step {i}: removing temporary fixture directory" for i in range(300)]
        + ["Process completed with exit code 1"]
    )
    out = error_excerpt(log)
    assert "first error (line 301)" in out and "charge created twice" in out
    assert out.rstrip().endswith("Process completed with exit code 1")
    assert "AssertionError" not in log[-6000:]  # old tail missed the cause


def fake_gh(view, checks=None, logs=""):
    def run(args, **kw):
        if args[1:3] == ["pr", "view"]:
            out = json.dumps(view)
        elif args[1:3] == ["pr", "checks"]:
            out = json.dumps(checks or [])
        elif args[1:3] == ["run", "view"]:
            out = logs
        else:
            out = ""
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    return run


VIEW = {
    "title": "Fix webhook",
    "state": "OPEN",
    "isDraft": False,
    "mergeable": "MERGEABLE",
    "reviewDecision": "REVIEW_REQUIRED",
    "changedFiles": 2,
    "additions": 10,
    "deletions": 3,
    "baseRefName": "main",
    "headRefName": "fix",
    "files": [
        {"path": "a.py", "additions": 8, "deletions": 1},
        {"path": "b.py", "additions": 2, "deletions": 2},
    ],
    "statusCheckRollup": [
        {"name": "lint", "conclusion": "SUCCESS"},
        {"name": "test", "conclusion": "FAILURE"},
        {"context": "vercel", "state": "PENDING"},
    ],
}


def test_pr_status_one_call_summary_with_failure_details():
    gh = GitHubConnector(
        run=fake_gh(
            VIEW,
            [
                {
                    "name": "test",
                    "state": "FAILURE",
                    "link": "https://github.com/o/r/actions/runs/9/job/1",
                }
            ],
            "ok\nE   AssertionError: boom\nmore",
        ),
        which=lambda _: "gh",
    )
    out = gh.pr_status("https://github.com/o/r/pull/5")
    assert "state: OPEN | mergeable: MERGEABLE | review: REVIEW_REQUIRED" in out
    assert "checks: failing (1 passing, 1 failing, 1 pending, 0 skipped)" in out
    assert "files changed: 2 (+10 -3)" in out and "a.py  +8 -1" in out
    assert "AssertionError: boom" in out


def test_pr_status_no_checks_and_tool_listing():
    view = {**VIEW, "statusCheckRollup": []}
    gh = GitHubConnector(run=fake_gh(view), which=lambda _: "gh")
    assert "checks: none (0 passing" in gh.pr_status("u")
    names = [t.name for t in gh.tools()]
    assert names[0] == "gh_pr_status"
    assert "gh_pr_status" not in [
        t.name for t in GitHubConnector(shaped=False, which=lambda _: "gh").tools()
    ]
