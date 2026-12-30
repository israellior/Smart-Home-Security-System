"""A fake of IoT Core's publish API, for the bench.

The server says everything to a doorbell by publishing it through IoT Core
(the IoT Data API: `POST /topics/<topic>`). On the bench nothing delivers
those messages. This records them, so a test playing the doorbell can read
what it was sent.

The server only ever calls it over HTTPS. So the fake has a certificate of
its own: made on the laptop, for 127.0.0.1 only, never committed, and
trusted by the bench's server alone (python.env's IOT_DATA_CA_BUNDLE). It is
made once with

    uv run python -m harness.fake_iot

and again when it runs out after a year.
"""

import datetime
import ipaddress
import json
import ssl
import sys
import threading
import time
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from harness import bench

CERTIFICATE = bench.FAKE_IOT_DIR / "cert.pem"
KEY = bench.FAKE_IOT_DIR / "key.pem"


class FakeIotCore:
    """What the server published, by topic, until a test takes it."""

    def __init__(self) -> None:
        address = urlsplit(bench.IOT_DATA_ENDPOINT)
        self._server = ThreadingHTTPServer((address.hostname, address.port or 443), _handler_for(self))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(CERTIFICATE, KEY)
        self._server.socket = context.wrap_socket(self._server.socket, server_side=True)
        self._published: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._arrived = threading.Condition()

    def start(self) -> None:
        threading.Thread(target=self._server.serve_forever, name="fake-iot-core", daemon=True).start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def take(self, topic: str, within: float = 5.0) -> dict[str, Any]:
        """The oldest message on this topic not yet taken, waiting for one."""
        deadline = time.monotonic() + within
        with self._arrived:
            while not self._published[topic]:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError(f"nothing published on {topic} within {within} s")
                self._arrived.wait(left)
            return self._published[topic].pop(0)

    def waiting(self, topic: str, within: float = 1.0) -> list[dict[str, Any]]:
        """Everything on this topic, after giving the server this long to publish."""
        time.sleep(within)
        with self._arrived:
            taken, self._published[topic] = self._published[topic], []
            return taken

    def _record(self, topic: str, message: dict[str, Any]) -> None:
        with self._arrived:
            self._published[topic].append(message)
            self._arrived.notify_all()


def _handler_for(fake: FakeIotCore) -> type[BaseHTTPRequestHandler]:
    class Publish(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            url = urlsplit(self.path)
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if not url.path.startswith("/topics/"):
                self._answer(404)
                return
            topic = unquote(url.path.removeprefix("/topics/"))
            try:
                frame = json.loads(body)
            except ValueError:
                frame = {"unreadable": body.decode("utf-8", "replace")}
            fake._record(topic, frame)
            self._answer(200)

        def _answer(self, status: int) -> None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass  # quiet: the tests say what matters

    return Publish


def make_certificate(directory: Path = bench.FAKE_IOT_DIR) -> None:
    """A self-signed certificate for 127.0.0.1 and its key, good for a year."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Porchlight bench fake IoT Core")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "key.pem").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    (directory / "cert.pem").write_bytes(certificate.public_bytes(serialization.Encoding.PEM))


if __name__ == "__main__":
    make_certificate()
    print(
        f"Made {CERTIFICATE} and its key. The server trusts it through python.env's IOT_DATA_CA_BUNDLE.",
        file=sys.stderr,
    )
