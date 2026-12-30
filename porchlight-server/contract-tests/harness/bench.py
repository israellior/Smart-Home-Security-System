"""Where the server under test is, and how to make what no endpoint makes,
such as a doorbell.

Every setting has a default that fits the bench in bench/: the Python
server behind the router, as it is behind the load balancer in production.
Other values in the environment point the same tests elsewhere, for example
PORCHLIGHT_BASE_URL=http://localhost:8000 for the server without the router.
Relative paths are relative to contract-tests/, wherever pytest runs from.
"""

import os
from pathlib import Path

HOME = Path(__file__).resolve().parent.parent


def _setting(name: str, default: str | None) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or default


def _path(name: str, default: str) -> Path:
    return (HOME / _setting(name, default)).resolve()


def read_env_file(path: Path) -> dict[str, str]:
    """NAME=value lines, as Node's --env-file reads them; # starts a comment."""
    if not path.is_file():
        return {}
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            name, value = line.split("=", 1)
            values[name.strip()] = value.strip()
    return values


BASE_URL = _setting("PORCHLIGHT_BASE_URL", "http://localhost:4500")
"""The API's address: on the bench, the router in front of the server."""

MINT_COMMAND = _setting("PORCHLIGHT_MINT_COMMAND", "uv run porchlight mint --json --device-id").split()
"""How the server under test mints a doorbell: a command that takes the new
doorbell's id as its last argument and prints its birth certificate as JSON.
For the Python server that is its factory, `porchlight mint`."""

MINT_DIR = _path("PORCHLIGHT_MINT_DIR", "..")
"""Where the mint command runs: porchlight-server."""

MINT_ENV = _path("PORCHLIGHT_MINT_ENV", "bench/python.env")
"""The settings the mint command is given, over the environment's and with
BENCH_ENV's: the server's own on the bench, so a doorbell is minted into the
bench's database and nowhere else, with the key the server checks claim
codes with."""

_SERVER = read_env_file(MINT_ENV)
"""The bench server's own settings, where a test needs to know one of them."""

DEVICE_INBOX_URL = _setting("PORCHLIGHT_DEVICE_INBOX_URL", _SERVER.get("DEVICE_INBOX_URL"))
"""The doorbells' inbox the server reads: on the bench, the SQS stand-in in
compose.yaml, where the tests put messages as IoT Core's rules would."""

IOT_DATA_ENDPOINT = _setting("PORCHLIGHT_IOT_DATA_ENDPOINT", _SERVER.get("IOT_DATA_ENDPOINT"))
"""Where the server publishes to doorbells: on the bench, the tests' fake IoT
Core (harness/fake_iot.py) listens here."""

FAKE_IOT_DIR = _path("PORCHLIGHT_FAKE_IOT_DIR", "bench/fake-iot")
"""The fake IoT Core's certificate and key, made by `python -m harness.fake_iot`."""

STAND_INS = bool(DEVICE_INBOX_URL and IOT_DATA_ENDPOINT)
"""Whether the tests can play a doorbell on the link: only on a bench with the stand-ins."""

IOT = _setting("PORCHLIGHT_IOT", "true" if STAND_INS else "false").lower() == "true"
"""Whether the server under test connects doorbells through IoT Core (on the bench, its stand-ins)."""

VIDEO = _setting("PORCHLIGHT_VIDEO", "false").lower() == "true"
"""Whether the server under test has live video (Kinesis Video Streams). The bench's does not."""

PUSH = _setting("PORCHLIGHT_PUSH", "false").lower() == "true"
"""Whether the server under test has the keys to send browser notifications. The bench's does not."""

ROLLBACK = _setting("PORCHLIGHT_ROLLBACK", "true").lower() == "true"
"""Whether publishing an older version again makes it the latest, rolling the
fleet back (quirk 10). The Python server does; Node, which the tests ran
against until it was switched off (2026-12-30), did not."""

RELEASE_TOKEN = _setting("PORCHLIGHT_RELEASE_TOKEN", _SERVER.get("RELEASE_TOKEN"))
"""What the build machine's publish script sends to publish a release. By
default the bench's own, from `bench/python.env`, which a real server refuses.
Never set it to a real server's: a release published there is offered to
every doorbell on it."""

CLIENT_ORIGIN = _setting("PORCHLIGHT_CLIENT_ORIGIN", "http://localhost:5173")
"""The app's address, the one origin the API lets browsers call it from."""

BENCH_ENV = _path("PORCHLIGHT_BENCH_ENV", "bench/cognito.env")
"""The laptop's own settings for the test user pool, made from Terraform's
output and not committed. The server under test reads the same file, and so
does its factory."""

_LOCAL = read_env_file(BENCH_ENV)

COGNITO_USER_POOL_ID = _setting("PORCHLIGHT_COGNITO_USER_POOL_ID", _LOCAL.get("COGNITO_USER_POOL_ID"))
"""The test user pool. Needed only by tests that sign people in."""

COGNITO_CLIENT_ID = _setting("PORCHLIGHT_COGNITO_CLIENT_ID", _LOCAL.get("COGNITO_CLIENT_ID"))
"""The app client the server under test checks tokens against."""

AWS_PROFILE = _setting("PORCHLIGHT_AWS_PROFILE", _LOCAL.get("AWS_PROFILE"))
"""The AWS profile for the admin calls; without one, the SDK's usual search (as in CI)."""
