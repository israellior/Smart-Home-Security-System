"""Accounts: who a person is to Porchlight. Their profile, deleting the
account, and signing out everywhere (Node's /api/auth). Signing in is
Cognito's job; checking who's calling is this module's, for every module.

The sign-in check is here from the first module that moved (Notifications).
Accounts' own routes move later, after Doorbells, because deleting an
account purges the doorbells it owns. Other modules use only what this file
exports. The package's other files are private (named _like_this.py), and
`lint-imports` checks that.
"""

from fastapi import APIRouter

from porchlight.accounts._signin import Caller, SignedIn, current_user

router = APIRouter()
"""This module's routes. Empty until it moves."""

__all__ = ["Caller", "SignedIn", "current_user", "router"]
