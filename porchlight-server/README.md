# porchlight-server

The Python rewrite of the Porchlight backend. It replaces
`porchlight-backend` (Node) route by route, behind a load balancer that sends
each route to whichever server owns it. The doorbell doesn't change.

## Projects

| Project | What it is |
| --- | --- |
| this folder | the server: one codebase and one image, which runs as the **api** (HTTP, and in time the browsers' socket) or the **worker** (in time the doorbells' inbox and the update tick) |
| [`contract-tests`](contract-tests/README.md) | black-box tests of the API, run against Node alone or against both servers behind a router, as production will be during the move |

Seven modules have moved, or are moving:

- **Notifications** (`/api/push/*`): the browsers' push subscriptions and
  the test notification.
- **Updates' catalogue** (`/api/releases`): the build machine publishing the
  doorbells' software, and the app reading the latest. Here, publishing an
  older version again rolls the fleet back to it, as the publish script has
  always promised (Node's quirk 10). Update now moved too (below); the rest
  of a doorbell's update stays with Node until the doorbells' inbox moves.
- **Events** (`/api/devices/{id}/events...`, `/api/clips/*`): the Activity
  list, saving, playback links, and the doorbell's clip upload, with the
  alert pushed to whoever wants it and the hourly clean-up of what nobody
  saved. Still with Node: the alerts that arrive through IoT Core and
  recordings from the live view.
- **Faces** (`/api/devices/{id}/faces...`): the people a doorbell knows,
  their names and photos. Each change raises the doorbell's faces revision,
  tells the screens, and sends the new list to the doorbell through IoT
  Core when it is online, one person per message. Still with Node: the list
  a doorbell gets after its hello, the doorbell's verdict on each photo,
  and the visitor names in Node's alerts.
- **The doorbell commands** (`/api/devices/{id}/update`, `/api/devices/{id}/wifi`,
  `/api/devices/{id}/wifi/scan`): Update now, and scanning for and joining a
  network, sent to the doorbell through IoT Core. A Wi-Fi password passes
  through to the doorbell and is never stored or logged. Still with Node:
  what the doorbell answers (its progress, the networks it sees, how the
  move goes) and the nightly update round. Both servers start updates, so
  the start is claimed in the write, as Node claims it.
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
  own. Node still holds the browsers' and doorbells' sockets, so this
  server asks it over Redis to close the ones that should go. The work
  that crosses modules is the `removals` package's.

Under them is what every module will share:

- sign-in, with Cognito access tokens checked the way Node checks them;
- the database, the same MongoDB/DocumentDB as Node's, with documents
  shaped like Node's;
- rate limits, kept in that database so that every copy counts together;
- Redis, for live news to the browsers (Node holds their sockets and passes
  the news on, from `porchlight:browsers`), for orders to Node (from
  `porchlight:orders`: close a member's or a person's screens, forget a
  deleted doorbell's link) and for leases, so that one copy does a job
  meant to be done once. In AWS it signs in with the task role,
  as the database does: each connection shows a pass it signs itself, good
  for 15 minutes, so no password exists;
- work after the answer (an alert's pushes) and work on a timer (the hourly
  clean-up), finished or stopped cleanly at shutdown;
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
uv run porchlight worker     # no jobs yet: waits until Ctrl+C
```

Settings come from the environment, with Node's names where Node has the same
setting (see `src/porchlight/shared/settings.py`). The api needs
`MONGODB_URI`. Everything else has a default or is optional:

| Setting | Without it |
| --- | --- |
| `MONGODB_URI` | the api won't start |
| `COGNITO_USER_POOL_ID`, `COGNITO_CLIENT_ID` (both or neither) | no token is accepted: every route that needs a sign-in answers 401 |
| `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY` (both or neither), `VAPID_SUBJECT` | push answers 503, "not configured". A key pair that doesn't match stops the api at startup |
| `RELEASE_TOKEN` | publishing answers 503, "not configured" |
| `STORAGE_BUCKET`, with `AWS_REGION` or `STORAGE_ENDPOINT` (a stand-in such as the bench's S3Mock) | registering a release, the clip upload, playback, adding a face photo and Update now answer 503 |
| `STORAGE_ACCESS_KEY_ID` and `STORAGE_SECRET_ACCESS_KEY` (both or neither) | everything is signed with what the SDK finds, the task role on ECS, whose passes can run out before a face photo link's two hours are up (a warning at startup says so). With the key, a stand-in signs everything with it; in AWS it signs only the two-hour links (face photos, update downloads), and the rest keeps the task role |
| `IOT_DATA_ENDPOINT` (the account's IoT Core data address), with `IOT_DATA_CA_BUNDLE` for a stand-in's certificate | a change to the faces can't reach the doorbell until its next hello, Update now and Wi-Fi answer that the doorbell is offline, and deleting a doorbell neither tells it nor retires its certificates |
| `VIDEO_CREDENTIALS_ENDPOINT`, `VIDEO_ROLE_ALIAS` (Node's, both or neither) | deleting a doorbell leaves its KVS channel and stream behind |
| `REDIS_URL` (`rediss://` for TLS) | live news reaches nobody, and every copy runs the hourly clean-up (harmless, but wasted work with more than one). A Redis that can't be reached never fails a request |
| `REDIS_IAM_CACHE` (the ElastiCache cache's name), with `REDIS_URL` naming a user and no password (`rediss://porchlight-server@<address>:6379`) and `AWS_REGION` | Redis is signed in to without a password, as on the bench. Set without those, it stops the api at startup |
| `CLAIM_CODE_PEPPER` (Node's, 16 characters or more) | claiming hardware answers 503, "not configured" |
| `CLIENT_ORIGIN` | CORS allows `http://localhost:5173` |
| `COGNITO_ADMIN_VIA_CLI` with `AWS_PROFILE` (the bench only) | signing out everywhere and deleting an account sign their Cognito calls with what the SDK finds, the task role on ECS. Set, they sign with the profile through `aws configure export-credentials`, as the contract tests' harness does. Set without `AWS_PROFILE`, it stops the api at startup |

The contract tests' bench has a ready settings file. From this folder:

```sh
uv run --env-file contract-tests/bench/python.env --env-file contract-tests/bench/cognito.env porchlight api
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
at Cognito are checked against botocore's Stubber.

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
  another to delete.

`lint-imports` holds the shape in place (the rules are in `pyproject.toml`):

- **Layers.** The command uses the parts, the parts use `removals` and the
  modules, `removals` uses the modules, and the modules use `shared`. Nothing imports upward, and the api and the worker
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
SIGTERM, the way ECS stops a task. Open requests get 20 seconds to finish.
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

A module that has moved gets a rule of its own. Notifications' routes,
`/api/push/*`, go to Python in the share `push_to_python_percent` sets
(Terraform), and to Node otherwise. Node keeps those routes until the move
is trusted: setting the share to 0 and applying is the way back, in
seconds. Updates' catalogue, `/api/releases` and `/api/releases/*`, works
the same way with `releases_to_python_percent`, which is 0 or 100, as do
Events' routes with `events_to_python_percent`, Faces' with
`faces_to_python_percent`, the doorbell commands' with
`commands_to_python_percent`, Doorbells' with
`doorbells_to_python_percent`, and deleting, removing and the account
with `accounts_to_python_percent`. Doorbells' rules are regular
expressions, since `/api/devices/*` would also take the doorbell's own
calls and the live view. A doorbell's own path goes to Python for GET and
PATCH by Doorbells' rule, and for DELETE by module 7's.

- **Releases** are `.github/workflows/deploy-server.yml`, on every push to
  `main` that touches this folder (not the contract tests). It builds the
  image, copies the newest task definition with only the image changed, and
  rolls the service onto it. A new copy has to be healthy before the old one
  stops; if new copies keep failing, ECS rolls back and the job fails.
  Everything else in the task definition is Terraform's, and goes out with
  the next release (or "Run workflow").
- **Settings** come from the task definition: plain values from Terraform,
  and `MONGODB_URI`, the VAPID pair, `RELEASE_TOKEN`, the storage key and
  `CLAIM_CODE_PEPPER` from Node's own SSM parameters. In the bucket, the task role may sign
  uploads to and read `releases/`, and read, write and delete `pending/`,
  `clips/` and `faces/`, and nothing else in it. In IoT Core it may publish
  only to a doorbell's down topics for the commands that have moved:
  `faces-sync`, `update`, `wifi-scan`, `wifi-join` and `removed`. It may
  retire a doorbell's certificates and delete its thing, but never make or
  attach one. In KVS it may delete `porchlight-*` channels and streams, and
  at Cognito sign a person out everywhere or delete them.
- **Logs** go to the `/porchlight/prod` log group, streams `server/...`,
  one JSON line per request with its request id. The ALB's trace id is
  used when there is one, so a request can be followed from the ALB's logs.
  The ALB's own health checks are left out unless one fails, as Caddy
  leaves them out of Node's log. The HTTP client logs only warnings: its
  line for each request has the full URL, and a push endpoint names one
  browser.
- **The database login** is the task role, `porchlight-server-task`, through
  MONGODB-AWS, as Node logs in with its instance role. DocumentDB needs a
  user for the role, made once with the admin login:

  ```sh
  uv run --no-project --with pymongo python infra/scripts/docdb_iam_user.py porchlight-server-task
  ```

  (from the repo root, signed in with `aws login`; see the script for how it
  reaches the database).
