"""Doorbells: the doorbells a person has, and who shares them. Listing,
naming and preferences; claiming with a code; share codes and members;
Wi-Fi; the faces a doorbell knows. Also the doorbell's own calls: its
identity (/self) and its IoT certificate.

Moves from Node in step 4; which routes go with it is settled then. Other
modules use only what this file exports. The package's other files are
private (named _like_this.py), and `lint-imports` checks that.
"""

from fastapi import APIRouter

router = APIRouter()
"""This module's routes. Empty until it moves."""
