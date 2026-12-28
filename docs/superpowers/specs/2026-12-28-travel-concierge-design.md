# Travel-disruption concierge: design

## Intent
A product that lets a card benefit fix a disrupted trip: detect, rebook flight and hotel within
policy, and say what happened.

## Goals and non-goals
- Goals: fast detection, safe automatic rebooking, clear messages, sign-in for members and a
  travel desk, bookings and records that survive restarts.
- Non-goals for now: charging cards, multiple travellers per booking, native mobile apps.
- Would be a failure: spending outside policy unasked, buying twice, or leaving a member with no
  booking.

## Approaches considered
1. **Rules engine owns decisions, language model optional (chosen).** Predictable, testable, runs
   offline. The model can only pick among compliant options and write the reason.
2. **Language-model agent calls booking tools itself.** More flexible, but spending limits and
   booking order would depend on prompt behaviour, and failures are hard to reproduce.
3. **Agent framework (LangChain or AutoGen) around a fixed pipeline.** Adds dependencies and no
   behaviour this pipeline needs.

## Choices made
- Trips booked here are rebooked automatically; trips booked elsewhere need the member's approval
  (decided by the product owner).
- One Python/FastAPI process. PostgreSQL in deployment, SQLite for local use. Records are stored as
  JSON documents in one table; no queue or cache server.
- A mobile-width web app rather than React Native or Flutter.
- Duffel for flights (Amadeus self-service APIs are reported closed), LiteAPI for hotels,
  FlightAware AeroAPI for status. Each sits behind an interface in `concierge/providers/base.py`.
- Server-side sessions with scrypt password hashes. Accounts are created by the travel desk.
- A write-ahead journal for every purchase; unknown outcomes go to a person.
