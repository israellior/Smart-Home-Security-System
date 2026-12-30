"""The `porchlight mint` command: the doorbell factory (Node's
scripts/mint-device.mjs, ported when Node's server went, 2026-12-30). The
only place a doorbell's credential is ever made.

Three shapes, because the job has three:

    one doorbell, by hand    a block of text to read while holding the board
    one doorbell, scripted   --json, a birth certificate on stdout
    a production run         --batch 50, one file and one label row per unit

THE BIRTH CERTIFICATE IS A CONTRACT. The doorbell's first boot
(pi/porchlight-firstboot.py in the device repository) reads it from
/boot/firmware/porchlight.json, installs the credential and destroys the
file. Its field names are parsed there, so renaming one here breaks every
doorbell flashed afterwards:

    {
      "deviceId":      "porch-1",
      "credential":    "pl_porch-1_...",
      "url":           "https://api.porchl.stream",
      "name":          "Front Door",
      "setupSsid":     "Porchlight-3WK7",
      "setupPassword": "twelve characters",
      "claimCode":     "7K2M9P"
    }

deviceId, credential and url are required: without them the doorbell refuses
the card. claimCode is left out for a doorbell that's owned already.

In production it runs inside the Python server, where the secrets and the
database are, through ECS Exec (infra/README.md): one doorbell at a time with
--json, since a batch's files would stay in the container.

    porchlight mint --device-id porch-1 --name "Front Door"
    porchlight mint --device-id porch-1 --json > porchlight.json
    porchlight mint --batch 50 --prefix porch --out ./cards
    porchlight mint --device-id porch-1 --force            (a new credential; the old stops working)
    porchlight mint --device-id porch-1 --attach <doorbell id>   (hardware for one made in the app)
    porchlight mint --device-id porch-1 --force --reclaim  (claimable again; refused while it has an owner)

There is no share code here: ownership comes from the single-use claim code,
and share codes are made by an owner in the app and printed on nothing.
"""

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path

from porchlight import doorbells
from porchlight.doorbells import Factory, Minted, MintRefused
from porchlight.shared.resources import open_resources
from porchlight.shared.settings import Settings, get_settings

MAX_BATCH = 1000
SERIES_DIGITS = 4
"""porch-0001: the ids sort the way the boxes are stacked."""


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """`porchlight mint`'s options (__main__.py)."""
    one = parser.add_argument_group("one doorbell")
    one.add_argument("--device-id", help="the doorbell's name on the hardware: 2-32 of a-z, 0-9 and -")
    one.add_argument("--name", help='what the app calls it (a new doorbell is "Front Door")')
    one.add_argument("--location", help="where it is")
    one.add_argument("--attach", metavar="DOORBELL_ID", help="hardware for a doorbell made in the app")
    one.add_argument("--force", action="store_true", help="replace its credential; the old one stops working")
    one.add_argument("--reclaim", action="store_true", help="let it be claimed again (it must have no owner)")
    one.add_argument("--json", action="store_true", help="print only the birth certificate, as JSON")
    batch = parser.add_argument_group("a production run")
    batch.add_argument("--batch", type=int, metavar="N", help=f"mint N new doorbells, 1 to {MAX_BATCH}")
    batch.add_argument("--prefix", help="their series: porch makes porch-0001, porch-0002, ...")
    batch.add_argument("--start", type=int, metavar="N", help="the first number (default: the next free one)")
    batch.add_argument("--out", default="./cards", help="where the certificates and labels.csv go")
    parser.add_argument("--url", help="the server the doorbells call (default: PUBLIC_API_URL)")


def run(args: argparse.Namespace, settings: Settings | None = None) -> int:
    """Mints as asked; 0 when it did, 1 when it was refused or failed."""
    say = _progress(json_only=args.json)
    try:
        settings = settings or get_settings()
        return asyncio.run(_mint(args, settings, say))
    except MintRefused as refused:
        print(f"\n{refused}\n", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"\nFailed: {error}", file=sys.stderr)
        return 1


def _progress(*, json_only: bool) -> Callable[[str], None]:
    # --json promises one object on stdout and nothing else, so every word of
    # progress goes to stderr then.
    out = sys.stderr if json_only else sys.stdout
    return lambda line: print(line, file=out)


async def _mint(args: argparse.Namespace, settings: Settings, say: Callable[[str], None]) -> int:
    url = args.url or settings.public_api_url or ""
    async with open_resources(settings) as r:
        # Checked before anything is minted, not at the first hash: a batch
        # that stops at unit thirty has written twenty-nine cards.
        key = doorbells.claim_key(r)
        if key is None:
            raise MintRefused(
                "CLAIM_CODE_PEPPER is not set (needs 16+ characters). Claim codes are hashed under it, "
                "so codes minted without it could never be claimed."
            )
        if not url:
            raise MintRefused(
                "No server url. The doorbell needs one to reach the API and refuses its card without it. "
                "Pass --url https://api.porchl.stream, or set PUBLIC_API_URL."
            )
        factory = doorbells.factory(r, key=key)
        await factory.prepare()
        if args.batch is not None:
            await _batch(factory, args, url, say)
        else:
            await _one(factory, args, url, say)
    return 0


def certificate(minted: Minted, url: str) -> dict[str, str]:
    """What the doorbell is born knowing, in the contract's order. The claim
    code is left out, not null, for a doorbell that's owned already."""
    born = {
        "deviceId": minted.doorbell["deviceId"],
        "credential": minted.credential,
        "url": url,
        "name": minted.doorbell["name"],
        "setupSsid": minted.setup_ssid,
        "setupPassword": minted.setup_password,
    }
    if minted.claim_code:
        born["claimCode"] = minted.claim_code
    return born


def _as_json(value: object) -> str:
    """As JSON.stringify(value, null, 2) writes it, and a newline."""
    return json.dumps(value, indent=2, ensure_ascii=False) + "\n"


async def _one(factory: Factory, args: argparse.Namespace, url: str, say: Callable[[str], None]) -> None:
    device_id = doorbells.device_id_of(args.device_id)
    if not device_id:
        raise MintRefused("--device-id is required.")
    if not doorbells.is_device_id(device_id):
        raise MintRefused(
            f'"{device_id}" is not a valid device id: 2-32 chars, lowercase letters, digits and hyphens.'
        )
    minted = await factory.mint(
        device_id,
        record=args.attach,
        name=args.name,
        location=args.location,
        force=args.force,
        reclaim=args.reclaim,
    )
    _retirement(minted, say)
    if args.json:
        sys.stdout.write(_as_json(certificate(minted, url)))
        return

    doorbell = minted.doorbell
    where = f" ({doorbell['location']})" if doorbell.get("location") else ""
    say("")
    say("  RE-MINTED - the previous credential no longer works" if minted.replacing else "  Provisioned")
    say("")
    say(f"  doorbell     {doorbell['name']}{where}")
    say(f"  device id    {doorbell['deviceId']}")
    say(f"  record       {doorbell['_id']}")
    say("")
    say("  ---- shown once, not recoverable ------------------------------")
    say("")
    say(f"  credential   {minted.credential}")
    say("               write to the Pi, readable only by the daemon")
    say("")
    if minted.claim_code:
        say(f"  claim code   {minted.claim_code}")
        say("               on the sticker. Whoever enters this first becomes")
        say("               the owner, once - it is consumed by that claim.")
        say("")
        say(f"  setup wi-fi  {minted.setup_ssid} / {minted.setup_password}")
        say("               the access point shown before it has a network")
        say("")
    else:
        owner = await factory.owner_email(doorbell["_id"])
        if owner:
            say(f"  owner        {owner} (claimed already)")
            say("               no new claim code: it has an owner. They can share")
            say("               it from inside the app, or --reclaim to release it.")
            say("")
    say("  ---------------------------------------------------------------")
    say("")
    say("  Write these into /boot/firmware/porchlight.json, or re-run with")
    say("  --json to have that file made for you.")
    say("")


def _retirement(minted: Minted, say: Callable[[str], None]) -> None:
    if minted.retired:
        say(f"Retired {minted.retired} IoT Core certificate(s) of the old credential.")
    if minted.retire_failed:
        print(
            f"WARNING: the old IoT Core certificate could not be retired ({minted.retire_failed}).",
            file=sys.stderr,
        )
        print(
            "  It still connects. Delete it in the IoT console under Security > Certificates.",
            file=sys.stderr,
        )


def series_id(prefix: str, number: int) -> str:
    return f"{prefix}-{number:0{SERIES_DIGITS}d}"


async def _batch(factory: Factory, args: argparse.Namespace, url: str, say: Callable[[str], None]) -> None:
    prefix = doorbells.device_id_of(args.prefix)
    # Checked as a device id, not just as something: it goes into a pattern,
    # and a device id holds nothing a pattern reads specially.
    if not prefix or not doorbells.is_device_id(prefix):
        raise MintRefused("--batch needs --prefix as a slug, e.g. --prefix porch")
    size: int = args.batch
    if not 1 <= size <= MAX_BATCH:
        raise MintRefused(f"--batch takes a whole number of units, 1 to {MAX_BATCH}.")
    if args.force or args.attach or args.reclaim:
        raise MintRefused("--batch mints new units only: --force, --attach and --reclaim are one at a time.")
    first: int = args.start if args.start is not None else await factory.next_in_series(prefix)
    if first < 1:
        raise MintRefused("--start takes a whole number from 1.")
    ids = [series_id(prefix, first + i) for i in range(size)]

    # Everything that can refuse the batch is checked before one unit is
    # minted. A batch that stops at unit thirty has written twenty-nine
    # credentials that exist only in the files just written; whoever deletes
    # the half-done folder and starts again has made twenty-nine doorbells
    # nobody can ever provision.
    too_long = next((device_id for device_id in ids if not doorbells.is_device_id(device_id)), None)
    if too_long:
        raise MintRefused(f'"{too_long}" is not a valid device id - shorten the prefix.')
    taken = await factory.taken(ids)
    if taken:
        raise MintRefused(
            f"Already provisioned: {', '.join(taken)}. Re-mint those one at a time with --force, or move the "
            f"batch past them with --start {await factory.next_in_series(prefix)}."
        )

    out = Path(args.out)
    rows: list[list[str]] = []
    say(f"\n  Minting {size} units, {ids[0]} to {ids[-1]}\n")
    for device_id in ids:
        minted = await factory.mint(device_id, name=args.name, location=args.location)
        born = certificate(minted, url)
        # One folder per unit, so copying is `cp cards/<id>/porchlight.json
        # <boot partition>/` with no renaming: a step somebody would skip.
        await asyncio.to_thread(_write_secret, out / device_id / "porchlight.json", _as_json(born))
        rows.append(
            [
                device_id,
                born["name"],
                born.get("claimCode", ""),
                minted.setup_ssid,
                minted.setup_password,
                born.get("claimCode", ""),
                str(minted.doorbell["_id"]),
            ]
        )
        say(f"  {device_id}  claim {born.get('claimCode', '')}  ap {minted.setup_ssid}")

    # What the label printer reads. `qr` is the text to encode, not an image:
    # every label program makes the image from a column.
    header = ["deviceId", "name", "claimCode", "setupSsid", "setupPassword", "qr", "record"]
    labels = out / "labels.csv"
    await asyncio.to_thread(
        _write_secret,
        labels,
        "\n".join(",".join(_csv_cell(cell) for cell in row) for row in [header, *rows]) + "\n",
    )

    say("")
    say(f"  {size} certificates written to {out}/<device-id>/porchlight.json")
    say(f"  labels               {labels}")
    say("")
    say("  ---- shown once, not recoverable ------------------------------")
    say("  Those files hold every credential and claim code in this batch.")
    say("  Nothing can reprint them: a lost certificate means --force and a")
    say("  re-flash. Move them to the line, then delete them.")
    say("  ---------------------------------------------------------------")
    say("")


def _write_secret(path: Path, text: str) -> None:
    """Readable by its owner only (0600): it holds credentials and the codes
    that give ownership, and the usual umask would leave them readable to all.
    Its folder is made if it isn't there."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(descriptor, "w", encoding="utf-8", newline="\n") as file:
        file.write(text)


def _csv_cell(value: str) -> str:
    """Quoted only when it has to be, so the file stays readable (Node's csvCell)."""
    return '"' + value.replace('"', '""') + '"' if any(c in value for c in '",\n') else value
