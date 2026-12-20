"""Gives an IAM role its DocumentDB user, so a service can log in as itself.

DocumentDB maps a role's ARN to a database user in `$external`
(MONGODB-AWS): the Node API logs in that way as its instance role, and the
Python server as its task role. Making the user takes the admin login, once
per role:

    uv run --no-project --with pymongo python infra/scripts/docdb_iam_user.py porchlight-server-task

Run from the repo root, signed in with `aws login`. Nothing outside the VPC
can reach the database, so this opens a Session Manager port forward through
the API server (the same way as an admin's mongosh would), reads the admin
password from Secrets Manager into memory, and creates the user with
readWrite on porchlight. It changes nothing if the user is already there.
The password is never printed, and account IDs are masked in what is.

Every AWS call goes through the CLI, whose refresh of an `aws login`
session works where the SDKs' doesn't.
"""

import json
import os
import re
import signal
import socket
import subprocess
import sys
import time

from pymongo import MongoClient

PROFILE = os.environ.get("AWS_PROFILE", "porchlight")
REGION = "eu-west-1"
CLUSTER = "porchlight"
SERVER_TAG = "porchlight-api"
DATABASE = "porchlight"
LOCAL_PORT = 27018
CA_BUNDLE = "porchlight-server/certs/global-bundle.pem"


def aws(*args: str) -> str:
    done = subprocess.run(
        ["aws", "--profile", PROFILE, "--region", REGION, "--output", "text", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def masked(text: str) -> str:
    return re.sub(r"\d{12}", "************", text)


def wait_for_port(port: int, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.5)
    raise SystemExit(f"The port forward never opened on {port}")


def stop_tree(process: subprocess.Popen[bytes]) -> None:
    """Stops the CLI and the session-manager-plugin it runs as its child.

    Ending only the CLI leaves the plugin, and the open local port, behind,
    so the whole tree goes: taskkill /T on Windows, the process group
    elsewhere.
    """
    if sys.platform == "win32":
        taskkill = ["taskkill", "/T", "/F", "/PID", str(process.pid)]
        subprocess.run(taskkill, check=False, capture_output=True)
    else:
        os.killpg(process.pid, signal.SIGTERM)
    process.wait(timeout=10)


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: docdb_iam_user.py <role-name>")
    role_arn = aws("iam", "get-role", "--role-name", sys.argv[1], "--query", "Role.Arn")
    endpoint, secret_arn = aws(
        "docdb",
        "describe-db-clusters",
        "--db-cluster-identifier",
        CLUSTER,
        "--query",
        "DBClusters[0].[Endpoint, MasterUserSecret.SecretArn]",
    ).split()
    instance = aws(
        "ec2",
        "describe-instances",
        "--filters",
        f"Name=tag:Name,Values={SERVER_TAG}",
        "Name=instance-state-name,Values=running",
        "--query",
        "Reservations[0].Instances[0].InstanceId",
    )
    print(f"Role: {masked(role_arn)}")

    forward = subprocess.Popen(
        [
            "aws", "--profile", PROFILE, "--region", REGION,
            "ssm", "start-session", "--target", instance,
            "--document-name", "AWS-StartPortForwardingSessionToRemoteHost",
            "--parameters", json.dumps({
                "host": [endpoint], "portNumber": ["27017"], "localPortNumber": [str(LOCAL_PORT)],
            }),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,  # its own process group, for stop_tree
    )  # fmt: skip
    try:
        wait_for_port(LOCAL_PORT, 30)
        admin = json.loads(aws("secretsmanager", "get-secret-value", "--secret-id", secret_arn,
                               "--query", "SecretString"))  # fmt: skip
        # Through the tunnel the address is localhost, not the name on the
        # certificate: the CA is still checked, the hostname can't be.
        client = MongoClient(
            f"mongodb://127.0.0.1:{LOCAL_PORT}/",
            tls=True,
            tlsCAFile=CA_BUNDLE,
            tlsAllowInvalidHostnames=True,
            directConnection=True,
            retryWrites=False,
            username=admin["username"],
            password=admin["password"],
            authSource="admin",
            serverSelectionTimeoutMS=15000,
        )
        external = client["$external"]
        existing = external.command("usersInfo", role_arn)["users"]
        if existing:
            print("The user is already there:", existing[0]["roles"])
        else:
            external.command(
                "createUser",
                role_arn,
                mechanisms=["MONGODB-AWS"],
                roles=[{"role": "readWrite", "db": DATABASE}],
            )
            print(f"Created, with readWrite on {DATABASE}")
        print("IAM users now:")
        for user in external.command("usersInfo", 1)["users"]:
            print(
                " ",
                masked(user["user"]),
                [f"{r['role']}@{r['db']}" for r in user["roles"]],
            )
        client.close()
    finally:
        stop_tree(forward)


if __name__ == "__main__":
    main()
