"""Real provider adapters against mocked HTTP. No network or accounts needed."""

import json
import ssl
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from concierge.advisor import ClaudeAdvisor
from concierge.app import build
from conftest import DEMO
from concierge.demo import demo_trip, scenario_status
from concierge.models import FlightState, utcnow
from concierge.providers.aeroapi import AeroApiStatus
from concierge.providers.base import ProviderError, UnknownOutcome
from concierge.providers.duffel import DuffelFlights
from concierge.providers.messaging import SmtpEmail, TwilioSms


def duffel(handler):
    client = httpx.Client(base_url="https://api.duffel.com", transport=httpx.MockTransport(handler))
    return DuffelFlights("test-token", client=client)


def offer(live=False):
    airport = lambda code: {"iata_code": code}
    return {"id": "off_1", "total_amount": "210.00", "total_currency": "USD", "live_mode": live,
            "passengers": [{"id": "pas_1"}], "slices": [{"segments": [{
                "origin": airport("BLR"), "destination": airport("LHR"), "marketing_carrier": airport("ZZ"),
                "marketing_carrier_flight_number": "7879",
                "departing_at": "2027-01-05T10:00:00", "arriving_at": "2027-01-05T16:00:00"}]}]}


def test_duffel_search_book_and_cancel():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        assert request.headers["Duffel-Version"] == "v2"
        path = request.url.path
        if path == "/air/offer_requests":
            data = {"offers": [offer()], "passengers": [{"id": "pas_1"}]}
        elif path == "/air/orders":
            body = json.loads(request.content)["data"]
            assert body["selected_offers"] == ["off_1"] and body["payments"][0]["amount"] == "210.00"
            data = {"id": "ord_1"}
        elif path == "/air/orders/ord_1":
            data = {"available_actions": ["cancel"], "slices": [{"segments": [{}]}]}
        elif path == "/air/order_cancellations":
            data = {"id": "ore_1"}
        else:
            data = {}
        return httpx.Response(200, json={"data": data})

    provider, member = duffel(handler), demo_trip().member
    [option] = provider.search("BLR", "LHR", utcnow(), member)
    assert option.segments[0].departs.hour == 4  # 10:00 in Bengaluru is 04:30 UTC
    booked = provider.book(option, member, "k1")
    assert provider.book(option, member, "k1") == booked  # idempotent
    provider.cancel(booked)
    assert seen.count(("POST", "/air/orders")) == 1
    assert seen[-1] == ("POST", "/air/order_cancellations/ore_1/actions/confirm")


def test_duffel_refuses_live_fares():
    provider = duffel(lambda r: httpx.Response(200, json={"data": {"offers": [offer(live=True)], "passengers": []}}))
    member = demo_trip().member
    [option] = provider.search("BLR", "LHR", utcnow(), member)
    with pytest.raises(ProviderError, match="live fare"):
        provider.book(option, member, "k")


def test_duffel_timeout_on_order_is_an_unknown_outcome():
    def handler(request):
        if request.url.path == "/air/orders":
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, json={"data": {"offers": [offer()], "passengers": []}})

    provider, member = duffel(handler), demo_trip().member
    [option] = provider.search("BLR", "LHR", utcnow(), member)
    with pytest.raises(UnknownOutcome):
        provider.book(option, member, "k")


def test_duffel_5xx_on_order_is_unknown_but_4xx_is_a_clean_failure():
    codes = iter([502, 422])

    def handler(request):
        if request.url.path == "/air/orders":
            return httpx.Response(next(codes), text="<html>gateway</html>")
        return httpx.Response(200, json={"data": {"offers": [offer()], "passengers": []}})

    provider, member = duffel(handler), demo_trip().member
    [option] = provider.search("BLR", "LHR", utcnow(), member)
    with pytest.raises(UnknownOutcome):
        provider.book(option, member, "k")
    with pytest.raises(ProviderError) as failure:
        provider.book(option, member, "k")
    assert not isinstance(failure.value, UnknownOutcome)


def test_unknown_outcome_is_never_retried():
    c = build(DEMO)
    calls = []

    def book(*args):
        calls.append(1)
        raise UnknownOutcome("no confirmation")

    c.world.book = book
    [case] = c.monitor.ingest(scenario_status("cancel_first", c.store.trips()[0], c.world))
    assert case.status.value == "escalated" and len(calls) == 1


def test_aeroapi_picks_the_right_day():
    seg = demo_trip().segments[0]
    iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")
    flights = [{"scheduled_out": iso(seg.departs - timedelta(days=1)), "cancelled": False},
               {"scheduled_out": iso(seg.departs), "cancelled": True}]

    def handler(request):
        assert request.url.path == "/aeroapi/flights/EK565" and request.headers["x-apikey"] == "key"
        return httpx.Response(200, json={"flights": flights})

    provider = AeroApiStatus("key", client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert provider.status(seg).state == FlightState.CANCELLED


def test_twilio_request():
    def handler(request):
        assert request.url.path.endswith("/Accounts/AC1/Messages.json")
        assert b"Body=hello" in request.content
        return httpx.Response(201, json={})

    sms = TwilioSms("AC1", "tok", "+1000", client=httpx.Client(transport=httpx.MockTransport(handler)))
    sms.send(demo_trip().member, "t", "hello")


def test_email_uses_a_verified_tls_connection(monkeypatch):
    seen = {}

    class Server:
        def __init__(self, host, port, timeout):
            seen["host"] = host

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self, context):
            seen["verify"] = context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname

        def login(self, user, password):
            seen["user"] = user

        def send_message(self, message):
            seen["to"] = message["To"]

    monkeypatch.setattr("smtplib.SMTP", Server)
    SmtpEmail("mail.test", 587, "u", "p", "from@example.com").send(demo_trip().member, "Subject", "Body")
    assert seen == {"host": "mail.test", "verify": True, "user": "u", "to": "asha@example.com"}


class FakeClaude:
    """Stands in for anthropic.Anthropic().beta.messages.create."""

    def __init__(self, pick, stop="end_turn"):
        self.pick, self.stop, self.request = pick, stop, None
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **request):
        self.request = request
        options = json.loads(request["messages"][0]["content"])["options"]
        text = json.dumps({"option_id": self.pick(options), "reason": "It suits you."})
        return SimpleNamespace(stop_reason=self.stop, content=[SimpleNamespace(type="text", text=text)])


def run_with_advisor(fake):
    c = build(DEMO)
    c.agent.advisor = ClaudeAdvisor(client=fake)
    [case] = c.monitor.ingest(scenario_status("cancel_first", c.store.trips()[0], c.world))
    return case


def test_claude_can_choose_among_compliant_options_without_seeing_personal_data():
    fake = FakeClaude(lambda options: options[-1]["option_id"])
    case = run_with_advisor(fake)
    assert case.decided_by == "claude" and case.reason == "It suits you."
    sent = fake.request["messages"][0]["content"]
    assert not any(secret in sent for secret in ("Asha", "Rao", "+91", "@", "ORIG01"))


@pytest.mark.parametrize("fake", [
    FakeClaude(lambda o: "OPT-invented"),
    FakeClaude(lambda o: o[-1]["option_id"], stop="refusal"),
])
def test_bad_advice_falls_back_to_rules(fake):
    case = run_with_advisor(fake)
    assert case.status.value == "resolved" and case.decided_by == "rules"
    assert case.chosen_option_id == case.options[0].option.id
