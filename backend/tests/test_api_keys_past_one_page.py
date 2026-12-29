"""#457: every per-user walk over keys sees all of them, not one query page."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("moto")

from dynamo import ApiKeysRepository  # noqa: E402

USER = "u-457"


@pytest.fixture
def repo(dynamodb_mock, monkeypatch):
    """A table whose queries return two rows a page, as a full table returns 1 MB."""
    try:
        dynamodb_mock.create_table(
            TableName="stratoclave-api-keys",
            KeySchema=[{"AttributeName": "key_hash", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "key_hash", "AttributeType": "S"},
                {"AttributeName": "user_id", "AttributeType": "S"}],
            GlobalSecondaryIndexes=[{
                "IndexName": "user-id-index",
                "KeySchema": [{"AttributeName": "user_id", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"}}],
            BillingMode="PAY_PER_REQUEST")
    except dynamodb_mock.meta.client.exceptions.ResourceInUseException:
        pass
    repo = ApiKeysRepository()
    real = repo._table.query
    monkeypatch.setattr(repo._table, "query", lambda **kw: real(**{**kw, "Limit": 2}))
    return repo


def _make(repo, n=7):
    later = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    return [repo.create(user_id=USER, name=f"k{i}", scopes=["messages:send"],
                        expires_at=later, created_by=USER)[0] for i in range(n)]


def test_listing_and_finding_reach_every_key(repo, monkeypatch):
    monkeypatch.setattr("dynamo.api_keys.MAX_ACTIVE_KEYS_PER_USER", 100)
    made = _make(repo)
    assert {i["key_hash"] for i in repo.list_by_user(USER)} == {i["key_hash"] for i in made}
    for item in made:
        assert repo.find_by_user_and_key_id(USER, item["key_id"])
        assert repo.find_by_key_id_under_user(user_id=USER, key_id=item["key_id"])


def test_the_active_key_cap_counts_every_key(repo, monkeypatch):
    monkeypatch.setattr("dynamo.api_keys.MAX_ACTIVE_KEYS_PER_USER", 100)
    _make(repo)
    assert repo.count_active(USER) == 7


def test_revoking_a_users_keys_revokes_every_one(repo, monkeypatch):
    monkeypatch.setattr("dynamo.api_keys.MAX_ACTIVE_KEYS_PER_USER", 100)
    made = _make(repo)
    repo.revoke_all_for_user(USER, actor_user_id="admin")
    # Each row read by itself: a listing that stops at one page would hide the rest.
    assert [i["name"] for i in made if not repo.get_by_hash(i["key_hash"]).get("revoked_at")] == []


def test_scopes_are_stored_once_each(repo):
    later = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    scopes = ["messages:send", "messages:send", "apikeys:derive-self", "messages:send"]
    root, _ = repo.create(user_id=USER, name="r", scopes=scopes, expires_at=later,
                          created_by=USER, derivations_remaining=1)
    assert root["scopes"] == ["messages:send", "apikeys:derive-self"]


def test_the_listing_reads_the_keys_once(repo, monkeypatch):
    """Rows are never removed, so a second walk doubles a cost that only grows."""
    from mvp import me_api_keys
    from mvp.deps import AuthenticatedUser

    monkeypatch.setattr("dynamo.api_keys.MAX_ACTIVE_KEYS_PER_USER", 100)
    _make(repo)
    walks = []
    real = ApiKeysRepository.iter_by_user

    def counting(self, user_id, **kwargs):
        walks.append(kwargs)
        return real(self, user_id, **kwargs)

    monkeypatch.setattr(ApiKeysRepository, "iter_by_user", counting)
    monkeypatch.setattr(me_api_keys, "ApiKeysRepository", lambda: repo)
    user = AuthenticatedUser(
        user_id=USER, email="u@example.com", org_id="o", roles=["user"],
        raw_claims={}, auth_kind="jwt", key_scopes=None, api_key_hash=None)
    repo.revoke(repo.list_by_user(USER)[0]["key_hash"], actor_user_id=USER)
    walks.clear()  # list_by_user walks through iter_by_user too

    listing = me_api_keys.list_my_api_keys(include_revoked=False, user=user)
    assert (len(listing.keys), listing.active_count, len(walks)) == (6, 6, 1)
    listing = me_api_keys.list_my_api_keys(include_revoked=True, user=user)
    assert (len(listing.keys), listing.active_count, len(walks)) == (7, 6, 2)


def test_the_derived_keys_pool_is_counted_past_one_page(repo, monkeypatch):
    """#456's separate cap and the paging meet in one count."""
    monkeypatch.setattr("dynamo.api_keys.MAX_ACTIVE_KEYS_PER_USER", 100)
    _make(repo, 3)
    made = _make(repo, 5)
    for item in made:
        repo._table.update_item(
            Key={"key_hash": item["key_hash"]},
            UpdateExpression="SET ancestor_hashes = :a",
            ExpressionAttributeValues={":a": ["root", "child"]})
    assert repo.count_active(USER) == 3
    assert repo.count_active(USER, made_by_derived=True) == 5
    rows = repo.list_by_user(USER)
    assert repo.count_active(USER, rows=rows) == 3
    assert repo.count_active(USER, rows=rows, made_by_derived=True) == 5
