"""Create the first accounts.

    python -m concierge.manage create-desk --email desk@yourcompany.com
"""

import argparse
import getpass
import os
import sys

from .app import build
from .auth import AuthError
from .models import Role


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m concierge.manage")
    parser.add_argument("command", choices=["create-desk"])
    parser.add_argument("--email", required=True)
    args = parser.parse_args(argv)
    password = os.environ.get("CONCIERGE_PASSWORD") or getpass.getpass("Password: ")
    try:
        build().accounts.create(args.email, password, Role.DESK)
    except AuthError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"Created travel desk account {args.email}. Sign in to add card members.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
