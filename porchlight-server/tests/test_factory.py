"""The doorbell factory: `porchlight mint` (factory.py, doorbells/_minting.py),
Node's scripts/mint-device.mjs ported. What matters most is that what it
prints works: the credential signs the doorbell in, the claim code claims
it, and the birth certificate has the fields the doorbell's first boot reads.
"""

import argparse
import asyncio
import csv
import json
import os
import re
import secrets
import stat
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pymongo import AsyncMongoClient
from pymongo.database import Database

from porchlight import doorbells, factory
from porchlight.__main__ import main
from porchlight.doorbells import Factory, Minted
from porchlight.doorbells import _minting as minting
from porchlight.doorbells._access import parse_credential, secret_matches
from porchlight.doorbells._certificates import Certificate
from porchlight.doorbells._codes import ALPHABET, claim_hash
from porchlight.shared.resources import Resources
from porchlight.shared.settings import Settings
from tests.helpers import FakeNetwork, SignedInAs, a_porch, running, settings

KEY = "unit-test-factory-key-0123"
"""The claim codes' key here (CLAIM_CODE_PEPPER)."""

URL = "https://api.porchlight.example"

CERTIFICATE_FIELDS = ["deviceId", "credential", "url", "name", "setupSsid", "setupPassword", "claimCode"]
"""The birth certificate's fields in order: the contract with the doorbell's
first boot (pi/porchlight-firstboot.py in the device repository)."""

NODE_MINTED_FIELDS = {
    "_id", "name", "location", "sensitivity", "connected", "presence", "credentialHash",
    "provisionedAt", "iotCertificateId", "iotCertificateIssuedAt", "video", "lastContactAt",
    "claimCodeHash", "claimedAt", "firmware", "setupSsid", "autoUpdate", "timeZone", "update",
    "failedVersion", "motionAlertedAt", "facesRevision", "faces", "createdAt", "updatedAt", "__v",
    "deviceId",
}  # fmt: skip
"""A new doorbell as Node's script saved it: every default, and its device id."""

CODE = f"[{ALPHABET}]"


@pytest.fixture
def factory_settings(mongodb_uri: str) -> Settings:
    return settings(mongodb_uri, claim_code_pepper=SecretStr(KEY), public_api_url=URL)


@pytest.fixture
def app(factory_settings: Settings, network: FakeNetwork, signed_in: SignedInAs) -> Iterator[TestClient]:
    """The api on the same database, to try what the factory printed."""
    with running(factory_settings, network, signed_in) as client:
        yield client


def mint(app_settings: Settings, *argv: str) -> int:
    """`porchlight mint` with these options, on these settings."""
    parser = argparse.ArgumentParser()
    factory.add_arguments(parser)
    return factory.run(parser.parse_args(list(argv)), app_settings)


def new_device_id() -> str:
    return f"mint-{secrets.token_hex(4)}"


def born(capsys: pytest.CaptureFixture[str], app_settings: Settings, *argv: str) -> dict[str, str]:
    """The birth certificate `--json` prints, and nothing else on stdout."""
    assert mint(app_settings, *argv, "--json") == 0
    return json.loads(capsys.readouterr().out)


def signs_in(app: TestClient, device_id: str, credential: str) -> int:
    """What the doorbell's own call answers with this credential."""
    return app.get(
        f"/api/devices/{device_id}/self", headers={"Authorization": f"Bearer {credential}"}
    ).status_code


def stored(db: Database[dict[str, Any]], device_id: str) -> dict[str, Any]:
    found = db["devices"].find_one({"deviceId": device_id})
    assert found is not None
    return found


# One doorbell


def test_what_the_factory_prints_signs_the_doorbell_in_and_claims_it(
    app: TestClient,
    db: Database[dict[str, Any]],
    factory_settings: Settings,
    capsys: pytest.CaptureFixture[str],
) -> None:
    device_id = new_device_id()

    certificate = born(capsys, factory_settings, "--device-id", device_id, "--name", "Back Door")

    assert list(certificate) == CERTIFICATE_FIELDS
    assert (certificate["deviceId"], certificate["url"], certificate["name"]) == (device_id, URL, "Back Door")
    assert signs_in(app, device_id, certificate["credential"]) == 200
    claimed = app.post("/api/devices/claim", json={"claimCode": certificate["claimCode"]})
    assert claimed.status_code == 201, claimed.text
    assert claimed.json()["device"]["role"] == "owner"
    assert stored(db, device_id)["claimedAt"] is not None


def test_the_secrets_have_their_shapes_and_only_their_hashes_are_stored(
    db: Database[dict[str, Any]], factory_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    device_id = new_device_id()

    certificate = born(capsys, factory_settings, "--device-id", f"  {device_id.upper()} ")

    assert re.fullmatch(f"pl_{device_id}_[A-Za-z0-9_-]{{43}}", certificate["credential"])
    parsed = parse_credential(certificate["credential"])
    assert parsed is not None
    assert parsed[0] == device_id
    record = stored(db, device_id)
    assert secret_matches(parsed[1], record["credentialHash"])
    assert re.fullmatch(f"{CODE}{{6}}", certificate["claimCode"])
    assert record["claimCodeHash"] == claim_hash(KEY, certificate["claimCode"])
    assert re.fullmatch(f"Porchlight-{CODE}{{4}}", certificate["setupSsid"])
    assert re.fullmatch(f"{CODE}{{12}}", certificate["setupPassword"])
    # The setup Wi-Fi is on the card and the label, never in the database.
    assert certificate["setupSsid"] not in str(record)
    assert certificate["setupPassword"] not in str(record)
    assert certificate["credential"] not in str(record)


def test_a_new_doorbell_is_stored_as_nodes_script_stored_it(
    db: Database[dict[str, Any]], factory_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    device_id = new_device_id()

    born(capsys, factory_settings, "--device-id", device_id, "--location", "Gate")

    record = stored(db, device_id)
    assert set(record) == NODE_MINTED_FIELDS
    assert (record["name"], record["location"], record["claimedAt"], record["__v"]) == (
        "Front Door",
        "Gate",
        None,
        0,
    )
    assert record["provisionedAt"] == record["createdAt"] == record["updatedAt"]


def test_by_hand_it_prints_the_secrets_once_in_words(
    factory_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    device_id = new_device_id()

    assert mint(factory_settings, "--device-id", device_id, "--name", "Side Door") == 0

    words = capsys.readouterr().out
    assert "  Provisioned" in words
    assert f"  device id    {device_id}" in words
    assert re.search(f"  credential   pl_{device_id}_", words)
    assert re.search(f"  claim code   {CODE}{{6}}\n", words)
    assert re.search(f"  setup wi-fi  Porchlight-{CODE}{{4}} / {CODE}{{12}}\n", words)


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        ([], "--device-id is required."),
        (["--device-id", "x"], '"x" is not a valid device id'),
        (["--device-id", "porch_1"], '"porch_1" is not a valid device id'),
        (["--device-id", "mint-x", "--attach", "nope"], '--attach needs a device id; "nope" is not one.'),
        (["--device-id", "mint-x", "--attach", "0" * 24], f"No doorbell with id {'0' * 24}."),
    ],
)
def test_a_request_that_cant_be_minted_is_refused_in_words(
    factory_settings: Settings, capsys: pytest.CaptureFixture[str], argv: list[str], said: str
) -> None:
    assert mint(factory_settings, *argv) == 1

    assert said in capsys.readouterr().err


def test_without_the_claim_key_nothing_is_minted(
    mongodb_uri: str, db: Database[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    device_id = new_device_id()
    short = settings(mongodb_uri, claim_code_pepper=SecretStr("too-short"), public_api_url=URL)

    assert mint(settings(mongodb_uri, public_api_url=URL), "--device-id", device_id) == 1
    assert mint(short, "--device-id", device_id) == 1

    assert capsys.readouterr().err.count("CLAIM_CODE_PEPPER is not set") == 2
    assert db["devices"].find_one({"deviceId": device_id}) is None


def test_the_server_url_comes_from_the_option_or_the_setting(
    mongodb_uri: str, db: Database[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    device_id = new_device_id()
    no_url = settings(mongodb_uri, claim_code_pepper=SecretStr(KEY))

    assert mint(no_url, "--device-id", device_id) == 1
    assert "No server url." in capsys.readouterr().err
    assert db["devices"].find_one({"deviceId": device_id}) is None

    assert born(capsys, no_url, "--device-id", device_id, "--url", "https://other.example")["url"] == (
        "https://other.example"
    )


# A doorbell minted before


def test_a_doorbell_minted_already_needs_force(
    db: Database[dict[str, Any]], factory_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    device_id = new_device_id()
    born(capsys, factory_settings, "--device-id", device_id)
    before = stored(db, device_id)

    assert mint(factory_settings, "--device-id", device_id) == 1

    assert f'"{device_id}" is already provisioned. Re-run with --force' in capsys.readouterr().err
    assert stored(db, device_id) == before


def test_a_re_mint_stops_the_old_credential_and_keeps_the_people(
    app: TestClient,
    db: Database[dict[str, Any]],
    factory_settings: Settings,
    signed_in: SignedInAs,
    capsys: pytest.CaptureFixture[str],
) -> None:
    device_id = new_device_id()
    first = born(capsys, factory_settings, "--device-id", device_id)
    db["users"].insert_one(
        {"_id": signed_in.caller.user_id, "name": "Lior", "email": f"{signed_in.caller.user_id}@example.com"}
    )
    assert app.post("/api/devices/claim", json={"claimCode": first["claimCode"]}).status_code == 201
    record = stored(db, device_id)

    second = born(capsys, factory_settings, "--device-id", device_id, "--force")

    # Claimed already: no second live way to own it, so no claim code.
    assert list(second) == CERTIFICATE_FIELDS[:-1]
    assert signs_in(app, device_id, first["credential"]) == 401
    assert signs_in(app, device_id, second["credential"]) == 200
    after = stored(db, device_id)
    assert (after["_id"], after["claimedAt"], after["claimCodeHash"]) == (
        record["_id"],
        record["claimedAt"],
        record["claimCodeHash"],
    )
    assert db["memberships"].count_documents({"device": record["_id"], "role": "owner"}) == 1

    assert mint(factory_settings, "--device-id", device_id, "--force") == 0
    words = capsys.readouterr().out
    assert "  RE-MINTED - the previous credential no longer works" in words
    assert f"  owner        {signed_in.caller.user_id}@example.com (claimed already)" in words
    assert "  claim code   " not in words


def test_reclaiming_is_refused_while_it_has_an_owner(
    app: TestClient,
    db: Database[dict[str, Any]],
    factory_settings: Settings,
    capsys: pytest.CaptureFixture[str],
) -> None:
    device_id = new_device_id()
    first = born(capsys, factory_settings, "--device-id", device_id)
    assert app.post("/api/devices/claim", json={"claimCode": first["claimCode"]}).status_code == 201
    before = stored(db, device_id)

    assert mint(factory_settings, "--device-id", device_id, "--force", "--reclaim") == 1

    assert "Front Door still has an owner." in capsys.readouterr().err
    assert stored(db, device_id) == before
    assert signs_in(app, device_id, first["credential"]) == 200


def test_reclaiming_a_doorbell_nobody_owns_makes_it_claimable_again(
    app: TestClient,
    db: Database[dict[str, Any]],
    factory_settings: Settings,
    capsys: pytest.CaptureFixture[str],
) -> None:
    device_id = new_device_id()
    first = born(capsys, factory_settings, "--device-id", device_id)
    assert app.post("/api/devices/claim", json={"claimCode": first["claimCode"]}).status_code == 201
    db["memberships"].delete_many({"device": stored(db, device_id)["_id"]})

    again = born(capsys, factory_settings, "--device-id", device_id, "--force", "--reclaim")

    assert list(again) == CERTIFICATE_FIELDS
    assert stored(db, device_id)["claimedAt"] is None
    assert app.post("/api/devices/claim", json={"claimCode": again["claimCode"]}).status_code == 201


def test_hardware_for_a_doorbell_made_in_the_app(
    app: TestClient,
    db: Database[dict[str, Any]],
    factory_settings: Settings,
    capsys: pytest.CaptureFixture[str],
) -> None:
    made = app.post("/api/devices", json={"name": "Garage", "location": "Back"})
    assert made.status_code == 201, made.text
    record_id = made.json()["device"]["_id"]
    device_id = new_device_id()

    certificate = born(capsys, factory_settings, "--device-id", device_id, "--attach", record_id)

    assert certificate["name"] == "Garage"
    record = stored(db, device_id)
    assert (str(record["_id"]), record["location"]) == (record_id, "Back")
    assert signs_in(app, device_id, certificate["credential"]) == 200

    assert mint(factory_settings, "--device-id", new_device_id(), "--attach", record_id) == 1
    assert "Garage already has hardware provisioned. Re-run with --force" in capsys.readouterr().err


# What can go wrong underneath


def test_a_claim_code_already_out_is_drawn_again(
    db: Database[dict[str, Any]],
    factory_settings: Settings,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    taken = "".join(secrets.choice(ALPHABET) for _ in range(6))
    fresh = "".join(secrets.choice(ALPHABET) for _ in range(6))
    born(capsys, factory_settings, "--device-id", new_device_id())  # the indexes
    a_porch(db, claimCodeHash=claim_hash(KEY, taken), claimedAt=None)
    draws = iter([taken, taken, fresh])
    monkeypatch.setattr(minting, "new_claim_code", lambda: next(draws))
    device_id = new_device_id()

    assert born(capsys, factory_settings, "--device-id", device_id)["claimCode"] == fresh
    assert stored(db, device_id)["claimCodeHash"] == claim_hash(KEY, fresh)


def test_two_runs_minting_one_device_id_at_once_leave_one(
    db: Database[dict[str, Any]],
    factory_settings: Settings,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device_id = new_device_id()
    first = born(capsys, factory_settings, "--device-id", device_id)

    async def nothing_there(*_: object, **__: object) -> None:
        return None

    # The other run saved it between this one's look and its save.
    monkeypatch.setattr(Factory, "_which", nothing_there)
    assert mint(factory_settings, "--device-id", device_id) == 1

    assert f'Another doorbell is already provisioned as "{device_id}".' in capsys.readouterr().err
    assert db["devices"].count_documents({"deviceId": device_id}) == 1
    assert stored(db, device_id)["claimCodeHash"] == claim_hash(KEY, first["claimCode"])


@dataclass
class StandInIdentities:
    """IoT Core as the factory reaches it: only retiring."""

    retired: list[tuple[str, str | None, bool]] = field(default_factory=list[tuple[str, str | None, bool]])
    failing: bool = False

    async def sign(self, csr: str) -> Certificate:
        raise AssertionError("the factory signs nothing")

    async def attach(self, thing_name: str, certificate_arn: str, policy: str) -> None:
        raise AssertionError("the factory attaches nothing")

    async def retire(self, certificate_arn: str, thing_name: str) -> None:
        raise AssertionError("the factory retires all or nothing")

    async def retire_all(self, thing_name: str, *, keep: str | None = None, keep_thing: bool = False) -> int:
        if self.failing:
            raise ConnectionError("IoT Core can't be reached")
        self.retired.append((thing_name, keep, keep_thing))
        return 2


@pytest.fixture
def identities(monkeypatch: pytest.MonkeyPatch) -> StandInIdentities:
    """IoT Core, standing in for the one the factory would reach."""
    stand_in = StandInIdentities()

    def with_stand_in(r: Resources, *, key: str) -> Factory:
        return Factory(r.db, stand_in, key=key)

    monkeypatch.setattr(doorbells, "factory", with_stand_in)
    return stand_in


def test_a_re_mint_retires_the_old_certificates_and_keeps_the_thing(
    factory_settings: Settings, capsys: pytest.CaptureFixture[str], identities: StandInIdentities
) -> None:
    device_id = new_device_id()
    born(capsys, factory_settings, "--device-id", device_id)
    assert identities.retired == []  # nothing to retire on a first mint

    assert mint(factory_settings, "--device-id", device_id, "--force") == 0

    # The re-flashed doorbell comes back as the same thing in IoT Core.
    assert identities.retired == [(device_id, None, True)]
    assert "Retired 2 IoT Core certificate(s) of the old credential." in capsys.readouterr().out


def test_a_certificate_that_wont_retire_leaves_the_re_mint_standing(
    app: TestClient,
    factory_settings: Settings,
    capsys: pytest.CaptureFixture[str],
    identities: StandInIdentities,
) -> None:
    device_id = new_device_id()
    born(capsys, factory_settings, "--device-id", device_id)
    identities.failing = True

    assert mint(factory_settings, "--device-id", device_id, "--force", "--json") == 0

    printed = capsys.readouterr()
    assert signs_in(app, device_id, json.loads(printed.out)["credential"]) == 200
    warning = printed.err
    assert (
        "WARNING: the old IoT Core certificate could not be retired (IoT Core can't be reached)." in warning
    )
    assert "Delete it in the IoT console" in warning


def test_no_free_claim_code_after_five_draws_saves_nothing(
    mongodb_uri: str, db: Database[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    taken = "".join(secrets.choice(ALPHABET) for _ in range(6))
    a_porch(db, claimCodeHash=claim_hash(KEY, taken), claimedAt=None)
    monkeypatch.setattr(minting, "new_claim_code", lambda: taken)
    device_id = new_device_id()

    async def mint_one() -> Minted:
        client: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(mongodb_uri, tz_aware=True)
        try:
            made = Factory(client.get_default_database(), StandInIdentities(), key=KEY)
            await made.prepare()
            return await made.mint(device_id)
        finally:
            await client.close()

    with pytest.raises(doorbells.MintRefused, match="No free claim code after five draws"):
        asyncio.run(mint_one())
    assert db["devices"].find_one({"deviceId": device_id}) is None


# A production run


def read_card(cards: Path, device_id: str) -> dict[str, str]:
    return json.loads((cards / device_id / "porchlight.json").read_text(encoding="utf-8"))


def test_a_batch_writes_a_card_and_a_label_per_unit(
    app: TestClient,
    db: Database[dict[str, Any]],
    factory_settings: Settings,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prefix = f"b{secrets.token_hex(3)}"
    cards = tmp_path / "cards"

    assert (
        mint(factory_settings, "--batch", "3", "--prefix", prefix, "--name", "Porch", "--out", str(cards))
        == 0
    )

    ids = [f"{prefix}-0001", f"{prefix}-0002", f"{prefix}-0003"]
    assert sorted(path.name for path in cards.iterdir()) == [*ids, "labels.csv"]
    certificates = [read_card(cards, device_id) for device_id in ids]
    assert all(list(certificate) == CERTIFICATE_FIELDS for certificate in certificates)
    assert len({certificate["credential"] for certificate in certificates}) == 3
    for device_id, certificate in zip(ids, certificates, strict=True):
        assert (certificate["deviceId"], certificate["name"]) == (device_id, "Porch")
        assert signs_in(app, device_id, certificate["credential"]) == 200
    with (cards / "labels.csv").open(encoding="utf-8", newline="") as file:
        labels = list(csv.DictReader(file))
    assert [row["deviceId"] for row in labels] == ids
    for row, certificate in zip(labels, certificates, strict=True):
        assert row["claimCode"] == row["qr"] == certificate["claimCode"]
        assert (row["setupSsid"], row["setupPassword"]) == (
            certificate["setupSsid"],
            certificate["setupPassword"],
        )
        assert row["record"] == str(stored(db, row["deviceId"])["_id"])
    if os.name == "posix":
        assert stat.S_IMODE((cards / "labels.csv").stat().st_mode) == 0o600
        assert stat.S_IMODE((cards / ids[0] / "porchlight.json").stat().st_mode) == 0o600
    # The secrets are in the files, not on the terminal.
    words = capsys.readouterr().out
    assert certificates[0]["credential"] not in words
    assert "  3 certificates written to" in words


def test_the_next_batch_carries_on_where_the_last_stopped(
    db: Database[dict[str, Any]], factory_settings: Settings, tmp_path: Path
) -> None:
    prefix = f"b{secrets.token_hex(3)}"
    assert mint(factory_settings, "--batch", "2", "--prefix", prefix, "--out", str(tmp_path / "one")) == 0

    assert mint(factory_settings, "--batch", "2", "--prefix", prefix, "--out", str(tmp_path / "two")) == 0

    assert sorted(path.name for path in (tmp_path / "two").iterdir()) == [
        f"{prefix}-0003",
        f"{prefix}-0004",
        "labels.csv",
    ]
    assert db["devices"].count_documents({"deviceId": {"$regex": f"^{prefix}-"}}) == 4


def test_a_batch_over_units_minted_already_is_refused_whole(
    db: Database[dict[str, Any]],
    factory_settings: Settings,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prefix = f"b{secrets.token_hex(3)}"
    assert mint(factory_settings, "--batch", "3", "--prefix", prefix, "--out", str(tmp_path / "one")) == 0

    assert (
        mint(
            factory_settings,
            "--batch",
            "3",
            "--prefix",
            prefix,
            "--start",
            "2",
            "--out",
            str(tmp_path / "two"),
        )
        == 1
    )

    said = capsys.readouterr().err
    assert f"Already provisioned: {prefix}-0002, {prefix}-0003." in said
    assert "--start 4." in said
    assert not (tmp_path / "two").exists()
    assert db["devices"].count_documents({"deviceId": {"$regex": f"^{prefix}-"}}) == 3


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        (["--batch", "2"], "--batch needs --prefix as a slug"),
        (["--batch", "2", "--prefix", "Has_Underscore"], "--batch needs --prefix as a slug"),
        (["--batch", "0", "--prefix", "porch"], "--batch takes a whole number of units, 1 to 1000."),
        (["--batch", "1001", "--prefix", "porch"], "--batch takes a whole number of units, 1 to 1000."),
        (["--batch", "2", "--prefix", "porch", "--force"], "--batch mints new units only"),
        (["--batch", "2", "--prefix", "porch", "--attach", "0" * 24], "--batch mints new units only"),
        (["--batch", "2", "--prefix", "porch", "--start", "0"], "--start takes a whole number from 1."),
        (["--batch", "2", "--prefix", "p" * 28], f'"{"p" * 28}-0001" is not a valid device id'),
    ],
)
def test_a_batch_that_cant_be_minted_is_refused_before_one_unit(
    factory_settings: Settings,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    said: str,
) -> None:
    assert mint(factory_settings, *argv, "--out", str(tmp_path / "cards")) == 1

    assert said in capsys.readouterr().err
    assert not (tmp_path / "cards").exists()


@pytest.mark.parametrize(
    ("value", "cell"),
    [
        ("Front Door", "Front Door"),
        ('Say "hi"', '"Say ""hi"""'),
        ("a,b", '"a,b"'),
        ("two\nlines", '"two\nlines"'),
    ],
)
def test_a_label_cell_is_quoted_only_when_it_has_to_be(value: str, cell: str) -> None:
    assert factory._csv_cell(value) == cell  # pyright: ignore[reportPrivateUsage]


def test_the_series_sorts_the_way_the_boxes_stack() -> None:
    assert [factory.series_id("porch", n) for n in (1, 10, 999)] == ["porch-0001", "porch-0010", "porch-0999"]


def test_the_command_offers_the_factory(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["mint", "--help"])

    assert stopped.value.code == 0
    words = capsys.readouterr().out
    assert "--device-id" in words
    assert "--batch N" in words


def test_a_new_doorbells_record_id_is_an_object_id(
    db: Database[dict[str, Any]], factory_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    device_id = new_device_id()
    born(capsys, factory_settings, "--device-id", device_id)

    assert isinstance(stored(db, device_id)["_id"], ObjectId)
