"""The server's settings, read from the environment once.

Names match the Node server's where both have the setting (CLIENT_ORIGIN,
PORT), so one place's configuration means the same thing to either server.
Case doesn't matter: CLIENT_ORIGIN and client_origin are the same setting.
"""

from functools import cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(frozen=True)

    client_origin: str = "http://localhost:5173"
    """The app's address: the one origin browsers may call the API from."""

    host: str = "127.0.0.1"
    """Where the api listens. The image sets 0.0.0.0, since inside a
    container only the container's own network can see it. On a laptop it
    stays local."""

    port: int = 8000

    forwarded_allow_ips: str = "127.0.0.1"
    """The proxies trusted to say who the client is (X-Forwarded-For).
    Behind the load balancer this is the VPC's range. Then each address
    inside the range is skipped, and the client is the first one from the
    right that isn't. Trusting "*" would let a client pick its own address."""


@cache
def get_settings() -> Settings:
    """The settings, read on first use and kept for the life of the process."""
    return Settings()
