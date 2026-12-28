"""Live view: watching and talking. Starting a view; the talk and recording
turns; the doorbell's media tokens for Kinesis Video Streams. Also the
browsers' socket (/signal), which carries each module's live news to the
app.

Moves from Node in step 4; which routes go with it is settled then. So far
deleting a doorbell's KVS channel and stream, when the doorbell is deleted
(module 7, 2026-12-28: _video.py), which the removals package calls; making
them when the doorbell is issued its certificate (module 8: prepare_video,
which the devicelink package calls); and passing on what the doorbell says
about its live call (module 8: _calls.py). Its live calls are Node's until
then: Node forgets them, and follows them, on orders (shared/redis.py,
ForgetDoorbell, CallStatus).

Other modules use only what this file exports. The package's other files
are private (named _like_this.py), and `lint-imports` checks that.
"""

from fastapi import APIRouter

from porchlight.liveview._calls import call_status
from porchlight.liveview._video import Video, forget_video, prepare_video, video

router = APIRouter()
"""This module's routes. Empty until it moves."""

__all__ = ["Video", "call_status", "forget_video", "prepare_video", "router", "video"]
