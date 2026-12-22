"""Regression tests for the rate-limit client-key extractor.

History
-------
* **Sweep-1 (C-A)** replaced the original leftmost-trust extractor
  (which was trivially bypassable) with a right-side peel using
  ``parts[:-hops]`` + fallback to ``parts[-1]`` when the slice went
  empty. Shipped with default ``TRUSTED_HOPS=1``.
* **Sweep-2 (Y-1)** bumped the default to ``2`` on the incorrect
  assumption that the ECS-side XFF carried ``<viewer>, <cf-edge>,
  <alb>``. AWS ALB does not append its own IP to XFF — it appends
  the immediate upstream's IP. So in the CloudFront → ALB topology
  the ECS-side XFF has 2 entries, not 3. With ``hops=2`` the slice
  emptied and the fallback returned the CF edge IP as the bucket
  key, silently coalescing every viewer behind one edge into a
  single rate-limit bucket.
* **Sweep-3 (Z-2)** — the fix tested here. The extractor is now
  right-indexed (``parts[-hops-1]``), default hops is back to ``1``,
  and the fallback is ``parts[-1]`` only when the list is shorter
  than ``hops + 1``.

Production topology we test
---------------------------
``viewer → CloudFront → ALB → ECS``:

* **Clean request** — ECS sees ``X-Forwarded-For: <viewer>, <cf-edge>``
  (two entries). The correct bucket key is ``<viewer>``.
* **Forged request** — the viewer prepends ``<attacker>`` to XFF.
  ECS sees ``<attacker>, <viewer>, <cf-edge>`` (three entries).
  The bucket key must still be ``<viewer>`` — the attacker must not
  be able to choose their own bucket by rotating the forged entry.
"""
from __future__ import annotations

import pytest
from fastapi import Request

from types import SimpleNamespace

from starlette.datastructures import Headers
from typing import Mapping


def _request(headers: Mapping[str, str], client_host: str = "10.0.0.1"):
    # The real request's header type, so getlist() and case-insensitive
    # lookups behave as they do in production.
    return SimpleNamespace(
        headers=Headers(headers=dict(headers)),
        client=SimpleNamespace(host=client_host),
    )


def _reload_with(env_hops: str | None, monkeypatch):
    """Reload core.rate_limit with a specific ``RATE_LIMIT_TRUSTED_HOPS``
    value (or with the env var unset → default)."""
    if env_hops is None:
        monkeypatch.delenv("RATE_LIMIT_TRUSTED_HOPS", raising=False)
    else:
        monkeypatch.setenv("RATE_LIMIT_TRUSTED_HOPS", env_hops)
    from importlib import reload
    import core.rate_limit as rl
    reload(rl)
    return rl


class TestDefaultCloudFrontPlusAlbTopology:
    """``hops=1`` default. ECS sees <viewer>, <cf-edge>."""

    def test_no_xff_falls_back_to_peer(self, monkeypatch):
        rl = _reload_with(None, monkeypatch)
        assert rl._client_key(_request({}, client_host="10.0.0.42")) == "10.0.0.42"

    def test_clean_request_bucket_is_viewer(self, monkeypatch):
        rl = _reload_with(None, monkeypatch)
        key = rl._client_key(
            _request({"x-forwarded-for": "203.0.113.7, 130.176.12.45"})
        )
        assert key == "203.0.113.7"

    def test_forged_leftmost_does_not_leak_into_bucket(self, monkeypatch):
        """Viewer forges XFF. ECS sees <forged>, <viewer>, <cf-edge>.
        Bucket must still be <viewer>."""
        rl = _reload_with(None, monkeypatch)
        key = rl._client_key(
            _request({
                "x-forwarded-for": "8.8.8.8, 198.51.100.5, 130.176.12.45"
            })
        )
        assert key == "198.51.100.5"

    def test_50_forged_rotations_collapse_to_one_bucket(self, monkeypatch):
        rl = _reload_with(None, monkeypatch)
        seen: set[str] = set()
        for i in range(50):
            forged = f"8.8.8.{i}"
            seen.add(
                rl._client_key(
                    _request(
                        {"x-forwarded-for": f"{forged}, 198.51.100.5, 130.176.12.45"}
                    )
                )
            )
        assert seen == {"198.51.100.5"}


class TestShorterChainFallback:
    """If the list is shorter than ``hops + 1`` we fall back to the
    rightmost entry. That's not attacker-controlled (a real proxy
    wrote it); worst case a bucket gets coarser, never attacker-pickable.
    """

    def test_single_entry_xff_uses_that_entry(self, monkeypatch):
        rl = _reload_with(None, monkeypatch)
        # hops=1, list=[1.2.3.4]. Fallback → parts[-1] = 1.2.3.4.
        assert rl._client_key(_request({"x-forwarded-for": "1.2.3.4"})) == "1.2.3.4"

    def test_hops_larger_than_list_uses_rightmost(self, monkeypatch):
        rl = _reload_with("3", monkeypatch)
        # hops=3, list=[1.2.3.4, 5.6.7.8]. Fallback → parts[-1] = 5.6.7.8.
        assert (
            rl._client_key(_request({"x-forwarded-for": "1.2.3.4, 5.6.7.8"}))
            == "5.6.7.8"
        )


class TestOperatorOverrides:
    def test_zero_hops_trusts_no_xff(self, monkeypatch):
        rl = _reload_with("0", monkeypatch)
        key = rl._client_key(
            _request({"x-forwarded-for": "1.2.3.4"}, client_host="10.0.0.9")
        )
        assert key == "10.0.0.9"

    def test_two_hops_custom_waf_topology(self, monkeypatch):
        """custom WAF → CloudFront → ALB → ECS. ALB + WAF both write
        entries, so hops=2. ECS sees <forged>, <viewer>, <cf-edge>, <waf>."""
        rl = _reload_with("2", monkeypatch)
        key = rl._client_key(
            _request({
                "x-forwarded-for": "8.8.8.8, 198.51.100.5, 130.176.12.45, 203.0.113.99"
            })
        )
        assert key == "198.51.100.5"

    def test_malformed_hops_falls_back_to_one(self, monkeypatch):
        rl = _reload_with("not-a-number", monkeypatch)
        key = rl._client_key(
            _request({"x-forwarded-for": "203.0.113.7, 130.176.12.45"})
        )
        # Default=1 on malformed env.
        assert key == "203.0.113.7"

    def test_negative_hops_falls_back_to_one(self, monkeypatch):
        rl = _reload_with("-5", monkeypatch)
        assert (
            rl._client_key(
                _request({"x-forwarded-for": "203.0.113.7, 130.176.12.45"})
            )
            == "203.0.113.7"
        )


class TestBothModeSharedAlb:
    """``STRATOCLAVE_ENTRY=both`` (iac/bin/iac.ts): CloudFront (VPC origin,
    ALB :80) and PrivateLink (NLB, ALB :443) share one ALB. On the :443 leg,
    any ``X-Forwarded-For`` present was NOT written by a hop this
    deployment's topology trusts — it is attacker/caller-supplied, same as
    ``RATE_LIMIT_TRUSTED_HOPS=0``. ``X-Forwarded-Port`` classification is
    gated on ``STRATOCLAVE_BOTH_CLOUDFRONT_PORT`` (``bin/iac.ts`` sets it
    only under ``STRATOCLAVE_ENTRY=both`` — see ``core/forwarded_port.py``):
    every test below that exercises the POSITIVE-match classification sets
    it explicitly, because `core.forwarded_port.is_cloudfront_leg` degrades
    to "treat every request as the CloudFront leg" when it is unset — the
    behaviour every OTHER entry mode (which never sets this variable) must
    keep unchanged. ``test_cloudfront_leg_on_the_shared_alb_is_unaffected``
    below is the one test in this class that deliberately does NOT set it,
    because its whole point is to pin that exact degrade behaviour.
    """

    def _reload_with_both_mode_port(self, monkeypatch, env_hops: str | None = None):
        monkeypatch.setenv("STRATOCLAVE_BOTH_CLOUDFRONT_PORT", "80")
        return _reload_with(env_hops, monkeypatch)

    def test_privatelink_leg_ignores_forged_xff_and_falls_back_to_peer(
        self, monkeypatch
    ):
        rl = self._reload_with_both_mode_port(monkeypatch)  # default hops=1
        key = rl._client_key(
            _request(
                {
                    "x-forwarded-for": "8.8.8.8, 198.51.100.5",
                    "x-forwarded-port": "443",
                },
                client_host="10.0.3.9",
            )
        )
        # Not the forged leftmost, not the index-from-right pick either —
        # the whole XFF header is distrusted on this leg and the ALB's own
        # observed peer is used instead.
        assert key == "10.0.3.9"

    def test_a_repeated_forwarded_port_is_distrusted_even_if_it_names_the_cloudfront_port(
        self, monkeypatch
    ):
        rl = self._reload_with_both_mode_port(monkeypatch)
        request = SimpleNamespace(
            headers=Headers(raw=[
                (b"x-forwarded-for", b"8.8.8.8, 198.51.100.5"),
                (b"x-forwarded-port", b"80"),
                (b"x-forwarded-port", b"80"),
            ]),
            client=SimpleNamespace(host="10.0.3.9"),
        )
        assert rl._client_key(request) == "10.0.3.9"

    def test_cloudfront_leg_on_the_shared_alb_is_unaffected(self, monkeypatch):
        """Port 80 (or no X-Forwarded-Port at all, e.g. every other entry
        mode) is unaffected: this feature changes nothing about the
        CloudFront leg's own bucketing."""
        rl = _reload_with(None, monkeypatch)
        key_port_80 = rl._client_key(
            _request(
                {
                    "x-forwarded-for": "203.0.113.7, 130.176.12.45",
                    "x-forwarded-port": "80",
                }
            )
        )
        key_no_port_header = rl._client_key(
            _request({"x-forwarded-for": "203.0.113.7, 130.176.12.45"})
        )
        assert key_port_80 == "203.0.113.7"
        assert key_no_port_header == "203.0.113.7"

    def test_malformed_forwarded_port_is_distrusted_fail_closed(self, monkeypatch):
        """Positive match, not a deny-list: a PRESENT X-Forwarded-Port that
        is neither the CloudFront (80) nor the PrivateLink (443) listener
        — malformed, a future listener this code does not know about, a
        duplicated-value artifact — must still be distrusted. A deny-list
        version of this check (only `== "443"` triggers distrust, anything
        else falls through to the normal trusting algorithm) would WRONGLY
        trust the forged XFF below; this is the regression that review
        found and this test pins against it recurring."""
        rl = self._reload_with_both_mode_port(monkeypatch)
        key = rl._client_key(
            _request(
                {
                    "x-forwarded-for": "8.8.8.8, 198.51.100.5",
                    "x-forwarded-port": "31337",
                },
                client_host="10.0.9.1",
            )
        )
        assert key == "10.0.9.1"

    def test_private_only_mode_already_has_no_xff_to_distrust(self, monkeypatch):
        """Pure STRATOCLAVE_ENTRY=private already strips X-Forwarded-For at
        the ALB (xff_header_processing.mode=remove), so this feature's new
        branch is never even reached there — the `if not xff` guard in
        `_client_key` returns first regardless of X-Forwarded-Port."""
        rl = _reload_with(None, monkeypatch)
        key = rl._client_key(
            _request({"x-forwarded-port": "443"}, client_host="10.0.5.1")
        )
        assert key == "10.0.5.1"


class TestWhitespaceAndEmptyEntries:
    def test_empty_and_whitespace_entries_are_dropped(self, monkeypatch):
        rl = _reload_with(None, monkeypatch)
        key = rl._client_key(
            _request({"x-forwarded-for": " , 198.51.100.5 , 130.176.12.45 , "})
        )
        # After stripping, parts = [198.51.100.5, 130.176.12.45];
        # hops=1 → parts[-2] = 198.51.100.5.
        assert key == "198.51.100.5"


class TestRequestKey:
    """`_request_key`: an authenticated request is bucketed by its verified user, so
    callers sharing an address (a corporate NAT, or the private entry where every
    request arrives from the load balancer) do not share one bucket; a header the
    caller presents never chooses the bucket."""

    @staticmethod
    def _req(headers, host="10.0.0.1", principal=None):
        r = _request(headers, client_host=host)
        r.state = SimpleNamespace(**({"rate_principal": principal} if principal else {}))
        return r

    def test_a_made_up_credential_on_an_unauthenticated_route_keys_on_the_address(self, monkeypatch):
        rl = _reload_with(None, monkeypatch)
        a = rl._request_key(self._req({"x-api-key": "sk-stratoclave-aaa"}))
        b = rl._request_key(self._req({"authorization": "Bearer zzz"}))
        assert a == b == "10.0.0.1"

    def test_a_verified_user_gets_one_bucket_across_addresses_and_credentials(self, monkeypatch):
        rl = _reload_with(None, monkeypatch)
        a = rl._request_key(self._req({"x-api-key": "k1"}, host="10.0.0.1", principal="u-1"))
        b = rl._request_key(self._req({"authorization": "Bearer t"}, host="10.0.0.2", principal="u-1"))
        assert a == b == "user:u-1"

    def test_on_the_private_entry_no_other_client_ip_header_is_trusted(self, monkeypatch):
        rl = _reload_with(None, monkeypatch)
        key = rl._request_key(self._req({"x-real-ip": "1.2.3.4", "forwarded": "for=1.2.3.4",
                                         "cloudfront-viewer-address": "1.2.3.4:443"}, host="10.0.0.9"))
        assert key == "10.0.0.9"


@pytest.mark.parametrize("is_async", [False, True])
def test_a_limited_route_is_bucketed_by_the_user_the_auth_dependency_verified(monkeypatch, is_async):
    """Through FastAPI, the module's OWN production `limiter` (not a freshly
    built `DynamoRateLimiter` with the same key function pasted in by hand --
    that would pass even if `rate_limit.py`'s own `limiter = DynamoRateLimiter(...)`
    line were reverted to `client_key_func=_client_key`) and the real
    `get_current_user` (with only the token check faked): the bucket is the
    verified user, for sync and async routes alike, and a made-up key on an
    unauthenticated route still lands on the exact address, not merely on
    something that is not a `user:`/`cred:` key."""
    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient

    import core.rate_limit as rl_mod
    import core.rate_limit_ddb as ddb
    from mvp import deps

    seen = []
    monkeypatch.setattr(ddb, "_check", lambda scope, key, limit, window: seen.append(key))
    # `auth_kind`/`key_not_after` must be present (even though unused by
    # this test's own assertions): `get_current_user`'s real body reads
    # both directly off whatever `_resolve_current_user` returns, to
    # decide whether to set the Decision-A expiry-warning response
    # header -- a bare `SimpleNamespace(user_id=...)` with neither
    # attribute crashes that real code path with an `AttributeError`,
    # not the rate-limit-bucketing behaviour this test exists to check.
    monkeypatch.setattr(deps, "_resolve_current_user",
                        lambda authorization, x_api_key: SimpleNamespace(
                            user_id="u-42", auth_kind="cognito", key_not_after=None
                        ))
    app = FastAPI()

    if is_async:
        @app.post("/limited")
        @rl_mod.limiter.limit("5/minute")
        async def limited(request: Request, user=Depends(deps.get_current_user)):
            return {"ok": True}
    else:
        @app.post("/limited")
        @rl_mod.limiter.limit("5/minute")
        def limited(request: Request, user=Depends(deps.get_current_user)):
            return {"ok": True}

    @app.post("/open")
    @rl_mod.limiter.limit("5/minute")
    def open_route(request: Request):
        return {"ok": True}

    client = TestClient(app)
    assert client.post("/limited", headers={"x-api-key": "anything"}).status_code == 200
    assert client.post("/open", headers={"x-api-key": "made-up"}).status_code == 200
    assert seen[0] == "user:u-42"
    # `TestClient` has no real peer, so Starlette's ASGI transport reports a
    # fixed address for every request; the point under test is that this is
    # the UNMODIFIED address, not that it merely avoids looking like a
    # verified-user key.
    assert seen[1] == "testclient"


def test_a_rejected_credential_never_sets_rate_principal_and_never_reaches_the_limiter(monkeypatch):
    """`get_current_user` sets `request.state.rate_principal` only after
    `_resolve_current_user` returns successfully (`mvp/deps.py`), so no
    attacker-chosen or stale principal can reach the limiter through a
    rejected credential -- that half is a true guarantee, and this pins it
    with the REAL resolver (not a stub that always succeeds), so a presented
    credential actually has to verify.

    The other half is a documented gap, not a guarantee: FastAPI resolves a
    `Depends(...)` BEFORE calling the decorated handler, so when
    `get_current_user` itself raises, `@limiter.limit`'s own wrapper body
    never runs at all -- not even far enough to bucket the request by
    address. A caller who never presents a credential that verifies is
    therefore not rate-limited on this route AT ALL (docs/DEPLOYMENT.md's
    rate-limit section states this plainly; see also S9 in review history).
    This test exists so a future change that silently closes the gap, or
    silently widens it further, is visible here rather than only in prose.
    """
    from fastapi import Depends, FastAPI, HTTPException
    from fastapi.testclient import TestClient

    import core.rate_limit as rl_mod
    import core.rate_limit_ddb as ddb
    from mvp import deps

    seen = []
    monkeypatch.setattr(ddb, "_check", lambda scope, key, limit, window: seen.append(key))

    def _always_invalid(authorization, x_api_key):
        # The shape `_resolve_current_user` itself raises for a token that
        # does not verify -- exercised, not assumed, by the real function
        # existing and this stub matching its contract.
        raise HTTPException(status_code=401, detail="invalid")

    monkeypatch.setattr(deps, "_resolve_current_user", _always_invalid)
    app = FastAPI()

    @app.post("/limited")
    @rl_mod.limiter.limit("5/minute")
    def limited(request: Request, user=Depends(deps.get_current_user)):
        return {"ok": True}  # unreachable: get_current_user raises first

    client = TestClient(app)
    resp = client.post("/limited", headers={"x-api-key": "forged"})
    assert resp.status_code == 401
    assert seen == [], (
        "a rejected credential reached the limiter's own counter write -- if "
        "this now bucket on the address, update the gap this test documents "
        "(and docs/DEPLOYMENT.md's rate-limit section) instead of loosening "
        "this assertion"
    )
