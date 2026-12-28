from fastapi.testclient import TestClient

from concierge.api import create_app
from concierge.app import build


def client(env=None):
    env = env or {}
    return TestClient(create_app(build(env), env=env, poll=False))


def test_demo_flow():
    api = client()
    assert api.get("/").status_code == 200
    assert api.get("/static/app.js").status_code == 200
    [case_id] = api.post("/api/demo/over_limit").json()["cases"]
    state = api.get("/api/state").json()
    option = state["cases"][0]["options"][0]["option"]["id"]
    assert api.post(f"/api/cases/{case_id}/choose", json={"option_id": option}).json()["status"] == "resolved"
    assert api.post(f"/api/cases/{case_id}/choose", json={"option_id": option}).status_code == 409
    assert api.post("/api/cases/nope/choose", json={"option_id": option}).status_code == 404
    api.post("/api/demo/reset")
    assert api.get("/api/state").json()["cases"] == []


def test_webhook_checks_secret():
    api = client({"CONCIERGE_WEBHOOK_SECRET": "s3cret"})
    seg = api.get("/api/state").json()["trips"][0]["segments"][0]
    body = {"flight_no": seg["flight_no"], "departs": seg["departs"], "state": "cancelled"}
    assert api.post("/api/webhooks/flight-status", json=body).status_code == 401
    ok = api.post("/api/webhooks/flight-status", json=body, headers={"X-Webhook-Secret": "s3cret"})
    assert len(ok.json()["cases"]) == 1


def test_demo_controls_disappear_with_a_real_provider():
    api = client({"DUFFEL_ACCESS_TOKEN": "x"})
    assert api.post("/api/demo/reset").status_code == 404
    assert api.get("/api/state").json()["scenarios"] == {}
    assert api.post("/api/webhooks/flight-status", json={"flight_no": "A1", "departs": "2027-01-01T00:00:00Z"}
                    ).status_code == 503
