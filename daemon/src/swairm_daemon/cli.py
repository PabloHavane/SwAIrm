"""``swairm-daemon``: connect this machine's daemon to a SwAIrm server.

Usage: ``swairm-daemon --server wss://swairm.example.org [--token-file PATH]``.
Ctrl+C stops the daemon at once (docs/daemon-protocol.md).
"""

import argparse
import logging
import sys
from pathlib import Path

import anyio

from swairm_daemon.config import ConfigError, Settings, connect_url, read_token
from swairm_daemon.link import Stopped, run

DEFAULT_TOKEN_FILE = Path.home() / ".config" / "swairm" / "daemon-token"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="swairm-daemon", description=__doc__)
    parser.add_argument("--server", required=True, help="the server, as wss://host[:port]")
    parser.add_argument(
        "--token-file",
        type=Path,
        default=DEFAULT_TOKEN_FILE,
        help=f"file holding the daemon token, mode 600 (default: {DEFAULT_TOKEN_FILE})",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        settings = Settings(url=connect_url(args.server), token=read_token(args.token_file))
        anyio.run(run, settings)
    except (ConfigError, Stopped) as error:
        print(f"swairm-daemon: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
