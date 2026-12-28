# Autonomous Travel-Disruption Concierge

A concierge for card members that notices a cancelled flight or a broken connection, rebooks it
within the card's limits, adjusts the hotel and tells the member what happened. The member does
not have to do anything.

It runs out of the box against a built-in airline and hotel simulator, so no accounts are needed.

## Run it

Python 3.11 or newer.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python -m concierge                 # open http://127.0.0.1:8000
```

Use the buttons under **Demo controls** to cause a disruption and watch the concierge handle it.

```bash
pytest                              # tests, no network needed
python -m scripts.benchmark         # detection, rebooking and message measurements
```

## How it works

```
flight status (webhook or adaptive polling)
        |
     detector ----> cancellation | diversion | missed connection | long delay
        |
      agent ------> search -> card policy -> rank (optionally Claude picks) -> book new -> cancel old -> hotel
        |
    notifier -----> app, SMS, email
```

| Part | File |
|---|---|
| Disruption detection | `concierge/detector.py` |
| Live monitoring | `concierge/monitor.py` |
| Card-tier limits and ranking | `concierge/policy.py` |
| Rebooking and hotel logic | `concierge/agent.py` |
| Messages | `concierge/notify.py` |
| Airline, status, messaging adapters | `concierge/providers/` |
| API and member web app | `concierge/api.py`, `concierge/web/` |

### Rules the agent follows

- It buys only options inside the card's limits. Anything else waits for the member's approval.
- It issues the new ticket before cancelling the old one.
- If a booking may or may not have gone through, it does not retry. A travel specialist gets the case.
- For a delay, it switches only if a replacement arrives at least 30 minutes sooner.
- A language model, when enabled, can only choose among options that already passed policy.

| Card | Extra fare covered | Hotel per night | Delay that triggers rebooking |
|---|---|---|---|
| Platinum | $900 | $350 | 3 h |
| Gold | $500 | $220 | 3 h |
| Classic | $250 | $150 | 4 h |

These limits are illustrative. Change them in `concierge/policy.py`.

## Connecting real services

Each service switches on when its environment variables are set.

| Service | Variables |
|---|---|
| Flights (search, book, cancel) via Duffel | `DUFFEL_ACCESS_TOKEN`; live fares also need `CONCIERGE_ALLOW_LIVE=1` |
| Flight status via FlightAware AeroAPI | `AEROAPI_KEY` |
| SMS via Twilio | `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER` |
| Email via SMTP | `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM` |
| Claude as rebooking advisor | `CONCIERGE_ADVISOR=claude` and `ANTHROPIC_API_KEY` |
| Status webhooks | `CONCIERGE_WEBHOOK_SECRET`, sent as `X-Webhook-Secret` to `POST /api/webhooks/flight-status` |
| Keep data between restarts | `CONCIERGE_DB=concierge.db` |

The brief suggests Amadeus. Third-party reports say Amadeus closed its self-service developer APIs
in July 2026, so the flight adapter targets [Duffel](https://duffel.com/docs) instead.

## What is and is not proven

- The Duffel, AeroAPI, Twilio and Claude adapters are tested against mocked responses only.
  They have never been run against the real services. The SMTP sender has no test.
- No hotel supplier is connected. Hotels are simulated.
- There is no member sign-in, and no card is charged. The server listens on your own machine
  by default. Add authentication before putting it anywhere public.
- The demo has one fictional card member.
- With Duffel, the card limit is compared with the full price of the replacement ticket, and only
  USD offers are used. The demo trip was not booked through Duffel, so releasing it becomes a
  follow-up task for a person.

## Measured on the simulator

From `python -m scripts.benchmark --runs 2000`, with random outages and sold-out fares injected:

| Measure | Result |
|---|---|
| Disruptions detected | 100% |
| Rebooked, when a seat existed within card limits | 100% (1,858 cases) |
| Purchases outside policy without approval | 0 |
| Processing time after a status update | under 1 ms median |
| Texts that fit two SMS segments and state cause, new flight, cost and next step | 100% |

These measure the agent's logic. Real airline and network calls will take seconds, and real
detection speed depends on the status feed. Without a webhook, the worst-case wait for the next
poll is 20 seconds in the last two hours before departure, rising to 30 minutes a day or more out.

The message measure is an automated checklist. It has not been tested with real readers.
