"""Live view: watching and talking. Starting a view; the talk and recording
turns; the doorbell's media tokens for Kinesis Video Streams. Also the
browsers' socket (/signal), which carries each module's live news to the
app.

Moves from Node in step 4; which routes go with it is settled then. So far
only deleting a doorbell's KVS channel and stream, when the doorbell is
deleted (module 7, 2026-12-28: _video.py), which the removals package
calls. Its live calls are Node's until then, and Node forgets them on an
order (shared/redis.py, ForgetDoorbell).

Other modules use only what this file exports. The package's other files
are private (named _like_this.py), and `lint-imports` checks that.
"""

from fastapi import APIRouter

from porchlight.liveview._video import Video, forget_video, video

router = APIRouter()
"""This module's routes. Empty until it moves."""

__all__ = ["Video", "forget_video", "router", "video"]
