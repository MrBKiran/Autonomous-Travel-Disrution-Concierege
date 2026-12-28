"""Settings, all from environment variables. See .env.example."""

import os
from dataclasses import dataclass


@dataclass
class Settings:
    env: dict

    def __getattr__(self, name):  # settings.duffel_access_token -> DUFFEL_ACCESS_TOKEN
        if name.startswith("__"):
            raise AttributeError(name)
        return self.env.get(name.upper(), "")

    def flag(self, name: str, default: bool = False) -> bool:
        value = self.env.get(name, "")
        return default if value == "" else value.lower() in ("1", "true", "yes", "on")

    @property
    def demo(self) -> bool:
        """Sandbox mode: simulated suppliers, sample accounts and disruption buttons."""
        return self.flag("CONCIERGE_DEMO")


def load(env: dict | None = None) -> Settings:
    return Settings(dict(os.environ if env is None else env))
