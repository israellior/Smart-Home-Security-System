# porchlight-server

The Python rewrite of the Porchlight backend. It replaces
`porchlight-backend` (Node) route by route, behind a load balancer that sends
each route to whichever server owns it. The doorbell doesn't change.

## Projects

| Project | What it is |
| --- | --- |
| this folder | the server: one codebase and one image, which runs as the **api** (HTTP, and the browsers' socket) or the **worker** (the doorbells' inbox and the update round) |
| [`contract-tests`](contract-tests/README.md) | black-box tests of the API, run against Node alone or against both servers behind a router, as production will be during the move |

Nine modules have moved, or are moving:

- **Notifications** (`/api/push/*`): the browsers' push subscriptions and
  the test notification.
- **Updates' catalogue** (`/api/releases`): the build machine publishing the
  doorbells' software, and the app reading the latest. Here, publishing an
  older version again rolls the fleet back to it, as the publish script has
  always promised (Node's quirk 10). Update now moved too (below), and the
  rest of a doorbell's update with the doorbell's messages.
- **Events** (`/api/devices/{id}/events...`, `/api/clips/*`): the Activity
  list, saving, playback links, and the doorbell's clip upload, with the
  alert pushed to whoever wants it and the hourly clean-up of what nobody
  saved. The alerts that arrive through IoT Core came with the doorbell's
  messages; recordings from the live view moved with the live view (below).
- **Faces** (`/api/devices/{id}/faces...`): the people a doorbell knows,
  their names and photos. Each change raises the doorbell's faces revision,
  tells the screens, and sends the new list to the doorbell through IoT
  Core when it is online, one person per message. The list a doorbell gets
  after its hello, and its verdict on each photo, came with the doorbell's
  messages.
- **The doorbell commands** (`/api/devices/{id}/update`, `/api/devices/{id}/wifi`,
  `/api/devices/{id}/wifi/scan`): Update now, and scanning for and joining a
  network, sent to the doorbell through IoT Core. A Wi-Fi password passes
  through to the doorbell and is never stored or logged. What the doorbell
  answers (its progress, the networks it sees, how the move goes) and the
  nightly update round came with the doorbell's messages. The start of an
  update is claimed in the write, as Node claims it, since Node's round may
  still run.
- **Doorbells** (`/api/devices`, `/api/devices/claim`, `/api/devices/join`,
  a doorbell's details and settings, `/preferences`, `/seen`,
  `/share-code`, `/members`): the app's main screen. The list with what's
  new on each doorbell, adding one, claiming hardware with the code on the
  unit (wrong codes counted per person and per code in the database, so
  every copy shares the count), joining with a share code, a person's own
  notification settings, and who is on it.
- **Deleting, removing and the account** (`DELETE /api/devices/{id}`,
  `DELETE /api/devices/{id}/members/{user}`, `/api/auth/me`,
  `/api/auth/sign-out-everywhere`): deleting a doorbell, which tells it
  first and then takes everything it had (clips, faces, events, who was on
  it, its certificates and thing at IoT Core, its live video channel and
  stream); removing someone, or leaving; who you are and your name;
  signing out everywhere; and deleting the account, with the doorbells you
  own. The screens that should go are closed by an order over Redis,
  which every copy of this server carries out for its own, and Node for
  its own until it stops. The work that crosses modules is the `removals`
  package's.
- **The doorbell's messages, the update round and the doorbell's own
  calls** (the worker; `GET /api/devices/{id}/self`,
  `POST /api/devices/{id}/iot-certificate`): what the doorbells say through
  IoT Core, which the worker reads from the SQS inbox. A doorbell's hello
  (its software, then its faces' list), its alerts (recorded, pushed and
  acknowledged), an update's progress, its verdict on each face photo, the
  networks it sees and how a move goes, and IoT Core's word that it
  connected or went away. The update round, every five minutes: trials
  that held, updates gone quiet, and tonight's offers at 3 a.m. in each
  doorbell's time zone, by whichever copy holds the round's lease. And the
  doorbell's own two calls: what it is, and a certificate for its own key,
  at most one every ten minutes, with its live video channel and stream
  made after the answer when it has none. A doorbell's presence, its Wi-Fi
  signal and the live view's call status are kept and told to this
  server's screens, and passed to Node over Redis for its own screens
  until it stops. Node reads the inbox too until
  its `INBOX_READER` says `python`; with both reading, each message is
  handled once, by either. The work that crosses modules is the
  `devicelink` package's.
- **The screens and the live view** (`/signal`,
  `/api/devices/{id}/live`, `/talk`, `/record`, `/recordings...`): the
  browsers' socket, which carries the news out and a viewer's `watching`
  and `leave` in; the way in to a doorbell's call through KVS (a viewer's
  signed URL and TURN servers, and joining it to the doorbell's storage
  session once its socket is open and the doorbell is live); the talk turn
  (last press wins) and the recording turn (first press holds); and the
  recordings made in the browser from the live view. Every copy holds its
  own screens and hears all the news and orders on Redis; what lasts as
  long as a connection (each doorbell's call and who is watching, the two
  turns, the last Wi-Fi reading, who has a doorbell open) is kept in Redis,
  where every copy sees it, and the timers of all of it are run once a
  second by whichever copy holds the sweep's lease. The work that crosses
  modules is the `screens` package's.

Under them is what every module will share:

- sign-in, with Cognito access tokens checked the way Node checks them;
- the database, the same MongoDB/DocumentDB as Node's, with documents
  shaped like Node's;
- rate limits, kept in that database so that every copy counts together;
- Redis, for live news to the browsers (`porchlight:browsers`, heard by
  every copy and by Node, each passing it to the screens it holds), for
  orders (`porchlight:orders`: close a member's or a person's screens,
  forget a deleted doorbell's call and link, and, for Node's screens until
  it stops, a doorbell's presence, signal and call status), for what lasts
  as long as a connection (`shared/state.py`: values with a lifetime, a
  lock per doorbell, the due list and the marks) and for leases, so that
  one copy does a job meant to be done once. In AWS it signs in with the task role,
  as the database does: each connection shows a pass it signs itself, good
  for 15 minutes, so no password exists;
- work after the answer (an alert's pushes) and work on a timer (the hourly
  clean-up, the update round), finished or stopped cleanly at shutdown;
- JSON logs with a request id;
- what every answer shares: errors as `{"error": "..."}`, the security
  headers Caddy adds in front of Node, CORS for the app, and a 100 KB limit
  on bodies.

Each other module's routes arrive when the module moves from Node.

## Tools

Python 3.15 and [uv](https://docs.astral.sh/uv/), which installs that Python
and each project's libraries (pinned in its `uv.lock`). FastAPI and Uvicorn
for the server, pytest for tests, Ruff for lint and format, Pyright (strict)
for types, and import-linter for the module boundaries.

## Running it

```sh
uv sync                      # once, and after the libraries change
uv run porchlight api        # http://127.0.0.1:8000/api/health
uv run porchlight worker     # the inbox (with DEVICE_INBOX_URL) and the update round
uv run porchlight mint --help  # the doorbell factory: a new doorbell's credential and claim code
```

`porchlight mint` is the only place a doorbell's credential is made, by
hand and never over the network (`src/porchlight/factory.py`, Node's
`scripts/mint-device.mjs` until 2026-12-30). It prints the doorbell's
birth certificate, the file its first boot reads, so its field names are a
contract with the device repository. In production it runs inside a
running copy of the api through ECS Exec (`infra/README.md`, step 10). It
needs `MONGODB_URI`, `CLAIM_CODE_PEPPER` and the address the doorbells call
(`PUBLIC_API_URL`, or `--url`).

Settings come from the environment, with Node's names where Node has the same
setting (see `src/porchlight/shared/settings.py`). Both need
`MONGODB_URI`. Everything else has a default or is optional:

| Setting | Without it |
| --- | --- |
| `MONGODB_URI` | neither the api nor the worker will start |
| `COGNITO_USER_POOL_ID`, `COGNITO_CLIENT_ID` (both or neither) | no token is accepted: every route that needs a sign-in answers 401 |
| `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY` (both or neither), `VAPID_SUBJECT` | push answers 503, "not configured". A key pair that doesn't match stops the api at startup |
| `RELEASE_TOKEN` | publishing answers 503, "not configured" |
| `STORAGE_BUCKET`, with `AWS_REGION` or `STORAGE_ENDPOINT` (a stand-in such as the bench's S3Mock) | registering a release, the clip upload, playback, adding a face photo and Update now answer 503 |
| `STORAGE_ACCESS_KEY_ID` and `STORAGE_SECRET_ACCESS_KEY` (both or neither) | everything is signed with what the SDK finds, the task role on ECS, whose passes can run out before a face photo link's two hours are up (a warning at startup says so). With the key, a stand-in signs everything with it; in AWS it signs only the two-hour links (face photos, update downloads), and the rest keeps the task role |
| `IOT_DATA_ENDPOINT` (the account's IoT Core data address), with `IOT_DATA_CA_BUNDLE` for a stand-in's certificate | a change to the faces can't reach the doorbell until its next hello, Update now and Wi-Fi answer that the doorbell is offline, deleting a doorbell neither tells it nor retires its certificates, and the doorbell's certificate call answers 503, as Node's does without IoT Core |
| `IOT_DEVICE_POLICY` (Node's: the one IoT policy a doorbell's certificate gets), with `IOT_DATA_ENDPOINT` | the doorbell's certificate call answers 503. Set without `IOT_DATA_ENDPOINT`, it stops the server at startup |
| `DEVICE_INBOX_URL` (the SQS inbox, Node's), with `IOT_DATA_ENDPOINT`, and `AWS_ENDPOINT_URL_SQS` for a stand-in such as the bench's ElasticMQ | the worker runs only the update round, and nobody here reads what the doorbells say. Set without `IOT_DATA_ENDPOINT`, it stops the server at startup |
| `VIDEO_CREDENTIALS_ENDPOINT`, `VIDEO_ROLE_ALIAS` (Node's, both or neither) | a doorbell's new certificate doesn't come with its KVS channel and stream, and deleting a doorbell leaves them behind |
| `REDIS_URL` (`rediss://` for TLS) | live news and orders reach nobody, and every copy runs the hourly clean-up and the update round (harmless, but wasted work with more than one). A Redis that can't be reached never fails a request |
| `REDIS_IAM_CACHE` (the ElastiCache cache's name), with `REDIS_URL` naming a user and no password (`rediss://porchlight-server@<address>:6379`) and `AWS_REGION` | Redis is signed in to without a password, as on the bench. Set without those, it stops the api at startup |
| `CLAIM_CODE_PEPPER` (Node's, 16 characters or more) | claiming hardware answers 503, "not configured", and `porchlight mint` refuses to mint |
| `PUBLIC_API_URL` (the address the doorbells call) | `porchlight mint` needs `--url`. Nothing else reads it |
| `CLIENT_ORIGIN` | CORS allows `http://localhost:5173` |
| `COGNITO_ADMIN_VIA_CLI` with `AWS_PROFILE` (the bench only) | signing out everywhere and deleting an account sign their Cognito calls with what the SDK finds, the task role on ECS. Set, they sign with the profile through `aws configure export-credentials`, as the contract tests' harness does. Set without `AWS_PROFILE`, it stops the api at startup |

The contract tests' bench has a ready settings file. From this folder:

```sh
uv run --env-file contract-tests/bench/python.env --env-file contract-tests/bench/cognito.env porchlight api
uv run --env-file contract-tests/bench/python.env --env-file contract-tests/bench/cognito.env porchlight worker
```

## Checks

The same ones CI runs (`.github/workflows/ci.yml`, job "Python server checks
and image"):

```sh
uv run ruff check && uv run ruff format --check
uv run pyright
uv run lint-imports
uv run pytest
```

The tests that touch the database need a MongoDB. They use the contract
tests' bench (`127.0.0.1:27117`, started by its `compose.yaml`) unless
`PORCHLIGHT_TEST_MONGODB_URI` names another. Each run makes its own
database and drops it at the end. With no database, those tests are skipped
on a laptop. CI sets `PORCHLIGHT_TEST_REQUIRE_MONGODB=1`, so there they fail
instead. Three tests go through a real Redis, the bench's (`127.0.0.1:26379`)
or `PORCHLIGHT_TEST_REDIS_URL`, and are skipped without one
(`PORCHLIGHT_TEST_REQUIRE_REDIS=1` fails them instead); the rest hear live
news in memory. The AWS pass is checked against one Node's tests hold too
(`test/awsPass.test.js`), so the two servers sign the same way. Nothing in the tests reaches the internet: Cognito and the
push services are fakes, a delivered notification is decrypted the way a
browser would decrypt it, the clips' bucket is held in memory, and the
calls that retire a certificate, delete a video channel or delete a person
at Cognito are checked against botocore's Stubber. The worker's inbox is a
queue in memory, and the certificate's and video's AWS calls are fakes.

To run the contract tests against both servers, as production will be during
the move, see [the contract tests' README](contract-tests/README.md). The
bench's router on `localhost:4500` sends each route to the server that owns
it.

## How the code is laid out

```
src/porchlight/
  __main__.py     the `porchlight` command: picks the part a copy runs
  api.py          the api: one FastAPI app, built from the modules' routers
  worker.py       the worker
  removals/       deleting a doorbell or an account, which reaches into
                  every module
  devicelink/     the doorbells' link: the inbox reader (the worker's) and
                  the certificate route, which reach into several modules
  accounts/  doorbells/  events/  liveview/  notifications/  updates/
                  the six modules, one per area of the product
  shared/         what every module needs and none owns: settings, the
                  database and HTTP client (resources), rate limits, logs,
                  and what every HTTP answer shares
```

Where a design pattern fits, the docstring names it:

- the middleware is a Chain of Responsibility;
- `Resources.per_app` keeps one of each service per app, a Singleton
  without globals;
- the token checker is a caching Proxy over Cognito's keys;
- the stores are Repositories;
- the Cognito call is an Adapter, and so are the bucket behind the release
  catalogue and the one behind the clips, and IoT's certificates, KVS and
  Cognito's admin calls;
- web push is a Facade over encryption, VAPID and the HTTP call;
- live news is the Observer pattern across processes: a module says what
  happened, and whoever holds the browsers' sockets passes it on;
- an order to Node is a Command: a small object naming what to do, carried
  over Redis;
- `removals` is a Mediator: deleting a doorbell or an account goes through
  each module's own part (a Facade, `Purge`), so no module reaches into
  another to delete;
- so is the inbox reader in `devicelink`: each kind of doorbell message
  goes to the module that owns it, from a table of handlers.

`lint-imports` holds the shape in place (the rules are in `pyproject.toml`):

- **Layers.** The command uses the parts, the parts use `removals`,
  `devicelink` and the modules, those two use the modules, and the modules
  use `shared`. Nothing imports upward, and the api and the worker
  don't import each other. A new top-level package has to be given a layer
  before it passes.
- **No circles.** Modules may use each other, but only one way round.
- **Private files.** A module's public face is its `__init__.py`. Its other
  files are named `_like_this.py`, and only its own package may import them.
  A module can rework its insides without breaking another.

## The image

```sh
docker build -t porchlight-server .
docker run -p 127.0.0.1:8000:8000 \
  -e MONGODB_URI=mongodb://host.docker.internal:27117/porchlight \
  porchlight-server                                            # the api
docker run porchlight-server worker                            # the worker
```

CI builds it for arm64 (Graviton), the architecture it will run on. It runs
as an unprivileged user, holds no source or build tools, and stops cleanly on
SIGTERM, the way ECS stops a task. Open requests get 20 seconds to finish;
the worker takes no more messages and finishes those in hand.
It also carries AWS's CA bundle for DocumentDB's TLS (`certs/`), at the same
path as in Node's image, so both servers use the one `MONGODB_URI`.

## In production

The api runs on ECS Fargate (arm64, 0.25 vCPU and 0.5 GB), 1 to 3 copies on
CPU, behind the same load balancer as Node (`infra/terraform/server.tf`).
Until a module moves, only requests with the header `X-Porchlight-Server:
python` reach it, so it can be tried in production first:

```sh
curl -i -H "X-Porchlight-Server: python" https://api.porchl.stream/api/health
```

An answer with `X-Request-Id` is Python's; Node sends no such header.

The worker runs as its own service (`infra/terraform/worker.tf`), the same
image with the command `worker`: no port, no load balancer, nothing let in.
`worker_copies` (Terraform) says how many copies run, 0 until it is
trusted; one is plenty, and the update round is done by whichever copy
holds its lease. Node reads the inbox and runs the round as well until
`inbox_reader` (Terraform, Node's `INBOX_READER`) says `python` and Node
restarts.

A module that has moved gets a rule of its own. Notifications' routes,
`/api/push/*`, go to Python in the share `push_to_python_percent` sets
(Terraform), and to Node otherwise. Node keeps those routes until the move
is trusted: setting the share to 0 and applying is the way back, in
seconds. Updates' catalogue, `/api/releases` and `/api/releases/*`, works
the same way with `releases_to_python_percent`, which is 0 or 100, as do
Events' routes with `events_to_python_percent`, Faces' with
`faces_to_python_percent`, the doorbell commands' with
`commands_to_python_percent`, Doorbells' with
`doorbells_to_python_percent`, deleting, removing and the account with
`accounts_to_python_percent`, the doorbell's own calls with
`hardware_to_python_percent`, and the screens and the live view with
`screens_to_python_percent`. That one is 0 or 100 and nothing between:
each server keeps its own calls and turns, so a split would show two. The
ALB keeps an open socket where it opened, so after a switch Node is
restarted and the app's screens reconnect to the new owner. Doorbells' rules are regular expressions,
since `/api/devices/*` would also take the doorbell's own calls and the
live view. A doorbell's own path goes to Python for GET and
PATCH by Doorbells' rule, and for DELETE by module 7's.

- **Releases** are `.github/workflows/deploy-server.yml`, on every push to
  `main` that touches this folder (not the contract tests). It builds the
  image, copies each service's newest task definition with only the image
  changed, and rolls the api's service onto it, then the worker's. A new
  copy has to be healthy (the worker's, running) before the old one stops;
  if new copies keep failing, ECS rolls back and the job fails.
  Everything else in the task definition is Terraform's, and goes out with
  the next release (or "Run workflow").
- **Settings** come from the task definition: plain values from Terraform,
  and `MONGODB_URI`, the VAPID pair, `RELEASE_TOKEN`, the storage key and
  `CLAIM_CODE_PEPPER` from Node's own SSM parameters. In the bucket, the task role may sign
  uploads to and read `releases/`, and read, write and delete `pending/`,
  `clips/` and `faces/`, and nothing else in it. In IoT Core it may publish
  only to a doorbell's down topics for the commands that have moved:
  `faces-sync`, `update`, `wifi-scan`, `wifi-join`, `removed`,
  `viewer-requested` and `call-end`. It may
  sign a doorbell's certificate from the doorbell's own request, make its
  thing and attach the two (with the doorbell policy, `IOT_DEVICE_POLICY`,
  and no other), and retire certificates and delete the thing. In KVS it
  may make and delete `porchlight-*` channels and streams, sign a viewer in
  to one (`ConnectAsViewer`, with its TURN servers) and join the viewer to
  its storage session, but never be a doorbell (no `ConnectAsMaster`, no
  `PutMedia`); and at Cognito
  sign a person out everywhere or delete them. The worker's role,
  `porchlight-worker-task`, is its own: it may read the inbox, publish
  `event-ack`, `faces-sync`, `update` and `viewer-requested`, and join a
  viewer to a doorbell's call when the doorbell says it is live, and
  nothing else; its links are signed with the storage key, so it needs
  nothing in the bucket. Its settings are the database, the VAPID pair,
  the storage key, the inbox's address and live video's two settings.
- **Logs** go to the `/porchlight/prod` log group, streams `server/...`
  (the api, one JSON line per request with its request id) and
  `worker/...`. The ALB's trace id is
  used when there is one, so a request can be followed from the ALB's logs.
  The ALB's own health checks are left out unless one fails, as Caddy
  leaves them out of Node's log. The HTTP client logs only warnings: its
  line for each request has the full URL, and a push endpoint names one
  browser.
- **The database login** is the task role, `porchlight-server-task` (the
  worker's, `porchlight-worker-task`), through MONGODB-AWS, as Node logs in
  with its instance role. DocumentDB needs a user for each role, made once
  with the admin login:

  ```sh
  uv run --no-project --with pymongo python infra/scripts/docdb_iam_user.py porchlight-server-task
  uv run --no-project --with pymongo python infra/scripts/docdb_iam_user.py porchlight-worker-task
  ```

  (from the repo root, signed in with `aws login`; see the script for how it
  reaches the database).
