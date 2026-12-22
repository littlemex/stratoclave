"""#345 item 3 (Cognito hardening): SECRET_HASH for the confidential
machine app client.

Formula confirmed against AWS's own documentation, 2026-12-22
(https://docs.aws.amazon.com/cognito/latest/developerguide/signing-up-users-in-your-app.html
 -- "Computing secret hash values"):

    Base64(HMAC_SHA256(client_secret, username + client_id))

Required on `AdminInitiateAuth`'s `AuthParameters` (and several other
Cognito user pools APIs) whenever the app client carries a secret --
which the machine client does and the human client does not
(`iac/lib/cognito-stack.ts` COG-06/07). Cross-checked below against an
INDEPENDENT computation (Python's own `hmac`/`hashlib`/`base64`, not a
call into the function under test) rather than a hand-picked fixture
value, so a bug that corrupts the implementation AND the test the same
way cannot pass unnoticed.
"""
from __future__ import annotations

import base64
import hashlib
import hmac

from core.cognito_secret_hash import compute_secret_hash


def _reference_secret_hash(username: str, client_id: str, client_secret: str) -> str:
    message = (username + client_id).encode("utf-8")
    key = client_secret.encode("utf-8")
    digest = hmac.new(key, message, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def test_matches_an_independently_computed_hmac_sha256_base64_value():
    username = "svc-account@example.com"
    client_id = "7h3clienti dwithsomechars123"
    client_secret = "s3cr3t-value-not-logged-anywhere"
    expected = _reference_secret_hash(username, client_id, client_secret)
    assert compute_secret_hash(username, client_id, client_secret) == expected


def test_is_sensitive_to_every_one_of_its_three_inputs():
    base = compute_secret_hash("user-a", "client-1", "secret-1")
    assert compute_secret_hash("user-b", "client-1", "secret-1") != base
    assert compute_secret_hash("user-a", "client-2", "secret-1") != base
    assert compute_secret_hash("user-a", "client-1", "secret-2") != base


def test_concatenation_order_is_username_then_client_id_not_the_reverse():
    """AWS's pseudocode is explicit about the order: `"Username" +
    "Client Id"`, not the other way around. Swapping them produces a
    different HMAC input and therefore a different hash almost always
    -- this is the regression a transposed argument order would cause."""
    username, client_id, secret = "alice", "bob", "shared-secret"
    forward = compute_secret_hash(username, client_id, secret)
    swapped_reference = _reference_secret_hash(client_id, username, secret)
    assert forward != swapped_reference
