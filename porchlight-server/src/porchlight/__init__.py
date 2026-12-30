"""The Porchlight server, which took over from the Node one route by route
(step 4 of the backend rewrite, 2026-12-20 to 2026-12-30).

How the package is laid out, top to bottom. The layers are enforced by
`lint-imports` (the rules are in pyproject.toml): a package may import the
ones below it, never the ones above.

- `__main__`: the `porchlight` command, which picks the part this copy runs.
- `api` and `worker`: the two parts, each built from the modules.
- The six modules: `accounts`, `doorbells`, `events`, `liveview`,
  `notifications` and `updates`. Each has a public face, its `__init__.py`.
  Its other files are private (their names start with `_`), so another
  module can't reach inside. The modules may use each other, but never in a
  circle.
- `shared`: what every module needs and none of them owns, such as the
  settings and the shape of an HTTP answer.
"""
