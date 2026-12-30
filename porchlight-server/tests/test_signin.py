"""The sign-in check, end to end through a real route: a fake Cognito on the
fake network signs tokens and answers GetUser, and the people are real
documents in the test database, written as Node's Mongoose writes them."""

import json
import secrets
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from porchlight.accounts._signin import INVALID, MISSING
from tests.helpers import FakeNetwork, b64url, new_key_pair, running, settings

POOL = "eu-west-1_TestPool"
CLIENT = "the-apps-client"
COGNITO = "cognito-idp.eu-west-1.amazonaws.com"
ISSUER = f"https://{COGNITO}/{POOL}"


@dataclass
class FakeCognito:
    """Signs tokens with its own keys, publishes them, and answers GetUser."""

    key: rsa.RSAPrivateKey = field(default_factory=lambda: rsa.generate_private_key(65537, 2048))
    kid: str = "key-1"
    reachable: bool = True
    people: dict[str, dict[str, str]] = field(default_factory=dict[str, dict[str, str]])
    """Attributes by access token, for GetUser."""

    def token(self, *, sub: str | None = None, signed_in: datetime | None = None, **claims: Any) -> str:
        now = int(time.time())
        sub = sub or secrets.token_hex(8)
        body = {
            "sub": sub,
            "iss": ISSUER,
            "client_id": CLIENT,
            "token_use": "access",
            "username": sub,
            "auth_time": int((signed_in or datetime.now(UTC)).timestamp()),
            "iat": now,
            "exp": now + 3600,
        }
        body.update(claims)
        return jwt.encode(body, self.key, algorithm="RS256", headers={"kid": self.kid})

    def person(self, email: str, *, verified: bool = True, name: str | None = None, **claims: Any) -> str:
        """A token for someone Cognito knows by this email."""
        token = self.token(**claims)
        attributes = {"email": email, "email_verified": "true" if verified else "false"}
        if name:
            attributes["name"] = name
        self.people[token] = attributes
        return token

    def answer(self, request: httpx2.Request) -> httpx2.Response:
        if not self.reachable:
            return httpx2.Response(503)
        if request.method == "GET" and request.url.path == f"/{POOL}/.well-known/jwks.json":
            jwk = json.loads(RSAAlgorithm.to_jwk(self.key.public_key()))
            return httpx2.Response(
                200, json={"keys": [{**jwk, "kid": self.kid, "alg": "RS256", "use": "sig"}]}
            )
        if request.headers.get("X-Amz-Target") == "AWSCognitoIdentityProviderService.GetUser":
            attributes = self.people.get(json.loads(request.content)["AccessToken"])
            if attributes is None:
                return httpx2.Response(400, json={"__type": "NotAuthorizedException"})
            listed = [{"Name": name, "Value": value} for name, value in attributes.items()]
            return httpx2.Response(200, json={"Username": "someone", "UserAttributes": listed})
        return httpx2.Response(404)


@pytest.fixture
def cognito(network: FakeNetwork) -> FakeCognito:
    fake = FakeCognito()
    network.answer(COGNITO, fake.answer)
    return fake


@pytest.fixture
def api(mongodb_uri: str, network: FakeNetwork, cognito: FakeCognito) -> Iterator[TestClient]:
    """The api with the real sign-in check, against the fake pool."""
    app_settings = settings(mongodb_uri, cognito_user_pool_id=POOL, cognito_client_id=CLIENT)
    with running(app_settings, network, signed_in=None) as client:
        yield client


def save_as(api: TestClient, authorization: str | None) -> httpx2.Response:
    """A route that needs a sign-in: saving a push subscription."""
    body = {
        "endpoint": f"https://fcm.googleapis.com/fcm/send/{secrets.token_hex(8)}",
        "keys": {"p256dh": new_key_pair().public_b64, "auth": b64url(secrets.token_bytes(16))},
    }
    headers = {"Authorization": authorization} if authorization is not None else {}
    return api.put("/api/push/subscriptions", json=body, headers=headers)


def email() -> str:
    return f"someone-{secrets.token_hex(6)}@example.com"


# Who the token belongs to


def test_a_new_identity_becomes_a_new_person_as_mongoose_writes_them(
    api: TestClient, cognito: FakeCognito, db: Database[dict[str, Any]]
) -> None:
    address = email()
    token = cognito.person(address.upper(), name="  Dana  ")

    answer = save_as(api, f"Bearer {token}")

    assert answer.status_code == 204
    person = db["users"].find_one({"email": address})
    assert person is not None
    assert set(person) == {"_id", "name", "email", "cognito", "createdAt", "updatedAt", "__v"}
    assert person["name"] == "Dana"
    assert person["__v"] == 0
    claims = jwt.decode(token, options={"verify_signature": False})
    assert person["cognito"] == [{"sub": claims["sub"], "username": claims["username"]}]
    assert db["pushsubscriptions"].find_one({"user": person["_id"]}) is not None


def test_a_known_identity_is_not_asked_about_again(
    api: TestClient, cognito: FakeCognito, network: FakeNetwork
) -> None:
    token = cognito.person(email())
    save_as(api, f"Bearer {token}")
    asked = len([r for r in network.to(COGNITO) if r.method == "POST"])

    assert save_as(api, f"Bearer {token}").status_code == 204
    assert len([r for r in network.to(COGNITO) if r.method == "POST"]) == asked == 1


def test_a_second_identity_with_the_same_email_is_linked_to_the_same_person(
    api: TestClient, cognito: FakeCognito, db: Database[dict[str, Any]]
) -> None:
    address = email()
    save_as(api, f"Bearer {cognito.person(address)}")

    assert save_as(api, f"Bearer {cognito.person(address)}").status_code == 204

    [person] = db["users"].find({"email": address})
    assert len(person["cognito"]) == 2


def test_a_new_person_without_a_name_is_named_from_their_email(
    api: TestClient, cognito: FakeCognito, db: Database[dict[str, Any]]
) -> None:
    address = email()
    save_as(api, f"Bearer {cognito.person(address)}")

    person = db["users"].find_one({"email": address})
    assert person is not None
    assert person["name"] == address.split("@")[0]


def test_an_unverified_email_is_not_let_in(api: TestClient, cognito: FakeCognito) -> None:
    answer = save_as(api, f"Bearer {cognito.person(email(), verified=False)}")

    assert answer.status_code == 401
    assert answer.json() == {"error": INVALID}


def test_an_identity_cognito_no_longer_knows_is_not_let_in(api: TestClient, cognito: FakeCognito) -> None:
    assert save_as(api, f"Bearer {cognito.token()}").status_code == 401


# Signing out everywhere


def test_a_session_from_before_signing_out_everywhere_is_over(
    api: TestClient, cognito: FakeCognito, db: Database[dict[str, Any]]
) -> None:
    address = email()
    signed_in = datetime.now(UTC) - timedelta(hours=1)
    token = cognito.person(address, signed_in=signed_in)
    assert save_as(api, f"Bearer {token}").status_code == 204

    db["users"].update_one({"email": address}, {"$set": {"signedOutAt": signed_in + timedelta(minutes=5)}})

    assert save_as(api, f"Bearer {token}").status_code == 401


def test_a_session_from_after_signing_out_everywhere_goes_on(
    api: TestClient, cognito: FakeCognito, db: Database[dict[str, Any]]
) -> None:
    address = email()
    save_as(api, f"Bearer {cognito.person(address)}")
    db["users"].update_one(
        {"email": address}, {"$set": {"signedOutAt": datetime.now(UTC) - timedelta(hours=1)}}
    )
    person = db["users"].find_one({"email": address})
    assert person is not None

    token = cognito.token(sub=person["cognito"][0]["sub"])
    assert save_as(api, f"Bearer {token}").status_code == 204


# Tokens that aren't accepted


@pytest.mark.parametrize("authorization", [None, "", "Bearer", "Bearer ", "Basic abc", "bearer abc"])
def test_without_a_bearer_token_it_is_401(api: TestClient, authorization: str | None) -> None:
    answer = save_as(api, authorization)

    assert answer.status_code == 401
    assert answer.json() == {"error": MISSING}


@pytest.mark.parametrize(
    "claims",
    [
        {"client_id": "another-client"},
        {"token_use": "id"},
        {"iss": "https://cognito-idp.eu-west-1.amazonaws.com/eu-west-1_Other"},
        {"exp": int(time.time()) - 10},
    ],
    ids=["another client", "an id token", "another pool", "expired"],
)
def test_a_token_that_isnt_ours_is_401(api: TestClient, cognito: FakeCognito, claims: dict[str, Any]) -> None:
    answer = save_as(api, f"Bearer {cognito.person(email(), **claims)}")

    assert answer.status_code == 401
    assert answer.json() == {"error": INVALID}


def test_a_token_signed_with_another_key_is_401(api: TestClient, cognito: FakeCognito) -> None:
    forger = FakeCognito(kid=cognito.kid)

    assert save_as(api, f"Bearer {forger.person(email())}").status_code == 401


def test_rubbish_is_401(api: TestClient) -> None:
    assert save_as(api, "Bearer not.a.token").status_code == 401


def test_when_cognitos_keys_cant_be_fetched_it_is_500_not_401(api: TestClient, cognito: FakeCognito) -> None:
    """A blip at Cognito must never look like a bad token, which would sign people out."""
    cognito.reachable = False

    answer = save_as(api, f"Bearer {cognito.person(email())}")

    assert answer.status_code == 500


def test_without_cognito_set_up_nothing_is_accepted(
    mongodb_uri: str, network: FakeNetwork, cognito: FakeCognito
) -> None:
    with running(settings(mongodb_uri), network, signed_in=None) as api:
        assert save_as(api, f"Bearer {cognito.person(email())}").status_code == 401


def test_a_new_key_is_fetched_but_not_more_than_every_ten_seconds(
    api: TestClient, cognito: FakeCognito, network: FakeNetwork
) -> None:
    save_as(api, f"Bearer {cognito.person(email())}")
    fetches = len([r for r in network.to(COGNITO) if r.method == "GET"])

    cognito.kid = "key-2"  # Cognito rotates its key.
    save_as(api, f"Bearer {cognito.person(email())}")
    save_as(api, f"Bearer {cognito.person(email())}")

    # One fetch at the first token, then none for ten seconds, however many
    # tokens name a key it hasn't seen.
    assert fetches == 1
    assert len([r for r in network.to(COGNITO) if r.method == "GET"]) == 1


# The database's rules, made at start as Node's Mongoose made them, so a new
# database has them without Node.


def test_the_people_and_their_browsers_indexes_are_made_at_start(
    api: TestClient, db: Database[dict[str, Any]]
) -> None:
    users = db["users"].index_information()
    subscriptions = db["pushsubscriptions"].index_information()

    assert users["email_1"]["key"] == [("email", 1)]
    assert users["email_1"]["unique"] is True
    assert users["cognito.sub_1"]["key"] == [("cognito.sub", 1)]
    assert (users["cognito.sub_1"]["unique"], users["cognito.sub_1"]["sparse"]) == (True, True)
    assert subscriptions["user_1"]["key"] == [("user", 1)]
    assert "unique" not in subscriptions["user_1"]
    assert subscriptions["endpoint_1"]["unique"] is True


def test_one_person_per_email_and_per_identity(api: TestClient, db: Database[dict[str, Any]]) -> None:
    address = email()
    db["users"].insert_one({"email": address, "cognito": [{"sub": "sub-1", "username": "u1"}]})

    with pytest.raises(DuplicateKeyError):
        db["users"].insert_one({"email": address, "cognito": []})
    with pytest.raises(DuplicateKeyError):
        db["users"].insert_one({"email": email(), "cognito": [{"sub": "sub-1", "username": "u2"}]})
    # Sparse: any number of people without an identity yet.
    db["users"].insert_many([{"email": email()}, {"email": email()}])
