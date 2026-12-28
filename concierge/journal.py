"""Write-ahead record of every call that moves money.

An entry is written before the supplier is called. If the process dies in
between, the entry is still "started" at the next start-up and a person checks
with the supplier. Nothing with an unknown outcome is ever repeated.
"""

from datetime import datetime
from typing import Callable, Optional, TypeVar

from pydantic import BaseModel, Field

from .models import utcnow
from .providers.base import ProviderError, UnknownOutcome

T = TypeVar("T")


class Action(BaseModel):
    key: str
    kind: str  # book_flight, cancel_flight, book_hotel, ...
    case_id: str = ""
    member_id: str = ""
    description: str
    state: str = "started"  # started, done, failed, unknown
    reference: str = ""
    at: datetime = Field(default_factory=utcnow)


class Journal:
    def __init__(self, store):
        self.store = store

    def run(self, kind: str, key: str, description: str, call: Callable[[], T],
            case_id: str = "", member_id: str = "", reference: Optional[Callable[[T], str]] = None) -> T:
        action = Action(key=key, kind=kind, case_id=case_id, member_id=member_id, description=description)
        self.store.put("action", f"{kind}:{key}", action, member_id or None)
        try:
            result = call()
        except UnknownOutcome:
            self._close(action, "unknown")
            raise
        except ProviderError:
            self._close(action, "failed")
            raise
        except BaseException:  # we cannot tell whether the supplier acted
            self._close(action, "unknown")
            raise
        action.reference = reference(result) if reference else ""
        self._close(action, "done")
        return result

    def _close(self, action: Action, state: str) -> None:
        action.state = state
        self.store.put("action", f"{action.kind}:{action.key}", action, action.member_id or None)

    def actions(self) -> list[Action]:
        return self.store.all("action", Action)
