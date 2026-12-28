import pytest

from concierge.app import build
from concierge.demo import scenario_status

DEMO = {"CONCIERGE_DEMO": "1", "CONCIERGE_DEMO_PASSWORD": "test-password-1"}


@pytest.fixture
def c():
    return build(DEMO)


@pytest.fixture
def play(c):
    """Run a demo scenario and return the resulting case."""
    def _play(name):
        status = scenario_status(name, c.store.trips()[0], c.world)
        cases = c.monitor.ingest(status)
        return cases[0] if cases else None
    return _play
