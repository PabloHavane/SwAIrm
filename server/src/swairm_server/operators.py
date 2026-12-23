"""``swairm-operator``: create an operator account from the command line, or list them.

With registration closed (the default), this is how the instance administrator
creates accounts (docs/internals/authentication.md). The password is read from the
terminal, or from the first line of standard input, never from the command line,
where other users of the machine could see it.
"""

import argparse
import getpass
import os
import re
import sys
from collections.abc import Sequence

from sqlalchemy import create_engine, pool, select
from sqlalchemy.orm import Session

from swairm_server.audit import record_event
from swairm_server.auth import MAX_EMAIL_LENGTH, MAX_NAME_LENGTH, NAME_PATTERN, create_operator
from swairm_server.db.models import Operator


def _read_password() -> str:
    if sys.stdin.isatty():
        password = getpass.getpass("Password: ")
        if getpass.getpass("Password again: ") != password:
            raise ValueError("The passwords differ.")
        return password
    return sys.stdin.readline().rstrip("\n")


def _printable(text: str) -> str:
    """No escape sequence reaches the administrator's terminal, whatever was registered."""
    return "".join(char if char.isprintable() else "\N{REPLACEMENT CHARACTER}" for char in text)


def _list(url: str) -> int:
    """One line per account; nothing when there is none, which ``install.sh`` relies on."""
    engine = create_engine(url, poolclass=pool.NullPool)
    try:
        with Session(engine) as db:
            for email, name in db.execute(
                select(Operator.email, Operator.display_name).order_by(Operator.email)
            ):
                print(f"{_printable(email)}\t{_printable(name)}")
    finally:
        engine.dispose()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="swairm-operator")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="create an operator account")
    create.add_argument("--email", required=True)
    create.add_argument("--name", required=True, help="display name")
    commands.add_parser("list", help="list the accounts: email and display name")
    args = parser.parse_args(argv)

    url = os.environ.get("SWAIRM_DATABASE_URL")
    if not url:
        print("Set SWAIRM_DATABASE_URL.", file=sys.stderr)
        return 2
    if args.command == "list":
        return _list(url)
    email, name = args.email.strip(), args.name.strip()
    valid_name = len(name) <= MAX_NAME_LENGTH and re.fullmatch(NAME_PATTERN, name)
    valid_email = len(email) <= MAX_EMAIL_LENGTH and re.fullmatch(NAME_PATTERN, email)
    if "@" not in email or not valid_email or not valid_name:
        print("Invalid email or display name.", file=sys.stderr)
        return 2
    try:
        password = _read_password()
        engine = create_engine(url, poolclass=pool.NullPool)
        try:
            with Session(engine) as db, db.begin():
                operator = create_operator(db, email, name, password)
                if operator is None:
                    print("An operator with this email already exists.", file=sys.stderr)
                    return 1
                created = operator.display_name
                record_event(
                    db,
                    actor_type="system",
                    actor_id=None,
                    actor_name="swairm-operator",
                    action="operator.created",
                    target=f"operator:{operator.id}",
                )
        finally:
            engine.dispose()
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    print(f"Operator {created} created.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
