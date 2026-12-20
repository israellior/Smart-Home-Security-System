"""GET /api/devices/{deviceId}/self: a doorbell reading its own record.

The setup script calls it after joining a network, as the proof that the
network reaches the server and the credential works. It also shows the
device authentication every doorbell route shares.
"""

from harness.api import api, expect, expect_error
from harness.doorbells import Doorbell, mint


def self_of(device_id: str) -> str:
    return f"/api/devices/{device_id}/self"


def test_a_doorbell_reads_its_own_record(doorbell):
    record = expect(api(doorbell).get(self_of(doorbell.device_id)), 200)["device"]

    assert record["deviceId"] == doorbell.device_id
    assert record.get("provisionedAt") is not None
    assert record.get("lastContactAt") is not None


def test_the_record_is_six_fields_and_nothing_else(doorbell):
    """Nothing about the people who use the doorbell, and none of its
    secrets (credential hash, share code, claim code)."""
    body = expect(api(doorbell).get(self_of(doorbell.device_id)), 200)

    assert list(body) == ["device"]
    assert set(body["device"]) == {
        "deviceId", "name", "location", "sensitivity", "provisionedAt", "lastContactAt",
    }  # fmt: skip
    assert body["device"]["sensitivity"] == "standard"


def test_without_a_credential_the_answer_is_401():
    expect_error(api().get(self_of("ct-nobody")), 401)


def test_anything_but_bearer_is_401(doorbell):
    answer = api().get(self_of(doorbell.device_id), headers={"Authorization": f"Basic {doorbell.credential}"})

    expect(answer, 401)


def test_a_wrong_secret_and_an_unknown_doorbell_get_the_same_answer(doorbell):
    """Different answers would let anyone probe which doorbells exist.

    A credential is pl_<deviceId>_<secret>, so swapping the id gives a
    well-formed credential for a doorbell that doesn't exist. The id
    "ct-unknown0" can never be minted: the mint alphabet has no 'o' or '0'.
    """
    credential = doorbell.credential
    wrong_secret = Doorbell(doorbell.device_id, credential[:-1] + ("b" if credential[-1] == "a" else "a"))
    unknown = Doorbell("ct-unknown0", credential.replace(doorbell.device_id, "ct-unknown0"))

    for_wrong_secret = expect_error(api(wrong_secret).get(self_of(wrong_secret.device_id)), 401)
    for_unknown = expect_error(api(unknown).get(self_of(unknown.device_id)), 401)

    assert for_wrong_secret == for_unknown


def test_another_doorbells_credential_is_403(doorbell):
    """The path and the credential both name a doorbell, and they have to agree."""
    theirs = mint()

    expect_error(api(doorbell).get(self_of(theirs.device_id)), 403)
