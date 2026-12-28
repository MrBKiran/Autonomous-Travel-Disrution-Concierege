"""Optional Claude advisor: picks one policy-compliant option and says why.

It never widens what the agent may buy. It only receives options that already
passed policy, its answer is checked against that list, and any error falls
back to the rules-based ranking.
"""

import json
import logging
from typing import Optional

from .airports import clock
from .models import Case, Evaluated

log = logging.getLogger(__name__)
MODEL = "claude-opus-5-6"

SYSTEM = (
    "You are the rebooking advisor for a travel card concierge. A member's trip was disrupted. "
    "Choose the single best option for them from the list, all of which are already within card policy. "
    "Favour arriving close to the planned time, fewer connections, and their original cabin and airline. "
    "Write the reason as one plain sentence addressed to the member, using only facts in the data."
)

SCHEMA = {
    "type": "object",
    "properties": {"option_id": {"type": "string"}, "reason": {"type": "string"}},
    "required": ["option_id", "reason"],
    "additionalProperties": False,
}


class ClaudeAdvisor:
    def __init__(self, client=None, model: str = MODEL):
        if client is None:
            import anthropic

            client = anthropic.Anthropic(timeout=20, max_retries=1)
        self.client, self.model = client, model

    def choose(self, case: Case, compliant: list[Evaluated]) -> Optional[tuple[str, str]]:
        planned = case.original_segments[-1]
        # No name, contact details or booking references leave the system.
        facts = {
            "what_happened": case.disruption.detail,
            "planned_arrival": clock(planned.arrives, planned.destination),
            "original_airlines": sorted({s.carrier for s in case.original_segments}),
            "options": [{
                "option_id": e.option.id,
                "flights": [s.flight_no for s in e.option.segments],
                "departs": clock(e.option.departs, e.option.segments[0].origin),
                "arrives": clock(e.option.arrives, e.option.segments[-1].destination),
                "stops": e.option.stops,
                "fare_difference_usd": e.option.price,
                "rules_score_lower_is_better": e.score,
            } for e in compliant],
        }
        try:
            response = self.client.beta.messages.create(
                model=self.model,
                max_tokens=4000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                system=SYSTEM,
                output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
                messages=[{"role": "user", "content": json.dumps(facts)}],
            )
            if response.stop_reason != "end_turn":
                return None
            answer = json.loads(next(b.text for b in response.content if b.type == "text"))
            if answer["option_id"] in {e.option.id for e in compliant}:
                return answer["option_id"], answer["reason"].strip()[:300]
            log.warning("advisor picked an option outside the list; using rules")
        except Exception as exc:
            log.warning("advisor unavailable: %s", type(exc).__name__)
        return None
