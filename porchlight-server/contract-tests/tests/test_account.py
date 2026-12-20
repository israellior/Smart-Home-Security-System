"""/api/auth: you, as the server knows you.

Signing up, signing in and passwords are Cognito's. The server's part is the
person behind the token: who they are on their first request, their name,
signing out everywhere, and deleting the account.
"""

import time

import pytest

from harness.api import api, expect, expect_error

ME = "/api/auth/me"
SIGN_OUT_EVERYWHERE = "/api/auth/sign-out-everywhere"


@pytest.fixture(scope="module")
def renamer(people):
    """One person for the name tests, so the run makes as few as it can."""
    return people.sign_up()


def test_a_person_is_made_on_their_first_request_and_kept_after(people):
    """The first request makes the account, from what Cognito says about them."""
    person = people.sign_up()

    body = expect(api(person).get(ME), 200)

    assert list(body) == ["user"]
    user = body["user"]
    assert set(user) == {"id", "name", "email"}
    assert user["email"] == person.email
    assert user["name"] == person.name
    assert user["id"]
    assert expect(api(people.sign_in_again(person)).get(ME), 200)["user"]["id"] == user["id"]


def test_an_unverified_email_is_not_let_in(people):
    """Only an email Cognito has verified links a sign-in to an account."""
    person = people.with_unverified_email()

    expect_error(api(person).get(ME), 401)


def test_without_a_token_it_is_401():
    expect_error(api().get(ME), 401)


def test_something_that_is_not_cognitos_token_is_401():
    expect(api().get(ME, headers={"Authorization": "Bearer not-a-token"}), 401)


def test_a_doorbells_credential_is_not_a_persons_token(doorbell):
    """A doorbell's credential opens the doorbell's routes and nothing of a person's."""
    expect(api(doorbell).get(ME), 401)


def test_a_name_is_saved_without_the_spaces_around(renamer):
    """What greetings use, and what the people you share a doorbell with see."""
    user = expect(api(renamer).patch(ME, json={"name": "  Ada Lovelace  "}), 200)["user"]

    assert user["name"] == "Ada Lovelace"
    assert user["email"] == renamer.email
    assert expect(api(renamer).get(ME), 200)["user"]["name"] == "Ada Lovelace"


def test_a_hundred_characters_is_the_longest_name(renamer):
    """The limit counts the name, not the spaces around it."""
    longest = "n" * 100

    user = expect(api(renamer).patch(ME, json={"name": f"  {longest}  "}), 200)["user"]

    assert user["name"] == longest


@pytest.mark.parametrize(
    "body",
    [{}, {"name": None}, {"name": ""}, {"name": "   "}, {"name": 42}, {"name": "n" * 101}],
    ids=["no name", "null", "empty", "spaces", "a number", "101 characters"],
)
def test_a_name_that_is_not_a_name_is_400(renamer, body):
    expect_error(api(renamer).patch(ME, json=body), 400)


def test_signing_out_everywhere_ends_every_session_at_once(people):
    """ "I think someone has my login": every session ends at once, whatever
    its token's own expiry says, and a new sign-in works again."""
    on_this_phone = people.sign_up()
    on_that_laptop = people.sign_in_again(on_this_phone)
    expect(api(on_that_laptop).get(ME), 200)

    expect(api(on_this_phone).post(SIGN_OUT_EVERYWHERE), 204)

    expect(api(on_this_phone).get(ME), 401)
    expect(api(on_that_laptop).get(ME), 401)

    # The sign-out is timed by the server's clock, a sign-in by Cognito's,
    # in whole seconds. So a sign-in just after the sign-out can count as
    # before it, by a second or so plus however far the server's clock is
    # off (on a laptop, it can be). Hence a few tries, not a fixed wait.
    deadline = time.monotonic() + 10
    while True:
        time.sleep(0.5)
        status = api(people.sign_in_again(on_this_phone)).get(ME).status_code
        if status != 401 or time.monotonic() >= deadline:
            break
    assert status == 200, "a new sign-in after signing out everywhere"


def test_deleting_the_account_removes_the_person_here_and_at_cognito(people):
    """Gone here and at Cognito, so the next sign-in can't bring back an
    empty account. (A sign-in more than ten minutes old gets a 403 asking to
    sign in again; not tested, as it would take ten minutes.)"""
    person = people.sign_up()
    expect(api(person).get(ME), 200)

    expect(api(person).delete(ME), 204)

    expect(api(person).get(ME), 401)
    assert not people.exists_at_cognito(person)
