"""Measure detection speed, rebooking success and message clarity on the simulator.

    python -m scripts.benchmark [--runs 500]

The numbers describe the agent's logic against simulated airlines. They do not
include real network or airline system latency.
"""

import argparse
import random
import statistics
import time
from datetime import timedelta

from concierge.app import build
from concierge.demo import demo_trip
from concierge.models import CaseStatus, FlightState, FlightStatus, utcnow
from concierge.monitor import poll_interval
from concierge.notify import SMS_LIMIT


def clarity_checks(body: str, case, trip) -> dict[str, bool]:
    """What a member needs from a text: cause, outcome, cost and next step."""
    checks = {
        "fits two SMS segments": len(body) <= SMS_LIMIT,
        "says what happened": case.disruption.cause_flight in body,
        "says what to do": any(p in body for p in ("Nothing to do", "Open the app", "Expect a call")),
        "no jargon": not any(w in body for w in ("PNR", "IRROP", "SSR", "null", "None")),
    }
    if case.status == CaseStatus.RESOLVED:
        chosen = next(e for e in case.options if e.option.id == case.chosen_option_id)
        checks["names the new flight"] = chosen.option.segments[0].flight_no in body
        checks["states the cost"] = "No cost to you" in body or "You pay" in body
    return checks


def windows():
    """How long a change can wait for the next poll, by time left to departure."""
    seg = demo_trip().segments[0]
    for label, hours in (("over 24h out", 30), ("6 to 24h out", 12), ("2 to 6h out", 4), ("under 2h out", 1)):
        yield label, seg, seg.departs - timedelta(hours=hours)


def run(runs: int, seed: int = 1) -> dict:
    rng = random.Random(seed)
    concierge = build({"CONCIERGE_DEMO": "1", "CONCIERGE_DEMO_PASSWORD": "benchmark-only"})
    detected = expected = resolvable = resolved = unsafe = 0
    pipeline_ms, checks = [], {}

    for _ in range(runs):
        concierge.reset_demo()
        world = concierge.world
        world.seed = rng.randrange(10**6)
        trip = demo_trip()
        concierge.store.save_trip(trip)
        kind = rng.choice(["cancel_first", "cancel_onward", "missed", "delay"])
        # Inject trouble the airline systems might have at the same moment.
        world.failures = {"book": rng.choice([0] * 8 + [1, 2]), "hotel": rng.choice([0] * 19 + [1]),
                          "search": rng.choice([0] * 19 + [1])}
        if rng.random() < 0.05:
            world.price_surcharge = 1500
        if rng.random() < 0.03:
            world.no_inventory = True

        seg = trip.segments[1 if kind == "cancel_onward" else 0]
        delay = timedelta(minutes={"missed": rng.randint(60, 170), "delay": rng.randint(185, 600)}.get(kind, 0))
        status = FlightStatus(
            flight_no=seg.flight_no, departs=seg.departs,
            state=FlightState.CANCELLED if kind.startswith("cancel") else FlightState.DELAYED,
            estimated_departure=seg.departs + delay, estimated_arrival=seg.arrives + delay)

        expected += 1
        start = time.perf_counter()
        cases = concierge.monitor.ingest(status)
        elapsed = (time.perf_counter() - start) * 1000
        if not cases:
            continue
        case = cases[0]
        detected += 1
        pipeline_ms.append(elapsed)

        if not world.no_inventory and not world.price_surcharge:
            resolvable += 1
            resolved += case.status == CaseStatus.RESOLVED
        chosen = next((e for e in case.options if e.option.id == case.chosen_option_id), None)
        unsafe += bool(chosen and chosen.violations)

        sms = next(n for n in concierge.store.notifications() if n.channel == "sms")
        for name, ok in clarity_checks(sms.body, case, concierge.store.trip(trip.id)).items():
            passed, total = checks.get(name, (0, 0))
            checks[name] = (passed + ok, total + 1)

    pipeline_ms.sort()
    pct = lambda data, p: data[min(int(len(data) * p), len(data) - 1)]
    return {
        "runs": runs,
        "detection_rate": detected / expected,
        "push_pipeline_ms_median": statistics.median(pipeline_ms),
        "push_pipeline_ms_p95": pct(pipeline_ms, 0.95),
        "worst_case_poll_lag": {window: str(poll_interval(seg, now)) for window, seg, now in windows()},
        "rebooking_success_rate": resolved / resolvable,
        "resolvable_cases": resolvable,
        "out_of_policy_auto_bookings": unsafe,
        "clarity": {k: p / t for k, (p, t) in checks.items()},
    }


if __name__ == "__main__":
    import logging

    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=500)
    result = run(parser.parse_args().runs)
    for key, value in result.items():
        if key == "worst_case_poll_lag":
            print("worst-case polling lag (h:mm:ss) when there is no webhook:")
            for name, lag in value.items():
                print(f"  {name:28} {lag}")
        elif key == "clarity":
            print("message clarity checks (share of texts passing):")
            for name, share in value.items():
                print(f"  {name:28} {share:.1%}")
        elif key.endswith("rate"):
            print(f"{key:30} {value:.1%}")
        elif isinstance(value, float):
            print(f"{key:30} {value:,.1f}")
        else:
            print(f"{key:30} {value}")
