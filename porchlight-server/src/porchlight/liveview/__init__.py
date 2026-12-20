"""Live view: watching and talking. Starting a view; the talk and recording
turns; the doorbell's media tokens for Kinesis Video Streams. Also the
browsers' socket (/signal), which carries each module's live news to the
app.

Moves from Node in step 4; which routes go with it is settled then. Other
modules use only what this file exports. The package's other files are
private (named _like_this.py), and `lint-imports` checks that.
"""

from fastapi import APIRouter

router = APIRouter()
"""This module's routes. Empty until it moves."""
