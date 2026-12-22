"""`SECRET_HASH` for Cognito app clients that carry a secret.

#345 item 3 (Cognito hardening): the machine app client
(`iac/lib/cognito-stack.ts`'s `MachineClient`) is confidential
(`generateSecret: true`), unlike the human client. Every
`AdminInitiateAuth` call the backend makes through it
(`mvp/sso_exchange.py`) must therefore carry a `SECRET_HASH` in its
`AuthParameters`, or Cognito refuses the call outright.

Formula confirmed against AWS's own documentation, 2026-12-22
(https://docs.aws.amazon.com/cognito/latest/developerguide/signing-up-users-in-your-app.html
 -- "Computing secret hash values"):

    Base64(HMAC_SHA256(client_secret, username + client_id))

-- concatenate the client secret with the app client ID and the
user's username, base64-encode that HMAC-SHA256. AWS's own published
Python reference implementation (same page) is reproduced almost
verbatim below; the only change is accepting the three values as
ordinary function arguments instead of `sys.argv`.
"""
from __future__ import annotations

import base64
import hashlib
import hmac


def compute_secret_hash(username: str, client_id: str, client_secret: str) -> str:
    """Returns the `SECRET_HASH` value for one (username, client_id,
    client_secret) triple. Order matters: AWS's own pseudocode is
    `"Username" + "Client Id"`, not the reverse."""
    message = (username + client_id).encode("utf-8")
    key = client_secret.encode("utf-8")
    digest = hmac.new(key, message, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")
