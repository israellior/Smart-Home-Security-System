"""The server's settings, read from the environment once.

Names match the Node server's where both have the setting (CLIENT_ORIGIN,
PORT, MONGODB_URI, COGNITO_*, VAPID_*, RELEASE_TOKEN, STORAGE_*,
AWS_REGION, REDIS_URL, REDIS_IAM_CACHE, IOT_DATA_ENDPOINT, DEVICE_INBOX_URL,
IOT_DEVICE_POLICY), so one place's configuration means
the same thing to either server. Case doesn't matter: CLIENT_ORIGIN and
client_origin are the same setting.
"""

from functools import cache
from typing import Self
from urllib.parse import urlsplit

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(frozen=True)

    mongodb_uri: SecretStr
    """The database, which the Node server shares until step 4 is done. The
    path names the database (`mongodb://host/porchlight`). Required: without
    it the health check would pass while every real route failed."""

    client_origin: str = "http://localhost:5173"
    """The app's address: the one origin browsers may call the API from."""

    public_api_url: str | None = None
    """This API's own address, as a doorbell calls it: what `porchlight mint`
    writes on a birth certificate (factory.py). Nothing else uses it."""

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

    max_body_bytes: int = 100 * 1024
    """The largest request body accepted: Node's limit for JSON (express.json)."""

    cognito_user_pool_id: str | None = None
    """Who signs people in (eu-west-1_AbCdEfGhI). With the client id, or
    neither: without them no token is accepted at all."""

    cognito_client_id: str | None = None
    """The app's client of that pool. Tokens for any other client are refused."""

    vapid_public_key: str | None = None
    """The push key pair, as web-push makes it (base64url: the 65-byte
    public point, the 32-byte private number). The same pair Node signs
    with, since every browser's subscription was made for that public key.
    Both, or neither: without them notifications are off."""

    vapid_private_key: SecretStr | None = None

    vapid_subject: str | None = None
    """Who the push services may contact about our traffic. CLIENT_ORIGIN if unset, as in Node."""

    release_token: SecretStr | None = None
    """What the build machine's publish script sends to register and publish
    a release. Without it publishing answers 503: no publish endpoint at all,
    rather than an open one."""

    storage_bucket: str | None = None
    """The bucket the doorbells' software bundles go to (under releases/),
    shared with Node's clips and photos. Without it (or without a region or
    an endpoint) registering a release answers 503."""

    aws_region: str | None = None
    """The bucket's region."""

    storage_endpoint: str | None = None
    """Only for an S3 stand-in, such as the bench's S3Mock. Unset in
    production, which means Amazon S3."""

    storage_access_key_id: str | None = None
    """The storage user's key (iam.tf), Node's. Both, or neither. Signs
    everything for a stand-in (STORAGE_ENDPOINT set). In AWS it signs only
    the links that must last hours, the faces' photo links for the doorbell
    (two hours): a link dies with the credentials that signed it, and the
    task role's are temporary. Everything else signs with the task role,
    which the SDK finds on ECS."""

    storage_secret_access_key: SecretStr | None = None

    iot_data_endpoint: str | None = None
    """IoT Core's data endpoint (<prefix>-ats.iot.<region>.amazonaws.com),
    through which everything said to a doorbell is published (doorbell_link.py).
    With or without https://, as Node takes it. Without it the doorbells are
    told nothing, as if every one were offline."""

    device_inbox_url: str | None = None
    """The doorbells' inbox: the SQS queue IoT Core's rules put everything
    the doorbells say into (iot.tf), which the worker reads
    (devicelink/_inbox.py). With IOT_DATA_ENDPOINT, since the reader answers
    the doorbells through it. Without it the worker reads nothing, and only
    runs the update round. AWS_ENDPOINT_URL_SQS points it at a stand-in."""

    iot_device_policy: str | None = None
    """The IoT Core policy a doorbell's certificate is given when it is issued
    one (/iot-certificate): what the doorbell may do on IoT Core. With
    IOT_DATA_ENDPOINT, where the doorbell is told to connect. Without it the
    doorbell is told this server doesn't connect doorbells through IoT Core."""

    iot_data_ca_bundle: str | None = None
    """Only for a stand-in of IoT Core with a certificate of its own, such as
    the contract tests' fake: a PEM file the link trusts, for that client
    alone. Unset in production."""

    redis_url: SecretStr | None = None
    """Redis, which every copy of this server and Node share: live news for
    the browsers' sockets (Node passes it on while it holds them), and the
    leases that let one copy do a job meant to be done once. rediss:// in AWS
    (ElastiCache Serverless only takes TLS). Without it the news goes nowhere
    and every lease is granted, which is right for a single copy."""

    redis_iam_cache: str | None = None
    """The ElastiCache Serverless cache's name, to sign in to it with the task
    role (shared/redis.py, AwsPass) as REDIS_URL's user, which then has no
    password. Unset on the bench, whose Redis takes anyone."""

    claim_code_pepper: SecretStr | None = None
    """The key claim codes are hashed with, Node's own (the same parameter), so
    a code printed on hardware Node set up still matches. Under 16 characters
    claiming answers 503, as in Node."""

    video_credentials_endpoint: str | None = None
    """IoT Core's credentials endpoint, through which the doorbells get their
    KVS keys. With VIDEO_ROLE_ALIAS it says live video is set up (Node's
    test): deleting a doorbell then deletes its KVS channel and stream too."""

    video_role_alias: str | None = None
    """The role alias the doorbells' KVS keys come from (iot.tf)."""

    cognito_admin_via_cli: bool = False
    """Only for the bench, never in AWS: Cognito's admin calls (signing out
    everywhere, deleting an account) are signed with what `aws configure
    export-credentials` gives for AWS_PROFILE, as the contract tests sign
    theirs. The bench's other AWS calls go to stand-ins with stand-in keys,
    and the test user pool is real. In AWS the task role signs them."""

    aws_profile: str | None = None
    """The AWS CLI profile COGNITO_ADMIN_VIA_CLI reads (the bench's
    cognito.env names it). Nothing else reads it here."""

    @property
    def video_configured(self) -> bool:
        return self.video_credentials_endpoint is not None and self.video_role_alias is not None

    @property
    def certificates_configured(self) -> bool:
        """Whether a doorbell can be issued an IoT Core certificate here."""
        return self.iot_data_endpoint is not None and self.iot_device_policy is not None

    @property
    def storage_configured(self) -> bool:
        return self.storage_bucket is not None and (self.aws_region or self.storage_endpoint) is not None

    @model_validator(mode="after")
    def _pairs_go_together(self) -> Self:
        if (self.cognito_user_pool_id is None) != (self.cognito_client_id is None):
            raise ValueError("COGNITO_USER_POOL_ID and COGNITO_CLIENT_ID go together: set both, or neither.")
        if (self.vapid_public_key is None) != (self.vapid_private_key is None):
            raise ValueError("VAPID_PUBLIC_KEY and VAPID_PRIVATE_KEY go together: set both, or neither.")
        if (self.storage_access_key_id is None) != (self.storage_secret_access_key is None):
            raise ValueError(
                "STORAGE_ACCESS_KEY_ID and STORAGE_SECRET_ACCESS_KEY go together: set both, or neither."
            )
        for name, value in (
            ("DEVICE_INBOX_URL", self.device_inbox_url),
            ("IOT_DEVICE_POLICY", self.iot_device_policy),
        ):
            if value is not None and self.iot_data_endpoint is None:
                raise ValueError(f"{name} takes IOT_DATA_ENDPOINT: it is half of a link to the doorbells.")
        if self.cognito_admin_via_cli and not self.aws_profile:
            raise ValueError("COGNITO_ADMIN_VIA_CLI takes AWS_PROFILE: the profile `aws login` signed in.")
        if self.redis_iam_cache is not None:
            parts = urlsplit(self.redis_url.get_secret_value()) if self.redis_url else None
            if parts is None or not parts.username or parts.password is not None or not self.aws_region:
                raise ValueError(
                    "REDIS_IAM_CACHE takes REDIS_URL with a user and no password"
                    " (rediss://<user>@<address>:6379), and AWS_REGION."
                )
        return self


@cache
def get_settings() -> Settings:
    """The settings, read on first use and kept for the life of the process."""
    return Settings()  # pyright: ignore[reportCallIssue]  # pydantic-settings fills the fields from the environment
