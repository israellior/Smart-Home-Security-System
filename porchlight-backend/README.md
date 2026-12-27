# Porchlight API

Express + MongoDB (Mongoose) backend for the Porchlight frontend, with
accounts in Amazon Cognito: people sign in on Cognito's own pages (a
password, a passkey or Google), and every request here carries Cognito's
access token. Each user's doorbells, settings and activity events live in
the database here.

## Setup

**1. Get a MongoDB database.** Two options:

- **Easiest for Windows: MongoDB Atlas (free tier, cloud-hosted).**
  Sign up at https://www.mongodb.com/cloud/atlas, create a free (M0)
  cluster, add your current IP to the access list, create a database
  user, and copy the connection string it gives you (looks like
  `mongodb+srv://user:pass@cluster0.xxxxx.mongodb.net/porchlight`).
  This avoids installing anything locally.

- **Local install.** Download MongoDB Community Server from
  https://www.mongodb.com/try/download/community, install it (it can
  run as a Windows service, started automatically), and use
  `mongodb://127.0.0.1:27017/porchlight` as your connection string.

**2. Configure environment variables.** Copy `.env.example` to `.env`
and fill in `MONGODB_URI` with whichever connection string you got
above, and `COGNITO_USER_POOL_ID` and `COGNITO_CLIENT_ID` from Terraform's
`github_variables` output - without them nobody can sign in.

**3. Install and run:**

```
npm install
npm run dev
```

`npm run dev` uses Node's built-in `--watch` flag, so the server
restarts automatically when you edit a file. You should see:

```
MongoDB connected
Porchlight API listening on http://localhost:4000
```

If you instead see a connection error, double check `MONGODB_URI` in
`.env` and (for Atlas) that your current IP is on the cluster's access
list.

## DocumentDB

Production runs on Amazon DocumentDB Serverless (`infra/terraform/database.tf`),
in private subnets that only the API server's security group may reach. Its
`MONGODB_URI` is Terraform's `docdb_uri` output, and it holds no password:

```
mongodb://<cluster endpoint>:27017/porchlight?tls=true
  &tlsCAFile=/app/certs/global-bundle.pem   AWS's CA bundle, baked into the image
  &replicaSet=rs0
  &retryWrites=false                        DocumentDB has no retryable writes
  &authSource=$external&authMechanism=MONGODB-AWS
```

- **The API logs in as its IAM role.** The driver signs a request with the
  instance role's credentials (through IMDS, the same way every AWS client
  here gets them) and DocumentDB maps the role's ARN to a database user with
  `readWrite` on `porchlight`. That needs two optional modules the driver
  loads on its own - `@aws-sdk/credential-providers` for the credentials and
  `aws4` to sign with them (AWS's DocumentDB guide names only the first; the
  first switchover failed on `Optional module 'aws4' not found`) - and driver
  6.13.1 or later.
  The user was created once, as the admin, in `$external`:
  `db.createUser({user: "arn:aws:iam::<account>:role/porchlight-api-instance",
  mechanisms: ["MONGODB-AWS"], roles: [{role: "readWrite", db: "porchlight"}]})`.
- **The admin password** is made and kept by AWS in Secrets Manager
  (`manage_master_user_password`). Nobody needs it day to day.
- **Read preference stays `primary`**, the default. The code reads its own
  writes, and a replica added later could lag behind them.
- **The partial unique indexes** filter on `$type: 'string'`, which
  DocumentDB's documentation does not list among the supported partial filter
  operators. Checked on the real cluster (8.0.0) before the move: they build,
  a second `'a'` is refused, and documents without the field (or with `null`)
  are all accepted. One difference: a plain `find({ deviceId: 'a' })` does not
  use such an index there - DocumentDB only uses a partial index when the query
  repeats its filter.
- **Restoring a dump needs mongorestore 100.9.x.** Newer versions send
  `bypassEmptyTsReplacement` to 8.0 servers, and DocumentDB rejects the field
  (`Unrecognized field`). Restore without indexes (`--noIndexRestore`); the API
  builds them at startup.
- **Nothing outside the VPC can connect**, a laptop included. Admin work runs
  on the API server, or through an SSM port forward via it.

## API overview

All routes are prefixed with `/api`. Routes marked (auth) require an
`Authorization: Bearer <token>` header with a Cognito access token - the app
gets one by signing in on Cognito's pages, so there is no register or login
route here. The first request of a new Cognito identity links it to a user
by verified email (`services/identity.js`).

| Method | Path                          | Description                        |
|--------|-------------------------------|-------------------------------------|
| GET    | `/health`                     | Liveness check                      |
| GET    | `/auth/me`             (auth) | Current user                        |
| PATCH  | `/auth/me`             (auth) | `{ name }` - what others see        |
| DELETE | `/auth/me`             (auth) | Delete the account, at Cognito first. Needs a sign-in in the last 10 minutes, else 403 `reauthenticate` |
| POST   | `/auth/sign-out-everywhere` (auth) | Sets `signedOutAt`: every session, this one included, ends at once; Cognito's refresh tokens are revoked and open sockets close with 4002 |
| GET    | `/devices`              (auth)| Devices you're a member of, each with your `role` |
| POST   | `/devices`              (auth)| Create a device — you become its owner |
| POST   | `/devices/join`         (auth)| `{ shareCode }` → join a device. **First joiner becomes its owner** |
| GET    | `/devices/:id`          (auth)| One device (must be a member)       |
| PATCH  | `/devices/:id`          (auth)| Update name/location/sensitivity (shared by all members) |
| PATCH  | `/devices/:id/preferences` (auth) | Your own notification preferences for this device |
| POST   | `/devices/:id/seen`     (auth)| Mark the activity list as read (moves your watermark; until the first time, it is when you joined) |
| DELETE | `/devices/:id`          (auth)| Delete a device — **owner only**, cascades events + memberships |
| GET    | `/devices/:id/members`  (auth)| Who has access, and in what role    |
| DELETE | `/devices/:id/members/:userId` (auth) | Remove someone (owner) or leave (yourself) |
| GET    | `/devices/:deviceId/events` (auth) | Events, newest first: the last week plus anything saved. `?filter=ring\|motion\|live\|saved`, `?limit=` (max 100), `?before=<cursor>` |
| POST   | `/devices/:deviceId/events` (auth) | Log an event: `{ type, meta, eventId?, at? }` → `{ event, outcome }` |
| GET    | `/devices/:deviceId/events/:eventId/clip` (auth) | Short-lived signed URL to play a clip |
| PUT    | `/devices/:deviceId/events/:eventId/saved` (auth) | Keep it past the week, for everyone on the doorbell → `{ event }` |
| DELETE | `/devices/:deviceId/events/:eventId/saved` (auth) | Stop keeping it. Past the week, that deletes it within the hour |
| POST   | `/devices/:deviceId/record` (auth) | Take the recording turn - one member at a time, **first press holds**; 409 names the holder |
| DELETE | `/devices/:deviceId/record` (auth) | Give it back — holder only |
| POST   | `/devices/:deviceId/recordings` (auth) | `{ bytes, durationMs }` → `{ eventId, url, … }`, a PUT grant for a live-view recording |
| POST   | `/devices/:deviceId/recordings/:eventId/confirm` (auth) | Recording uploaded → it appears in Activity |
| POST   | `/devices/:deviceId/live`   (auth) | The way in to the doorbell's call - a KVS viewer session or a LiveKit token - and asks the doorbell for it |
| POST   | `/devices/:deviceId/talk`   (auth) | Take the microphone (last press wins) |
| DELETE | `/devices/:deviceId/talk`   (auth) | Give it back — holder only |
| POST   | `/devices/:deviceId/update` (auth) | Install the latest release now instead of tonight → 202 |
| POST   | `/devices/:deviceId/wifi/scan` (auth) | Ask the doorbell which networks it sees → arrives as `wifi-networks` on the socket |
| POST   | `/devices/:deviceId/wifi`   (auth) | `{ ssid, psk }` → move it to another network; it falls back if that one fails. Progress as `wifi-status` |
| GET    | `/releases/latest`          (auth) | The release doorbells are being brought to: `{ version, notes, publishedAt }` |
| POST   | `/releases`         (release token) | `{ version, notes, bytes, sha256 }` → a PUT grant for the bundle |
| POST   | `/releases/:version/publish` (release token) | Bundle uploaded and the right size → offered to every doorbell |
| GET    | `/devices/:deviceId/self` (device) | What the Pi can see about itself. Device credential, not a user's token |
| POST   | `/devices/:deviceId/media-token/publisher` (device) | Camera + mic up, cannot subscribe |
| POST   | `/devices/:deviceId/media-token/listener` (device) | Subscribe only, publishes nothing |
| POST   | `/clips/:eventId/upload-url` (device) | `{ bytes }` → a short-lived PUT grant for exactly that many bytes |
| POST   | `/clips/:eventId/confirm`   (device) | `{ kind, at, durationMs, partial, bytes }` → 204 |

Routes marked **(device)** authenticate with a *device credential*
(`Authorization: Bearer pl_porch-1_…`), not a user's Cognito token. The two are separate
principals and neither is accepted where the other is expected.

**Every route authenticates.** There is no enrolment endpoint and no
unauthenticated route anywhere in the app — devices are provisioned offline,
not over the wire.

### Sharing model

Access lives in a `Membership` collection — `{ device, user, role }` — rather
than an `owner` field on the device. That's what lets one household share a
doorbell and one account hold several. A compound unique index on
`{ device, user }` makes joining idempotent: a double-tapped button can't
grant two memberships.

- **owner** — created the device in the app, or was the first to claim a
  provisioned one with its share code. Can rename, delete, and manage access.
  Sees the `shareCode`.
- **member** — joined a doorbell that already had an owner. Can view and
  change settings. Cannot delete the device, remove other people, or see the
  share code.

Exactly one owner per doorbell, enforced by a partial unique index rather than
a check — see "Claiming" below for why that matters.

The owner cannot leave a device (there'd be nobody left to manage it) — they
delete it instead. Transferring ownership isn't built yet.

Share codes look like `PORCH-7K2M9P`, generated with `crypto.randomInt` over
an alphabet that omits `0/O` and `1/I/L`, since these get read aloud. Input is
normalized, so `porch 7k2m9p` and `7K2M9P` both work.

## Hardware identity and provisioning

**A doorbell is born with its credential and takes no part in deciding who
owns it.** It is provisioned once, when the hardware is built, by an operator
running a script. It never enrols over the network, never negotiates for a
secret, and never waits for a person. It boots, authenticates, and starts
reporting — whether or not anyone has claimed it yet.

That split is the whole design: **authentication** answers "is this a real
doorbell", **ownership** answers "whose is it", and only the second involves a
human. A doorbell that comes up at 3am reports motion at 3am.

### Provisioning

```
node scripts/mint-device.mjs --device-id porch-1 --name "Front Door"

  credential   pl_porch-1_xK3mQ9…      write this onto the Pi
  share code   PORCH-7K2M9P            give this to whoever will own it
```

Two secrets, printed once each, with completely different jobs:

| | grants | to whom | lifetime |
|---|---|---|---|
| **credential** `pl_porch-1_…` | "I am porch-1", on every request | that Pi | until re-minted |
| **share code** `PORCH-7K2M9P` | access to this doorbell | any *person* | until revoked |

`--force` re-mints: the new credential replaces the old one, which stops
working the instant it saves. That is the recovery path for a lost credential
and the revocation path for a Pi that walked off. There is deliberately **no
rotate-over-the-network endpoint**, so this means re-flashing the card — a
conscious trade of convenience for having no remote path to a device's
identity.

`--attach <id>` binds hardware to a doorbell that already exists in the app,
rather than creating a new record. Its share code and members are untouched.

### Claiming: first joiner becomes the owner

A minted device has **no owner at all**. The first person to submit its share
code becomes `owner`; everyone after is a `member`.

Two people submitting the same code in the same instant would both read "no
owner yet" and both become owner, so this is enforced by a **partial unique
index** on `{ device, role: 'owner' }` rather than by a check — the loser's
insert fails and `joinDevice` retries them as a member. Same reasoning as the
share code's own unique index: a uniqueness rule that matters is enforced by
the database or it is not enforced at all. Verified with 8 simultaneous
claims: one owner, seven members, nobody rejected.

The trade-off worth knowing: whoever holds the share code first owns the
doorbell, so a code that leaks before its intended owner uses it is a
land-grab. That is the cost of having no separate claim code, and it closes
the moment someone claims.

### Events arrive before owners exist

An unclaimed doorbell's alerts are stored normally. The notification fan-out
finds zero members and returns early; nothing errors and nothing is lost. When
someone finally claims it, `lastSeenAt` is `null` — meaning "never looked" —
so the entire history counts as unread and they see everything that happened
before they arrived.

This is rule 4's order independence generalised to ownership, and it needed no
code: the watermark already said the right thing.

### Secrets are stored hashed and shown once

Only hashes are persisted, and the schema's `toJSON` strips `credentialHash`
on every path out, the same way `User` strips its Cognito identities. There is no
endpoint that reads a credential back — not for the owner, not for the device.

**SHA-256, not bcrypt**, for device secrets. bcrypt is slow to make guessing a
*human-chosen* password expensive; a device credential is 32 bytes from the
CSPRNG, where there is no dictionary and stretching buys nothing. The slowness
would cost ~100ms on every media-token mint, clip upload and socket reconnect
in the fleet. People's passwords are Cognito's, hashed there — the rule is
about the secret's entropy, not about who keeps it.

**The deviceId rides inside the credential** (`pl_<deviceId>_<secret>`), so
authenticating is one indexed lookup plus one hash rather than a comparison
against every device row — the same reason GitHub and Stripe keys are prefixed
rather than opaque. Parsing scans left to right: base64url's alphabet includes
`_`, so splitting from the right would cut the secret in half.

### Three states, and they are not the same question

- **provisioned** — a Pi was built for this doorbell and holds a credential.
- **claimed** — at least one person has an owner Membership for it.
- **connected** — IoT Core says the doorbell is connected *right now*.

All three are independent. A doorbell can be provisioned, unclaimed and
online, reporting alerts nobody is reading yet.

### `req.hardware`, not `req.device`

`requireDeviceAccess` already puts a device on `req.device`, meaning "one this
*user* may touch". The two middlewares authorize against different principals,
and a handler reading the wrong one would be checking the wrong thing
entirely.

## Events: the device's contract

An event's identity belongs to the device, not to us. `porchlightd` mints an
`eventId` when the sensor fires and **resends that alert until it is
acknowledged**, so retries are the normal case rather than the exception. Four
rules follow from that, and all four live in exactly one place —
`services/events/ingestEvent.js`. Both the HTTP endpoint and (next) the
signaling socket call it, because two implementations of the upgrade rule is
how a ring silently becomes a motion on whichever path got it wrong.

**1. Dedupe on `(device, eventId)`.** Enforced by a unique index, not by a
check — a check loses the race it exists to prevent. Verified: 90 concurrent
posts of 30 distinct events produced exactly 30 rows and 60 duplicates.

**2. `motion` → `ring` is an upgrade; `ring` → `motion` is ignored.** Written
as a maximum, never a sequence, because after an outage the two can arrive in
either order. The kind is stored as `kindRank` (0/1) so the upgrade is an
atomic compare-and-set on a number; `type` is a virtual derived from it, so
there is no second copy to drift. `$max` on the *string* appears to work —
`"ring" > "motion"` — which is a coincidence that survives exactly until
someone adds a third kind.

**3. A rejection is permanent; a transient failure is not.** `ok: false` makes
the device **drop that alert forever**, so it is only ever returned for things
that will still be wrong next time: an unknown kind, a malformed timestamp.
Anything transient — a database blip, a deploy — must produce *no answer at
all*, because a missing acknowledgement is the retryable case. `ingestEvent`
encodes this in its signature: permanent problems are **returned** as
`REJECTED`, transient ones are **thrown**.

**4. Order independence.** Nothing requires anything else to have arrived
first. `at` is applied with `$min`, so whichever of the motion and the ring
lands first, the event keeps the earliest sensor time.

### Two timestamps, and why neither is optional

| | means | used for |
|---|---|---|
| `at` | when the sensor fired | display, ordering, cursor paging |
| `receivedAt` | when we last learned something new | unread counts |

They differ exactly when it matters most. An alert a doorbell held through a
ten-minute outage carries an *old* `at` — so the activity list shows it at the
time someone was actually at the door, which is right. But counting unread by
`at` would file it below the watermark and mark it read **before anyone saw
it**. Counting by `receivedAt` is what stops the one alert you most wanted
from being the one that goes unnoticed. The UI tags such a row `delayed`, so a
backfilled event isn't quietly buried in yesterday.

`outcome` on the response is `created` | `upgraded` | `duplicate`, and 201
only for `created` — telling a device replaying an hour of backlog that it
"created" something several hundred times would be a lie.

## Clips

Three steps, and the server is not in the middle of the one that carries
bytes:

```
1. POST /api/clips/<eventId>/upload-url   (device)  -> a short-lived PUT grant, { bytes } in the body
2. PUT  <that url>                                  -> straight to the bucket
3. POST /api/clips/<eventId>/confirm      (device)  -> metadata, in the body
```

Storage is an **Amazon S3** bucket (it was Cloudflare R2; any S3-compatible
store works - see `STORAGE_ENDPOINT` in `.env.example`). URLs are signed with
a dedicated IAM user's key rather than the server's role, because a presigned
URL dies with the credentials that signed it and some must last two hours
(`infra/terraform/iam.tf`). The device never holds bucket
credentials — what step 1 mints is scoped to one object, PUT only, for fifteen
minutes. A stolen doorbell can write one clip; it cannot read or delete
anything.

That window was five minutes, on the reasoning that the uploader never caches
a grant so a longer one bought nothing. The device side measured what it
actually cost: a failed confirm re-PUTs the whole file — ~3.5MB with a real
camera — roughly every 60 seconds until it succeeds. And our confirm genuinely
can fail for minutes, because it needs Mongo and this cluster drops operations
in bursts. Fifteen minutes lets the uploader **reuse a grant that hasn't
reached its `expiresAt` and retry step 3 alone**, about a dozen times, before
re-uploading anything.

**A 2xx on step 3 — not step 2 — is what lets the device delete its local
copy.** An object uploaded and never confirmed is one the server doesn't know
exists, so every non-2xx anywhere means "keep your copy", and the device
restarts at step 1.

### Step 1 takes an empty body, and that shapes the schema

The uploader sends literally `{}` — no kind, no timestamp, nothing but the
credential and the eventId in the path. That is not enough to create an
`Event`, which requires a kind and a sensor time. So clips get **their own
collection**: `Clip` binds `(device, eventId)` to an object at step 1, and the
confirm fills it in and creates the Event.

Order independence falls out of that for free. A clip may arrive before its
alert or with no alert ever, and nothing in step 1 depends on the Event
existing.

### The confirm goes through `ingestEvent`

`kind` arrives on the confirm as well as on the alert, and needs the same
maximum rule — a late `motion` confirm must never pull an event back down from
`ring`. Rather than reimplement that, the confirm is simply a **third caller**
of `ingestEvent`, alongside the socket and the HTTP endpoint. No second
implementation, so no way for the two to disagree, and it creates the Event
when the clip arrived first.

### Confirming is idempotent, which is subtler than it sounds

Re-confirming is how a device that crashed between the PUT and the confirm
recovers — so it has to work *after* the first confirm has already promoted the
object out of the pending prefix. The confirm therefore looks in both places,
skips the promote when there is nothing new, and treats an absent field as
"unchanged" rather than "false". Writing defaults for whatever a particular
call omitted would quietly erase a `partial` flag the first confirm was
explicit about. Both of those were caught by tests, not by reading.

### Presigning for a client that isn't an SDK

The uploader is Python's `urllib`. It sends `Host`, `User-Agent`,
`Accept-Encoding`, `Content-Length` and `Content-Type` — and **no checksum
header of any kind**. Two settings in `config/storage.js` exist entirely
because of that:

- `requestChecksumCalculation: 'WHEN_REQUIRED'` — since v3.729 the AWS SDK adds
  `x-amz-sdk-checksum-algorithm` to PutObject by default. If that lands in the
  signature, a client that doesn't send it fails **every** upload.
- `signableHeaders: new Set(['host', 'content-length', 'content-type'])` —
  anything signed becomes a header the device is required to reproduce
  byte-for-byte, so the set is exactly what urllib already sends. urllib
  computes `Content-Length` from the body, and `Content-Type` comes from the
  returned `headers`, which the uploader copies verbatim. Signing the length is
  the size cap: step 1 takes the clip's size as `bytes` (at most 100MB), and the
  bucket refuses a PUT of any other length. It was `['host']` alone until the
  uploader sent its size; an unsized grant let one leaked credential store
  objects of any size.

From the server's side that failure is invisible: we generate a URL that looks
perfectly good and the device sees a non-2xx it can only retry forever. Both
settings are verified against the live bucket by a client that sends exactly
urllib's headers and nothing else — not by an SDK upload, which would pass
even if the signature demanded headers the real device never sends.

### What the confirm body is and isn't

`{ kind, at, durationMs, partial, bytes }`. Two fields deserve naming:

- **`deviceId` carries no authority and is ignored.** The credential already
  says who is calling. It was briefly a 403 on mismatch, which was wrong in
  the expensive direction — a stale label in a device config would have made
  every confirm fail permanently, wedging uploads over a field that decides
  nothing. Mismatches are logged, not enforced.
- **`eventId` is never read from the body.** The path is the only event
  identity on the wire.

### What each status means to the uploader

The uploader is judged purely by its exit code, so the mapping matters:

| response | meaning |
|---|---|
| `204` | done — delete the local copy |
| `400` | **permanent.** Bad `kind`, unparseable `at`. Retrying cannot help |
| `409` | the object isn't there, or its size disagrees — **restart at step 1** |
| `503` | storage unconfigured — transient, keep the clip |
| `5xx` / no response | transient, keep the clip |

Only `400` means give up. `409` is not a failure so much as an instruction.

### `bytes` is checked, not trusted

A truncated upload can still return 2xx from the bucket, which makes it
indistinguishable from a good one unless the sizes are compared. The confirm
HEADs the object and compares; a mismatch is a 409, which means the device
keeps its copy and tries again.

### Object layout and the lifecycle rule

```
pending/<deviceId>/<eventId>.mp4    uploaded, not yet confirmed
clips/<deviceId>/<eventId>.mp4      confirmed, playable
```

The split exists so "an object nobody confirmed" is answerable **by prefix**,
which lets a bucket lifecycle rule expire orphans with no cron job and no
sweeper of ours. The bucket has one rule, in `infra/terraform/storage.tf`:
**delete objects under `pending/` after 1 day.** The move costs one
server-side copy and one delete per clip — no egress, about half a cent per
thousand clips (deletes are free).

Keys are derived from `(deviceId, eventId)`, never stored. Storing them would
be a second source of truth for where a file lives, and the two would disagree
the first time the layout changed.

### A week, unless somebody saves it

Activity keeps seven days of what nobody saved (`RETENTION_MS` in
`models/Event.js`). After that the row, its clip object and its `Clip` record
are deleted by the Python server's sweep
(`porchlight-server/src/porchlight/events/_retention.py`), which runs a couple
of minutes after start and then hourly, one copy each hour under a lease in
Redis. Node's own sweep was turned off on 2026-12-27, when events moved to
Python. `listEvents` stops returning a row the moment it is due, so nothing
lingers on screen for the hour before the sweep.

- **Counted from `receivedAt`, not `at`**, so a doorbell's alerts held through
  a long outage still get their full week.
- **Saving is per doorbell, not per person** — the clip is one object for the
  whole household. `savedAt` and a snapshot of `savedBy` live on the Event.
  Saves and unsaves are pushed as an `event-saved` frame, not `event`, so they
  never count as unread.
- **A sweep of ours, not a lifecycle rule or a TTL index.** Neither can see
  the other: a bucket rule would delete saved clips with the rest, and a TTL
  index would delete the rows and leave their videos in the bucket. The sweep
  deletes rows first, guarded by `savedAt: null`, reads back which survived,
  and only then deletes objects for the rows that went — so a Save pressed
  mid-sweep keeps its file. A failed object delete leaves a few megabytes
  nobody can see, and is logged.
- One index serves it: `{ savedAt, receivedAt }`. Deletes go one key at a
  time, sixteen in flight; S3's batch DeleteObjects requires a checksum header
  the client is configured not to send.

Every event in the API carries `expiresAt` (null when saved), and the list
carries `retentionMs`, so the app shows "Deleted tomorrow" and asks before an
unsave that would delete something without keeping its own copy of the number.

## Software updates

The doorbell does the dangerous part itself and has shown it can: RAUC writes
the slot it is not running, U-Boot boots it on trial, and `porchlight-health`
falls back if porchlightd is not steady within five minutes. This server
decides when to ask and reads the outcome (`services/updates/index.js`).

- **Releases** are signed RAUC bundles under `releases/<version>.raucb` in the
  clip bucket, published from the build machine by the device repo's
  `image/buildroot/publish-release.sh`. Publishing needs `RELEASE_TOKEN`
  (Parameter Store, `infra/scripts/put-secret.sh RELEASE_TOKEN`); without it
  the publish endpoints answer 503. The token cannot make a doorbell install
  anything: RAUC refuses a bundle the build machine's key did not sign.
- **The newest published release is the target.** Publishing an older version
  again is how a fleet is rolled back.
- **When:** every doorbell with `autoUpdate` on (the default) is offered it in
  its 3am hour, by `timeZone` - set from the first member's browser that sees
  it unset. A tick every five minutes, only over doorbells connected to this
  process (`registry.updatableDeviceKeys()`). Update now asks at once.
- **Only doorbells that say they can.** The hello carries `version` (RAUC's
  record of the booted slot) and `updater`; a bridge from before updates
  sends neither and is never sent the frame. Such a doorbell needs one manual
  update to a release with the updater.
- **The outcome comes from the next hello.** Back on the new version is
  `trial`, and `done` ten minutes later; back on the old one after
  `rebooting`, or during the trial, is `rolled-back`, recorded in
  `failedVersion` and never offered automatically again. An update silent for
  45 minutes is `failed`, and retried the next night.
- Progress is pushed to the app as `software` frames; the device contract is
  in the device repo's `docs/server-brief.md`.

## Changing a doorbell's Wi-Fi

Online, from Settings: the app asks for a scan, the doorbell answers with what
it sees, and `POST /wifi` hands it a network and password
(`services/wifi.js`). Nothing is stored and the password is never logged; the
doorbell keeps its old network until the new one reaches this server, and
falls back otherwise. Offline - usually because the Wi-Fi itself changed - the
doorbell cannot be asked anything, but after a restart it raises its setup
network (`setupSsid`, kept from its last hello), and the app says how to use
it.

### Playback

`GET /api/devices/:deviceId/events/:eventId/clip` (user auth, membership
checked) returns a short-lived signed GET. The browser fetches from the bucket
directly — proxying recordings would keep this server out of the live media
path only to make it a CDN for the recorded one.

The events list reports `clip: { durationMs, partial, bytes }` but **no URL**:
playback URLs expire, and a list loaded twenty minutes ago would hold a page of
dead ones. The frontend asks for one when someone presses play. Clips are
attached with a single `$in` per page, the same shape the notification dispatch
uses.

Without storage configured the clip endpoints return **503** and everything else
runs normally. A doorbell that cannot upload keeps its recording and retries,
which is what it already does for every other transient failure.

### Recordings from the live view

A member can press **Rec** while watching. The doorbell cannot record then -
its camera belongs to the call, and a second H.264 encode is more than the Pi
has - so the viewer's browser records what it is already showing: the
doorbell's picture and sound, mixed with the viewer's own microphone while they
hold Talk.

**One member records at a time.** `POST /record` takes the turn before the
browser starts its recorder, and `DELETE /record` gives it back the moment it
stops - before the upload, so the next person need not wait for it. It is the
talk floor's opposite rule: first press holds, because taking a turn away would
cut someone's recording short. Everyone watching is pushed a `record-floor`
frame (`{ recorder: { userId, name } | null }`, also on `hello-ok`), so their
Rec button says who has it, and they are told their voice is included if they
talk. A closed tab frees the turn; a holder that never says anything loses it
after five and a half minutes. It is coordination, not access control - see
`services/media/recordingFloor.js`.

The recording itself is the same three steps as a doorbell clip, made by a
person:

1. `POST /devices/:deviceId/recordings` with `{ bytes, durationMs }`. The
   server mints the `eventId` and signs a PUT for **exactly** `bytes`
   (Content-Length is in the signature), capped at 100MB and five minutes.
2. `PUT` straight to the bucket - same `pending/` key, same lifecycle rule.
3. `POST …/recordings/:eventId/confirm`. Only the member who was given the
   grant can confirm it. The object is promoted, then an event of kind `live`
   is created, so a recording appears in Activity only once it is playable.

`live` is an event kind but **not an alert** (`ALERT_KINDS` in
`models/Event.js`): `ingestEvent` refuses it, nobody is notified, and it never
counts towards unread. Recordings are MP4 only, because they play back on every
member's phone; Firefox cannot record MP4 and is told so.

**The bucket needs a CORS rule for this.** A doorbell's urllib does not care
about CORS; a browser PUT is refused without it. It is in Terraform
(`aws_s3_bucket_cors_configuration.storage` in `infra/terraform/storage.tf`),
and it says:

```json
[
  {
    "AllowedOrigins": ["https://porchl.stream"],
    "AllowedMethods": ["PUT"],
    "AllowedHeaders": ["content-type"],
    "MaxAgeSeconds": 3600
  }
]
```

For local development, add `http://localhost:5173` to a dev bucket's origins,
not the production one. Playback needs no rule: a `<video src>` is not a CORS
request.

## The doorbell's link (AWS IoT Core)

Doorbells speak MQTT to AWS IoT Core, never to this process. They send on
`porchlight/<deviceId>/up/<type>` and listen on
`porchlight/<deviceId>/down/<type>`, with the JSON the WebSocket used to carry,
and IoT Core's policy lets a certificate use its own doorbell's topics and
nothing else.

- **In.** Two IoT rules put every `up/*` message and every connect and
  disconnect event into the SQS queue `porchlight-device-inbox` (a dead-letter
  queue after five tries), and `src/devicelink/inbox.js` long-polls it. What a
  message means is decided in one place, `routeDeviceFrame` in
  `src/signaling/index.js`.
- **Out.** `toDevice` (`src/devicelink/send.js`) publishes at QoS 1 through
  the IoT Data API, with an expiry per command, because the doorbell's session
  holds messages while it is away: `viewer-requested` and `call-end` 30 s,
  `wifi-*` 60 s, `update` and `faces-sync` ten minutes, `event-ack` and
  `removed` none.
  `faces-sync` goes one person per message, since a whole list can pass MQTT's
  128 KB.
- **Certificates.** `POST /api/devices/:deviceId/iot-certificate`, with the
  device credential and the doorbell's own signing request, answers
  `{ certificate, endpoint }` - the key never leaves the doorbell. One live
  certificate per doorbell, at most one every ten minutes (429 with
  `Retry-After`), and deleting the doorbell or `mint-device --force` retires
  it. `401` is permanent to a doorbell, so anything transient is a `503`.
- **Config.** `DEVICE_INBOX_URL`, `IOT_DATA_ENDPOINT` and `IOT_DEVICE_POLICY`:
  all three or none. Never point a development server at the production
  queue - it would take the real doorbells' messages.

### Rule 3, where it actually bites

Over HTTP a 500 was self-correcting. Here, `ok: false` makes the device
**discard a real doorbell press forever**. So the handler sends:

- `event-ack { ok: true }` — stored (or already stored, or upgraded)
- `event-ack { ok: false }` — permanent: unknown kind, unparseable timestamp
- **nothing at all** — transient: the database blipped, a deploy is mid-flight.
  The inbox leaves the message to be tried again, and the doorbell sends the
  alert again too; either way it is stored once.

The ack echoes the kind that was **sent**, not the kind now stored. The device
dedupes its own outbox by `(eventId, kind)`, so acknowledging a motion as
"ring" because a later press upgraded the record would leave that motion
looking unsent forever.

This was tested against the real failure mode rather than a mock, on the
WebSocket before IoT Core - the rule is the same. A 40-event backlog flushed
at once had **7 acknowledged and 33 dropped transiently — and zero rejected**.
Three retry rounds later: 40 acknowledged, exactly 40 rows, no duplicates,
kinds and sensor times intact. Silence is only correct because the device
retries; confusing it with rejection would have lost 33 real events.

### Presence

`Device.connected` comes from IoT Core's connect and disconnect events
(`src/devicelink/presence.js`), and it means *right now*: the doorbell's
keepalive is 30 s, so one that loses power shows offline within 45 s. A
restart of this process changes nothing - the doorbells are connected to IoT
Core, not to it.

The events are not tidy: they arrive out of order and twice. Within half an
hour of each other the connection's `versionNumber` orders them, and on the
same version the disconnect wins; further apart, time does, because the
counter resets after an hour away. A disconnect waits five seconds before it
applies, so a doorbell that reconnects at once never flaps the app.

## Signaling (`/signal`)

A WebSocket sharing the API's port — one origin, one deployment, no second
CORS story — for the app. It carries new events, clips, presence, the Wi-Fi
signal and who is watching, talking or recording **out** to anyone with a
doorbell open, and a KVS viewer's `watching` and `leave` **in**. It carries no
media and none of the call's own signaling - that goes between the browser and
AWS (or LiveKit).

Every connection opens with a `hello` — `{ role: 'browser', deviceId, token }`
— and is closed after ten seconds if it doesn't send one. The access token and
the membership are checked **at connect**. A refusal closes with `4002`, which the
app does not reconnect on; a transient failure with `1013 Try again later`,
which it does. A doorbell's hello from before IoT Core (`role` `device` or
`pi`) closes with `1008` — not `4002`, which an old bridge would take as a dead
credential and stop for good.

Ping/pong every 30 s clears a phone that vanished without closing its socket.

### Wi-Fi signal

The doorbell's bridge sends `{ type: 'link', rssi }` (dBm, or `null` for not
on Wi-Fi) after it connects and then whenever it moves by 3 dB, sampled every
30s. It is held in memory, forwarded to every browser on that doorbell as
the same frame and included in a browser's `hello-ok`, and forgotten when
the doorbell disconnects. Reports less than 5s apart are
dropped, because each one fans out. The contract is in the device repo's
`docs/server-brief.md`.

### Live updates

New events are pushed to browsers watching that doorbell, so the activity list
updates without a refresh. It fires on `created` and `upgraded` and never on
`duplicate` — a doorbell flushing an hour of retries must not strobe everyone's
screen. Ingest publishes to an in-process `eventBus` rather than importing the
socket registry, so the rules stay testable without a server.

## Live video and talk

Two ways, chosen per doorbell until LiveKit goes (step 6 of the AWS
migration): **KVS** for a doorbell whose hello says `kvsCall: true`, LiveKit
for every other. `POST /live` answers `via: 'kvs' | 'livekit'` and the app
follows it. Deploying this server first is safe for that reason: no doorbell
from before KVS ever says it can.

### KVS WebRTC, Multi-viewer

Each doorbell has a signaling channel and a stream, both
`porchlight-<deviceId>`, made by this server with its first certificate (or
its first live view) and deleted with it; their ARNs are kept on the Device.
The doorbell joins its channel as the master with credentials from its own
IoT certificate (`infra/terraform/video.tf`), and AWS's **storage session**
copies its picture out to **up to three viewers** and mixes their voices back
to it. Viewers do not hear each other.

The browser holds no AWS credentials. `POST /live`, behind the membership
check, opens a **viewer session** and answers `{ clientId, url, iceServers,
expiresAt, callLive, viewers, talkingUserId }`: a URL to the channel signed for
two minutes under a client ID this server chose, and TURN servers. The URL
carries the server's access key ID and session token, never its secret key,
and is good for that one connect. Sent again with `{ clientId }`, it signs a
fresh URL for the same session - AWS closes a viewer's socket after an hour,
or when idle. A fourth session is a `409` with `full: true`.

The doorbell never learns who is watching, so this server decides
(`src/services/media/viewerSessions.js`, tested in `test/`):

- **When to join a viewer.** `JoinStorageSessionAsViewer` is what makes the
  storage session send a viewer its offer, and a viewer joined before its
  socket is open or before the doorbell is live is connected and dropped. So
  the join waits for both: the browser's first `watching { clientId,
  connected }` on `/signal`, and the doorbell's `call-status { state: 'live',
  session }`. A new `session` - the doorbell rejoined - joins every viewer
  again. A viewer reporting `connected: false` is joined again at most every
  six seconds; that is the safety net for a join that went nowhere.
- **When to keep the call going.** `viewer-requested` (with `video: {
  channel, region, credentialsEndpoint, roleAlias }`) when a session opens and
  every minute while any is open. The doorbell stops a call two and a half
  minutes after the last one, so two can be lost.
- **When to end it.** `call-end`, ten seconds after the last session ends - a
  reload comes back into the running call. A session ends on `leave`, 75 s
  without `watching` (30 s before its first), 15 s after its `/signal` socket
  closes unless it comes back, or when the person is removed from the doorbell.

Sessions are **in memory**, like the talk floor. A restart loses them, and the
browsers rebuild them: a `watching` for a session this process does not know
opens it again under the same client ID, if the person is still a member and
there is room, and the doorbell answers the `viewer-requested` that follows
with `live` - it says `live` in answer to every one while it is. A session
that cannot be opened again is told `watch-ended`.

Who is watching goes out as `{ type: 'viewers', viewers: [{ userId, name }] }`
and the call being up as `{ type: 'call-live', live }`; both are in
`hello-ok`.

**Talk** is the same floor and the same endpoints, with the session's
`clientId` as its `identity`. There is no permission to flip: AWS mixes every
viewer's audio, so the browser attaches its microphone only while it holds the
floor (`replaceTrack`) and detaches and stops it the moment it does not. In
between it sends **silence** (Web Audio, no microphone): the storage session
sends a viewer nothing - picture or sound - until that viewer has sent it
audio. Measured on porch-2: connected and empty until silence went on, both
arriving within two seconds after (`src/lib/kvsViewer.js`, `src/lib/silence.js`). A modified browser could talk without the floor; that
was accepted when KVS was chosen, since only members can watch at all.

`VIDEO_CREDENTIALS_ENDPOINT` and `VIDEO_ROLE_ALIAS` turn it on: both or
neither, from `infra/terraform/config.tf`. The API's role reaches
`porchlight-*` channels and streams only, and can never be a master.

### LiveKit

LiveKit Cloud carries the media. The Pi publishes one stream and LiveKit
copies it out to each viewer; both ends connect **outward**, so no home
router has to accept an incoming connection and no TURN relay is needed.
This server is never in the media path — it mints tokens and decides who may
speak.

Minting is **local signing**: the API key and secret never leave the server
and there is no call to LiveKit to issue a token, which is why tokens can be
two minutes long without costing a round trip.

### Four kinds, and the differences are the security model

| kind | identity | canPublish | canSubscribe |
|---|---|---|---|
| device publisher | `device:<id>:pub` | **camera + mic only** | **false** |
| device listener | `device:<id>:sub` | false | true |
| viewer | `user:<uid>:<session>` | false | true |
| talker | `user:<uid>:<session>` | **microphone only** | true |

**A viewer's identity is per session, not per person.** LiveKit allows one
participant per identity in a room and disconnects the older one, so plain
`user:<uid>` meant the same account on a phone and a laptop knocked each other
out of the call. The person stays the prefix; that is what the device's
`is_viewer()` and the app's "who is watching" read, and the token's `name` is
the user's name so the other viewers can show it.

**The Pi is two participants, not one**, and that leaks into the UI. The
`:sub` half publishes nothing, ever — so anything asking "is the camera
there yet?" must key on **a video track**, never on participant count.
Counting would see two and conclude the camera had arrived, or see one and
wait forever, depending on which connected first. The mirror rule applies on
the device: it must skip `device:` identities when deciding who its audience
is, or it counts itself and the call never ends.

**The Pi holds two tokens, not one.** Split this way the publishing half
*literally cannot* subscribe — `canSubscribe: false` is a claim inside the
token that LiveKit rejects on, not a policy this server enforces. A leaked
publisher token can't be turned into a way to watch the house. The split also
lands cleanly on the two processes already running on the Pi.

**Only the talker publishes, and only audio.** `canPublishSources` supersedes
`canPublish` in LiveKit, so listing `microphone` alone is a whitelist rather
than a request: never camera, never screen share.

Permissions are looked up **by kind in a table** rather than assembled from
arguments, so no call site can ask for "publisher, but also able to
subscribe".

### Push-to-talk, last press wins

Holding takes the floor from whoever had it; releasing gives it up. 1–5
viewers with typically one talking — a queue would be machinery for a
situation that doesn't arise, and being cut off is self-regulating among
people who know each other.

Three details that matter more than they look:

- **Revoke before grant**, so two microphones are never live at once. A
  doorbell with two people talking into it is worse than a moment of silence.
- **Permissions change on the live session** via `updateParticipant`, not by
  issuing a new token. A token swap would tear down and rebuild the
  connection — a second of dead air every time somebody spoke.
- **Floors expire after a minute and release when the holder's socket
  drops.** Closing a laptop mid-sentence is the ordinary way a turn ends; the
  alternative is a floor nobody can take back. Only the holder may release,
  so a stale release from someone already cut off can't silence whoever took
  it from them.
- **The floor belongs to a session.** `POST /talk` carries the browser's own
  participant `identity`, checked to be one of the caller's; the grant goes to
  that participant only. A socket dropping releases the floor only if that
  person has no other tab open on the doorbell, since the browser socket
  cannot say which session it was.

Asking for a viewer token also sends `viewer-requested` to the doorbell —
requesting a token *is* the intent to watch, and relying on the browser's own
socket for that cue would be one more thing that has to be up.

### Frontend

`livekit-client` is roughly three times the size of the rest of this app, so
`LiveView` is loaded with `React.lazy`. Inline it would be downloaded by
everyone opening any page to serve the one thing they may never press; split,
the main bundle stays ~198KB and the 565KB chunk arrives with the component.

Talk is push-to-talk in the UI too, not a toggle. A toggle left on is a
microphone in someone's hallway that nobody remembers switching on — and
since the floor is exclusive, it would also lock everyone else out.

### The server's clock is load-bearing

Every token carries `nbf` set to the moment it was minted, and the SDK
hardcodes that — there is no option to backdate it. So a server clock running
fast issues tokens that are not yet valid, and LiveKit's leeway is about a
minute.

Nothing here can fix a wrong clock, but `checkClockSkew()` stops it being
silent: on startup it compares this machine against the `Date` header of a
response from LiveKit itself — no NTP client, no extra dependency — and warns
if they differ by 20 seconds or more. It runs after `listen` and is not
awaited, because a media check must never delay the API from taking alerts.

### A failure worth knowing about

A wrong API secret is nearly invisible. Because minting is local signing,
every endpoint returns 200 with perfectly-formed claims whatever the secret
is; it only breaks where media actually connects. During development the
configured secret turned out to be the dashboard's *masked display* — 32
bullet characters — and everything looked healthy. The check that caught it
was a real `listRooms()` call, which is worth keeping in mind as the way to
tell "configured" from "correct".

Without LiveKit configured the live endpoints return **503** and the rest of
the app runs normally.

## Notifications

Two different things, deliberately kept apart:

- **Seeing** an event — everyone with access sees every event in the activity
  list. Shared, unfiltered, stored once.
- **Being notified** about it — opt-in, per person, per doorbell, pushed out
  to a phone or an inbox.

Because the event is already shared and stored once, there is no per-user
notification row duplicating its content. At 100k devices × 50 events/day
that would be four times the writes and storage to say nothing the event
list doesn't already say.

**Unread** is a watermark, not a flag. `Membership.lastSeenAt` is one
timestamp; "new events" is a range scan on the `{ device, createdAt }` index
Event already has. That's O(1) storage per person-per-device instead of
O(events × members). `GET /devices` folds every device's count into a single
aggregation rather than one count query per device.

**Dispatch** (`src/services/notifications/`) costs a fixed three queries no
matter how many members a device has: memberships with the preference on,
all their push subscriptions in one `$in`, then one `insertMany` for the
delivery log. It is never awaited — recording that motion happened is the job
that matters, and telling people is best-effort on top. That call site is
where a job queue slots in at real volume, without callers changing.

**It fires on `created` and `upgraded`, never on `duplicate`.** That rule
lives inside `ingestEvent` rather than at each call site, because it is part
of the dedupe rule and not a thing each transport should be trusted to
remember. Both halves matter: a doorbell flushing an hour of retries must not
re-notify anyone, and a ring arriving after its motion **must**, because it is
new information with its own per-person preference.

**Channels** (`src/services/notifications/channels/`) are `webPush` and
`email`. Both are **stubs**: they resolve recipients, honour preferences, and
log an honest `skipped` reason rather than pretending to succeed. Each names
in its header exactly what finishing it requires. Nothing else has to change.

**`NotificationDelivery`** records one row per attempt — a pointer plus an
outcome, not a copy of the content. It exists to answer "why didn't I get an
alert?", which is otherwise unanswerable: preference off, no subscription,
provider rejected it, or channel not configured are four different rows. A
TTL index prunes them after 30 days with no cron job.

**Events are paged by cursor**, never `skip`/`limit`. `.skip(n)` makes Mongo
walk and discard n documents, so page 1000 costs a thousand times page 1. The
cursor encodes `at` *and* `_id`, because a motion detector firing several
frames in one second produces events sharing a timestamp, and `at` alone would
skip or repeat them.

## Where this connects to the embedded (C/V4L2) side of the project

`POST /devices/:deviceId/events` is the endpoint the Raspberry Pi's
`v4l2_motion_detect.c` program could eventually call once it detects
motion on real hardware - e.g. via `libcurl` or a lightweight HTTP
client, sending `{ "type": "motion", "meta": { "pixelsChanged": 2240 } }`.
That's a deliberate seam: the frame-differencing logic on the device
stays simple C/V4L2 code, and "what happens with a detected event"
(storing it, notifying a user, showing it in the app) is entirely the
backend's job.

That gap is mostly closed now. Devices have their own credentials and their
own middleware (`middleware/deviceAuth.js`), and events carry the device-owned
identity and the dedupe/upgrade rules the daemon expects — see "Hardware
identity and provisioning" and "Events: the device's contract" above.

The gap is closed. Real hardware connects to `/signal` with its own
credential, reports events there, and is acknowledged per the contract — see
"Signaling" above. `POST /devices/:deviceId/events` still requires a user's
token and stays that way deliberately: it is the app's path and the one tests
use, and it runs through the same `ingestEvent`, so the two transports cannot
disagree about a rule.

What is left is media (LiveKit tokens) and clips (pre-signed uploads).
`viewer-requested` is already delivered to the device; nothing answers it yet.

## Project structure

```
server.js                    - entry point: connect, indexes, presence, listen
src/
  app.js                     - Express app: middleware, routes, error handler
  signaling/                 - the WebSocket: registry, hello auth, frames
  config/db.js               - Mongoose connection + ensureIndexes
  models/                    - User, Device, Event, Membership, ... schemas
  middleware/auth.js         - Cognito access tokens (requireAuth) -> a user
  config/cognito.js          - the User Pool, its client, the token verifier
  services/identity.js       - a Cognito identity -> its user here, by verified email
  middleware/deviceAuth.js   - device credentials (requireDevice)  -> a Pi
  middleware/deviceAccess.js - "may this user touch this device?"
  controllers/               - request handlers, one file per resource
                               (recordingController: live-view recordings)
  routes/                    - route tables, wired to controllers
  config/storage.js          - S3: presigned upload and playback grants
  services/events/           - ingestEvent: the only way an event gets in
  services/notifications/    - fan-out to push and email, plus the log
  utils/shareCode.js         - person-to-person access codes
  utils/deviceCredential.js  - device credentials: mint, parse, verify
scripts/mint-device.mjs      - provision hardware; the only credential source
scripts/migrate-*.mjs        - one-off migrations, all --dry-run capable
```

## Notes on choices made here

- **express-async-errors** - Express 4 doesn't automatically catch
  a rejected promise thrown inside an `async` route handler; without
  this package, a database error would crash the whole process instead
  of returning a 500. It's imported once in `app.js` and after that
  every controller can just be a plain `async function` with no
  try/catch boilerplate.
- **A device you're not a member of returns 404 rather than 403** -
  403 would confirm the id is real, and different answers would let
  someone probe which ids exist. (Cognito's sign-in pages do the same for
  accounts: "no such user" and "wrong password" look alike.)
  Owner-only actions *do* return 403, because there the caller can
  already see the device - there's nothing left to hide, only a
  permission to deny.
- **Schema-level `toJSON` transforms** on every model strip `__v`, and
  the Cognito identities on User. Doing it in the schema rather than per
  response means it holds no matter how a document reaches the client -
  including through `.populate('user')`, which the members list uses and
  which would otherwise hand back a full user document.
- **Tokens in `localStorage` (Amplify keeps them there), not an httpOnly
  cookie.** The usual advice is the cookie, which protects the token from
  XSS exfiltration. This app has close to no XSS surface (React escapes by
  default, no `dangerouslySetInnerHTML`, a strict CSP of our own scripts
  only, no third-party scripts), the refresh token rotates on every use,
  and "sign out everywhere" ends every session at once. Its realistic
  threat is a shared or stolen laptop -
  which a cookie doesn't help with either, since it persists the same
  way. The cookie's cost is real: CORS credentials, CSRF handling, flags
  that differ dev vs prod, and logout becoming a server round-trip.
  Revisit this the day any third-party script or user-generated markup
  gets rendered.
- **Retried start-up steps** (`config/db.js`) - the connect and each index
  build, every one retried on its own. Written for Atlas M0, whose TLS
  handshakes failed intermittently (that database is gone); kept because
  DocumentDB builds one index at a time per collection, so `ensureIndexes`
  can collide with the build Mongoose's autoIndex starts by itself. One
  retry absorbed exactly that on the move to DocumentDB (2026-12-05).
  Without the retries a failed first try exits the process, and in
  production deploy.sh rolls the release back.
- **Indexes are awaited before the port opens** (`ensureIndexes`). Mongoose
  builds indexes on its own, but in the background at model-compile time, and
  it reports failures on an `'index'` event nothing listens to. So a fresh
  process serves requests during the window before its unique indexes exist -
  and every unique index here enforces a rule with no other enforcement: one
  doorbell per `deviceId`, one membership per `(device, user)`, one share code
  in the world. This was not theoretical. An end-to-end run had two doorbells
  successfully provision under the same `deviceId`, and the damage outlives
  the window: the duplicate rows persist, and the unique index can then never
  finish building. Every check had passed.
- **`maxPoolSize` is capped at 10.** The driver defaults to 100 and opens
  connections on demand. Ten concurrent operations is more than this workload
  needs, the driver queues the rest, and every server holds its own pool, so
  raising it multiplies by the number of servers sharing the database. It was
  first capped for Atlas M0, where one failing handshake cleared the whole
  pool (a simulated doorbell flushing an hour of backlog saw 86 of 90 requests
  fail); the sizing stayed because it was right anyway. What makes a transient
  failure survivable is the contract: no acknowledgement means the device
  sends it again.
- **Index builds run one model at a time, each retried.** A failure then
  costs one model one retry, where a `Promise.all` would reject as a whole
  and retrying it would re-roll every build together. On Atlas M0, where one
  failed handshake failed everything in flight, five batch attempts in a row
  once failed that way. They are no-ops once the indexes exist, so it costs
  nothing worth measuring.
