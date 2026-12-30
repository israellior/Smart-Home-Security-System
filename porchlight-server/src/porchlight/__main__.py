"""The `porchlight` command: `porchlight api`, `porchlight worker`, or
`porchlight mint`.

One image runs any part. Each ECS service gives its own command, so the
browsers' socket could later become a part of its own with only this file
and a deployment changed. `mint` is the doorbell factory, run by hand
(factory.py).
"""

import argparse
import sys

from porchlight import factory
from porchlight.shared import logs


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="porchlight", description="Runs one part of the Porchlight server.")
    parts = parser.add_subparsers(dest="part", required=True, metavar="{api,worker,mint}")
    parts.add_parser("api", help="HTTP and the browsers' socket.")
    parts.add_parser("worker", help="The doorbells' inbox and the update round.")
    mint = parts.add_parser(
        "mint",
        help="Mints a doorbell's identity: its credential and claim code (the factory).",
        description="Mints a doorbell's identity: its credential, its claim code and its setup Wi-Fi.",
    )
    factory.add_arguments(mint)
    args = parser.parse_args(argv)

    if args.part == "mint":
        # Its own words on the terminal, not the servers' JSON log lines.
        sys.exit(factory.run(args))
    logs.configure()
    # Imported here, so the worker never loads the web server.
    if args.part == "api":
        from porchlight import api

        api.serve()
    else:
        from porchlight import worker

        worker.run()


if __name__ == "__main__":
    main()
