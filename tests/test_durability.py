"""What survives a restart or a crash. Set CONCIERGE_TEST_POSTGRES to a database URL
to run the same checks on PostgreSQL."""

import os
from datetime import timedelta

import pytest

from concierge.app import build
from concierge.demo import scenario_status
from concierge.models import CaseStatus, utcnow
from concierge.store import Conflict, Store
from conftest import DEMO

POSTGRES = os.environ.get("CONCIERGE_TEST_POSTGRES")


@pytest.fixture(params=["sqlite", "postgres"])
def url(request, tmp_path):
    if request.param == "sqlite":
        return str(tmp_path / "concierge.db")
    if not POSTGRES:
        pytest.skip("CONCIERGE_TEST_POSTGRES is not set")
    import psycopg

    with psycopg.connect(POSTGRES, autocommit=True) as db:
        db.execute("DROP TABLE IF EXISTS docs")
    return POSTGRES


def app(url):
    return build(DEMO, db_url=url)


def test_state_survives_a_restart(url):
    first = app(url)
    first.monitor.ingest(scenario_status("cancel_first", first.store.trips()[0], first.world))
    again = app(url)
    assert [c.status for c in again.store.cases()] == [CaseStatus.RESOLVED]
    assert again.store.trips()[0].segments[0].flight_no != "EK565"
    assert again.store.notifications() and len(again.store.users()) == 2
    assert again.accounts.login("asha@example.com", DEMO["CONCIERGE_DEMO_PASSWORD"])


def test_emails_are_unique_and_only_one_copy_runs(url):
    c = app(url)
    with pytest.raises(Conflict):
        c.store.insert("email", "asha@example.com", c.store.users()[0])
    assert c.store.claim_single_instance()
    if url == POSTGRES:
        assert not Store(url).claim_single_instance()


class Crash(BaseException):
    """The process dying: nothing in the application gets to handle it."""


def test_crash_during_booking_is_never_retried(url):
    c = app(url)
    real = c.world.book

    def book_then_die(*args):
        real(*args)  # the airline took the order
        raise Crash()

    c.world.book = book_then_die
    with pytest.raises(Crash):
        c.monitor.ingest(scenario_status("cancel_first", c.store.trips()[0], c.world))

    again = app(url)
    calls = []
    again.world.book = lambda *a: calls.append(a)
    assert again.agent.recover() == 1
    [case] = again.store.cases()
    assert case.status == CaseStatus.ESCALATED and calls == []
    assert "Check with the supplier" in case.follow_ups[0]
    assert [a.state for a in again.agent.journal.actions()] == ["unknown"]


def test_crash_before_buying_starts_again(url):
    c = app(url)
    real = c.world.search

    def die(*args):
        raise Crash()

    c.world.search = die
    with pytest.raises(Crash):
        c.monitor.ingest(scenario_status("cancel_first", c.store.trips()[0], c.world))
    c.world.search = real

    again = app(url)
    again.world.statuses = c.world.statuses
    assert again.agent.recover() == 1
    assert [x.status for x in again.store.cases()] == [CaseStatus.RESOLVED]


def test_failed_messages_are_retried_until_delivered(c, play):
    sms = c.agent.notifier.channels[1]
    real, broken = sms.send, [True]

    def send(*args):
        if broken[0]:
            raise RuntimeError("down")
        real(*args)

    sms.send = send
    play("cancel_first")
    message = lambda: next(n for n in c.store.notifications() if n.channel == "sms")
    assert not message().delivered
    broken[0] = False
    c.agent.notifier.retry_due(utcnow())
    assert not message().delivered  # waits before trying again
    c.agent.notifier.retry_due(utcnow() + timedelta(minutes=1))
    assert message().delivered and message().attempts == 2
