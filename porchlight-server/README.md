# porchlight-server

The Python rewrite of the Porchlight backend. It replaces
`porchlight-backend` (Node) route by route, behind a load balancer that sends
each route to whichever server owns it. The doorbell doesn't change.

## Projects

| Project | What it is |
| --- | --- |
| this folder | the server: one codebase and one image, which runs as the **api** (HTTP, and in time the browsers' socket) or the **worker** (the doorbells' inbox, push, the timers) |
| [`contract-tests`](contract-tests/README.md) | black-box tests of the API, run against Node today and against this server as routes move |

So far the server is a skeleton. It has the health check and what every
answer shares: errors as `{"error": "..."}`, the security headers Caddy adds
in front of Node, and CORS for the app. Each module's routes arrive when the
module moves from Node.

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
setting (see `src/porchlight/shared/settings.py`). On a laptop the defaults
are enough.

## Checks

The same ones CI runs (`.github/workflows/ci.yml`, job "Python server checks
and image"):

```sh
uv run ruff check && uv run ruff format --check
uv run pyright
uv run lint-imports
uv run pytest
```

To run the contract tests against this server instead of Node, start it, then
run them from `contract-tests` with `PORCHLIGHT_BASE_URL=http://localhost:8000`.

## How the code is laid out

```
src/porchlight/
  __main__.py     the `porchlight` command: picks the part a copy runs
  api.py          the api: one FastAPI app, built from the modules' routers
  worker.py       the worker
  accounts/  doorbells/  events/  liveview/  notifications/  updates/
                  the six modules, one per area of the product
  shared/         what every module needs and none owns (settings, HTTP answers)
```

`lint-imports` holds the shape in place (the rules are in `pyproject.toml`):

- **Layers.** The command uses the parts, the parts use the modules, and the
  modules use `shared`. Nothing imports upward, and the api and the worker
  don't import each other. A new top-level package has to be given a layer
  before it passes.
- **No circles.** Modules may use each other, but only one way round.
- **Private files.** A module's public face is its `__init__.py`. Its other
  files are named `_like_this.py`, and only its own package may import them.
  A module can rework its insides without breaking another.

## The image

```sh
docker build -t porchlight-server .
docker run -p 127.0.0.1:8000:8000 porchlight-server            # the api
docker run porchlight-server worker                            # the worker
```

CI builds it for arm64 (Graviton), the architecture it will run on. It runs
as an unprivileged user, holds no source or build tools, and stops cleanly on
SIGTERM, the way ECS stops a task. Open requests get 20 seconds to finish.
