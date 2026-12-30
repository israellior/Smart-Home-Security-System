# Contract tests

Black-box tests of the Porchlight API, run over HTTP against whichever server
`PORCHLIGHT_BASE_URL` points at: by default the Python server behind the
bench's router (`localhost:4500`), as it is behind the load balancer in
production.

During the rewrite they ran against Node (`porchlight-backend`) alone and
against the pair, the router sending each route to the server that owned it
with the load balancer's rules. A module moved to Python only when the whole
suite passed against the pair. Node was switched off on 2026-12-30.

On error bodies the tests check the status and the `{"error": "..."}` shape,
not the wording. The doorbell and the app act on the status; the words can
improve.

## What's covered

| Group | File | Needs |
| --- | --- | --- |
| Health, "not found", CORS for the app | `test_api_basics.py` | the bench |
| A doorbell reading its own record, and device authentication | `test_doorbell_self.py` | the bench |
| Clip upload: grant, PUT to the bucket, confirm (which must say motion or ring) | `test_clip_upload.py` | the bench |
| IoT certificate: authentication, a request that isn't one, and the 503s | `test_iot_certificate.py` | the bench |
| Accounts: who you are, your name, signing out everywhere, deleting the account | `test_account.py` | the bench, signed in to AWS |
| Your doorbells: adding, listing, settings, alerts, "seen", deleting | `test_my_doorbells.py` | the bench, signed in to AWS |
| Claiming hardware with the code on the unit, and the limit on guessing | `test_claim.py` | the bench, signed in to AWS |
| Sharing: share codes, joining, what members may do, the member list, removing and leaving | `test_sharing.py` | the bench, signed in to AWS |
| Activity: alerts filed by the doorbell's clips, order, motion turning into ring, paging, filters | `test_activity.py` | the bench, signed in to AWS |
| Saving events past the week, and who saved them | `test_saving.py` | the bench, signed in to AWS |
| The unread badge on each doorbell | `test_unread.py` | the bench, signed in to AWS |
| Playing a clip from a short-lived URL | `test_playback.py` | the bench, signed in to AWS |
| Recordings from the live view: grant, upload, confirm, limits | `test_recordings.py` | the bench, signed in to AWS |
| Faces: the people a doorbell knows, their names and photos, who may change them | `test_faces.py` | the bench, signed in to AWS |
| Browser notifications: the public key, saving and deleting a subscription, the test notification's refusals and limit | `test_push.py` | the bench, signed in to AWS |
| Releases: what the app is told is latest, and the publish script's register, upload and publish | `test_releases.py` | the bench, signed in to AWS |
| The live view: the recording turn, and who may watch or talk (the answers without live video) | `test_live_view.py` | the bench, signed in to AWS |
| Update now and Wi-Fi: owner only, what is checked before the doorbell is asked, the offline answer | `test_doorbell_control.py` | the bench, signed in to AWS |
| The app's live socket (`/signal`): who is let in, alerts, clips, saves, the recording turn and faces changes as they happen, and being cut off | `test_browser_socket.py` | the bench, signed in to AWS |
| The doorbell's link through IoT Core: online and offline, the hello, alerts sent and acknowledged, the visitor's name, the Wi-Fi signal, a message from the wrong client, being deleted | `test_doorbell_link.py` | the bench with its IoT stand-ins, signed in to AWS |
| Update now and Wi-Fi with the doorbell online: what it is sent, its progress, trial and rollback | `test_doorbell_commands.py` | the bench with its IoT stand-ins, signed in to AWS |
| Faces on the doorbell: the list on its hello and on a change, one person per message, its verdict per photo, removal | `test_faces_on_the_doorbell.py` | the bench with its IoT stand-ins, signed in to AWS |

A doorbell's JSON is checked against the fields the app reads and the ones
that must never be sent (`harness/doorbell_json.py`), and an event's against
the fields the app reads (`harness/event_json.py`), not against every stored
field, so the Python server needn't copy Mongo's insides.

A full run makes about 55 people and takes about ten minutes, most of it
minting doorbells (a `porchlight mint` each) and waiting on the doorbell's
queue.

The certificate's 200 and 429 answers need IoT Core's control plane, which
the bench has no stand-in for. The push key's 200 needs a server with push
keys. A test notification actually sent (204, 410, 502) would go to a real
push service, so no test asks for one on a subscription the caller holds.
Releases are published only on the bench: by default the tests use the
bench's own release token, which a real server refuses. Watching and
talking need KVS and a doorbell in a call, which the bench doesn't have, so
those tests stop at who may ask and the "not available" answers.

## Layout

| Path | What it is |
| --- | --- |
| `tests/` | the tests, one file per group, and `conftest.py` with the shared fixtures (`doorbell`, `sockets`, `link`, `build_machine`, `people`) |
| `harness/` | what the tests share: settings (`bench.py`), requests as a caller (`api.py`), doorbells, people, a doorbell's clips and alerts (`clips.py`), releases as the publish script makes them (`releases.py`), a browser's `/signal` socket (`browser_socket.py`), a doorbell on its link (`doorbell_link.py`) and the fake IoT Core it is heard through (`fake_iot.py`), waiting for what the server does next (`waiting.py`), and the app's common steps (`app.py`) |
| `bench/` | the bench: Docker services, the router (`Caddyfile`), the server's settings (`python.env`), and, not committed, the fake IoT Core's certificate and the test pool's settings (`cognito.env`) |

## The bench

Everything runs on your machine, with no AWS account and no secrets:

- **Mongo** (`mongo:8.0.38`) on `127.0.0.1:27117`, with its data in memory
- **S3Mock** (`adobe/s3mock:5.2.3`) on `127.0.0.1:9090`, a stand-in for the
  clip bucket. It accepts any signature, so tests about signing belong
  against a real bucket.
- **ElasticMQ** (`softwaremill/elasticmq-native:1.7.1`) on `127.0.0.1:9324`,
  a stand-in for the doorbells' inbox, the SQS queue IoT Core's rules fill
  (`bench/elasticmq.conf`). The tests put doorbell messages in it, and the
  worker reads them.
- **Redis** (`valkey/valkey:9.2.2-alpine`) on `127.0.0.1:26379`, a one-node
  cluster, as ElastiCache Serverless is a cluster behind one address. The
  server publishes live news there for the browsers' sockets, and keeps the
  live calls and the turns there. It signs in as its own user,
  `porchlight-server`, with the access AWS gives it
  (`infra/terraform/redis.tf`), and with a pass signed as in AWS, with
  stand-in keys (`python.env`), for a cache AWS doesn't have
  (`porchlight-bench`). The bench takes any pass; the server's own tests
  check them.
- **a fake IoT Core** on `https://127.0.0.1:9443`, run by the tests
  themselves (`harness/fake_iot.py`): what the server publishes to a
  doorbell lands there, and the tests read it. HTTPS, because the server
  always calls IoT Core that way, with a throwaway certificate made on your
  laptop (step 0).
- **the Python server** on `localhost:8000`, configured by
  `bench/python.env` plus `bench/cognito.env`, on the bench's Mongo, Redis
  and S3Mock. Its doorbell link points at the two stand-ins, and IoT Core's
  control plane (issuing and retiring certificates) at an address nothing
  answers at, so nothing reaches AWS. KVS and push are off because their
  settings are missing. It has a test-only release token, so the tests can
  publish releases to it. Its Cognito calls (signing out everywhere,
  deleting an account) reach the test pool, signed with the `cognito.env`
  profile through the AWS CLI (`COGNITO_ADMIN_VIA_CLI`), as the tests' own
  admin calls are: the tests check that a deleted person is gone there.
- **the Python worker**, the same settings and the command `worker`: it
  reads the inbox and runs the update round.
- **the factory**, `porchlight mint`, run by the tests with the same
  settings whenever they need a doorbell (below).
- **the router** (`caddy:2.11.9-alpine`) on `127.0.0.1:4500`, which stands
  in for the load balancer and sends everything to the server
  (`bench/Caddyfile`). Like the ALB, it adds no `Server` or `Via` header,
  and it keeps an idle connection to the server for 60 seconds, as the ALB
  does, under the server's own 65.
- **people** in the test user pool, a real Cognito pool kept for the tests
  (`infra/terraform/contract-tests.tf`). It costs nothing within Cognito's
  free tier.

### 0. Once per laptop: uv, the test pool's settings, the fake's certificate

The tests need [uv](https://docs.astral.sh/uv/), which installs the right
Python (3.15) and the libraries by itself:

```sh
winget install astral-sh.uv        # Windows; see uv's docs for others
```

`bench/cognito.env` is not committed. Make it from Terraform's output:

```sh
cd infra/terraform
terraform output contract_tests
```

and write the two values, with your `aws login` profile, into
`porchlight-server/contract-tests/bench/cognito.env`:

```sh
COGNITO_USER_POOL_ID=eu-west-1_...
COGNITO_CLIENT_ID=...
AWS_PROFILE=porchlight
```

Without this file, the tests that need people fail at their first person;
the doorbell's tests still run.

The fake IoT Core needs a certificate, which the server trusts
(`python.env`'s `IOT_DATA_CA_BUNDLE`). From `porchlight-server/contract-tests`:

```sh
uv run python -m harness.fake_iot
```

That writes `bench/fake-iot/cert.pem` and `key.pem`: for 127.0.0.1 only,
good for a year, and ignored by git. Run it again when it runs out.

### 1. Sign in to AWS, and start Mongo, S3Mock, ElasticMQ, Redis and the router

The tests make and delete people through Cognito's admin API, and the
server calls Cognito when someone signs out everywhere or leaves. Both use
your `aws login` session (it lasts up to 12 hours):

```sh
aws login --profile porchlight
```

From `porchlight-server/contract-tests`:

```sh
docker compose -f bench/compose.yaml up -d
```

### 2. Start the server and its worker

In two more terminals, from `porchlight-server`:

```sh
uv run --env-file contract-tests/bench/python.env --env-file contract-tests/bench/cognito.env porchlight api
uv run --env-file contract-tests/bench/python.env --env-file contract-tests/bench/cognito.env porchlight worker
```

The api is ready when it logs `Uvicorn running on http://127.0.0.1:8000`.
The router reaches it there from inside Docker, through
`host.docker.internal`. The worker is ready when it logs `Worker started:
the inbox and the update round`.

### 3. Run the tests

From `porchlight-server/contract-tests`:

```sh
uv run pytest
```

The first run makes `.venv` with Python 3.15 and the libraries in `uv.lock`.
One file: `uv run pytest tests/test_account.py`; one test: add
`-k signing_out`. If nothing answers at the server's address, the run stops
at once and says so.

Lint and format with `uv run ruff check .` and `uv run ruff format .`.

### 4. Stop the bench

```sh
docker compose -f bench/compose.yaml down
```

Everything on the bench lives in memory, so this leaves nothing behind.

## How tests get a doorbell

There's no endpoint that makes a doorbell, on purpose: a credential is made
only at the factory. So `harness.doorbells.mint()` runs the server's factory
command (`porchlight mint --json`, in `porchlight-server`) with the bench
server's settings (`bench/python.env` and `bench/cognito.env`), and reads the birth certificate it
prints. A test that asks for the `doorbell` fixture gets a freshly minted
one, with an id starting `ct-`, so tests never share state.

## How tests get an event

A clip's confirm files its event (a clip can arrive before its alert), so
most tests use `harness.clips.alert()`, which does what the doorbell does:
upload a clip and confirm it with what happened. `claimed_doorbell()` in
`harness/app.py` gives it hardware that belongs to someone, claimed with
the code on the unit. The alert itself, sent through IoT Core and
acknowledged, is tested in `test_doorbell_link.py`.

## How tests play a doorbell on its link

A real doorbell talks to IoT Core, and IoT Core's rules put what it says,
and its connects and disconnects, in the inbox queue in an envelope of
their own (`infra/terraform/iot.tf`). `harness/doorbell_link.py` writes
those envelopes into the stand-in queue, shaped as the doorbell's bridge
sends them (`pi/server-bridge.py` in the device repo), and reads what the
server published to the doorbell from the fake IoT Core. The `link` fixture
gives a test that; `bring_online()` connects a claimed doorbell and says
its hello, and waits until the server has taken both in.

## How tests get a person

The `people` fixture is the test pool. `people.sign_up()` makes someone
through the admin API, with a verified email (`ct-...@example.com`) and a
random password, and signs them in with the admin password flow. That gives
the same kind of access token the app gets from Cognito's sign-in page.
Everyone made is deleted when the run ends; anyone left from a crashed run
is deleted at the start of the next run (if over an hour old). No email is
ever sent, and no password outlives the run.

Each person counts once toward the month's active users in Cognito, and
10,000 a month are free, so each test file shares its people (fixtures with
`scope="module"`) where it can.

The credentials for the admin calls come from the AWS CLI
(`aws configure export-credentials`), not from the SDK reading your
`aws login` session itself. When an SDK refreshed the session on its own,
a second refresh with the already-retired token failed; the CLI refreshes
it reliably.

## Settings

All are environment variables; set them only to change a default.

| Variable | Default | What it is |
| --- | --- | --- |
| `PORCHLIGHT_BASE_URL` | `http://localhost:4500` | the server under test (on the bench, the router in front of it) |
| `PORCHLIGHT_MINT_COMMAND` | `uv run porchlight mint --json --device-id` | the factory command; the id is added at the end |
| `PORCHLIGHT_MINT_DIR` | `..` (`porchlight-server`) | where the factory command runs |
| `PORCHLIGHT_MINT_ENV` | `bench/python.env` | the settings the factory command is given, over the environment's, with `PORCHLIGHT_BENCH_ENV`'s |
| `PORCHLIGHT_IOT` | `true` with the stand-ins, else `false` | `true` when the server connects doorbells through IoT Core |
| `PORCHLIGHT_DEVICE_INBOX_URL` | from `bench/python.env` | the doorbells' inbox the server reads (on the bench, ElasticMQ) |
| `PORCHLIGHT_IOT_DATA_ENDPOINT` | from `bench/python.env` | where the server publishes to doorbells (on the bench, the fake IoT Core listens there) |
| `PORCHLIGHT_FAKE_IOT_DIR` | `bench/fake-iot` | the fake IoT Core's certificate and key |
| `PORCHLIGHT_VIDEO` | `false` | `true` when the server has live video (Kinesis Video Streams) |
| `PORCHLIGHT_PUSH` | `false` | `true` when the server has the keys to send browser notifications |
| `PORCHLIGHT_ROLLBACK` | `true` | `true` when publishing an older version again rolls the fleet back (quirk 10), as the Python server does (Node didn't) |
| `PORCHLIGHT_RELEASE_TOKEN` | from `bench/python.env` | the token for publishing releases. Never a real server's: a release published there is offered to every doorbell on it |
| `PORCHLIGHT_CLIENT_ORIGIN` | `http://localhost:5173` | the app's origin, the one the API allows for CORS |
| `PORCHLIGHT_BENCH_ENV` | `bench/cognito.env` | the file the next three come from when not set; the factory command is given it too |
| `PORCHLIGHT_COGNITO_USER_POOL_ID` | from `cognito.env` | the test user pool |
| `PORCHLIGHT_COGNITO_CLIENT_ID` | from `cognito.env` | the app client the server checks tokens against |
| `PORCHLIGHT_AWS_PROFILE` | from `cognito.env` | the AWS profile for the admin calls; none means the SDK's usual search (CI) |

Relative paths are relative to `contract-tests/`.
