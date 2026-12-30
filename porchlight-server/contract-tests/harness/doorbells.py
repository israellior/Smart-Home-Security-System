"""Makes doorbells for the tests.

There is no endpoint for this on purpose: a doorbell's credential is made
only at the factory (`porchlight mint`, porchlight/factory.py), never over
the network. So this runs the server's own factory command, set in
harness.bench, with the bench server's settings, and reads the birth
certificate it prints.
"""

import json
import os
import secrets
import subprocess
from dataclasses import dataclass, field

from harness import bench

_ALPHABET = "abcdefghijkmnpqrstuvwxyz23456789"


@dataclass(frozen=True)
class Doorbell:
    """A doorbell as the factory makes it: the parts of its birth certificate the tests use."""

    device_id: str
    """Its name in paths and topics, such as ct-k3j9xq2m."""

    credential: str = field(repr=False)
    """What it sends as Authorization: Bearer ..."""

    claim_code: str | None = field(default=None, repr=False)
    """The one-time code on its sticker, which makes the first person to type it the owner."""

    @property
    def authorization(self) -> str:
        return f"Bearer {self.credential}"


def random_id(length: int) -> str:
    """Lower case letters and digits, without the ones that look alike."""
    return "".join(secrets.choice(_ALPHABET) for _ in range(length))


def _factory_environment() -> dict[str, str]:
    """The server's settings on the bench, as its api is started with them
    (README.md, step 2). Without this run's own environment: `uv run` in
    porchlight-server takes that project's, and says so if VIRTUAL_ENV
    names this one's."""
    inherited = {name: value for name, value in os.environ.items() if name != "VIRTUAL_ENV"}
    return {**inherited, **bench.read_env_file(bench.MINT_ENV), **bench.read_env_file(bench.BENCH_ENV)}


def mint() -> Doorbell:
    """A new doorbell with a fresh id, so tests never share one."""
    device_id = f"ct-{random_id(8)}"
    command = [*bench.MINT_COMMAND, device_id]
    try:
        done = subprocess.run(
            command,
            cwd=bench.MINT_DIR,
            env=_factory_environment(),
            capture_output=True,
            encoding="utf-8",
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"Could not run {' '.join(command)}") from e
    if done.returncode != 0:
        raise RuntimeError(f"Minting {device_id} failed:\n{done.stderr}")

    certificate = json.loads(done.stdout)
    return Doorbell(certificate["deviceId"], certificate["credential"], certificate["claimCode"])
