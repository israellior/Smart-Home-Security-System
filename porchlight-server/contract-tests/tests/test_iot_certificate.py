"""POST /api/devices/{deviceId}/iot-certificate: a doorbell trading its
signing request for an IoT Core certificate.

The bridge acts on each answer: 200 connect, 400 a bug on the doorbell, 401
the credential is gone, 429 wait for Retry-After, 503 ask again later. The
200 and 429 answers need IoT Core's control plane, which the bench has no
stand-in for: there it is an address nothing answers at, which is how a
moment when AWS can't be reached looks.
"""

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from harness import bench
from harness.api import api, expect, expect_error
from harness.doorbells import mint

A_REQUEST = {"csr": "-----BEGIN CERTIFICATE REQUEST-----"}


def certificate_of(device_id: str) -> str:
    return f"/api/devices/{device_id}/iot-certificate"


def test_without_a_credential_it_is_401():
    expect(api().post(certificate_of("ct-nobody"), json=A_REQUEST), 401)


def test_another_doorbells_credential_is_403(doorbell):
    theirs = mint()

    expect(api(doorbell).post(certificate_of(theirs.device_id), json=A_REQUEST), 403)


@pytest.mark.skipif(bench.IOT, reason="only on a server without IoT Core")
def test_without_iot_core_the_answer_is_503(doorbell):
    """503, not 500: the retryable answer, so the doorbell asks again later rather than giving up."""
    answer = api(doorbell).post(certificate_of(doorbell.device_id), json={"csr": "not a real request"})

    expect_error(answer, 503)


def a_signing_request() -> str:
    """A real PEM signing request, as the doorbell's bridge makes one."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "porchlight-doorbell")])
    request = x509.CertificateSigningRequestBuilder().subject_name(name).sign(key, hashes.SHA256())
    return request.public_bytes(serialization.Encoding.PEM).decode()


@pytest.mark.skipif(not bench.IOT, reason="only on a server with IoT Core")
def test_a_request_that_is_not_a_signing_request_is_400(doorbell):
    """A bug on the doorbell, which asking again won't fix."""
    expect_error(
        api(doorbell).post(certificate_of(doorbell.device_id), json={"csr": "not a real request"}), 400
    )


@pytest.mark.skipif(not bench.STAND_INS, reason="only where IoT Core cannot be reached")
def test_when_iot_core_cannot_be_reached_it_is_503_and_no_wait(doorbell):
    """503 says ask again later. The server's own failure doesn't count against
    the doorbell: asking again is not the 429 of having been issued one."""
    request = {"csr": a_signing_request()}

    expect_error(api(doorbell).post(certificate_of(doorbell.device_id), json=request), 503)
    expect_error(api(doorbell).post(certificate_of(doorbell.device_id), json=request), 503)
