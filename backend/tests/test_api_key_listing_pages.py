"""#463: the two per-user key listings return bounded pages that a cursor walks."""
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytest.importorskip("moto")

from dynamo import ApiKeysRepository  # noqa: E402
from mvp import me_api_keys  # noqa: E402

USER = "u-463"
MINE, THEIRS = "/api/mvp/me/api-keys", f"/api/mvp/admin/users/{USER}/api-keys"


@pytest.fixture
def client(dynamodb_mock, monkeypatch):
    for name, hash_key, index, key in (
            ("stratoclave-api-keys", "key_hash", "user-id-index", "user_id"),
            ("stratoclave-users", "user_id", "email-index", "email")):
        schema = [{"AttributeName": hash_key, "KeyType": "HASH"}]
        attrs = [{"AttributeName": hash_key, "AttributeType": "S"},
                 {"AttributeName": key, "AttributeType": "S"}]
        if key == "user_id":
            attrs.append({"AttributeName": "created_at", "AttributeType": "S"})
        if name == "stratoclave-users":
            schema.append({"AttributeName": "sk", "KeyType": "RANGE"})
            attrs.append({"AttributeName": "sk", "AttributeType": "S"})
        try:
            dynamodb_mock.create_table(
                TableName=name, KeySchema=schema, AttributeDefinitions=attrs,
                GlobalSecondaryIndexes=[{
                    "IndexName": index,
                    "KeySchema": [{"AttributeName": key, "KeyType": "HASH"}] + (
                        # as iac/lib/dynamodb-stack.ts: newest first needs the sort key
                        [{"AttributeName": "created_at", "KeyType": "RANGE"}]
                        if key == "user_id" else []),
                    "Projection": {"ProjectionType": "ALL"}}],
                BillingMode="PAY_PER_REQUEST")
        except dynamodb_mock.meta.client.exceptions.ResourceInUseException:
            pass
    from dynamo import UsersRepository
    from mvp import authz
    from mvp.admin_api_keys import router as admin_router
    from mvp.deps import AuthenticatedUser, get_current_user
    from mvp.me_api_keys import router as me_router

    UsersRepository().put_user(
        user_id=USER, email="u@example.com", auth_provider="cognito",
        auth_provider_user_id=USER, org_id="o", roles=["admin"])
    monkeypatch.setattr(authz, "_get_permissions_for_role", lambda r: ["apikeys:*"])
    app = FastAPI()
    app.include_router(me_router)
    app.include_router(admin_router)
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        user_id=USER, email="u@example.com", org_id="o", roles=["admin"],
        raw_claims={}, auth_kind="jwt", key_scopes=None, api_key_hash=None)
    monkeypatch.setattr("dynamo.api_keys.MAX_ACTIVE_KEYS_PER_USER", 100_000)
    return TestClient(app)


def _make(n, revoked_every=0, ephemeral=False):
    repo = ApiKeysRepository()
    later = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    ids = []
    for i in range(n):
        item, _ = repo.create(user_id=USER, name=f"k{i}", scopes=["messages:send"],
                              expires_at=later, created_by=USER, ephemeral=ephemeral)
        if revoked_every and i % revoked_every == 0:
            repo.revoke(item["key_hash"], actor_user_id=USER)
        else:
            ids.append(item["key_id"])
    return ids[::-1]  # newest first


def _walk(client, url, **params):
    pages, cursor = [], None
    for _ in range(50):
        r = client.get(url, params={**params, **({"cursor": cursor} if cursor else {})})
        assert r.status_code == 200, r.text
        body = r.json()
        if url == MINE:
            pages.append([k["key_id"] for k in body["keys"]])
            cursor = body["next_cursor"]
        else:
            pages.append([k["key_id"] for k in body])
            cursor = r.headers.get("x-next-cursor")
        if not cursor:
            return pages
    raise AssertionError("the cursor never ended")


@pytest.mark.parametrize("url", [MINE, THEIRS])
def test_pages_hold_the_limit_and_together_every_key_newest_first(client, url):
    live = _make(11, revoked_every=3)
    pages = _walk(client, url, limit=3)
    assert [len(p) for p in pages] == [3, 3, 1]  # revoked rows do not thin a page
    assert [k for p in pages for k in p] == live


@pytest.mark.parametrize("url", [MINE, THEIRS])
def test_without_parameters_the_response_is_bounded_and_otherwise_as_before(
        client, url, monkeypatch):
    ids = _make(7)
    body = client.get(url).json()
    if url == MINE:
        assert set(body) == {"keys", "active_count", "max_per_user", "next_cursor"}
        assert body["next_cursor"] is None and body["active_count"] == 7
        body = body["keys"]
    assert [k["key_id"] for k in body] == ids


def test_the_default_page_is_large_and_the_count_is_of_all_keys(client):
    lasting = _make(2)
    _make(503, ephemeral=True)  # newer, so the lasting two are on the second page
    body = client.get(MINE).json()
    assert len(body["keys"]) == 500 and body["active_count"] == 2 and body["next_cursor"]
    rest = client.get(MINE, params={"cursor": body["next_cursor"]}).json()
    assert [k["key_id"] for k in rest["keys"]][-2:] == lasting
    r = client.get(THEIRS)
    assert len(r.json()) == 500 and r.headers["x-next-cursor"]


@pytest.mark.parametrize("url", [MINE, THEIRS])
@pytest.mark.parametrize("params, code", [
    ({"limit": 0}, 422), ({"limit": 1001}, 422), ({"cursor": "nonsense"}, 400),
    ({"cursor": "WzFd"}, 400), ({"cursor": "eyJhIjogMX0="}, 400),
])
def test_bad_paging_parameters_are_refused(client, url, params, code):
    assert client.get(url, params=params).status_code == code


def test_a_browser_may_read_the_cursor_header():
    import main

    cors = next(m for m in main.app.user_middleware if m.cls.__name__ == "CORSMiddleware")
    assert "X-Next-Cursor" in cors.kwargs["expose_headers"]


def _rows_read(monkeypatch):
    read = []
    real = ApiKeysRepository._query_page

    def counting(self, query):
        resp = real(self, query)
        read.append(len(resp.get("Items", [])))
        return resp

    monkeypatch.setattr(ApiKeysRepository, "_query_page", counting)
    return read


def test_the_admin_listing_reads_about_a_page_not_every_key(client, monkeypatch):
    monkeypatch.setattr(me_api_keys, "KEY_QUERY_MIN", 1)  # pages as small as asked
    ids = _make(30)
    read = _rows_read(monkeypatch)
    r = client.get(THEIRS, params={"limit": 3})
    assert [k["key_id"] for k in r.json()] == ids[:3] and sum(read) <= 6
    read.clear()
    r = client.get(THEIRS, params={"limit": 3, "cursor": r.headers["x-next-cursor"]})
    assert [k["key_id"] for k in r.json()] == ids[3:6] and sum(read) <= 6


@pytest.mark.parametrize("url", [MINE, THEIRS])
def test_keys_made_at_the_same_instant_are_each_listed_once(client, url, monkeypatch):
    monkeypatch.setattr("dynamo.api_keys._now_iso", lambda: "2026-12-29T00:00:00+00:00")
    ids = _make(11)
    pages = _walk(client, url, limit=3)
    assert [len(p) for p in pages] == [3, 3, 3, 2]
    assert sorted(k for p in pages for k in p) == sorted(ids)


def test_a_small_page_over_revoked_keys_does_not_query_row_by_row(client, monkeypatch):
    """`limit=1` with many revoked rows would otherwise take a query every 4 rows."""
    live = _make(41, revoked_every=1)
    assert live == []
    read = _rows_read(monkeypatch)
    assert client.get(THEIRS, params={"limit": 1}).json() == []
    assert len(read) == 1 and sum(read) == 41


# The listing of every user's keys.
ALL = "/api/mvp/admin/api-keys"


def _walk_all(client, **params):
    pages, cursors, cursor = [], [], None
    while True:
        r = client.get(ALL, params={**params, **({"cursor": cursor} if cursor else {})})
        assert r.status_code == 200, r.text
        pages.append([k["key_id"] for k in r.json()["keys"]])
        cursor = r.json()["next_cursor"]
        if not cursor:
            return pages, cursors
        cursors.append(cursor)
        assert len(cursors) < 50


def test_every_key_is_listed_once_newest_first_in_full_pages(client):
    live = _make(12, revoked_every=3)
    pages, _ = _walk_all(client, limit=3)
    assert [k for page in pages for k in page] == live
    assert [len(p) for p in pages] == [3, 3, 2]
    everything, _ = _walk_all(client, limit=5, include_revoked=True)
    assert len({k for page in everything for k in page}) == 12


def test_the_cursor_carries_no_key_hash(client):
    _make(4)
    _, cursors = _walk_all(client, limit=1)
    hashes = [row["key_hash"] for row in ApiKeysRepository().iter_by_user(USER)]
    assert cursors and hashes
    for cursor in cursors:
        said = base64.urlsafe_b64decode(cursor).decode()
        assert "key_hash" not in said and not any(h in said for h in hashes)


@pytest.mark.parametrize("cursor", [
    "not-base64!", base64.urlsafe_b64encode(b'{"key_hash": "x"}').decode(),
    base64.urlsafe_b64encode(b'["a", "b"]').decode(), base64.urlsafe_b64encode(b'[1, 2, 3]').decode()])
def test_a_cursor_that_is_not_one_of_ours_is_refused(client, cursor):
    assert client.get(ALL, params={"cursor": cursor}).status_code == 400
