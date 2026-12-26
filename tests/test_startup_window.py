"""The Windows logon task: closing a window must not be able to end the server."""

from xml.etree import ElementTree

from foreman.commands.mcp_serve import _task_xml


def test_the_logon_task_runs_without_a_window():
    exe = r"C:\Program Files\Python312\python.exe"
    xml = _task_xml([exe, "-m", "foreman.cli", "mcp-serve", "--port", "9123"])
    task = ElementTree.fromstring(xml.partition("?>")[2])
    text = {e.tag.rpartition("}")[2]: e.text for e in task.iter()}
    assert text["Command"] == r"%SystemRoot%\System32\conhost.exe"
    assert text["Arguments"] == f'--headless "{exe}" -m foreman.cli mcp-serve --port 9123'
