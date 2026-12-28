# Autonomous Travel-Disruption Concierge

A concierge for card members. It watches their trips, and when a flight is cancelled, diverted,
badly delayed or a connection breaks, it rebooks within the card's limits, adjusts the hotel and
tells the member what happened.

- **Trips booked through the concierge** are rebooked on their own.
- **Trips booked elsewhere** are watched too, but nothing is bought until the member approves,
  because only they can cancel the old ticket.

Members sign in to see alerts, choose options, book flights and hotels and read messages. A travel
desk adds members and handles whatever the software cannot finish.

## Try it without any accounts

Python 3.11 or newer.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python -m concierge --demo          # open http://127.0.0.1:8000
```

The log prints a password for `asha@example.com` (card member) and `desk@example.com` (travel
desk). Set `CONCIERGE_DEMO_PASSWORD` to choose it. In demo mode airlines and hotels are simulated,
and the buttons under **Demo controls** cause disruptions.

## Run it for real

Without `--demo` nothing is simulated: a service with no key reports "not connected".

```bash
cp .env.example .env                # fill in the keys you have, and POSTGRES_PASSWORD
docker compose up -d --build
docker compose run --rm app python -m concierge.manage create-desk --email desk@yourcompany.com
```

Sign in as the desk and add card members. The app listens on `127.0.0.1:8000`; put a TLS proxy
such as Caddy or nginx in front of it. Sign-in needs HTTPS unless `CONCIERGE_SECURE_COOKIES=0`.

Without Docker: set the variables, then `python -m concierge.manage create-desk ...` and
`python -m concierge`. Data goes to `concierge.db` unless `DATABASE_URL` points at PostgreSQL.

Run **one** copy of the app per database. A second copy on PostgreSQL refuses to start.

### Services

| Service | Variables | Without it |
|---|---|---|
| Flights: search, book, cancel ([Duffel](https://duffel.com/docs)) | `DUFFEL_ACCESS_TOKEN` | No flight booking or rebooking |
| Airline schedule changes (Duffel webhook) | `DUFFEL_WEBHOOK_SECRET`, pointed at `/api/webhooks/duffel` | Detection relies on status polling |
| Hotels ([LiteAPI](https://docs.liteapi.travel)) | `LITEAPI_KEY` | No hotel booking or changes |
| Live flight status ([FlightAware AeroAPI](https://flightaware.com/commercial/aeroapi)) | `AEROAPI_KEY` | Delays and cancellations are not polled |
| Text messages (Twilio) | `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER` | In-app messages only |
| Email (SMTP with STARTTLS) | `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM` | No email |
| Claude as advisor | `CONCIERGE_ADVISOR=claude`, `ANTHROPIC_API_KEY` | Fixed ranking rules |
| Your own status feed | `CONCIERGE_WEBHOOK_SECRET`, sent as `X-Webhook-Secret` to `/api/webhooks/flight-status` | |

Live Duffel fares and live LiteAPI keys are refused unless `CONCIERGE_ALLOW_LIVE=1`.

## How it works

```
status poll / airline webhook
        |
     detector ----> cancellation | diversion | missed connection | long delay
        |
      agent ------> search -> card policy -> rank -> book new -> cancel old -> hotel
        |
    notifier -----> app, SMS, email (retried until delivered)
```

| Part | File |
|---|---|
| Disruption detection and monitoring | `concierge/detector.py`, `concierge/monitor.py` |
| Card-tier limits and ranking | `concierge/policy.py` |
| Rebooking and hotel logic | `concierge/agent.py` |
| Member-initiated booking | `concierge/booking.py` |
| Booking journal and crash recovery | `concierge/journal.py` |
| Sign-in and sessions | `concierge/auth.py` |
| Storage (SQLite or PostgreSQL) | `concierge/store.py` |
| Supplier adapters | `concierge/providers/` |
| API and web app | `concierge/api.py`, `concierge/web/` |

### Rules the agent follows

- On its own it buys only options inside the card's limits, and only for trips booked here.
- It issues the new ticket before cancelling the old one.
- Every purchase is written down before it is made. If the outcome is unknown, because of a
  timeout or a restart, it is never retried: the travel desk checks it.
- For a delay, it switches only if a replacement arrives at least 30 minutes sooner.
- A language model, when enabled, can only choose among options that already passed policy.
- With suppliers that quote whole fares, a cancelled ticket counts towards the new one. For delays
  and missed connections the refund is not certain, so the limit applies to the whole new fare.

| Card | Extra fare covered | Hotel per night | Delay that triggers rebooking |
|---|---|---|---|
| Platinum | $900 | $350 | 3 h |
| Gold | $500 | $220 | 3 h |
| Classic | $250 | $150 | 4 h |

These limits are sample values. Set your own in `concierge/policy.py`.

## Tests and measurements

```bash
pytest                              # no network needed
CONCIERGE_TEST_POSTGRES=postgresql://... pytest    # also run the durability tests on PostgreSQL
python -m scripts.benchmark         # detection, rebooking and message measurements
python -m scripts.live_check        # book and cancel on Duffel and LiteAPI test systems
```

From `python -m scripts.benchmark --runs 2000` on the simulator, with random outages and sold-out
fares injected: every disruption was detected, all 1,858 cases that had a seat within card limits
were rebooked, nothing outside policy was bought without approval, and processing took about 1 ms.
Without a webhook, the wait for the next status poll is at most 20 seconds in the last two hours
before departure and 30 minutes a day or more out. Real supplier calls take longer.

## Before real members use it

- **Only the test systems have been used.** Flight and room booking, cancellation and a full
  disruption run work on Duffel's test mode and LiteAPI's sandbox. Live fares, Duffel's webhook,
  AeroAPI, Twilio, SMTP and Claude have never been run against the real services.
- **No card is charged.** The app keeps a ledger of what the member owes and what the card benefit
  covered, for the card issuer to bill.
- **It can only cancel tickets it bought.** For other trips it tells the member what to cancel.
- Flights: one traveller per booking, economy, at most one connection, no passport details
  (offers that require them are skipped).
- Hotels: LiteAPI has no late-arrival notice, so the member is asked to tell the hotel. Moving a
  stay books the new dates and then cancels the old booking.
- A change in the status feed for a flight it cannot match (flight number and date) goes unnoticed.
- Sign-in has lockout and hashed passwords but no two-factor step or self-service password reset.
- One app process. It has not been load tested or independently security reviewed.
- You are holding personal data (names, birth dates, phone numbers, travel plans). Decide retention
  and legal basis before collecting it.
