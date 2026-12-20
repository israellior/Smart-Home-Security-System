"""Accounts: who a person is to Porchlight. Their profile, deleting the
account, and signing out everywhere (Node's /api/auth). Signing in
is Cognito's job.

Moves from Node in step 4; which routes go with it is settled then. Other
modules use only what this file exports. The package's other files are
private (named _like_this.py), and `lint-imports` checks that.
"""

from fastapi import APIRouter

router = APIRouter()
"""This module's routes. Empty until it moves."""
