import pytest


@pytest.fixture(autouse=True)
def _no_web_server(monkeypatch):
    """Tests drive the `wolnut` command without starting the real web UI."""
    monkeypatch.setattr("wolnut.cli.start_web_ui", lambda: None)
