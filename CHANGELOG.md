# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

This file records **what changed**. What the project guarantees, and how strongly, lives
in [`docs/design/CONTRACTS.md`](docs/design/CONTRACTS.md); a release note here should
point at a clause rather than restate it, because a guarantee written in two places
drifts in one of them.

## What 2.0 promises

This is the compatibility surface. It is the one 1.0 committed to, restated for 2.x.

- **The clause levels in [`CONTRACTS.md`](docs/design/CONTRACTS.md) are the surface.** A
  clause's guarantee level (**P** machine-checked, **E** a test fails if violated, **B**
  true inside a stated configuration, **N** deliberately not guaranteed) is not lowered
  in a minor or patch release. Lowering one is a major version. This is clause C10.5 and
  it is enforced: the levels are recorded, and `test_clause_levels_are_a_ratchet.py` fails
  when one weakens while the released major has not moved. It does not check that a level
  is CORRECT — that is a human reading the clause, and it is named as such.
- **The HTTP surface is the second half of it.** The three inference routes, their
  request and response shapes, and the scope names that authorize them do not change
  incompatibly within 2.x.
- **What is NOT covered.** Internal storage layout, the DynamoDB item shapes, the
  environment variable set beyond what [`DEPLOYMENT.md`](docs/DEPLOYMENT.md) documents,
  and anything named in the open items list at the bottom of `CONTRACTS.md`. The open
  items are the honest list of what is known to be incomplete; they are expected to
  move within 2.x.
- **Defaults may change in a minor release**, and when a default changes the entry here
  says so under *Changed* with the variable that restores the previous behaviour. A
  default is a judgement about what is safe, not an interface.

## [Unreleased]

### Added

- `POST /v1/embeddings` on a self-hosted model served by Text Embeddings Inference (`served_by="vllm"`, #525).
  It needs a non-zero rate of your own, and the endpoint must report truncation off and the pinned revision.
  Not yet run against a real server: see [`docs/design/embeddings.md`](docs/design/embeddings.md#self-hosted-models).
- `POST /v1/embeddings`, OpenAI-compatible, on Amazon Titan Text Embeddings V2 (`titan-embed-text-v2`, #524):
  reserved from an upper bound on the input, charged the reported tokens, never another model. Models are now
  `chat` or `embedding`; `GET /v1/models` and `GET /api/mvp/me/rates` list embedding models with `?kind=embedding`.
  The task role needs the new `AllowRegistryEmbeddingInvoke` statement. The provider facts it rests on are not yet
  measured: see [`docs/design/embeddings.md`](docs/design/embeddings.md).
- Permission `members:read-own-tenant`, granted to every shipped role (a key holds it only if made with it):
  `GET /api/mvp/me/tenant-members/{user_id}` answers whether a user id is an active, undeleted member of the
  caller's own tenant, and whether they lead it, for a program that renews what a member started (littlemex/devbox#738). It writes no audit
  event; requests show in the server's request lines like the other `/me` reads.
- A tenant's budget is `monthly` or `prepaid` (#518). A monthly limit renews itself
  at the month boundary with no scheduled job; a prepaid total is used until spent,
  with an optional expiry and top-ups.
- **A key's cost is counted whether or not it has a cap** (littlemex/devbox#196). `GET /api/mvp/me/api-keys/by-key-id/{key_id}`
  answers `metered_microusd`, `metered_requests` and `metered_unpriced_requests` for the key itself (a derived key
  counts its own), under the same rule as the cap figures: a key sees them for itself and the keys it derived. It is a
  report, not a wall: nothing is admitted or refused by it, an update that fails is logged and left out, and
  settled requests with no price are counted apart. It can be lower than what a cap was charged: requests that end
  without reported usage may be missing or counted as 0, as may one whose usage row could not be written. A rotated or
  refreshed key starts at 0; the old key keeps its figure, which a signed-in owner can read and the new key cannot.
  It starts at the deploy; nothing is backfilled. One more item update per
  settled request sent with a key.

### Changed

- A tenant with a budget and no row for the current month is no longer refused with
  `pool_period_row_missing`: the request creates the row from the standing limit. The
  refusal remains for the case where the row cannot be established.

## [2.0.0] — 2027-01-01

A major release because some requests and deploys that worked on 1.7.0 are now
refused or behave differently. Read the upgrade notes before deploying.

### Upgrade notes

Deploying:

- **CloudFront now reaches the backend through API Gateway by default** (`STRATOCLAVE_CLOUDFRONT_ORIGIN`
  unset means `apigw`, not `vpc`; #353). Set `STRATOCLAVE_ORIGIN_VERIFY_SECRET` to a random
  string of at least 32 characters (`openssl rand -hex 32`), keep it, and pass the same value on
  every deploy: `cdk synth` stops without it. This includes a first install. A deployment that
  still has a public ALB is refused until it has gone through the `vpc` migration steps, or pins
  `STRATOCLAVE_CLOUDFRONT_ORIGIN`. `STRATOCLAVE_ENTRY=both` still defaults to `vpc`. See
  [API Gateway origin](docs/DEPLOYMENT.md#api-gateway-origin-bpa-safe).
- **ECS egress now defaults to `isolated`** (`STRATOCLAVE_ECS_EGRESS`; #353). A deployment on
  `public` egress deploys `isolated-expand` first and then `isolated`, or pins `public`. See
  [Isolated ECS egress](docs/DEPLOYMENT.md#isolated-ecs-egress).
- **SSO sign-ins use a separate, confidential Cognito app client, and a PreAuthentication
  trigger refuses a sign-in through the wrong client** (#361). Deploy the Cognito and ECS stacks
  together. Anything of yours that checks `client_id` on access tokens has to accept both.
- **Redeploy the quota stacks if you use them**: the month rollover gains a schedule for the first
  hour of a month (#503).
- **Temporary AWS credentials need CLI 0.2.2 or later and `sts:GetScopedCredentials`**; details
  under *Changed*.

Clients and keys:

- **A new API key must expire** (#345). `expires_in_days` of `0` or `null` on
  `POST /api/mvp/me/api-keys` is a 422. The maximum is 365 days, or 90 for a key with
  `apikeys:refresh-self`. Keys that already have no expiry keep working. `stratoclave api-key
  create --expires-days 0` is refused too.
- **A model refusal's `error.message` on `/v1/messages` is now a sentence**; match `detail.reason`.
- **An API key can no longer manage privileged users, roles, SSO invites or trusted accounts**
  (403). Use an interactive session.
- **Per-user key listings are paged** (500 by default) and the admin listing's cursor format
  changed. A client that needs every key follows the cursor.
- **The default model is now Claude Opus 5.6**, and `max_tokens` bounds are per model. See
  *Changed* and *Fixed*.

### Known limits

- **A long-context request is not charged at the long-context rate.** Above a model's threshold
  Bedrock bills more than the gateway records, so dollar pools and caps can be overspent by the
  difference (CONTRACTS.md, "Not guaranteed").
- `/v1/chat/completions` and `/openai/v1/responses` still refuse more than 500 messages or items;
  the larger limits are on `/v1/messages` only (#421 is not in this release).

### Added

- **The server, CLI, console and CDK versions are all 2.0.0** (the CLI was 0.2.2).
- **API Gateway origin and isolated ECS egress**, which keep a deployment serving under VPC Block
  Public Access (#353). Under `block-bidirectional`, Cognito sign-in is still blocked.
- **Self-service key rotation**, `POST /api/mvp/me/api-keys/refresh`, for a key granted
  `apikeys:refresh-self`; reuse of a replaced key revokes its lineage (#349).
- **An optional idle timeout per API key** (`idle_timeout_minutes`; #343).
- **`stratoclave opencode`**, a wrapper for opencode that routes each model by the gateway's own
  catalog (#364, #368).
- **A key can be limited to an entry** (`entries`: `private`, `cloudfront`; #487). Used anywhere
  else it is answered 403; derived keys inherit the list and can only narrow it. A backend older
  than this ignores the list, so keep that in mind when rolling an image back. The CLI has no
  option for it yet.
- **A PrivateLink leg next to CloudFront** (#486). `STRATOCLAVE_ENTRY=both` takes the API Gateway
  origin (safe under VPC Block Public Access); a `cloudfront` deployment on that origin can gain the
  leg under the same prefix (`STRATOCLAVE_ENTRY_MIGRATION=add-private-link`); optional
  `STRATOCLAVE_PRIVATE_RATE_LIMIT` and `STRATOCLAVE_PRIVATE_SUPPORTED_REGIONS`.

### Changed

- The admin listing of every API key is ordered newest first, returns full pages (revoked keys no
  longer leave gaps), and has a new cursor format; a cursor from before an upgrade is refused.
- Defaults that stopped ordinary work are more generous, and each can be tightened by the named
  variable: active API keys per user 5 to 50 (`STRATOCLAVE_MAX_ACTIVE_KEYS_PER_USER`), key
  derivations 30 to 300 an hour per owner, replacements of one derived key 12 to 60 an hour,
  rotations 10 to 60 an hour. Spending limits, sign-in and billing-write rate limits and the
  limits on derived keys are unchanged.
- A streamed `/v1/messages` request whose only available model target is throttled is retried
  with back-off (up to `STRATOCLAVE_THROTTLE_MAX_ATTEMPTS`, default 5, waiting 0.5 to 8 s)
  instead of failing at once, and a target resting after a throttle is still tried when there is
  no other. Leaving during a wait costs nothing unless an earlier attempt may have been billed. Server errors are retried as often as before.
- A non-streaming call over the OpenAI-compatible transport may take 95 s by default (was 50;
  `OPENAI_TRANSPORT_NONSTREAM_READ_TIMEOUT_SECONDS`).

### Security

- A key that was itself derived no longer spends its owner's derive limit or replace backstop, an
  ephemeral one derives only ephemeral keys, and lasting keys made by derived keys count against a
  cap of their own. Before, one workspace could stop every other key of the same owner from being
  issued (devbox#481). New limits `STRATOCLAVE_API_KEY_DERIVED_CALLER_RATE_LIMIT` (10/hour) and
  `STRATOCLAVE_API_KEY_DERIVED_OWNER_RATE_LIMIT` (300/hour). See CONTRACTS C6.17.

### Added

- `kind: "service"` on `POST /api/mvp/admin/users`: that user takes no seat in a seat-tracked tenant pool.
- Permission `limits:read-self`, held by every shipped role: `GET /api/mvp/me/limit-raises/wall-status`
  accepts it beside `limits:raise-self`, so a key can read the remaining capacity without being
  able to file a raise.
- `GET /api/mvp/me` returns the tenant's `status`, `active` or `archived` (null when the tenant
  has no record). An archived tenant's `name` is still null.
- `GET /api/mvp/me/limit-raises/wall-status` returns `pool_state` (`none`, `period_row_missing`,
  `present`), so a missing period row no longer reads as a tenant without a pool.
- `budget_microusd` on `POST /api/mvp/me/api-keys` and `/derive`: a lifetime dollar cap on a
  key, refused with 402 `key_budget_exhausted`. Derived keys also spend their parents' caps.
  A capped key gets inference and self-service permissions only.
  On the Responses route, and on Chat Completions for the same models, it cannot use
  `previous_response_id`, `conversation`, `prompt`, `item_reference` (or a reasoning item
  without its content), remote files or images, audio references, `web_search_options`,
  hosted tools, `background`, or a non-default `service_tier`, whose cost the gateway cannot size. A call cut off before its usage arrives stays charged in full.
  `GET /api/mvp/me/api-keys/by-key-id/{key_id}` reports the cap and the amount charged, also
  after revocation (until 7 days past the key's expiry). A signed-in user sees these for any
  of their keys; an API key only for itself and the keys it derived.
  An administrator can issue a capped key for a user (`budget_microusd` on
  `POST /api/mvp/admin/users/{user_id}/api-keys`) and change a capped key's figure
  (`PATCH /api/mvp/admin/api-keys/by-key-id/{key_id}`), from a signed-in session.

### Fixed

- A CLI request that fails no longer prints its URL, and a paged listing stops with an error if
  the server hands out the same cursor twice.
- `stratoclave api-key admin-list` shows every key: it stopped after the first page of 50, which
  could be empty when that page held only revoked keys (#476).
- A streamed `/v1/messages` request refused because every model target is resting no longer
  keeps its reservation: nothing was sent upstream (#472).
- The `provider_attempt_failed` log line names the tenant, the user and the reserved tokens, so
  a reservation kept after a disconnect can be traced (#407).
- The admin listing of a user's API keys reads newest first and stops once its page is full
  (at least 100 rows at a time, further when many rows are revoked). The self-service listing
  still reads every row to count the active keys, but holds only its page in memory (#463).
- The two per-user API key listings return at most 500 keys by default (`limit` up to 1000),
  newest first. More follow by `cursor`: `next_cursor` in the body of `/me/api-keys`, the
  `X-Next-Cursor` header on the admin listing. The CLI and web UI follow it; another client
  that needs every key of a user with more than 500 must do the same (#463).
- Listing, finding, counting and revoking a user's API keys now reads all of them, not the
  first 1 MB page; a key stores each scope once (#457).
- Log text also redacts Basic credentials, `password=` values, session tokens and client
  secrets. `scripts/check-deploy.py` uses no proxy for a local http address.
- A cap change that was applied is reported, and audited, even when its answers came back as
  failures. Log lines also redact keys and URL passwords written inside a message, and
  URL-encoded or very long bearer credentials.
- Log lines from modules that use the standard `logging` module now carry their fields (hold
  id, outcome, route and so on); only the event name was written. E-mail addresses in them are
  replaced with a short hash.
- The pool's hold sweep no longer stops behind retained holds. Ten of them (the number one
  sweep reads) were enough: later holds were then never retained, so never listed or
  resolvable, and holds of calls that never left were never reclaimed, while their amounts
  stayed reserved. After upgrading, the backlog moves to *retained* as requests arrive; it is
  still reserved until an operator resolves it.
- `GET /api/mvp/admin/tenants/{tenant_id}/pool-retained` lists every retained hold and totals
  all of them, not the first 100.
- **A streamed `/v1/messages` response no longer loses events when the client reads more
  slowly than the model writes.** Events past a 64-slot buffer were dropped: text and tool
  input could arrive incomplete, a lost usage block left the request's cost unobserved and
  its reservation kept, and a lost end marker left the stream open. The provider read now
  waits for the client.
- A 403 that refuses a model now carries `model` and a `message` saying what would change
  it, instead of only a `reason` (#408). On `/v1/messages` the `error.message` of these
  refusals is now that sentence, not the reason code: match `detail.reason` instead.
- A streamed `/v1/messages` request that fails after retrying or failing over is treated as
  an unobserved outcome when an earlier attempt may have been billed, even if the last error
  alone would have released the reservation. What a successful request is charged is unchanged.
- On the OpenAI-compatible transport, a response that ends without reporting usage is
  treated as an unobserved outcome instead of a zero-token charge, and a streamed
  Responses call that fails after it was sent is no longer refunded as never sent.
- A chat `image_url` that is not an object no longer returns 500.
- `/v1/messages` no longer drops `role: "system"` entries in `messages`. Their text now
  reaches the model, as user text, and their `cache_control` marks are honoured (up to the
  four a request may carry), so prompt caching works for clients that send mid-conversation
  system messages (#433).
- A malformed `image` source on `/v1/messages`, or a `function` that is not an object on
  `/v1/chat/completions`, is a 400 instead of a 500.
- An API key can no longer create an admin or team_lead user or change a user's role through
  the user routes, and can no longer create, change or delete SSO invites or trusted accounts
  (403). It can still create plain users. `EXPOSE_TEMPORARY_PASSWORD` applies to interactive
  sessions only. Review existing invites and trusted accounts after upgrading.
- **Long agent sessions are no longer refused (#416).** `/v1/messages` accepts up to
  100,000 messages (was 500), the Anthropic Messages API's own limit, and a request that
  fails validation there is a `400 invalid_request_error` rather than a `422` that echoes
  the input. The inference routes' body cap is 10 MiB
  (`REQUEST_MAX_INFERENCE_BODY_BYTES`; other routes stay at 2 MiB), and its `413` names
  the limit.
- **A turn with more than 200,000 characters is no longer refused (#417).** The
  per-message and `system` character cap on `/v1/messages` is removed: the Messages API
  has none. Size is bounded by the request body cap and the model's context window, the
  reservation now counts everything
  forwarded (tool traffic and definitions, images, multi-byte text), and Bedrock's "Input is too
  long for requested model" is worded "prompt is too long" so that clients compact.
- **Reconfiguring logging no longer strands loggers already in use.** A logger that had
  logged before a second `setup_logging()` kept the old processor list.
- **Long streamed responses are no longer closed mid-stream (#415).** The backend sends a
  keepalive during upstream silence (`STREAM_PING_INTERVAL_SECONDS`, default 15), the ALB
  drains a replaced or scaled-in task for 900 s instead of 30 s, and behind API Gateway,
  which cuts every response at 15 minutes, the stream ends first with an `error` event
  (`STREAM_MAX_SECONDS`). A Bedrock Converse stream may now be quiet for 300 s, not 120 s,
  once it has started: the Bedrock read timeout applied between stream events too. See "Long streamed responses" in `DEPLOYMENT.md`. The CDK
  changes need a deploy.

### Added

- **`POST /api/mvp/me/api-keys/derive` takes an optional `models` allow list
  (#424).** A child key with a list may call only those models, under any
  registry spelling; anything else is a 403 before a reservation or an upstream
  call. Descendants inherit the list and may only narrow it, and the model
  listings omit the rest. Omitting `models` on an unlimited key changes nothing.
  During a rolling deployment a task still running the previous version does not
  enforce the list, so mint limited keys after the rollout completes. See
  CONTRACTS.md C6.17.
- **`defaults/models.json` catches up with eight models already live via the
  discovery/promotion/activation ops path.** Claude Opus 5.5 and 5.6, Claude Sonnet
  5.6, Claude Fable 5.1 and 5.2, and GPT-6 Sol, GPT-6 Astra and GPT-6.1 Terra were
  each onboarded as an `ACTIVE` row in the promotion-candidates table before this
  file knew about them, so a fresh deployment built from this repository alone did
  not serve them — only a deployment an operator had already run discovery/promote/
  probe/activate against did. Every field (aliases, `pricing_key`, `model_family`,
  `access`) is copied from that already-active row, not invented; Opus 5.6 and
  Sonnet 5.6 share their predecessors' `pricing_key` (`opus-5-5`, `sonnet-5-5`)
  because that is the rate Bedrock bills them at, confirmed against
  `bedrock:ListFoundationModelAgreementOffers`. Landing an already-active model's
  entry here is safe on an existing deployment with no inference boundary
  configured (`STRATOCLAVE_INFERENCE_REGIONS` unset, production's current
  setting): `mvp.models`'s composed-registry cache settles a bundled entry
  and an already-activated row that share a name by alias, in the bundled
  entry's favour, and excludes the other as a variant — never serving the
  same model twice, never touching `PricingConfig`, and never deactivating
  anything. With a boundary set, an activated row sharing an alias and an
  in-boundary `profile_scope` with one of these eight bundled entries can
  instead stop startup outright (`ALIAS_CONFLICT`, not `VARIANT`); see #389
  before upgrading a bounded deployment that has already activated any of
  these eight through its own ops path. `access` on each new entry matches
  its production row rather than defaulting to `general`: Opus 5.6, Sonnet
  5.6, Fable 5.1, Fable 5.2, GPT-6 Sol, GPT-6 Astra and GPT-6.1 Terra are
  all `entitlement_required`, so `models.py::DEFAULT_MODEL` stays on its
  current general-access model — the shipped fallback does not require an
  entitlement grant, though an operator can still point
  `DEFAULT_BEDROCK_MODEL` at a gated model explicitly.

- **`POST /api/mvp/me/api-keys/derive`: a key can mint a narrower CHILD of itself.**
  The one deliberate exception to every other mint path refusing an
  `api_key`-authenticated caller: gated on the new `apikeys:derive-self` scope
  (granted to `admin` and `team_lead` only, not `user`), it narrows the CALLING
  key into a child whose scopes are a subset of the parent's own, whose expiry
  is no later than the parent's own, and whose own `derivations_remaining` is
  strictly less than the parent's. Revoking any ancestor kills every descendant
  on its next request — `mvp/deps.py::_authenticate_api_key` walks the whole
  ancestor chain, denormalised onto the child at mint time, and recomputes the
  key's effective scopes and expiry as the intersection/minimum across that
  chain rather than trusting the child's own stored fields. A derived key can
  never be rotated. Breadth counts toward `MAX_ACTIVE_KEYS_PER_USER` unless
  `ephemeral`; minting is rate-limited per owner
  (`STRATOCLAVE_API_KEY_DERIVE_RATE_LIMIT`, default 30/hour). `derivations_remaining`
  (bounded by `STRATOCLAVE_API_KEY_MAX_DERIVATION_DEPTH`, default 3) is also
  accepted by the ordinary self-serve and admin key-creation routes, so a key
  can be minted already able to derive. Out of scope for this change, blocked
  on #347: a per-key dollar ceiling that narrows across the chain. Clause C6.17.

- **Amazon Ergo 1.0 (`ergo-1.0`) in the shipped registry.** An open-weight reasoning model
  served over Converse through the `us.amazon.ergo-1.0` inference profile (Bedrock offers it
  through inference profiles only), reachable on `/v1/chat/completions`. Priced under the new
  `ergo` key at $1.10/$3.30 per MTok, cache read $0.033, cache write $1.375, from the Price
  List API's `AmazonBedrock` offer. The ECS task role gains `AllowRegistryConverseProfileInvoke`:
  the `us.amazon.*` profile prefix together with the `amazon.ergo-1.0` foundation model by
  exact id, so no other Amazon model becomes invocable. A deployment must be redeployed for
  the IAM change before the model answers.

- The scope probe: a sign-in with temporary AWS credentials (CLI 0.2.2) also
  signs `sts:GetScopedCredentials` with a policy that is not JSON, which STS
  refuses for a session scoped down without that action and answers with a
  malformed-policy error otherwise, issuing nothing. With
  `STRATOCLAVE_STS_SCOPE_PROBE_REQUIRED` on (CDK context `stsScopeProbeRequired`),
  credentials a user scoped down for a tool cannot sign in as that user; while
  off, the answer is logged on `sso_sts_exchange_verified`. A canary
  checks the behaviour against STS with the task role, which is granted
  `sts:GetScopedCredentials` on its own session. Clause C6.14;
  [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md#refusing-credentials-scoped-down-for-a-tool).

- `/v1/messages` serves extended thinking. `thinking` is forwarded to Bedrock, and the
  reasoning it produces comes back as the Messages API's own block types: a `thinking`
  block (`thinking` + `signature`, streamed as `thinking_delta` / `signature_delta`) and a
  `redacted_thinking` block (`data`, delivered whole in its `content_block_start`). Both,
  echoed back in history, map to Converse `reasoningContent`, so multi-turn thinking with
  tools works; a `redacted_thinking` block whose `data` is not base64 is a 400. Its bytes
  count toward the reservation bound. Previously the route accepted `thinking` with a 200
  and did not forward it.

- `GET /api/mvp/me/permissions` now returns `key_expires_at` (ISO 8601, or
  `null` for a key with no expiry) alongside `key_scopes`, populated only
  when `auth_kind` is `api_key`. A client holding a narrow API key (one
  without `apikeys:read-self`) previously had no way to read its own key's
  expiry short of waiting for the first `401`; `GET /me/api-keys`, which does
  carry `expires_at`, lists every key the owner holds and needs a scope a key
  minted only for `messages:send` does not have. `AuthenticatedUser` already
  loaded the value to enforce the expiry at authentication time, so this
  carries it the same way `key_scopes` already is.

- Claude Sonnet 5.5 as `claude-sonnet-5-5`, served from `us.anthropic.claude-sonnet-5-5`
  in a US deployment and from the Japan profile `jp.anthropic.claude-sonnet-5-5` (Tokyo
  and Osaka) in a deployment whose inference boundary is Japan. It carries its own
  pricing key `sonnet-5-5`: input and output match Sonnet 5, cache reads are half.
  The existing `inference-profile/jp.anthropic.*` grant already covers the Japan
  profile, so no IAM change.

### Changed

- The default Bedrock model moves from `us.anthropic.claude-opus-4-7` to
  `us.anthropic.claude-opus-5` everywhere a deployment or CLI resolves one without
  being told otherwise: the Anthropic Messages route's own fallback
  (`models.py::DEFAULT_MODEL`), the `.well-known/stratoclave-config` fallback the CLI
  advertises (`well_known.py::_DEFAULT_CLI_MODEL_FALLBACK`), and the CLI's own
  last-resort default (`cli/src/mvp/config.rs`) all now agree with the fallback `iac`
  has used since Opus 5 was onboarded (`iac/lib/region-config.ts::DEFAULT_BEDROCK_MODEL_FALLBACK`).
  This changes behaviour only for a deployment that never sets `DEFAULT_BEDROCK_MODEL`
  and for a CLI that has never run `stratoclave setup` against the deployment it is
  talking to; set `DEFAULT_BEDROCK_MODEL` (backend/iac) or `STRATOCLAVE_DEFAULT_MODEL`
  (CLI) to keep the previous default. One combination breaks rather than just changes:
  a `jp.`-bounded self-hosted deployment (`STRATOCLAVE_INFERENCE_REGIONS` set to a
  Japan region) talked to by a CLI that has never run `setup` against it.
  `claude-opus-4-7` is registered under both a `us.` and a `jp.` entry, so the old
  literal resolved either way; there is no `jp.` registry entry for Opus 5, so the new
  literal only resolves under the `us.` jurisdiction, and a `jp.`-bounded deployment
  will reject it. Run `stratoclave setup` against the deployment, or set
  `STRATOCLAVE_DEFAULT_MODEL` to a `jp.`-registered id, before relying on the CLI's
  default against a `jp.`-bounded deployment. `iac` itself is unaffected: it already
  requires `DEFAULT_BEDROCK_MODEL` to be set explicitly whenever
  `STRATOCLAVE_INFERENCE_REGIONS` is set, so this literal fallback was never reachable
  on an `iac`-deployed bounded stack.

- `STRATOCLAVE_STS_SCOPE_PROBE_REQUIRED` is on by default outside a local environment,
  and the CDK app writes `true` unless `-c stsScopeProbeRequired=false` is given. After
  upgrading, a sign-in with temporary AWS credentials needs CLI 0.2.2 or later and a
  role that allows `sts:GetScopedCredentials` (`ReadOnlyAccess` does not); a long-term
  IAM user key is unaffected. Outside CDK, an unset variable now means on, and the task
  role also needs `sts:GetScopedCredentials` on its own session for the canary. To
  upgrade without refusing anyone, set `"stsScopeProbeRequired": false` in
  `iac/cdk.json`'s `context` (a `-c` flag lasts one deploy), watch `scope_probe` on
  `sso_sts_exchange_verified`, then remove it.

- **`/v1/chat/completions`'s `max_completion_tokens` is now checked against a
  per-model ceiling too, where before it had no bound here at all.** `payload`
  (built by `_build_openai_chat_payload`) goes straight to the OpenAI-compatible
  endpoint via a raw `client.post(..., json=payload, ...)`, with no Pydantic
  re-validation downstream — `ChatCompletionsRequest` never declared this field,
  so `extra="allow"` let any value through untouched, bar an existing guard that
  only decides whether to prefer this spelling over `max_tokens` and enforces no
  ceiling of its own. The #395 check (below) is this field's first upper bound
  on this route, not a tightening of one that already existed, and for a
  `responses`-protocol model (none of which has a
  confirmed ceiling yet) it now enforces the same flat 65536 every other
  unconfirmed model gets. A caller sending `max_completion_tokens` above 65536
  against such a model, that previously reached the OpenAI-compatible endpoint
  unchecked, now gets a clean `400` instead — a deliberate new restriction,
  consistent with every other unconfirmed model's own behaviour, not a
  regression of a bound that used to exist.

- **Claude Opus 5.6 is now `general` access** in `defaults/models.json` --
  every tenant can reach it with no entitlement grant, as of any deployment
  that ships this release, REGARDLESS of whether that deployment sets
  `DEFAULT_BEDROCK_MODEL`. This is a repo decision, not a mirror of the
  production ACTIVE row the discovery/promotion/activation ops path put this
  model under (#386): that row is, and stays, `entitlement_required` --
  `mvp/discovery/promotion.py` never writes it as anything else. The bundled
  `general` entry shares its `bedrock_model_id`, so `mvp.inference_boundary
  .compose()`'s VARIANT rule keeps the bundled entry and excludes the ACTIVE
  row as a benign duplicate; every caller resolving this model, by alias or
  by Bedrock id, gets the `general` entry. An existing entitlement grant for
  `claude-opus-5-6`/`us` (if any tenant held one) still works, but granting a
  NEW one now fails (`admin_entitlements.validate_grant_target` refuses a
  grant whose resolved entry is already `general` as meaningless).

- **Claude Opus 5.6 is also the default Bedrock model** everywhere a
  deployment or CLI resolves one with no explicit override, moving off Claude
  Opus 5 the same way Opus 5 moved off Opus 4.7, above. The fallback call
  sites agree again: the Anthropic Messages route's own fallback
  (`models.py::DEFAULT_MODEL`, via the new `models.py::DEFAULT_MODEL_FALLBACK`),
  the `.well-known/stratoclave-config` fallback the CLI advertises
  (`well_known.py::_DEFAULT_CLI_MODEL_FALLBACK`, now importing that same
  constant instead of repeating the literal), the CLI's own last-resort
  defaults (`cli/src/mvp/config.rs::DEFAULT_MODEL_FALLBACK` and
  `cli/src/client.rs::DEFAULT_MODEL`), and the fallback `iac` injects
  (`iac/lib/region-config.ts::DEFAULT_BEDROCK_MODEL_FALLBACK`). Opus 5 itself
  is untouched — still a shipped, `general`-access registry entry, just no
  longer the fallback. UNLIKE the access change above, this part changes
  behaviour only for a deployment that never sets `DEFAULT_BEDROCK_MODEL` and
  for a CLI that has never run `stratoclave setup` against the deployment it
  is talking to; set `DEFAULT_BEDROCK_MODEL` (backend/iac) or
  `STRATOCLAVE_DEFAULT_MODEL` (CLI) to keep the previous default model (the
  access change above applies regardless). Opus 5.6 also drops
  `thinking.type="disabled"` support relative to Opus 5 (only `adaptive` is
  accepted, confirmed live against Bedrock), so a caller that was relying on
  the OLD default and explicitly sending `disabled` now gets a clean `400`
  (#387's pre-Bedrock check) instead of a successful response; pin
  `DEFAULT_BEDROCK_MODEL`/`STRATOCLAVE_DEFAULT_MODEL` back to Opus 5, or stop
  sending `disabled`, to avoid it. As with the Opus 5 move, there is no `jp.`
  entry for Opus 5.6 either, so the same `jp.`-bounded-deployment caveat
  applies unchanged.

### Fixed

- `/v1/messages`, `/v1/chat/completions` and `/openai/v1/responses` no longer reject
  a `max_tokens`/`max_output_tokens` above 65536 with the same flat `422` for every
  model. Claude Code 2.1.348's own default `max_tokens` for `claude-sonnet-5` is
  128000 — higher than the flat cap — so every Claude Code call through this
  gateway 422'd on its first model call. `ModelEntry.max_output_tokens`
  (`defaults/models.json`) now carries each model's own real Bedrock ceiling for 19
  entries, live-probed one `converse` call at a time (`ValidationException`'s own
  message states the exact number, in `us-east-1` only); six more (five `jp.*`
  regional siblings, across five different US entries, plus the one `global.*` id
  of Claude Fable 5) inherit the same number from the US sibling entry each is
  otherwise identical to, rather than being probed independently — see each entry's
  own `notes`. `None` means "not yet independently confirmed", for three different
  reasons depending on the entry (see `max_output_tokens_rejection`'s docstring),
  and falls back to the old flat 65536: an unconfirmed model's
  `max_tokens`/`max_output_tokens` bound does not regress. `/v1/chat/completions`'s
  modern `max_completion_tokens` spelling is now checked against that same fallback
  for the first time ever on an unconfirmed model — previously it had no bound
  there at all (see `_build_openai_chat_payload`'s comment and the `Changed` entry
  above). Each route's Pydantic field bound moves
  from 65536 to 1,000,000 (a pathological-input guard, comfortably above the highest
  confirmed ceiling, 262144 — not a per-model fact), and the real check runs after
  the model is resolved, against `mvp.models.max_output_tokens_rejection`, before
  any reservation (`/v1/messages`, `/v1/chat/completions`, `/openai/v1/responses`)
  and again after a cascade's final model selection (`/v1/messages`,
  `/v1/chat/completions`), returning `400 invalid_request_error` before any
  streaming starts. Twenty-five entries total (19 independently probed, 6 inherited;
  every live Anthropic and Amazon model, plus two Bedrock-hosted foundation models,
  Nvidia Nemotron and Qwen, that are not served through an inference profile) now
  carry a recorded ceiling; six Claude 3.x/Opus-4 families now answer Bedrock's own
  `ResourceNotFoundException` ("reached the end of its life") and stay unconfirmed
  rather than guessed. Every `responses`-protocol model stays unconfirmed too — the
  OpenAI-compatible endpoint enforced no ceiling up to 50,000,000 for every one of
  them the live probe could reach, which is every one except `gpt-6.3-astra`
  (throttled at every value tried, so never actually confirmed either way) — so
  `/openai/v1/responses` itself is still effectively held to the same flat 65536
  today; only the status code it answers with changed. #395

- `compose()` no longer crashes startup on a bounded deployment
  (`STRATOCLAVE_INFERENCE_REGIONS` set) that already has an `ACTIVE` row, through the
  discovery/promotion/activation ops path, for a model this repo also now ships
  statically in `defaults/models.json` with the same alias — the shape #386 put every
  one of its eight newly-bundled models into, for any bounded deployment that had
  already activated one of them itself. The two `ModelEntry` objects share a
  `bedrock_model_id`: when both survive the existing boundary filter and still claim
  one alias, that is the same model recorded twice, not two models claiming one name,
  and `compose()` now excludes the second as a non-fatal `VARIANT` rather than a fatal
  `ALIAS_CONFLICT`. The identity check runs only after the boundary filter, so a copy
  that cannot actually be served here can never evict an in-boundary copy of the same
  model just because it happens to be declared first; a genuine naming collision
  between two DIFFERENT models still raises `ALIAS_CONFLICT` and still refuses
  startup. #389
- The `vpc-contract` step of the VPC-origin migration no longer fails on a deployment
  that sets `BACKEND_REQUESTS_PER_TARGET`. The request-count scaling policy imports the
  public ALB's listener ARN and target-group full name, and `vpc-contract` removed both
  exports while the live EcsStack still imported them ("Cannot delete export ... as it
  is in use by ...-ecs"). AlbStack now keeps both exported through `vpc-switch` and
  `vpc-contract`, and keeps the internal ALB's two matching values exported under
  `vpc-expand` so that rolling back from `vpc-switch` does not hit the same refusal.
- From `vpc-switch` on, request-count scaling tracks the internal ALB's target group,
  which is where CloudFront sends every request. It used to keep reading the public
  target group during `vpc-switch`, whose request count is zero there.

## [1.7.0] — 2026-11-15

### Upgrade notes

- **`ENVIRONMENT` as the container sees it is now always `'production'`, independent of the
  resource tier a deploy was synthesized with.** `iac/bin/iac.ts:610` sets the backend's own
  `ENVIRONMENT` unconditionally, regardless of the operator-set `envName`/`isProd` the same
  file still uses for DynamoDB deletion protection, PITR, Cognito retention and the ECS exec
  default (`iac/bin/iac.ts:164-165`) — those are unchanged. Before this, a `cdk deploy` run
  with no `ENVIRONMENT` exported (the common case: `iac/scripts/deploy-all.sh` never sets it)
  shipped a production-reachable gateway with `ENVIRONMENT=development` on the container.
  Exactly three places in the backend read this variable, and only this one (`main.py:23`;
  also read by `core/deployment.py:23` and `mvp/authz.py:375` under their own defaults) --
  no scheduled Lambda (quota-reconciler, quota-grants, the certificate scheduler, the ledger
  projector) reads it at all, so none of them are affected by this change. What it gated:
  `main.py`'s `_REQUIRED_IN_PRODUCTION` env check, its `CORS_ORIGINS` no-`localhost`
  requirement and its `http://` CORS refusal; `mvp/authz.py`'s admin-creation bootstrap
  window (see "Action required" below); and `core.logging.setup_logging`'s choice between
  its development branch (a colored, human-readable `ConsoleRenderer`) and its production
  `JSONRenderer` -- a deployed gateway's CloudWatch logs were plain text, not the JSON the
  `sso_sts_exchange_verified` / `sso_sts_audience_refused` Logs Insights queries below need to
  read a field by name at all. `iac/test/backend-startup-validation.test.ts` runs the
  synthesized container environment (every resource tier, every entry mode, with placeholders
  standing in for values only CloudFormation resolves at deploy time) through `main.py`'s real
  startup validation in a subprocess, so a fresh task's own import-time checks are proven to
  pass, not merely asserted to. See docs/DEPLOYMENT.md's `ENVIRONMENT` row for what this
  variable now means for the backend and what remains a separate, IaC-only decision.

  **Action required** if this deployment relies on `ALLOW_ADMIN_CREATION=true` alone (with no
  `ALLOW_ADMIN_CREATION_UNTIL`) to promote admins after the first one, through the
  authenticated `POST /api/mvp/admin/users`: `mvp/authz.py::admin_creation_allowed()` now
  always takes the production branch, which refuses that promotion unless
  `ALLOW_ADMIN_CREATION_UNTIL=<future-epoch>` is ALSO set -- this already matched
  docs/DEPLOYMENT.md's own documented production instructions, so no procedure changes, but a
  deployment that had been relying on the bug (the sticky boolean alone, because every
  deployment ran as `development` for this check) must now set the epoch too before promoting
  a second admin. **This does NOT affect the first admin.**
  `backend/bootstrap/seed.py::seed_bootstrap_admin` (the `STRATOCLAVE_BOOTSTRAP_ADMIN_EMAIL`
  path `docs/DEPLOYMENT.md`'s "Post-deploy: first admin" documents) has no `ENVIRONMENT`
  dependency at all and is unaffected.
- **`STRATOCLAVE_API_ENDPOINT` is required outside a local environment.** The gateway refuses
  to start without it unless `ENVIRONMENT` is `development`, `local` or `test`, and
  `/.well-known/stratoclave-config` answers 503 rather than build its URL from request headers.
  The CDK app always sets it (`entryUrl`, composed once regardless of entry mode, feeds
  `STRATOCLAVE_API_ENDPOINT` unconditionally at `iac/bin/iac.ts:680`; `iac/test/backend-deployed-flag.test.ts`
  synthesizes both entry modes and asserts the container receives it). The document is now
  `Cache-Control: no-store`, including its own 503.
- **AWS sign-in can be bound to this gateway (CLI 0.2.1).** The CLI signs
  `X-Stratoclave-Audience`, the host of the gateway URL it sends the exchange to. A request
  bound to a host that is not this gateway's own is refused unconditionally, whatever
  `STRATOCLAVE_STS_AUDIENCE_REQUIRED` is set to; with that flag on, a request carrying no
  audience at all is refused too. Off by default; turn the flag on after every CLI is upgraded
  AND every host users reach this gateway by is listed in `STRATOCLAVE_STS_AUDIENCES` (now
  sourced from CDK CONTEXT, `iac/bin/iac.ts:729` — not `process.env`, specifically so a `cdk
  deploy` run from a shell that forgot to export something does not blank out what a PREVIOUS
  deploy configured; set it by editing `iac/cdk.json`'s own "context" object, not with a
  per-invocation `-c` flag, which would be exactly as forgettable —
  `iac/test/backend-deployed-flag.test.ts` pins it) — **list every host before distributing CLI
  0.2.1**, since the foreign-host refusal does not wait for the flag. Upgrading the gateway and
  the CLI can happen in either order: a gateway that predates this feature forwards the extra
  signed header to STS unchanged and never reads it, so CLI 0.2.1 against an unupgraded gateway
  works exactly as before. Every refusal is now logged as a WARNING, `sso_sts_audience_refused`,
  with the host that was presented and the reason (docs/DEPLOYMENT.md, "Binding AWS sign-in to
  this gateway").
- **Sign-in routes are rate-limited on the identity they name TOGETHER WITH the client's own
  address, not on the identity alone.** `/login` and `/respond` key on the email in the
  request body plus the caller's address; `/sso-exchange` charges the account STS actually
  verifies the signature belongs to — never an access key id merely parsed out of an
  unverified `Authorization` string — and only AFTER `verify_and_call_sts` has proven the
  caller holds the credential. The address is load-bearing, not incidental: an
  identity-only bucket is a lever an attacker who does NOT hold the credential can still
  pull — name a victim's email from
  address after address, ten guesses each, and the victim's own sign-in attempts share that
  same bucket no matter which address they come from. Binding the address means every
  attacking address only ever spends its OWN (identity, that address) bucket. Each route
  also keeps its own per-address flood guard, at the SAME numbers this project has always
  used (`AUTH_LOGIN_RATE_LIMIT`/`AUTH_RESPOND_RATE_LIMIT` default `10/minute`,
  `SSO_EXCHANGE_RATE_LIMIT` default `20/minute`, now sourced from CDK context —
  `iac/bin/iac.ts:742` — for the same persistence reason as the audience settings above) —
  this bounds total request volume (and so DynamoDB item growth) from one address
  regardless of how many identities it tries, which the identity-plus-address bucket alone
  does not. Rate limits on AUTHENTICATED routes remain per verified user, not per client
  address, so users behind one NAT or on the private entry do not share a bucket there
  either — but a request that FAILS authentication on an authenticated route is not
  rate-limited at all (FastAPI resolves `Depends(get_current_user)`, and its failure, before
  the limiter's own wrapper runs); this is a documented gap, not a guarantee. **On the
  private entry, every client shares one address** (the internal NLB-facing one), so there
  the (identity, address) bucket is effectively per identity again: any client inside an
  accepted consumer VPC can still lock out a named user from everyone else on that same
  private entry. Size `AUTH_LOGIN_RATE_LIMIT`/`AUTH_RESPOND_RATE_LIMIT` with that in mind on
  that entry mode, and rely on Cognito's own account lockout (distributed across many
  identities, which this gateway's own per-identity bucket cannot see) for guessing spread
  across many different accounts. See docs/DEPLOYMENT.md, "Rate limits on sign-in routes".
- **`STRATOCLAVE_CLOUDFRONT_ORIGIN` now defaults to `vpc`, not `public`.** A fresh
  `STRATOCLAVE_ENTRY=cloudfront` deployment builds an internal ALB reached by CloudFront
  through a CloudFront VPC origin, with no public address at all, instead of an
  internet-facing one. An EXISTING deployment is not silently moved onto this: a bare
  `cdk deploy --all` (or `./iac/scripts/deploy-all.sh`) against a deployment whose ALB is
  still internet-facing is refused at a pre-flight check unless
  `STRATOCLAVE_CLOUDFRONT_ORIGIN` is set explicitly to one of the three-step migration
  values or to `public`, the variable that restores the previous default behaviour. See
  [`docs/DEPLOYMENT.md`, "VPC origin"](docs/DEPLOYMENT.md#vpc-origin) for the migration
  steps, the Availability Zone limitation, and what the new default does and does not
  provide.
- **The gateway refuses to start when `DEFAULT_ORG_ID` does not pass the marker value rule**
  (1 to 256 ASCII letters, digits and `:_@$#=/+,.-`, inner spaces allowed, none leading or
  trailing), and no tenant row is written with such an id. The check runs before the seed.
  Reconciliation needs `sc_tenant` on every call, which is why this stops startup rather than
  logging. The default `default-org` passes (C13.6).

### Added

- **`STRATOCLAVE_INFERENCE_REGIONS` keeps Bedrock inference inside the regions you list.**
  A comma-separated list of AWS regions (optional). Only models whose every destination lies
  inside it are offered; the gateway role's Bedrock permissions are generated from the same
  list, so AWS refuses a call outside it too; startup and failover respect it. Unset keeps
  the previous behaviour. It cannot be combined with `STRATOCLAVE_RESIDENCY`.
- **`STRATOCLAVE_ENTRY=private`: a headless entry reachable only over AWS PrivateLink.** An
  internal load balancer on 443 behind a Network Load Balancer, published as a VPC endpoint
  service that accepts only the AWS principals you list; no CloudFront, no console, no public
  address. It is a separate deployment shape, not an in-place switch from `cloudfront`; see
  docs/DEPLOYMENT.md, "Private entry (PrivateLink), headless".
- **`stratoclave setup --allow-internal-host`.** Needed to point the CLI at a private entry
  whose name ends in `.internal`, `.local` or `.localdomain`; it lifts only that check.
- **`GET /api/mvp/me/rates`** (requires `usage:read-self`) returns the billing rate table for
  the models the caller may use; `/me/usage-history` rows now carry `cost_microusd` and
  `request_id`.
- **A reviewed pricing floor for Claude Fable 5.2** under its own key, at 0.8 times the
  Fable 5.1 rate on every leg.

- **CloudFront VPC origin, replacing a shared-secret origin-verification design that never
  shipped.** `STRATOCLAVE_CLOUDFRONT_ORIGIN` (`public` | `vpc-expand` | `vpc-switch` |
  `vpc-contract` | `vpc`, default `vpc`) decides whether the ALB behind CloudFront has a
  public address. In `vpc` mode CloudFront reaches the ALB through
  `AWS::CloudFront::VpcOrigin` instead of the ALB's public DNS name, so the ALB has no
  public address and a third party's own CloudFront distribution cannot reach it directly.
  `vpc-expand`/`vpc-switch`/`vpc-contract` are three intermediate, staged steps for
  migrating an existing internet-facing deployment: `vpc-expand` adds the internal ALB and
  VPC origin alongside the existing public one, whose target-group registration and ALB
  attributes are not otherwise changed in this step; `vpc-switch` retargets the
  distribution's behaviours to the VPC origin while the public ALB stays declared as a
  rollback target; `vpc-contract` stops the frontend and backend from consuming the public
  ALB's exports while AlbStack still declares them, so the following `vpc` step can remove
  them without CloudFormation refusing an in-use export deletion; `vpc` removes the public
  ALB, its target group, and its CloudFront origin. Interruption during the migration —
  measured on a real migration (`vpc-expand` -> `vpc-switch` -> `vpc-contract` -> `vpc`,
  each its own `deploy-all.sh` run, against a live internet-facing deployment, with two
  concurrent probes throughout: an authenticated `GET /api/mvp/me` and an unauthenticated
  `GET /.well-known/stratoclave-config` roughly once a second, and back-to-back streaming
  `POST /v1/messages` calls): **zero interrupted requests and zero interrupted streams**
  across all four steps (2,294 authenticated requests, 382 unauthenticated requests, 231
  completed streams of 9-13s each, longest gap between consecutive probes 1.4s — ordinary
  jitter, not a hole). One isolated `401` (1 of 2,294) landed in the same second
  `vpc-contract`'s ECS rolling deployment finished retargeting the backend service to the
  internal target group alone; the very next probe a second later was `200`, so this did
  not compound into an outage. This measured run also caught and fixed a real bug in the
  migration guard itself — see "Fixed" below. `viewerProtocolPolicy: https-only` on the four ALB
  behaviours (previously `redirect-to-https`), and the ALB attributes
  `routing.http.drop_invalid_header_fields.enabled` and `routing.http.desync_mitigation_mode`
  (set explicitly to AWS's own default, `defensive`), apply unconditionally in every entry
  mode. See [`docs/DEPLOYMENT.md`, "VPC origin"](docs/DEPLOYMENT.md#vpc-origin).
- **`STRATOCLAVE_ENTRY=both`: CloudFront and PrivateLink on one shared internal ALB.**
  Requires the same `STRATOCLAVE_PRIVATE_*` variables as `STRATOCLAVE_ENTRY=private`.
  `STRATOCLAVE_CLOUDFRONT_ORIGIN` is forced to `vpc` in this mode. The internal ALB has its
  OWN security group, separate from the one a public ALB would use, admitting the
  CloudFront origin-facing prefix list on :80 and the internal NLB's security group on
  :443; PrivateLink traffic does not pass through CloudFront or WAF. `STRATOCLAVE_API_ENDPOINT_PRIVATE`
  is added to the task environment in this mode only; `STRATOCLAVE_STS_AUDIENCES` is set in
  every mode (read by `mvp.sso_sts.expected_audiences`), with the PrivateLink host appended
  only under `both`. See [`docs/DEPLOYMENT.md`,
  "Both"](docs/DEPLOYMENT.md#both-cloudfront-and-privatelink-together).

- **Model invocation logs can be attributed to a user and a task, on every transport
  (C13.6).** The correlation marker now carries `sc_user`, the principal's `user_id`, and
  `sc_task_tag`, the task tag the caller sent in `x-sc-task-tag`, beside `sc_tenant` and
  `sc_attempt_id`. This reverses the earlier statement that the marker carries no user
  identifier: whoever can read the invocation logs can now see calls per user, so grant read
  access to them as to per-user usage data (`docs/design/request-bodies.md`). A self-hosted
  endpoint receives the same marker as the headers `X-Stratoclave-Tenant`,
  `X-Stratoclave-User`, `X-Stratoclave-Attempt-Id` and `X-Stratoclave-Task-Tag`, which its
  operator can write to an access log. On the OpenAI-compatible surface `sc_user` and
  `sc_task_tag` are now reserved `metadata` keys: a value a caller sends under one is
  removed, and replaced when the gateway has its own value. When a caller's own keys leave no room for the full marker under Bedrock's
  16-key limit, `sc_task_tag` and then `sc_user` are left out and the attempt and tenant pair
  is still sent, as before; a caller with 15 or more keys gets no marker, as before.

- **Where request and response bodies are held, written down and checked (C12.7, issue #237).**
  `docs/design/request-bodies.md` lists the records the gateway writes to its tables and audit
  log, where a body can be found instead (Bedrock model invocation logging, an
  account-and-region setting), and what a logged record says about who sent it: the marker
  identifies the tenant and the attempt, carries no user id, and a user can still often be
  inferred from time, model and token counts. `test_usage_row_attributes_are_pinned.py` pins the usage row's attribute set,
  so an attribute added to its one writer fails a test that names it, and fails when the IaC
  adds a table the document does not name. No runtime change.

### Fixed

- **`GET /api/mvp/admin/usage-logs` with no filter answered 500.** It now answers 400 and asks
  for `tenant_id` or `user_id`; the console's Usage logs page waits for a filter before it
  queries. The table stays closed to full scans by design.
- **Model discovery's probe skipped a widened pricing leg in its rate-magnitude check,** which
  let a model whose rate card is published under only one scope verify at any cheap key.
  Every leg is compared now.
- **`/v1/chat/completions` returned `reasoning_content` as an object.** It is a string now,
  with the signature and redacted content in `reasoning_details`; the object shape made
  OpenAI-compatible routers such as vLLM Semantic Router answer 502.
- **`/v1/chat/completions` put the two cache legs at the top of `usage`** in the Anthropic
  shape on Claude-family responses. They are under `usage.prompt_tokens_details` now.
- **The OpenAI-compatible routes sent no correlation marker.** They now stamp `sc_tenant` and
  `sc_attempt_id` the same way the Converse routes do (issue #247).
- **The console's pool-mode sentence and follow-seats button** are composed in the reader's
  language, and a manual pool with no figure shows a dash rather than `$0.00`.

- **A tenant id with a character Bedrock does not accept in `requestMetadata` (such as
  `|`, or any non-ASCII) made every Converse call for that tenant fail with
  `ValidationException`.** Each marker value is now checked before it is sent and left out
  when it does not fit, so the call goes out with the other parts (C13.6).

- **Streaming calls carried no correlation marker.** `/v1/messages` and `/v1/chat/completions`
  streamed through Converse without `requestMetadata`, so their invocation-log records could
  not be matched to an attempt, a tenant or a user; only non-streaming calls carried it. The
  marker is now handed to every streaming route by the shared stream flow.

- **`bedrock-mantle` is named as unsupported, not just absent (C13.5, issue #246).**
  `docs/EVIDENCE.md`, `docs/MEASUREMENTS.md` and `docs/MEASUREMENTS.ja.md` no longer state
  a `bedrock-mantle` limitation as current. `docs/MEASUREMENTS.md` and `.ja` also carried a
  stale claim about the OpenAI-compatible routes themselves — that `requestMetadata` is
  recorded `null` there — which #247 had already corrected in `EVIDENCE.md` but not in
  these two. Comments, `models.json` and IaC prose that named `bedrock-mantle` where the
  supported surface (`bedrock-runtime`'s `/openai/v1`) was the point are renamed. The name,
  hyphenated or bare, is now banned from every `.md`/`.ts`/`.rs` file in the repository
  outside three named exceptions, and from `.py`/`.sh`/`.json`/`.txt` source under
  `backend/` and `scripts/`, pinned by new tests. The upstream AWS price-list usage-type
  strings that contain the literal word `mantle` are unchanged, pinned by a new test.
- **A tenant gets the same provisioning from either creation route (C14.36).** Both
  `POST /api/mvp/admin/tenants` and `POST /api/mvp/team-lead/tenants` now go through one
  operation. Behaviour change: a tenant created by a team lead now gets the explicit
  `shadow_vsr = true` routing default an admin-created tenant already got, and
  `STRATOCLAVE_SHADOW_VSR_NEW_TENANT_DEFAULT` opts out both routes. Existing
  team-lead tenants are not backfilled. A failed best-effort provisioning step now logs
  `tenant_provisioning_step_failed` with the step's name; the shadow default's failure
  used to log `shadow_default_provision_failed`.
- **`PATCH /api/mvp/team-lead/tenants/{id}` requires `tenants:update-own`.** The route
  renames a tenant and changes its `default_credit`, and was gated on `tenants:read-own`,
  so an API key scoped to `tenants:read-own` alone could change them. Such a key now
  gets 403 on this route; a team lead's console session is unaffected, since the
  `team_lead` role holds both. Clause C6.9 states the rule for every write route.
- **Tenant ownership has one statement, `authz.is_tenant_owner` (C6.10).** The
  team-lead routes, the team-lead limit-raise routes and the approve, reject and revoke
  services each had their own form of it, and none required the `team_lead` role: a
  user demoted out of `team_lead` while a tenant still named them passed the inner
  check. The outer permission gate refused such a user, so this was not reachable;
  every inner check now refuses too, and `GET /api/mvp/team-lead/tenants` lists no
  tenants for them. One case changes for a caller the outer gate admits: on the
  team-lead limit-raise routes, a user whose roles include `admin` but not
  `team_lead`, and whom a tenant still names as its owner, is now refused there; the
  admin limit-raise routes are unchanged.

## [1.4.0] — 2026-09-06

Found after 1.3.0 was cut, while asking what regression tests the release's own
findings deserved.

### Fixed

- **A third-party library's DEBUG output was writing provider bodies to the log.**
  `setup_logging` puts the root logger at DEBUG for any environment that is not
  `production`, and third-party loggers inherit that. botocore at DEBUG prints every
  request and response body it exchanges with DynamoDB verbatim, so a deployment running
  as `development` was writing whole rows from the users, tenants, user-tenants and
  permissions tables into a log group retained for ninety days — email addresses among
  them, which is the plaintext clause C12.4 forbids. `mask_sensitive_data` cannot reach
  it: the address sits inside a serialised body in the message position rather than in a
  field, the same blind spot that let the audit writer violate the same clause.
  `core/logging.NOISY_THIRD_PARTY_LOGGERS` now floors botocore, boto3, urllib3 and
  s3transfer at INFO in **every** environment, because a library's wire dump is not this
  gateway's logging. This closes the third-party half of C12.4's residual; the half that
  remains is this project's own writers.
- **`payload_hash` did not cover `additionalModelRequestFields`**, so two requests with
  identical messages and different thinking budgets collided on a pin recorded beside the
  charge, although they produce different output and a different charge. The field is added
  to the hash and deliberately not to the byte term, which is a bound on the input token
  count that a few dozen bytes of provider configuration would inflate without covering
  anything priced as input. The reservation bound always covered the field through
  `envelope_bytes`, so this carries no pricing change.
- **`_pipeline`'s docstring said `payload_hash` lets a retry "be verified byte-identical
  rather than merely trusted to be".** Nothing compares it, on the request path or in any
  reconciler. It is recorded, which makes a retry verifiable by whoever reads the row and
  does not by itself stop one. The docstring now says that.

### Added

- **`_converse_types.FIELD_DISPOSITION`**: every top-level request field this gateway has
  an opinion about, classified as `forwarded`, `read_by_name` or `accepted_and_unused`, and
  checked by building the payload and looking. This closes the class the release's own
  `thinking` defect belonged to: that field was named in a comment among fields "we forward
  to Bedrock" and was never sent, and a list of forwarded fields did not catch it because
  `thinking` was on such a list, in prose. Both directions are checked, so widening what
  reaches the provider means moving a field between classes rather than editing one call
  site, and a field in no class fails.

## [1.3.0] — 2026-09-06

### Fixed

- **A caller could not compute what it was charged.** The gateway bills four disjoint
  token legs and reported two. On a measured request it billed 3,538 tokens and answered
  `total_tokens: 14`, because the prompt-cache read and write legs were parsed, charged
  through `pricing.BILLABLE_LEGS`, and never put on the wire. Both Converse-backed
  transports now report `cache_read_input_tokens` and `cache_creation_input_tokens`,
  present only when the provider reported that leg and never `0` as a stand-in. Clause
  C8.4 in [`docs/design/CONTRACTS.md`](docs/design/CONTRACTS.md).
- **An unreadable provider usage block settled as a measured zero.**
  `normalized_events` read `int(usage.get("inputTokens", 0))`, so a `metadata` event with
  an absent or empty usage block produced a usage report of zero that looked measured, and
  the accumulator then marked the stream as having final usage. A billed call could settle
  at nothing and be recorded as fully observed. `usage_from_bedrock` is now the single
  constructor of a usage figure from a provider block and returns nothing rather than a
  default, so the ending goes through the unobserved path. This was a violation of clause
  C8.1.
- **`stream_options` was accepted and ignored on the Converse path**, leaving a streaming
  caller no way to compute its cost. It is now honoured: a terminal usage-only chunk at
  most once and only when the provider reported usage, `"usage": null` on the chunks
  before it, no usage chunk on an error-terminated stream, and `[DONE]` on exhaustion
  only. `stream=false` with `stream_options` is a `400` naming the parameter, which is
  what clause C13.1 requires.
- **`thinking` never reached Bedrock.** `_build_bedrock_kwargs` never sent
  `additionalModelRequestFields`, the only Converse channel those fields travel on, so a
  request enabling extended thinking was accepted and dropped in silence. An allowlist of
  `thinking`, `top_k` and `anthropic_beta` now reaches the provider, built inside the
  payload builder so the hard-ceiling survey prices what is actually sent.
- **The audit writer recorded an email address in plaintext**, against clause C12.4.
  `mask_sensitive_data` masks a field and this writer serialises its whole payload into
  the record's message, so the processor chain never saw one. The scrub now runs once over
  the serialised line, which covers all six routes an address reaches the writer — the
  four call sites plus a dict key and a value coerced by `default=str` after a tree walk.
  `actor_email` becomes `actor_email_hash`, the digest a usage row carries as
  `user_email_hash`. Clause C12.6.
- **Four documents disagreed with the code about a money flag's default.**
  `STRATOCLAVE_UNOBSERVED_HOLDS` and `STRATOCLAVE_HARD_CEILING_GATE` default on;
  `DEPLOYMENT.md`, `EVIDENCE.md`, `README.md` and clause C7.4 said otherwise, and
  `CONTRACTS.md` contradicted its own preamble. Corrected, and
  `test_documented_money_flag_defaults.py` now compares every documented default against
  the code that produces it.
- **The documented operator audit query named a field that never existed.**
  `ADMIN_GUIDE.md` selected `target_email`, so that column has always been blank. The
  query is corrected and its field list is compared against the writer's own output by a
  test.

### Added

- **Reasoning content reaches the caller.** `/v1/chat/completions` forwards it as
  `reasoning_content`, separate from `content`, on both the streaming and non-streaming
  paths. A reply that spends its whole output budget thinking previously arrived as an
  empty success with a full bill; a measured one now returns 7,881 characters that were
  being discarded. The three legs are normalised as independent conditions, since one
  delta can carry an empty `text` and a non-empty `signature` together.
- **An answer-less but billed reply is visible to the operator**, as
  `answerless_billed_reply` on both transports, carrying the resolved model id, request
  id, stop reason, output token count, whether reasoning text was present, and the block
  types seen — all as structured keys. The condition is deliberately a catch-all, because
  two distinct provider shapes produce the symptom, but a reply of nothing but tool-use
  blocks is not answer-less and does not warn.
- **A provider-side vocabulary member the gateway cannot represent is reported**, as
  `unknown_reasoning_leg`, by an explicit set difference on both transports. Clause C13.4.
- Clauses C8.5 through C8.7 state what happens to a provider call after a client
  disconnect: the gateway issues no cancellation, a client timeout bounds neither the work
  nor the charge, and the exposure is bounded by the reservation instead. C8.7 records
  that no public ledger or export schema is published.

### Changed

- `/v1/messages` does not serve extended thinking. That route renders `text` and
  `tool_use` blocks and would discard the reasoning the parameter produces, so `thinking`
  is not forwarded there rather than billed for and thrown away. `/v1/chat/completions`
  serves it. The README claimed otherwise and is corrected.
- Clause C7.4 moves from **B** to **E** — a strengthening, so it stays within 1.x.
  Clause C12.4 deliberately stays at **B**: this release fixes one writer, which closes an
  instance and not the class, and the clause's note now records both residuals, including
  third-party loggers that no sweep of this project's own writers can see.

## [1.2.0] — 2026-09-03

### Added

- **Live price feeds behind the existing source seam** (`backend/mvp/pricing_feeds/`).
  `STRATOCLAVE_PRICE_SOURCE=bedrock-live` resolves rates from
  `bedrock:ListFoundationModelAgreementOffers` — the only place every current Claude
  price and the OpenAI GPT-5.x prices are published — from the Price List API's
  `AmazonBedrock` offer for the families AWS bills directly, and from an operator
  document for self-hosted vLLM capacity, all through one `Feed` contract. Off by
  default. New IAM: two read-only price actions;
  `bedrock:CreateFoundationModelAgreement` is deliberately not granted, because the
  agreement response carries the signed token that action consumes.
- **A durable last-known-good rate snapshot** (DynamoDB, its own partition of the
  pricing-config table). A restarted task reads the last successful fetch instead of
  falling back to the bundled document, and the stored table is the UNION of what was
  known and what was just read, so a pass that lost coverage cannot erase it. Clauses
  C2.6-C2.8 in [`docs/design/CONTRACTS.md`](docs/design/CONTRACTS.md), design in
  [`docs/design/price-feeds.md`](docs/design/price-feeds.md).
- `python -m mvp.pricing_feeds.fetch [--apply] [--json] [--strict]`: fetch prices now,
  diff against the stored snapshot, optionally store it. `--strict` exits 2 when the pass
  found something a person has to act on, so it works as a deploy gate.
- **Events that make a silent price failure visible**: `price_feed_coverage_regression`
  (a key stopped being readable), `price_feed_leg_regression` (one leg of a key did, and
  is now being charged from the stored value — the shape a lapsed promotional rate takes),
  `price_feed_key_spans_prices`, `price_feed_scope_widened`,
  `price_feed_unparsed_names`, `price_feed_not_authorized`, `price_table_changed`.
- `price_model_id` on a model registry entry: the id the price APIs know a model by, for
  the case where the billed spelling differs from the invoked one.
- **`python -m mvp.reprice`**: recompute a period's charges at another rate table — a
  stored version, the current effective table, or the floor — from the per-leg token counts
  the ledger already stores, reporting as-charged against as-repriced. Read-only: the charge
  of record stands, and a correction remains a separate, idempotent adjustment event.
  Clauses C2.9 and C2.10.
- **A tenant's money ceiling is derived from one rule, and a person at it can ask for
  more.** The ceiling was a stored number with an attribute beside it saying whether the
  number followed seat count; setting a figure by hand switched that attribute and the
  ceiling then stopped following seats forever. It is now `baseline + granted`, where the
  baseline is an operator's figure when one is present and seats times a stored per-seat
  rate when it is not — clauses C14.1 through C14.14. Clearing the figure removes it
  rather than writing the seat term back, so the tenant returns to following seats.
- **A raise is a request, a decision, and a time-bounded grant that expires on its own**
  (clauses C14.15 through C14.25). One undecided request per person per tenant per UTC day
  through a row that is also the caller's idempotency anchor; the approver's authority is a
  condition check inside the transaction that moves the money, so a permission revoked
  mid-flight cancels it; a scheduled sweep revokes an expired grant and returns its
  capacity in the same transaction that takes the grant terminal. Nobody decides their own
  request.
- **The period boundary has an owner.** A tenant whose membership did not change on the
  first of the month previously had no current-period row, and the admission path read a
  missing row as "never pooled" and admitted with no ceiling at all. A scheduled pass rolls
  the row forward, the membership path still does it if it arrives first, and a missing row
  is now refused rather than read as unlimited (C14.13).
- **The refusal says what to do about itself.** A `402` names the wall that refused,
  whether that wall is raisable, and — for the raisable one — the candidates the request
  actually priced, the shortfall, and what is left of the tenant's aggregate cap, so a
  screen cannot offer an amount no approver may grant (C14.22, C14.26). A refusal that
  follows a grant expiring recently says so (C14.27).
- **Surfaces show the ceiling's composition rather than its total**, the same card for the
  operator and the team lead, a requester's own view carrying the approved amount beside
  the amount asked for, and a per-tenant grant inventory reconciled per target row
  (C14.28 through C14.30).
- **A daily reconciler compares the pool row against its sources** — seat count from
  memberships, granted capacity from the grants themselves — because an equation over the
  row alone cannot see a membership delta applied twice (C14.9).
- **A build-time check that a scheduled job's stack passes the tables its handler reads**
  (C14.32). Every repository resolves its table with a fallback naming another
  deployment's table, so an unset variable does not fail loudly; the audit walks the
  handler's call graph and the stack's synthesised environment must cover it. Its
  blind spots are stated in the clause rather than implied.
- The usage row now records `cache_read_tokens` and `cache_write_tokens` when the provider
  reported them. That row's stated purpose is that spend be re-derivable from it, and two
  legs out of four could only re-derive a request that used no prompt cache.

### Changed

- **`remaining_microusd` is signed and no longer clamped at zero**, and the clamped
  synonym that briefly sat beside it is gone rather than kept. The clamp made a tenant cut
  below its committed spend look exactly like a tenant sitting precisely at its limit;
  `over_ceiling_microusd` carries the size of the overshoot as a separate fact (C14.29).
  This is the pool and admin surface, not one of the three inference routes, so it is a
  minor change under the compatibility statement above — but a client reading that field
  must expect a negative number.
- **Request and grant `status` appear on the wire in the spelling they are stored in**
  (`PENDING`, `APPROVED`, `ACTIVE`, `REVOKE_BLOCKED`), so a value read from the API
  compares against the stored one with no translation step. These endpoints are new in
  this release, so nothing depended on the earlier lowercased projection.
- **The `sizing` attribute is gone**; the mode is derived from whether an operator's figure
  is present. Storage layout is not part of the compatibility surface, and a migration
  (`backend/migrations/pool_ceiling_migration.py`) moves existing rows onto the rule,
  dividing by the rate it seeded rather than by whatever the live environment says today
  and refusing to run where a grant is already present.
- **The pool reconciler and the grant sweep are their own stacks behind context flags**, on
  the convention every scheduled job in this repository already follows, because a Lambda
  image cannot be created against an ECR repository the same deploy has only just made.
  They are a REQUIRED second pass after the image exists, not an option:
  [`DEPLOYMENT.md`](docs/DEPLOYMENT.md) states it with the consequence rather than the
  feature name, since without them a grant never expires and a pool still vanishes on the
  first of the month.
- **`STRATOCLAVE_CODEX_ENABLED` now defaults to TRUE** (it briefly defaulted to FALSE in
  the change recorded below for 1.0.0 — see that entry for why, and why this reverses
  it). Codex does not itself gate money or safety: every request through it runs the
  same reservation/settlement pipeline and the same pool/quota walls as the Anthropic
  route. Defaulting it off did not make anything safer; it made `stratoclave codex`
  return a bare 503, for a reason nothing at deploy time mentioned, to any operator who
  deployed this gateway and never separately discovered and set an extra env var. Codex
  is one of this gateway's two supported CLIs, not an optional add-on. Set
  `STRATOCLAVE_CODEX_ENABLED=false` to opt back out (e.g. under strict residency, since
  this route's model registry pins the call to us-east-2/us-west-2 regardless of the
  deploy region).
- **The CLI's own fallback default model for `stratoclave codex`** (used only when
  neither an env var nor `~/.stratoclave/config.toml` names one — i.e. a CLI that has
  never run `stratoclave setup` against a codex-enabled deployment) **changed from
  `openai.gpt-5.4` to `openai.gpt-5.6-sol`.** The old value was codex's own upstream
  default, carried over unexamined; it is not in this gateway's model registry at all,
  so a bare `stratoclave codex` (no `--model`) on such a CLI failed immediately with
  `invalid_model`.
- **`stratoclave codex` now clarifies a non-retryable 4xx from the gateway** (a 402
  budget refusal, most concretely) instead of leaving codex's own retry loop to make it
  look like a broken connection. codex logs every failed provider call the same way
  regardless of cause, including "Reconnecting... N/5" for a request the gateway refused
  outright — the wrapper now relays codex's stderr line-for-line as before, but the
  moment it sees a terminal 4xx (anything 400-499 except 429), it also prints the
  gateway's own refusal body as prose: which wall refused, whether it can be raised, and
  the exact shortfall, none of it invented.
- **The bundled rate table now holds measured in-region list prices.** Every row was read
  from the provider's own APIs on 2026-08-31 and is pinned with its provenance in
  `tests/test_pricing_floor.py`. Notable corrections: GPT-5.6 sol was carried at
  $4.40/$22.00 per MTok and lists at $5.50/$33.00; Gemma, Nemotron and Qwen defaulted to
  the Opus tier for want of a published price and list at $0.14-$0.15 input, so they were
  over-charged by roughly 35x; the Claude tiers moved from the global rate to the
  in-region rate this gateway's `us.` profiles are actually billed at.
- **A pricing key is now one price point, not a family.** A shared key can only be
  charged at its dearest member, so `opus` covering Claude Opus 4.1 ($15/$75) and Opus 5
  ($5.50/$27.50) charged every Opus 5 request at nearly three times its rate. The registry
  splits `opus-legacy`, `sonnet-3`, `haiku-3-5` and `haiku-3` out, and a live fetch that
  finds a key whose models disagree now reports which models they are.
- **Claude Sonnet 5 has its own key at $2.20/$11.00 per MTok.** It lists BELOW Sonnet 4.5
  and 4.6 and was charged at their $3.30/$16.50 — 50% over — while it shared the `sonnet`
  key. Found by the new key-disagreement check on its first run against the real APIs,
  which is why that check reports structurally instead of only logging.
- **Cost tiers follow, because `_tier_for` derives a tier from the price rather than the
  name.** Gemma, Nemotron and Qwen move from tier 3 to tier 1, so a breaker downgrade now
  reaches the models it exists to reach.
- `default` is now priced at the dearest rate any registry entry is billed at rather than
  at the Opus tier, because Opus is no longer the ceiling.

### Fixed

- **Sign-in was broken on every deployment made through the documented path.**
  `deploy-all.sh` wrote the Cognito domain into the frontend config with a scheme the CDK
  output already carried, producing `https://https://…`.
- **A refusal reached the console as `422 Unprocessable Entity`.** The API client kept an
  error's `detail` only when it was a string and discarded it when it was an object, which
  is the shape every refusal in this codebase uses — so exceeding the approvable cap, or
  filing twice in a day, told the caller nothing.
- **The documented first-admin procedure could not work at all**: the endpoint it named
  requires an authenticated actor holding `users:create`, so it returned 401 before
  reaching the gate it documented. `DEPLOYMENT.md` now describes the path that works.
- **Two scheduled stacks imported their Lambda log group instead of creating it**, which
  fails on the first deploy of a fresh account, and the certificate scheduler was missing
  two table environment variables — one of them with no IAM grant at all.
- **The image built for the service carried no `--platform`**, silently producing an arm64
  image that Fargate surfaces only as a task exiting 255.
- **A grant list was silently truncated at 500 rows**, and the retirement drain and the
  orphan hunt both start from that list — so a tenant with more lifetime grants than that
  could be archived while a grant still bore capacity, against C14.23.
- **A rate migration could re-rate a row that had become an operator's figure** between the
  scan and the write, because the condition guarded the two figures it compared against and
  a row can acquire a figure without moving either.

## [1.1.0] — 2026-08-31

### Added

- **Exposure accounting and alarms for retained reservations.** `STRATOCLAVE_UNOBSERVED_HOLDS`
  defaults on as of 1.0.0, so retentions hold budget; until now nothing pushed the held
  amount anywhere and the first signal of an outage filling a tenant's headroom was a
  refusal for an unrelated request. The backend emits `retention_exposure` with the
  standing figures per tenant and period — when a retention is taken, when one is
  resolved, and from a sweep while any remain unresolved so the metric cannot go silent
  while the money is still held. Two alarms read it: saturation on the fraction of a pool
  that retentions hold, and staleness on the oldest unresolved one, kept separate because
  no single threshold distinguishes an incident in progress from an operator who stopped
  looking. This is the accounting `charge-loss.md` section 7 names as the precondition for
  ever releasing an unobserved hold automatically; the automatic release itself still
  needs a capped write-off budget and remains unbuilt.

## [1.0.0] — 2026-08-31

The first release that is not alpha. 290 commits since v0.2.0. The theme is that the
enforcement this gateway exists for is now what a default deployment does, and that the
money paths lose nothing on the failure routes.

### Breaking

- **The two money gates default to ON.** `STRATOCLAVE_HARD_CEILING_GATE` previously
  shipped off, so a default deployment priced admission with an estimate that the design
  document proves is not an upper bound; a request could settle above its reservation.
  `STRATOCLAVE_UNOBSERVED_HOLDS` previously shipped off, so a reservation whose provider
  call had departed but whose outcome was never observed was handed back as though the
  call were free — it is not, an abandoned Bedrock call is billed for the full
  generation. Both now default on. Set either to a falsy value to restore the previous
  behaviour; running with the ceiling gate off is the deliberate way to measure a
  refusal rate before refusing anyone. See [C1.5 and
  C8.3](docs/design/CONTRACTS.md).
- **`CODEX_ENABLED` → `STRATOCLAVE_CODEX_ENABLED`, and it now defaults to FALSE.** The
  old name is read as a deprecated alias with a warning. The previous default was
  effectively `true` because the CDK synth injected `'true'` when the operator left it
  unset, so an operator who wanted only the Anthropic route was publishing an
  OpenAI-compatible route without asking for it. A route that exposes a provider surface
  is now opted into.
- **`VLLM_ENDPOINTS` → `STRATOCLAVE_VLLM_ENDPOINTS`.** Old name read as a deprecated
  alias with a warning. No behaviour change beyond the name.
- **The OpenAI-compatible routes moved to the endpoint AWS recommends**
  (`bedrock-runtime`'s `/openai/v1`). Clients that hard-coded the previous host must
  update.
- **One object owns the end of a reservation.** The refactor that made a reservation
  reach exactly one ending changed internal seams that an out-of-tree patch may have
  depended on.

### Added

- **A hard dollar ceiling for strict-mode traffic**: the reservation is an upper bound on
  what the settle can charge, priced from a byte count rather than a token estimate, with
  the three states (`accounting`, `measured`, `shadow`, `enforced`) named and scoped per
  dimension. See [`hard-ceiling.md`](docs/design/hard-ceiling.md).
- **Unobserved provider outcomes are classified, recorded, and retained** rather than
  assumed free or assumed chargeable, with an admin surface to end a retention at the
  figure the provider's own record shows or release it when that record shows none.
- **A credit ledger with a Z3-checked no-double-post invariant** over the money
  transition model, an append-only event log, and at-most-once terminals keyed by sort
  key rather than by a mutable status.
- **Price identity**: reserve and settle price the same request with the same code over
  the same rate document, the rate version is frozen onto the reservation, and a rate
  that cannot be frozen refuses the request before the provider is called. Billable legs
  are declared in one registry, so adding a leg to the charge without adding it to the
  estimate cannot be done silently.
- **A replayable Savings Certificate**: a published money figure is reproducible from the
  artifact itself, months later, across a rate change.
- **A semantic-router seam** (`served_by="semantic-router"`, ships dark): a virtual pool
  entry names a router pool rather than a concrete model and is never the model of
  record; at settle the model that actually executed is normalised from router-replay
  evidence and charged at the ledger's snapshot price. With offline reconciliation
  joining the router's advice to billed usage.
- **A vLLM transport seam** (`served_by="vllm"`) with an operator endpoint allowlist, so
  a self-hosted GPU is a registry entry rather than a new transport.
- **A limits registry**, closing on the admission side what the billable-legs registry
  closed on the pricing side: the limit kinds are declared in one place and a test fails
  both when a declared kind has no builder and when a builder exists with no declaration.
- **A claim registry over the documents**: every guarantee-shaped sentence in the six
  covered documents is registered with the reason it is allowed to say that, and the
  reason is checked mechanically. See `contracts/claims/`.
- **Local operation against real Bedrock** on one machine, per-request timing telemetry
  that can be switched off, and load-based backend scaling in the CDK.
- **The model registry served over both transports**, with Opus 5, Fable 5, GPT-5.6,
  Grok, and Gemma entries plus token-limit controls and one-line installers.

### Fixed

- **The per-user token counter and the per-model quota no longer leak on a crash.** The
  admission transaction debits up to three counters and the hold row recorded only the
  pool amount, so a crash between reserve and settle left the per-user `credit_used`
  debited permanently — it is not period-scoped and has no TTL, so leaked debits
  accumulated until the user was locked out — and the per-model quota inflated until its
  period TTL. The hold now carries what is needed to reverse both, and the reaper's
  reclaim gives them back in the same transaction as the pool restore.
- **Retention now requires evidence that something left this process.** The exception
  classifier ends in the expensive state rather than in a guess, and the departure marker
  used to be written *because* of that classification — so an exception raised by this
  gateway's own code before the call was indistinguishable from a read timeout on a
  completed generation, and retention held a tenant's budget for a request that never
  left. Each route now announces the hand-off immediately before invoking the provider
  client, and retention requires that fact.
- **A settle that exhausted its retries no longer loses the usage it observed.** It
  records an owed-settle row and the reclaim honours it, so the ledger stops asserting a
  settled delta of zero for a request that was charged.
- **An idempotency record's presence now distinguishes "the debit committed" from "an
  attempt began"**, so a refused authorization no longer replays as authorized.
- **A charged authorization no longer 404s at its own client** in the window between the
  hold being deleted and the reserve projection landing.
- **A reservation priced below the charge is not a reservation**: the estimate priced
  three legs where settle charged four, and the missing one costs more than fresh input.
- **A refund decision is made from how far the request got**, rather than refunding on any
  exception.
- **Wire-protocol fixes**: a phantom text block in the stream prologue and a duplicated
  `content_block_stop` in the epilogue.
- **Jurisdiction-filtered default failover** for streaming, and region configuration
  extracted so a residency requirement is expressible.

### Security

- **A token claim grants nothing.** Authority comes from the store this gateway controls;
  the authorization path does not evaluate `cognito:groups` at all, checked statically so
  no branch can start honouring it by accident.
- **No AWS credential is presented to this gateway on the vouch path.** The CLI signs a
  `GetCallerIdentity` request locally and the backend forwards the signature; the request
  model has nowhere a credential could arrive.
- **A reservation HMAC** on the router seam, with a canary and a circuit breaker.

### Known gaps

Named here because they are the honest state, and in full at the bottom of
[`CONTRACTS.md`](docs/design/CONTRACTS.md).

- **Nothing drains the retention queue but a human.** The exposure is now reported and
  alarmed (saturation on the fraction of a pool that retentions hold, staleness on the
  oldest unresolved one), so a provider outage filling a tenant's headroom is visible
  rather than arriving as a refusal. Ending a retention is still manual by design:
  `charge-loss.md` section 7 requires a capped write-off budget before anything releases
  an unobserved hold automatically, and that budget does not exist.
- **The ledger's hot path pays for its atomicity.** The admission transaction is a
  multi-item `TransactWriteItems` on a hot row; single-item conditional updates and
  pool-row sharding are designed and not built.
- **The admin resolution of a retained hold reverses the counters on release but not on
  settle**, so settling a retention below its reserved amount leaves the difference on
  the token and quota counters.

## [0.2.0] — 2026-07-12

Tagged release. No changelog entry was written at the time; see the tag annotation and
the commits in `v0.1.0..v0.2.0`.

## [0.1.0] — 2026-04-26

First tagged release. See the tag annotation.

[1.4.0]: https://github.com/littlemex/stratoclave/releases/tag/v1.4.0
[1.3.0]: https://github.com/littlemex/stratoclave/releases/tag/v1.3.0
[1.2.0]: https://github.com/littlemex/stratoclave/releases/tag/v1.2.0
[1.1.0]: https://github.com/littlemex/stratoclave/releases/tag/v1.1.0
[1.0.0]: https://github.com/littlemex/stratoclave/releases/tag/v1.0.0
[0.2.0]: https://github.com/littlemex/stratoclave/releases/tag/v0.2.0
[0.1.0]: https://github.com/littlemex/stratoclave/releases/tag/v0.1.0
