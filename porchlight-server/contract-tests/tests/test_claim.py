"""POST /api/devices/claim: becoming the owner of a doorbell with the
one-time code on the unit, the only way anyone owns hardware.

Guessing is limited: ten wrong codes per account in ten minutes (and five
per code in an hour, against many accounts trying one code). Only wrong
codes count; a claim that works forgives the account's earlier misses. In
Node the counts live in the process's memory; behind a load balancer they
have to be shared.
"""

import secrets

import httpx
import pytest

from harness.api import api, expect, expect_error
from harness.doorbell_json import check_shape
from harness.doorbells import mint
from harness.people import Person

CLAIM = "/api/devices/claim"
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


@pytest.fixture(scope="module")
def claimer(people):
    return people.sign_up()


@pytest.fixture(scope="module")
def someone_else(people):
    return people.sign_up()


def test_claiming_makes_you_the_owner_of_the_hardware(claimer, doorbell):
    device = expect(claim(claimer, doorbell.claim_code), 201)["device"]

    assert device["role"] == "owner"
    assert device["provisioned"] is True
    assert device["deviceId"] == doorbell.device_id
    assert device["status"] == "never-connected"
    assert device.get("claimedAt") is not None
    check_shape(device)
    expect(api(claimer).get(f"/api/devices/{device['_id']}"), 200)


def test_the_code_can_be_typed_loosely(claimer, doorbell):
    """Typed off the back of the case: lower case, with a space or dash, still works."""
    code = doorbell.claim_code.lower()

    expect(claim(claimer, f"{code[:3]}-{code[3:]}"), 201)


def test_a_spent_code_is_409_for_everyone(claimer, someone_else, doorbell):
    """The code is spent by the first claim, and a second one is a 409 for
    everyone, the owner included: Node checks "spent" before "already
    yours", so its friendlier answer for the owner is never reached."""
    expect(claim(claimer, doorbell.claim_code), 201)

    expect_error(claim(someone_else, doorbell.claim_code), 409)
    expect(claim(claimer, doorbell.claim_code), 409)


@pytest.mark.parametrize("code", ["", "ABC23", "ABCDEFG", "ABCDE0", "ABCDE1"])
def test_a_code_of_the_wrong_shape_is_400(claimer, code):
    """The format is printed on the box, so saying a code is malformed gives nothing away."""
    expect_error(claim(claimer, code), 400)


def test_an_unknown_code_is_404(someone_else):
    expect_error(claim(someone_else, random_code()), 404)


def test_ten_wrong_codes_and_the_eleventh_try_is_429(people):
    guesser = people.sign_up()
    for _ in range(10):
        expect(claim(guesser, random_code()), 404)

    limited = claim(guesser, random_code())

    expect_error(limited, 429)
    assert int(limited.headers["Retry-After"]) > 0


def test_a_claim_that_works_forgives_the_misses_before_it(people):
    """Someone who fumbles their own code and then gets it right pays nothing for the misses."""
    fumbler = people.sign_up()
    for _ in range(9):
        expect(claim(fumbler, random_code()), 404)
    expect(claim(fumbler, mint().claim_code), 201)

    # Without the forgiveness this would be the eleventh try, and a 429.
    expect(claim(fumbler, random_code()), 404)


def claim(person: Person, code: str) -> httpx.Response:
    return api(person).post(CLAIM, json={"claimCode": code})


def random_code() -> str:
    """Six characters from the alphabet printed codes use: the right shape, almost surely no doorbell's."""
    return "".join(secrets.choice(ALPHABET) for _ in range(6))
