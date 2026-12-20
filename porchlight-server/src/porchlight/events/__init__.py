"""Events & clips: what happened at a door. The events list and saving
events; the clips a doorbell uploads and the recordings a browser makes;
the hourly sweep that deletes what is past keeping.

Moves from Node in step 4; which routes go with it is settled then. Other
modules use only what this file exports. The package's other files are
private (named _like_this.py), and `lint-imports` checks that.
"""

from fastapi import APIRouter

router = APIRouter()
"""This module's routes. Empty until it moves."""
