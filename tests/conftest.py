"""Keep the developer's own Foreman settings out of the test run.

Several tests start a real `foreman` process that inherits the environment. A shell that
exports FOREMAN_MCP_TOKEN (needed to use the shared MCP server) made those servers demand
a token the test never sends.
"""

import pytest


@pytest.fixture(autouse=True)
def _no_ambient_foreman_settings(monkeypatch):
    for key in (
        "FOREMAN_MCP_TOKEN",
        "FOREMAN_DB_URL",
        "FOREMAN_ALLOWED_HOSTS",
        "FOREMAN_MCP_PORT",
        "FOREMAN_REPOS",
        "FOREMAN_KB_PATH",
        "FOREMAN_NOTIFY_WEBHOOK",
    ):
        monkeypatch.delenv(key, raising=False)
