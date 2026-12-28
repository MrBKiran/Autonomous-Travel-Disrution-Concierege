# Travel-disruption concierge: design

## Intent
A challenge entry showing that a card benefit can fix a disrupted trip without the member doing
anything: detect, rebook flight and hotel within policy, and say what happened.

## Goals and non-goals
- Goals: fast detection, safe automatic rebooking, clear messages, a demo that runs with no accounts.
- Non-goals: trip planning, payments, member sign-in, multi-member administration.
- Would be a failure: spending outside policy unasked, or leaving a member with no booking.

## Approaches considered
1. **Rules engine owns decisions, language model optional (chosen).** Predictable, testable, runs
   offline. The model can only pick among compliant options and write the reason.
2. **Language-model agent calls booking tools itself.** More flexible, but spending limits and
   booking order would depend on prompt behaviour, and failures are hard to reproduce.
3. **Agent framework (LangChain or AutoGen) around a fixed pipeline.** Adds dependencies and no
   behaviour this pipeline needs.

## Choices made while building (change any of them)
- Python and FastAPI; SQLite instead of PostgreSQL and Redis, so it runs with one command.
- A mobile-width web app instead of React Native or Flutter, so judges can open it from a link.
- Duffel instead of Amadeus, and FlightAware AeroAPI for status.
- Card-tier limits are made-up sample values in `concierge/policy.py`.
