"""Updates: new software for the doorbells. Publishing releases from the
build machine, offering the latest one, asking a doorbell to update, and
the five-minute tick that moves updates along.

Moves from Node in step 4; which routes go with it is settled then. Other
modules use only what this file exports. The package's other files are
private (named _like_this.py), and `lint-imports` checks that.
"""

from fastapi import APIRouter

router = APIRouter()
"""This module's routes. Empty until it moves."""
