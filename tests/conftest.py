import os

# Keep tests away from the real database and trace file. Must run before app imports.
os.environ["DB_PATH"] = ":memory:"
os.environ["TRACES_PATH"] = ""
os.environ["ADDON_CHECK"] = "0"  # no startup call to the real gateway's /models from tests
os.environ["TOOL_PROBE"] = "0"  # no startup or /health tool-call probe against real models from tests


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_settings():
    """Tests that change env vars must not leak cached settings into the next test."""
    yield
    from app import probe
    from app.config import get_settings
    get_settings.cache_clear()
    probe.reset()  # probe results are per process; no test sees another's


@pytest.fixture(autouse=True)
def _test_tool_capability(monkeypatch):
    """The synthetic `lookup` tool used across tests gets a capability phrase, as every real tool must; a tool
    without one is refused (app/capabilities.py, tested in test_capabilities.py)."""
    from app import capabilities
    monkeypatch.setitem(capabilities.CAPABILITIES, "lookup",
                        lambda tz: capabilities.Capability("synthetic lookup results, through your lookup tool"))
