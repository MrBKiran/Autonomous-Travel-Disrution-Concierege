import argparse
import logging
import os

import uvicorn

from .api import create_app

parser = argparse.ArgumentParser(prog="python -m concierge")
parser.add_argument("--demo", action="store_true", help="simulated suppliers and sample accounts")
if parser.parse_args().demo:
    os.environ["CONCIERGE_DEMO"] = "1"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# Listens on this machine only unless HOST says otherwise; put TLS in front before exposing it.
uvicorn.run(create_app(), host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8000")))
