"""The `porchlight` command: `porchlight api` or `porchlight worker`.

One image runs either part. Each ECS service gives its own command, so the
browsers' socket could later become a part of its own with only this file
and a deployment changed.
"""

import argparse
import logging


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="porchlight", description="Runs one part of the Porchlight server.")
    parser.add_argument(
        "part",
        choices=("api", "worker"),
        help="api: HTTP and the browsers' socket. worker: the doorbells' inbox, push and the timers.",
    )
    part = parser.parse_args(argv).part
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    # Imported here, so the worker never loads the web server.
    if part == "api":
        from porchlight import api

        api.serve()
    else:
        from porchlight import worker

        worker.run()


if __name__ == "__main__":
    main()
