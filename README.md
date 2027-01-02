<div align="center">

<img src="./docs/assets/stratomark.svg" alt="Stratoclave" width="96" height="96">

# Stratoclave

**Budget enforcement and an auditable ledger for Amazon Bedrock.<br>Model routing stays external.**

Runnable on one machine against your own Bedrock — no always-on AWS infrastructure.<br>
An AWS account with Bedrock access is still required; Bedrock usage is billed normally.

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](./LICENSE)
[![Status: 2.0](https://img.shields.io/badge/status-2.0-blue.svg)](#project-status)
[![Backend: Python 3.11](https://img.shields.io/badge/backend-Python_3.11-3776AB.svg)](./backend)
[![CLI: Rust](https://img.shields.io/badge/cli-Rust-dea584.svg)](./cli)
[![Infra: AWS CDK v2](https://img.shields.io/badge/infra-AWS_CDK_v2-FF9900.svg)](./iac)
[![API: Anthropic Messages](https://img.shields.io/badge/API-Anthropic_Messages-C1572F.svg)](#api-compatibility)
[![API: OpenAI Chat](https://img.shields.io/badge/API-OpenAI_Chat_Completions-10A37F.svg)](#api-compatibility)
[![API: OpenAI Responses](https://img.shields.io/badge/API-OpenAI_Responses-412991.svg)](#api-compatibility)

**[Project page](https://littlemex.github.io/stratoclave/?lang=en)** ([日本語](https://littlemex.github.io/stratoclave/?lang=ja)): what Stratoclave does, with screenshots of the console.

</div>

---

## Start here: what a failed Bedrock call actually costs

Bedrock does not document which failures are billed, so it was measured against
the provider's own counters. A Converse call **abandoned at a 2 s client read
timeout was billed 1,493 output tokens** while its caller received nothing;
`Invocations` counts rejections that are **not** billed, so it is not a billing
proxy; and `Config(retries={"max_attempts": 1})` is rewritten by botocore into
**two** counted invocations, with the extra charge landing on the *success* path
where no error handler can see it.

**[docs/MEASUREMENTS.md](./docs/MEASUREMENTS.md)** ([日本語](./docs/MEASUREMENTS.ja.md))
has all five findings, each with the point where its evidence stops, and a harness
that reproduces the counter measurements. It is
useful whether or not you ever run this gateway: the facts are about Bedrock and
the AWS SDK. They are also why the budget code looks the way it does — a
reservation is ended through exactly one object, at most once, and an ending with no
usage to charge asks a versioned liability table rather than assuming an error was
free.

## Overview

**Stratoclave takes on two jobs and declines a third.** It enforces the budget
before a call is made, and it records what the call cost in a way a third party
can recompute. It does *not* choose which model your request should go to — that
judgment belongs to an external router such as
[vLLM Semantic Router](https://github.com/vllm-project/semantic-router).
Stratoclave receives that decision, executes it under the current budget, and
records the outcome.

Those two jobs are what produce the three kinds of visibility described below.
The ledger's transitions carry **Z3-checked invariants showing that the modelled
reserve → settle transitions cannot double-count funds** — a proof over the
money model, not over the deployment.

**You can run the gateway application on one machine while inference goes to real
Bedrock** — no CDK, no ALB, no Fargate, no Cognito, and no always-on AWS charges.
See [Run locally with real Bedrock](#run-locally-with-real-bedrock).

---

Stratoclave is a self-hosted **inference gateway** that sits in the data path
in front of Amazon Bedrock and adds the three things raw Bedrock does not give
you on its own: **who called which model, under whose budget, and through
which identity** — enforced *before* the model is invoked, on every single
request.

It exposes three inference routes: an Anthropic `Messages API`-compatible
endpoint at `/v1/messages` (for the Anthropic SDKs, Claude Code, and Claude
Desktop Cowork), an OpenAI `Chat Completions`-compatible endpoint at
`/v1/chat/completions` (for the OpenAI SDK, on the same Bedrock converse
backend), and an OpenAI Responses API-compatible endpoint at
`/openai/v1/responses` (for the `codex` CLI, backed by the OpenAI-compatible
models on Bedrock's OpenAI-compatible endpoint, such as GPT-5.6, GPT-6 and xAI Grok 4.6). Every route enforces per-user token
quotas and optional per-tenant **dollar pool** and **per-model** budgets with
atomic DynamoDB reservations; **streaming** Bedrock calls additionally get
retry + cross-region failover with quota-driven per-model fallback (the
non-streaming Anthropic path is single-region — see the comparison table).
Every call is recorded as a structured JSON log to CloudWatch, and three
orthogonal identity paths are accepted: Amazon Cognito password, AWS identity
attestation via a Vault-style STS vouch (aws sso / saml2aws / IAM user — **not**
SAML/OIDC SSO to Stratoclave itself), and long-lived `sk-stratoclave-*` keys.

Stratoclave is deliberately AWS-native and small: a single region in your own
account, one FastAPI service on ECS Fargate, DynamoDB for all state, Cognito
for token issuance, and AWS CDK v2 for the entire topology. There is no
Postgres, no Redis, no external control plane, and no SaaS dependency.

### The narrow thing this project is for: a proven invariant on pre-flight budget enforcement

If you are embedding AI into a SaaS product, inference is a **variable cost of
goods** — AI-feature gross margins sit near ~50% versus 80–90% for classic SaaS,
and *who pays that variable cost, and how you cap it* is the whole game. That
makes per-tenant cost control not a nice-to-have but the P&L core, and it is a
distributed-systems problem: *record the billable event across a trust boundary,
exactly once, against the right tenant, non-repudiably*.

Stratoclave's differentiator is narrow, and it is a **guarantee level, not a
feature nobody else has**: it reserves a tenant dollar pool **+** per-user token
quota **+** per-model dollar quota in a **single DynamoDB `TransactWriteItems`
before the model is invoked**. There is no client bypass and no
check-then-act (TOCTOU) overspend race — an overshoot loses the conditional
write and gets a `402`. A credential broker cannot do this at all — nothing is in
the data path, so there is no request-time point to enforce at.

A general-purpose proxy *can*: as of 2026, LiteLLM ships pre-call budget
reservation (fail-closed, seven scopes, adversarial `max_tokens` clamping), so
"only we reserve before the call" is no longer true and this README no longer
claims it. What differs is where the enforcing state lives and how the
invariant is established. LiteLLM's admission counter is a `DualCache`
(in-process + Redis) with the database as an authority that catches up; whether
the ceiling holds through cache loss is not something we have verified, and we
do not assert that it fails. Stratoclave puts the admission and the money move
in the *same* authoritative store — a conditional DynamoDB transition — and
carries Z3-checked invariants over that transition model showing it cannot
double-count funds. Having a reservation and having a *machine-checked invariant*
on the model of that reservation are different guarantee levels; this project
provides the second one. This holds for the artifact as shipped, with every money
flag at its default: what those flags gate is a stronger and separate property — a
bound on what the settle can charge, and retention of a charge the gateway could not
observe — and both are stated where they are claimed. Neither the implementation nor
DynamoDB's own behaviour is inside the proof — see
[EVIDENCE.md](docs/EVIDENCE.md) for where each claim actually stands.

Mapped to the canonical five-layer AI-billing gateway, Stratoclave now ships
all five layers:

| Layer | What it is | Stratoclave |
| --- | --- | --- |
| 1. Billing gateway | Proxy all I/O; keep metering out of app code | **Shipped** — every route terminates here |
| 2. Context propagation | Carry tenant / run / budget across hops | **Shipped** — `x-sc-group-id` / `x-sc-workflow-run-id`, hard `x-sc-model-pin`, and `x-sc-task-tag` for aggregating spend under a caller-chosen label |
| 3. Budget enforcement | Two-phase authorize/capture + staged breaker | **Shipped** — atomic pre-flight reserve + settle, staged budget breaker; also exposed as an [external authorize/capture API](#external-authorizecapture-api-layer-5) |
| 4. Credit ledger | Idempotent, event-sourced balance history | **Shipped** — dedicated append-only ledger table; each money move (RESERVE/SETTLE/RELEASE/RECLAIM/LATE_SETTLE) is one event, duplicate-proof by a conditional write on its own key. RESERVE and the terminals are written in the same `TransactWriteItems` as the counter they move; the release path is two writes with the reaper as backstop, so a crash between them leaves the hold to be reclaimed rather than losing the event |
| 5. Rating + revenue recognition | Physical usage → money, cost passthrough | **Shipped** — rate frozen at reserve — and a differential flips the live rate mid-request to check the code honours the pin, not just that pinning would be sufficient — versioned rating on the ledger terminal, per-run read API + provider-cost passthrough, and a routing decision log that makes router savings *recomputable* — from the stored rows and the pinned rate table they cite, which is a narrower claim than replayable: see C2.3 in [CONTRACTS.md](./docs/design/CONTRACTS.md) |

### Routing decides; Stratoclave enforces and records

The division of labour stated at the top of this README is a **responsibility
boundary**, not a promise about anyone's failure modes. Stratoclave does not ship
a router and does not intend to: model choice, semantic classification, and
quality scoring evolve on a different clock from the correctness of a ledger, and
coupling them would drag one into the other.

The integration surface is deliberately small — a decision identifier and a
selected model in, a settled cost and an outcome back out. Concretely, an
external router's verdict is honoured under the budget, model pin, session
affinity, and provider state in force at that moment, and the decision log
records which of `honored` / `overridden` / `denied` happened.

One observation that makes this composition easy rather than negotiated: the
vLLM Semantic Router reference Envoy configuration already runs its routing
`ext_proc` with `failure_mode_allow: true` and its authorization `ext_authz` with
`false`. Read as a pattern — a routing decision that may be skipped, an
authorization that may not — that is the same asymmetry this project draws
between judgment and enforcement. It is their configuration, not a guarantee
either project makes to the other; Stratoclave's own failure behaviour is
specified in [`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md).

**What this project does not claim.** Two stores are easy to conflate here, and
they have different properties. The **ledger** is the charge of record: every event
key is written under its own condition, and the task role's IAM policy excludes
update, delete and batch-write on that table, and the code that writes the ledger
contains no such call either, so a settled charge cannot be edited or removed —
not by a compromised task, and not by a future edit that only looks harmless
(C4.3, pinned from both sides). Its money transitions carry a
machine-checked invariant that double-counting cannot occur. The **usage-log** is a
projection for reporting, and it is the store with the caveats: a hardcoded 90-day
TTL, records overwritable via `PutItem`, and no immutable long-term sink. So what
is not claimed is *archival* audit-grade — WORM export, configurable retention, and
a frozen export contract for the decision log are tracked gaps rather than shipped
properties — not that the charge itself is mutable. Separating "proven" from "not
yet built" is the point of [EVIDENCE.md](docs/EVIDENCE.md).

## Why a gateway? (what a credential broker cannot do)

There are two ways to put Claude Code / codex on Bedrock in front of an
organization. A **credential broker** (such as the AWS *Guidance for Claude
Code with Amazon Bedrock*) hands each machine short-lived STS credentials and
lets the client call Bedrock **directly** — nothing sits in the data path.
Stratoclave takes the other route: it is a **gateway** that terminates every
inference call. That single architectural choice is what unlocks the
following, none of which a broker can offer because it has no request-time
choke point:

- **Real tenants, not just users.** `admin tenant create` provisions a tenant
  as a first-class object; users are assigned into it and can be moved between
  tenants atomically (`TransactWriteItems`). A broker has only the identity the
  IdP already emits — there is no "tenant" to create, budget, or reassign.
- **Budget enforced *per request*, before the call — not after.** Every call
  reserves `max_tokens + input_estimate` with a conditional DynamoDB write
  *before* Bedrock is invoked, and refunds the unused remainder afterwards.
  Concurrent requests that would overshoot a quota lose the conditional write
  and are rejected with `402`. A broker can only check a counter at credential
  **refresh** time (≈ every hour), and its usage numbers come from client-side
  telemetry the user can simply stop sending.
- **Both Claude and codex through one control plane.** The same identity,
  budget, and audit primitives cover the Anthropic Messages API *and* the
  OpenAI Responses API (GPT-5.x via bedrock-runtime). A Bedrock credential
  broker is Anthropic-only.
- **App-layer model / capability policy.** The model allowlist, and (on the
  roadmap) per-tenant reasoning-effort and tool caps, are enforced in the
  request handler. IAM can allow or deny a *model ARN*, but it cannot express
  "this tenant may not use `reasoning.effort = xhigh`".
- **A web console for non-engineers.** Tenants, users, credit, API keys and
  usage are managed from a React admin UI, not only a CLI.

The trade-off is honest and stated up front: a gateway is a component **you**
run and secure, it sits on the availability path of every call, and it sees
prompt text. See [Non-goals and honest limitations](#non-goals-and-honest-limitations)
and [Stratoclave vs. LiteLLM vs. a credential broker](#stratoclave-vs-litellm-vs-a-credential-broker)
for where a broker is the better choice.

## Highlights

- **Anthropic-compatible endpoint.** `POST /v1/messages` and `GET /v1/models`
  accept the same payloads as `api.anthropic.com`. Point `ANTHROPIC_BASE_URL`
  at your deployment and the Anthropic SDKs, Claude Code, and Claude Desktop
  work unchanged — the response bytes are pinned against the API being emulated
  by `test_anthropic_wire_bytes.py`, so an SDK validating its own contract sees a
  conforming response rather than one that merely parses
  ([CONTRACTS.md](./docs/design/CONTRACTS.md) C13.2). Supports streaming, tool
  calling, vision (base64 images), prompt caching (`cache_control`), and
  extended thinking (`thinking`), returned as `thinking` and `redacted_thinking`
  content blocks with their signatures, so multi-turn thinking with tools works.
- **OpenAI Chat Completions endpoint.** `POST /v1/chat/completions` accepts
  the same payloads as the OpenAI Chat Completions API — point
  `OPENAI_BASE_URL` at your deployment and use the OpenAI SDKs directly.
  Supports streaming, tool calling (including streaming `tool_calls`
  chunks), system messages, and `stop` sequences. Unsupported parameters —
  `n > 1`, `logprobs`, `response_format`, `image_url` content parts, and
  `parallel_tool_calls: false` — are rejected with an explicit 400 rather
  than silently dropped, so incompatible requests fail loudly instead of
  degrading quietly. For vision, use `/v1/messages` with base64 images.
  Both endpoints route to the same backend, so model behavior, limits, and
  credit accounting are identical regardless of which API shape you use.
  Auth: set your Stratoclave API key (`sk-stratoclave-*`) as
  `OPENAI_API_KEY`. Model names use Bedrock identifiers (e.g.
  `us.anthropic.claude-sonnet-4-6`); see `GET /v1/models` for the full
  list.
- **OpenAI Responses API endpoint.** `POST /openai/v1/responses` and
  `GET /openai/v1/models` accept OpenAI Responses-API payloads and forward
  them to the OpenAI-compatible models on Amazon Bedrock's bedrock-runtime
  service — OpenAI GPT-5.6 (`gpt-5.6-sol`, `gpt-5.6-terra`), xAI Grok
  (`grok-4.6`), and others; `GET /openai/v1/models` on your own deployment is
  the authority on the current list, which turns over every few months.
  Because all of these speak the same OpenAI wire shape, adding one is a
  registry entry, not a new transport. The `stratoclave codex` CLI
  subcommand wraps the `codex` binary against this endpoint with an ephemeral
  key; the `--codex` flag on `stratoclave setup` patches `~/.codex/config.toml`
  for direct use. Controlled by the `STRATOCLAVE_CODEX_ENABLED` ECS env flag, which
  **defaults to `true`**: codex is not itself a money or safety control — a request
  through it still runs the same reservation/settlement pipeline as the Anthropic
  route — so it ships on by default like that route does. Set
  `STRATOCLAVE_CODEX_ENABLED=false` to turn it off (e.g. under strict residency,
  since this route's model registry currently pins its OpenAI models to
  `us-east-2` regardless of the deploy region).
- **OpenAI Embeddings endpoint.** `POST /v1/embeddings` on Amazon Titan Text
  Embeddings V2, under the same budgets as inference. Request shape, charging
  and the open live checks: [embeddings.md](./docs/design/embeddings.md).
- **Two-level credit governance, enforced pre-flight.** Every tenant has a
  default credit, every user can carry a per-user override, and every
  inference call — to `/v1/messages` (Anthropic), `/v1/chat/completions`
  (OpenAI Chat), or `/openai/v1/responses` (OpenAI Responses) — reserves
  tokens atomically with a conditional DynamoDB write
  *before* Bedrock is invoked (`backend/dynamo/user_tenants.py:reserve`).
  Unused credit is refunded from the real token counts on return. Because the
  reservation is a conditional `UpdateItem`, concurrent requests that would
  push a balance past its limit lose the condition and are rejected — quotas
  cannot be raced past.
- **Dollar pool budgets, priced per model.** A tenant can additionally carry a
  shared **dollar pool** for a billing period. Each request debits the caller's
  per-user tokens *and* reserves the request's cost in integer micro-USD from
  the pool in **one** `TransactWriteItems`, so neither ceiling can be raced
  past; a breach returns `402` with a `reason` distinguishing
  `personal_budget_exhausted` from `tenant_pool_exhausted`. What cannot be raced
  past is the amount the request was ADMITTED at. Whether the settled charge can
  exceed it depends on how that amount was priced: a reservation priced from a
  byte-count *bound* dominates any usage the provider can report, while the older
  estimate is a guess at the token count and a prompt that tokenises above it
  settles above its reservation. The bound gates admission by default
  (`STRATOCLAVE_HARD_CEILING_GATE`), so a tenant with a dollar pool is reserved against
  a bound rather than a guess without configuring anything; it also refuses requests it
  cannot size, and an operator who wants to measure that refusal rate on real traffic
  before refusing anyone sets the flag falsy to run in shadow — see
  [docs/design/hard-ceiling.md](docs/design/hard-ceiling.md). Cost is derived from
  an admin-editable per-model price table (`PricingConfig`), so Opus and Haiku
  spend are counted differently — all in integer micro-USD, never floating
  point. **A tenant gets a dollar pool at creation** — `seats x $200` a month by
  default (`STRATOCLAVE_SEAT_MONTHLY_USD`), following the seat count until an
  operator sets a figure of their own, and following it again when they ask it to
  (`{"follow_seats": true}`) — so the ceiling a fresh deployment enforces is
  denominated in the unit the invoice arrives in, and choosing a figure once is not
  a decision a tenant is stuck with. `STRATOCLAVE_SEAT_MONTHLY_USD` and the pool's
  own admission ceiling are process-wide environment values, not per-tenant
  configuration — every tenant on a deployment is priced from the same seat figure
  and bounded by the same maximum, so two otherwise-unrelated tenants are coupled
  through this one setting rather than independently configurable
  ([docs/design/limits.md](docs/design/limits.md) §3). The per-user token
  quota remains, at a deliberately loose ten million tokens
  (`DEFAULT_TENANT_CREDIT`), as a fairness device between a tenant's users
  rather than as a budget: a token count cannot state a cost, since one million
  tokens is $0.25 of Haiku input and $27.50 of Opus output at this repository's
  own measured prices. Which ceiling protects what, and why the units differ, is
  [docs/design/limits.md](docs/design/limits.md).
- **Infrastructure resilience — retry, cross-region failover (streaming path).**
  Streaming requests flow through an **InfraRouter** that wraps the Bedrock
  call: a `ThrottlingException` (429), `ServiceUnavailableException`, timeout,
  or empty stream **fails over to the same model in another region** (e.g.
  `us-east-1 → us-west-2`), which is a fresh throttle bucket. A **first-event
  commit** rule guarantees that once the first stream byte is sent, the target
  is locked — a mid-stream failure never silently re-runs the model or
  double-bills. `ValidationException`/`AccessDenied` are fatal and fail fast.
  Retries are invisible to the client: same SSE shape, one settle, actual
  tokens only. **Scope, stated honestly:** failover applies to the *streaming*
  paths; the **non-streaming** requests (`/v1/messages`, `/v1/chat/completions`,
  `/openai/v1/responses` — all on the shared converse core) are a single Bedrock
  call with no region failover (an error refunds and surfaces the status). The
  failover region set is **operator-configured** via
  `STRATOCLAVE_FAILOVER_REGIONS` (comma-separated). When unset, the built-in
  defaults are **filtered to the model primary region's jurisdiction**, so a
  non-US primary (e.g. `eu-west-1`) never silently fails over into another
  jurisdiction. An explicit list is honoured verbatim. For single-region **data
  residency**, set it to a same-jurisdiction list or to **`none`** (or an empty
  string) **to disable failover entirely** — then a streaming request never
  sends prompt bytes outside the primary region. The effective set is logged at
  startup as `failover_regions_effective`. See
  [docs/DEPLOYMENT.md](./docs/DEPLOYMENT.md#regional-constraints) for the full
  residency recipe.
- **Staged budget breaker.** An advisory budget check shapes routing before
  the atomic reserve: at **≤25% remaining** it caps the model tier, at **≤5%**
  it rejects with `402` before any Bedrock call. This is live today.
- **Per-model quotas + cascading model fallback.** "Use Opus until its per-model
  budget is gone, then Sonnet, then Haiku." Each model has an optional per-tenant
  (and per-user) quota, charged in the *same* atomic `TransactWriteItems` as the
  budget reserve — so a request can never race past a per-model limit. When a
  model's quota is exhausted the request cascades to the next model in the
  tenant/user chain; each candidate is priced and settled at *its own* rate, and
  the request is served by the model actually reserved. Live today across the
  Anthropic Messages, OpenAI Chat Completions, and Responses routes. A quota is
  keyed on the **model**, not on the name a client used for it: every alias and
  Bedrock id of one registry entry counts against one counter, so a cap cannot be
  dodged by respelling its subject. And because the routing config only ever
  *restricts* a request, a config the gateway cannot read is not treated as a
  tenant without restrictions — a task serves the last config it read, or fails
  closed with `503 routing_config_unavailable`.
- **Crash-resilient budget accounting.** A pooled reservation writes a sibling
  *hold* record in the same atomic write; settle and release delete it, and if
  a task is killed (OOM, deploy drain) between reserve and settle, a bounded,
  self-healing sweep on later requests reclaims the orphaned hold — with no
  reaper process, timer, or any infrastructure beyond the single DynamoDB table.
  The reclaim itself is exactly-once by conditional transaction, so a sweep racing
  a settle cannot return the same reservation twice
  ([CONTRACTS.md](./docs/design/CONTRACTS.md) C3.1, C3.2a). The reclaim covers all
  three counters the admission transaction debits, not the pool alone: the hold
  freezes the token amount and its user row, and the quota amount with the scopes it
  moved, so the reversal rides the same transaction that restores the pool
  (C3.2b, C3.2c). One dimension is not covered, and it is a gap rather than a
  qualification: the sweep runs on the reserve path, so a tenant that goes quiet for a
  month strands its hold until a scheduled reconciler picks it up (C3.3 — the
  reconciler exists for other work; registering this scan in it is the fix). It is on
  the open-items list with the change named, not with a test waiting to be written.
- **Three role RBAC, tenant-scoped.** `admin`, `team_lead`, and `user` roles
  are normalized into DynamoDB from a versioned
  [`permissions.json`](./backend/permissions.json). Team leads see only the
  tenants they own; other tenants respond 404 even by direct URL.
- **Three identity paths, one backend.** Cognito email + password, passwordless
  AWS SSO (and saml2aws, and any AWS profile) through the Vouch-by-STS flow,
  and long-lived `sk-stratoclave-*` API keys with scope narrowing and
  per-user active-key caps.
- **Claude Desktop Cowork ready.** Cowork's Gateway mode discovers the model
  list via `/v1/models` and streams through `/v1/messages`. A CloudFront
  Function guards against the `/v1/v1/...` double-prefix pitfall.
- **CDK v2, one command.** A single `./scripts/deploy-all.sh` from
  [`iac/`](./iac) provisions the VPC (with Flow Logs), DynamoDB tables, ECR
  repository, ALB, **WAFv2 WebACL (CloudFront scope)**, CloudFront + S3
  frontend, Cognito User Pool, and the Fargate service in a single AWS
  region. `cdk-nag` runs at every synth so regressions in security posture
  fail the build.
- **Defense in depth at the edge.** CloudFront terminates TLS at 1.2_2021+.
  The SPA responses carry HSTS 730 d + preload and a strict CSP via a
  CloudFront `ResponseHeadersPolicy`; the API responses carry their own
  headers from the backend middleware (HSTS 365 d, `script-src 'none'`,
  `frame-ancestors 'none'`). A managed WAFv2 WebACL applies four rules by
  default — CommonRuleSet, KnownBadInputs, IpReputation, and a per-IP
  rate-limit rule (an optional IP-allowlist rule makes five). The S3 origin
  uses **Origin Access Control** with a bucket policy scoped by both
  `aws:SourceArn` and `aws:SourceAccount`. By default the ALB is internal and
  CloudFront reaches it through API Gateway and a VPC Link
  ([API Gateway origin](./docs/DEPLOYMENT.md#api-gateway-origin-bpa-safe)).
  The Fargate task's own egress is locked to TCP/443
  and UDP/53 (`allowAllOutbound: false`).
- **Auditable by construction.** Every privileged action is emitted as a
  structured JSON log to CloudWatch, keyed by the correlation ID the backend
  injects on ingress. Emails are recorded as stable SHA-256 markers rather
  than plaintext (`core/logging.py`); a usage row stores the marker
  ([CONTRACTS.md](./docs/design/CONTRACTS.md) C12.1) and so does an audit line, by every
  route an address reaches the audit writer (C12.6). The marker is the same digest in both,
  so one actor can be matched across the audit trail and the usage ledger — which is
  pseudonymisation for log hygiene, not anonymisation, since an unsalted digest is
  confirmable by anyone holding a list of candidate addresses. **C12.4, the universal form
  of this claim, is deliberately still at level B**: only two writers are checked, nothing
  sweeps every logging call, and third-party loggers are a separate residual the clause
  names as an open item.

## For agents

A coding agent or a batch job can hold a key of its own instead of a person's
sign-in. The `stratoclave claude`, `codex` and `opencode` wrappers do this for one
subprocess: a 30-minute key, revoked when the process exits. A program that manages
its own keys uses the HTTP API. The CLI and the web console have no command for
derived keys or key dollar caps yet.

| Need | What to use |
|---|---|
| Give a subagent less than you hold | `POST /api/mvp/me/api-keys/derive` with a key that has `apikeys:derive-self` (`admin` and `team_lead` roles), created with `derivations_remaining` above zero. The child's scopes and expiry stay within the parent's, and revoking a parent also stops its descendants ([CONTRACTS.md](./docs/design/CONTRACTS.md) C6.17) |
| Limit which models a child calls | `models` on the derive request; a child can only narrow the list |
| Put a dollar limit on one job | `budget_microusd` on key creation or derive. A call over the limit gets `402` `key_budget_exhausted`. Some Responses features whose cost cannot be sized are unavailable to a capped key; see [`CHANGELOG.md`](./CHANGELOG.md) |
| Keep a leaked key from working from the internet | `"entries": ["private"]` on key creation or derive, on a deployment with a private entry ([how](./docs/DEPLOYMENT.md#connecting-a-client-through-privatelink)) |
| See what a key has spent | `GET /api/mvp/me/api-keys/by-key-id/{key_id}` |
| Learn the key's own scopes and expiry | `GET /api/mvp/me/permissions` (`key_scopes`, `key_expires_at`) |
| Replace a key without a human | `POST /api/mvp/me/api-keys/refresh`, for a key granted `apikeys:refresh-self` |

```bash
# An agent holding $STRATOCLAVE_API_KEY hands a subagent a 30-minute, $2 key
curl -sS "$STRATOCLAVE_URL/api/mvp/me/api-keys/derive" \
  -H "Authorization: Bearer $STRATOCLAVE_API_KEY" -H 'content-type: application/json' \
  -d '{"expires_in_minutes":30,"ephemeral":true,"derivations_remaining":0,
       "scopes":["messages:send"],"models":["claude-haiku-4-5"],"budget_microusd":2000000}'
```

Long agent sessions are a supported shape on `/v1/messages`: up to 100,000
messages within a 10 MiB body, extended thinking, `cache_control` marks on
mid-conversation system messages, and a keepalive while the model is silent.
Behind API Gateway, which cuts a response at 15 minutes, a stream ends with an
`error` event before the cut. A streamed request whose one available model target
is throttled is retried with back-off. A model refusal (`403`) names the model and
what would change the answer.

For callers inside AWS, `STRATOCLAVE_ENTRY=private` serves the API over AWS
PrivateLink with no CloudFront, and `both` offers the two side by side. See
[Private entry](./docs/DEPLOYMENT.md#private-entry-privatelink-headless).

## Architecture at a glance

The diagrams are small on purpose: each one shows a single step. Read them in this order:
**architecture** (the map), **request flow** (what happens to one request), **failover**
(what happens when an upstream stalls or a quota runs out), the three **money** figures
(reserve, settle, reclaim), and **Vouch-by-STS** (the auth edge). Each PNG is drawn from the
JSON spec of the same name in [`docs/diagrams/src/`](./docs/diagrams/src).

<p align="center">
  <img src="./docs/diagrams/architecture.png" alt="Architecture: your tools reach CloudFront with WAF, then an ALB, then the Stratoclave service on ECS Fargate. The service checks identity with Cognito or AWS STS, reserves and settles money in DynamoDB, and calls Amazon Bedrock (Claude, and GPT and Grok on the OpenAI-compatible endpoint) or, when enabled, a self-hosted OpenAI-compatible model." width="100%">
</p>

The Stratoclave control plane lives inside a **single AWS region of your
choice** (`STRATOCLAVE_REGION`, default `us-east-1`) in your own account. Only
the WAF stack is pinned to `us-east-1`, because AWS requires CLOUDFRONT-scope
WebACLs to live there; every other stack deploys to your chosen region. Clients
reach CloudFront for TLS termination; static paths hit S3, API paths go through
API Gateway and a VPC Link (the default origin, not drawn in the figure) to an
internal ALB fronting a Fargate service that runs at least two tasks spread
across availability zones. The backend is stateless — all mutable state lives in
DynamoDB, authenticated by either a Cognito `access_token` or a
`sk-stratoclave-*` API key.

Inference fans out to two Bedrock surfaces, and the **Bedrock model region is
independent of the deploy region** (`BEDROCK_PRIMARY_REGION`). Anthropic Messages
(`/v1/messages`) and OpenAI Chat Completions (`/v1/chat/completions`) share a
single Bedrock `converse` / `converseStream` backend against an
inference-profile allowlist — different wire shapes, one control core. OpenAI
Responses calls (`/openai/v1/responses`) are forwarded by httpx to the
bedrock-runtime service at `bedrock-runtime.{region}.amazonaws.com/openai/v1`, where the
region is per-model, taken from each model's `bedrock_region` in
[`backend/mvp/defaults/models.json`](./backend/mvp/defaults/models.json). The gateway forwards the resolved Bedrock model id (not
the client-facing alias), so both `grok-4.6` and `xai.grok-4.6` route correctly.
All Bedrock calls
originate from the single Fargate task; no second control-plane region is
deployed. When the deploy region differs from `us-east-1`, the WAF WebACL is
consumed cross-region by the CloudFront distribution via CDK
`crossRegionReferences` (a no-op when they coincide).

### One request, end to end

Every call passes through the same money-and-routing pipeline: **budget
authorize → staged breaker → model selection → infrastructure retry/failover →
settle**, wrapped around exactly one Bedrock invocation. Retries and
cross-region failover (on the streaming path; the non-streaming Anthropic call
is single-region) are invisible to the client; the reservation settles once
against actual usage, even on mid-stream disconnect. The *model selection* stage
resolves the requested model and, when a per-model quota is exhausted, cascades
down the tenant/user fallback chain — reserving and settling each candidate at
its own price and serving the model actually reserved.

**Model pinning & passthrough.** Two escape hatches from routing policy:

- **Hard pin** — send `x-sc-model-pin: <model>` and the request runs on exactly
  that model: no cascade, no chain rewrite, no breaker downgrade, no
  quota-exhaustion fallback. The pin is validated against the tenant allowlist
  (`403` if not allowed) and the route's wire protocol (`400` if unservable) —
  it is never silently substituted. Pricing and per-model quota apply at the
  pinned model's own rate. Absent header ⇒ normal routing.
- **Passthrough mode** — a tenant with no chain, no quotas, and fallback off is
  served its requested model on every request, with no fallback or downgrade
  (an allowlist may still be configured purely as a gate). This is the default
  degenerate configuration; it needs no special setup and is locked by test.

<p align="center">
  <img src="./docs/diagrams/request-flow.png" alt="One request: reserve the budget; if it does not fit, return 402 without calling a model; otherwise pick the model, call it, settle once against the reported usage, and return the response." width="100%">
</p>

The request is admitted or refused at the reserve step, before any model is called. The
settle step runs once, against the usage the model reported, including on a mid-stream
disconnect.

<p align="center">
  <img src="./docs/diagrams/failover.png" alt="Two fallbacks: on the streaming path a 429 or an empty stream in us-east-1 retries the same model in us-west-2; when a per-model quota is used up, the request cascades from Opus to Sonnet to Haiku." width="100%">
</p>

Two fallbacks are independent. A stalled region retries the same model in another region
(streaming path only; the non-streaming Anthropic call and the OpenAI-compatible endpoint
have no failover). An exhausted per-model quota moves the request down the tenant's chain,
and each candidate is reserved and settled at its own price.


For a detailed walkthrough of components, data model, and invariants, see
[`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md).

## Quick start

Two ways in: **run the gateway locally against real Bedrock** (below), or
[**deploy the full stack to AWS**](#deploy-the-full-stack-to-aws).

### Run locally with real Bedrock

**This is the shortest path to exercising the production application code against
real Bedrock.** Reserve, settle, ledger writes, the three API routes, and rating
run the same code as the deployed service, backed here by DynamoDB Local.

It does **not** reproduce managed DynamoDB behaviour (throttling, contention,
retries, durability), AWS ingress (CloudFront / ALB / TLS / Cognito), the API key
issuance and revocation lifecycle, scaling, or production operations. The ledger's
behaviour *under real contention* is specifically not exercised here, which
matters because that is the property this project cares most about.

Prerequisites:

- Docker (or any Compose-compatible runtime) and GNU Make. DynamoDB Local runs as
  a container; the gateway is built from `backend/Dockerfile`.
- An AWS account whose credentials can invoke the demo models, with **Bedrock
  model access already enabled in your region** for the Claude family. Enabling
  model access is a one-time console step and is the most common first failure.
- Working credentials on the host. For AWS SSO run `aws sso login` first; `make up`
  mounts `~/.aws` read-only into the gateway container so the same profile is used
  for Bedrock. Nothing is baked into the image.
- Ports `8080` (gateway) and `8000` (DynamoDB Local), bound to `127.0.0.1` only.
  Override them in `docker-compose.yml` if they are taken.

```bash
git clone https://github.com/littlemex/stratoclave.git
cd stratoclave

export AWS_PROFILE=your-profile   # must be allowed to invoke the demo models
export AWS_REGION=us-east-1       # must be a region where those models are enabled

make up        # DynamoDB Local + the gateway, tables created, a local API key issued
make demo      # a real Bedrock call on each of the 3 routes, read back from the ledger
make prove     # replay the Z3 invariant checks over the money model (no network)
make down      # stop and remove the local state
```

`make demo` prints, per route, the token counts the provider reported, the reserve
and settle that ran against them, and the effective model the ledger recorded —
the same read-back the deployed stack gives you. **Those calls are billed by
Bedrock at normal rates** (the demo is deliberately tiny — a handful of calls with
`max_tokens` in the single digits). The exact model ids it uses, the IAM actions
they require, and what to do when a model is not enabled are in
[`docs/LOCAL.md`](./docs/LOCAL.md).

`make prove` replays the Z3 invariant checks over the **money model**. It does not
prove the implementation, the container, or DynamoDB.

No AWS account at all? `make demo-offline` needs neither Docker nor credentials
and makes no external network calls: it folds a checked-in workload through the
shipped rating and savings code. It exercises the accounting arithmetic only — no
reserve, no settle, no ledger write, no inference.

To put a self-hosted model (Ollama, vLLM, llama.cpp) behind the local gateway from
[`docs/LOCAL.md`](./docs/LOCAL.md), see [`docs/LOCAL_MODELS.md`](./docs/LOCAL_MODELS.md).
It is off by default (`HYBRID_SERVING_ENABLED=true` turns it on), and today only the
streaming `/v1/messages` route reaches a self-hosted model.

### Deploy the full stack to AWS

Prerequisites: AWS CLI with an administrator profile, Node.js 22.22.2 or later in the 22 line ([`.nvmrc`](./.nvmrc) selects 22; the `engines` fields in `frontend/package.json` and `iac/package.json` give the exact accepted ranges), Docker,
and Bedrock model access enabled for the Claude family in your region.

One-line install. The AWS account id is derived from your current credentials
(`aws sts get-caller-identity`), so the admin email is the only required input:

```bash
# Keep this value: every later deploy needs the same one.
export STRATOCLAVE_ORIGIN_VERIFY_SECRET=$(openssl rand -hex 32)
curl -fsSL https://raw.githubusercontent.com/littlemex/stratoclave/main/scripts/install-infra.sh \
  | STRATOCLAVE_ADMIN_EMAIL=admin@example.com bash
```

This clones, deploys all stacks, builds and pushes the backend image, bootstraps
the first admin, and prints the CloudFront URL. Override the region/prefix with
`STRATOCLAVE_REGION` / `STRATOCLAVE_PREFIX`. Or run the steps manually:

```bash
# Clone
git clone https://github.com/littlemex/stratoclave.git
cd stratoclave

# Set your profile / region / deployment prefix. The body stacks deploy to
# STRATOCLAVE_REGION (default us-east-1); the WAF stack is always us-east-1.
# For a non-us-east-1 deploy you must also set BEDROCK_PRIMARY_REGION and
# `cdk bootstrap` both regions — see "Regional constraints" in docs/DEPLOYMENT.md.
export AWS_PROFILE=your-admin-profile
export STRATOCLAVE_REGION=us-east-1
export AWS_DEFAULT_REGION=us-east-1
export CDK_DEFAULT_REGION=us-east-1
export CDK_DEFAULT_ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
export STRATOCLAVE_PREFIX=stratoclave
# Required by the default API Gateway origin. Store it and reuse it on every deploy.
export STRATOCLAVE_ORIGIN_VERIFY_SECRET=$(openssl rand -hex 32)

# One-shot deploy: network (+ Flow Logs), DynamoDB, ECR, ALB, WAF,
# CloudFront (OAC), Cognito, Fargate. cdk-nag runs during synth.
cd iac
npm install
./scripts/deploy-all.sh
```

The script prints the CloudFront URL at the end — hand that URL to your CLI
users. The first admin user is seeded by a bootstrap script in
[`iac/scripts/`](./iac/scripts); see [`docs/DEPLOYMENT.md`](./docs/DEPLOYMENT.md)
for day-2 operations.

### Use it from the CLI

One-line install. Given only the deployment URL, this builds the CLI, installs
it as both `stratoclave` and the short alias `sclv`, adds it to your PATH, and
runs `setup` (so the default models come from the deployment):

```bash
curl -fsSL https://raw.githubusercontent.com/littlemex/stratoclave/main/scripts/install-cli.sh \
  | STRATOCLAVE_URL=https://d111111abcdef8.cloudfront.net bash
```

Then open a new shell (or `source ~/.zshrc`) and sign in with `sclv auth login`.
Or build and configure manually:

```bash
# Build the Rust CLI (or use the one-line installer above)
cd cli
cargo build --release
export PATH="$PWD/target/release:$PATH"

# Bootstrap config from /.well-known/stratoclave-config
stratoclave setup https://d111111abcdef8.cloudfront.net

# (Optional) Also patch ~/.codex/config.toml for direct codex use
stratoclave setup https://d111111abcdef8.cloudfront.net --codex

# Sign in (pick one path)
stratoclave auth login --email you@example.com               # Cognito password
stratoclave auth sso   --profile your-aws-sso-profile        # AWS SSO / saml2aws

# Run Claude Code through Stratoclave (claude-code must be installed separately)
stratoclave claude -- "Summarize this repository in one sentence"

# Run OpenAI codex through Stratoclave (codex must be installed separately).
# Mints a short-lived responses:send-only key; ~/.codex/config.toml is untouched.
# `--model` is optional: omitting it uses the deployment's advertised default.
stratoclave codex -- "Summarize this repository in one sentence"

# Run opencode (sst/opencode) through Stratoclave (opencode must be installed
# separately, e.g. `npm i -g opencode-ai`). Mints a key scoped to BOTH
# messages:send and responses:send, because opencode can switch between a
# Claude and an OpenAI model in the same session; the generated config is
# injected via OPENCODE_CONFIG_CONTENT and never touches opencode.json.
stratoclave opencode -- run "Summarize this repository in one sentence"

# Open the web console in a pre-authenticated tab
stratoclave ui open
```

### Use it from the Anthropic SDK

```python
import anthropic

client = anthropic.Anthropic(
    base_url="https://d111111abcdef8.cloudfront.net",
    api_key="sk-stratoclave-xxxxxxxx...",  # issue via CLI or web console
)
resp = client.messages.create(
    model="claude-sonnet-4-6",
    max_tokens=1024,
    messages=[{"role": "user", "content": "Hello"}],
)
print(resp.content[0].text)
```

### Use it from the OpenAI SDK / codex

```python
import openai

client = openai.OpenAI(
    base_url="https://d111111abcdef8.cloudfront.net/openai/v1",
    api_key="sk-stratoclave-xxxxxxxx...",  # issue via CLI or web console
)
resp = client.responses.create(
    model="openai.gpt-5.6-sol",
    input="Hello",
)
print(resp.output_text)
```

The `responses:send` scope is required; all three roles (`admin`, `team_lead`,
`user`) carry it by default. GPT-5.6 and xAI Grok are served via
the OpenAI-compatible endpoint on bedrock-runtime and gated by the `STRATOCLAVE_CODEX_ENABLED` feature flag on the
ECS task. The default codex model is `openai.gpt-5.6-sol` (override per call with
`--model`, or per deployment with the `DEFAULT_CODEX_MODEL` env). See
[`docs/CODEX_GUIDE.md`](./docs/CODEX_GUIDE.md) for the full codex setup.

For a complete walkthrough including the web console, administrative
workflows, Cowork configuration, and codex setup, see
[`docs/GETTING_STARTED.md`](./docs/GETTING_STARTED.md).

## How it works

### Vouch by STS (passwordless login)

Stratoclave's SSO flow does not parse AWS credentials and never holds an IdP
refresh token. It is the same pattern
[HashiCorp Vault has used for a decade](https://developer.hashicorp.com/vault/docs/auth/aws)
in its AWS `iam` auth method: the client signs
`sts:GetCallerIdentity`, the backend replays the signed request to STS, and
the backend trusts only the `Arn` / `UserId` / `Account` that STS returns.

<p align="center">
  <img src="./docs/diagrams/vouch-by-sts.png" alt="Vouch-by-STS: the CLI signs GetCallerIdentity; the gateway checks the request shape and forwards it unchanged to AWS STS; STS checks the signature and returns the Arn; the gateway checks the account and role and issues an access token." width="100%">
</p>

This is what makes the SSO path identity-provider agnostic. Anything that
populates `~/.aws/credentials` works the same way: `aws sso login`,
`saml2aws login`, Entra ID / Okta / ADFS SAML federation, a regular IAM user
with long-lived keys (default DENY unless explicitly allowed per trusted
account), and so on. EC2 instance profiles are rejected by default because
they cannot be attributed to a single human.

A signed `GetCallerIdentity` says who signed it, not whether the credential was
narrowed with `sts:GetScopedCredentials` before it was handed to a coding agent:
IAM cannot deny that call. With temporary credentials, CLI 0.2.2 also signs a
scope probe, a `GetScopedCredentials` request STS answers with a malformed-policy
error for the user's own session and with access denied for one scoped down
without that action, issuing nothing in both cases. The gateway signs in only the
first (`STRATOCLAVE_STS_SCOPE_PROBE_REQUIRED`, on by default).
[docs/DEPLOYMENT.md](./docs/DEPLOYMENT.md#refusing-credentials-scoped-down-for-a-tool)
covers the permission it needs, the canary that checks STS still answers this way,
and the scopes it does not detect.

Because Stratoclave never stores an IdP refresh token, a full backend
compromise cannot pivot into the customer's IAM Identity Center or SAML IdP.
The worst-case blast radius is bounded to Stratoclave's own resources —
Bedrock overspend, DynamoDB tampering, impersonation within this deployment.
See [`SECURITY.md`](./SECURITY.md) and the *Security considerations* section
of [`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md) for the full threat
model.

### Credit reservation

Concurrent requests that would overshoot a quota cannot race. Both
inference routes share the same reservation pipeline (`backend/mvp/_pipeline.py`):
the request reserves `max_tokens + input_estimate` with a conditional
`UpdateItem` on `UserTenants`, invokes the upstream service (Bedrock
`converse` for `/v1/messages`, bedrock-runtime Responses for
`/openai/v1/responses`), then refunds the difference from the real token
counts. `UsageLogs` always records the actual spend, not the reservation.

The OpenAI Responses route applies a reasoning-effort multiplier to the
upfront reservation (1× / 2× / 4× / 8× for `low` / `medium` / `high` /
`xhigh`) because reasoning traces can emit far more output tokens than
`max_output_tokens` alone implies. The minimum reservation is 8 192 tokens
per request regardless of multiplier.

The money moves in three steps. Each figure below is one of them.

**1. Reserve.** With a dollar pool set, one `TransactWriteItems` adds the reservation `R` to
the user's counter, takes it from the pool headroom (and from the per-model quota when one is set), appends a `RESERVE` ledger event, and
writes a hold row with an expiry. Every write carries its own condition, so if any one fails
nothing is written and the caller gets `402` before a model is called.

<p align="center">
  <img src="./docs/diagrams/reserve.png" alt="Reserve: the request's reservation R goes into one TransactWriteItems that checks the user quota, the pool headroom, appends a RESERVE ledger event and writes a hold row; if all four hold the model is called, if any fails the caller gets 402 and nothing is written." width="100%">
</p>

**2. Settle.** When the model reports usage, one transaction releases `R`, charges the actual
cost, appends a `SETTLE` event and deletes the hold. The usage log gets one row. A second
settle for the same reservation loses its conditional write.

<p align="center">
  <img src="./docs/diagrams/settle.png" alt="Settle: the model's reported tokens go into one transaction that releases R, charges the actual cost, appends a SETTLE ledger event and deletes the hold row; the usage log gets one row, and a second settle is refused." width="100%">
</p>

**3. Reclaim.** If the process dies between reserve and settle, its hold row stays behind. A
later pooled request sweeps expired holds and returns the headroom in one conditional
transaction, so a hold is reclaimed at most once.

<p align="center">
  <img src="./docs/diagrams/reclaim.png" alt="Reclaim: a process dies after reserve, its hold row stays behind, a later request sweeps the expired hold, and a RECLAIM returns the headroom exactly once." width="100%">
</p>

The credit model, role matrix, and the underlying DynamoDB tables are
documented in [`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md) and
[`docs/ADMIN_GUIDE.md`](./docs/ADMIN_GUIDE.md).

### Dollar pool budgets and crash-safe accounting

When a tenant has a **dollar pool** for the current period, the same
reservation additionally reserves the request's cost — priced from the
per-model `PricingConfig` table — as integer **micro-USD** (1 USD =
1 000 000 micro-USD; never a float, and cost is rounded *up* so a request is
never under-charged). The per-user token debit and the pool debit are one
`TransactWriteItems`: either both commit or neither does, so under concurrency
a tenant can no more overshoot its dollar pool than a user can overshoot their
token balance. On settle, the reserved amount is released and the *actual*
cost — including cache-read/write tokens — is recorded to `pool_settled`.

Because a reservation is money held before the model call, a process killed
between reserve and settle (OOM, deploy drain) would otherwise strand that
amount forever. To prevent that **without adding any infrastructure**, each
reservation writes a sibling *hold* row in the same atomic write, carrying its
amount and an expiry encoded in the sort key. Settle and release delete the
hold in the same transaction that adjusts the pool. A killed request leaves its
hold behind; later pooled requests run a small, bounded **sweep** that reclaims
expired holds — decrement and delete in one conditional transaction, so a hold
is reclaimed at most once and concurrent sweepers cannot double-credit the pool:
the loser's transaction cancels. There is no reaper process, no timer, and no
store beyond the single `TenantBudgets` table. The counter can still be driven
negative one way: an operator deleting and recreating a period's pool row while a
reservation is in flight, because a hold does not name the incarnation of the row
it debited ([CONTRACTS.md](./docs/design/CONTRACTS.md) C3.1).

Set a pool with `stratoclave admin tenant pool-budget set` or the web console;
the `TenantBudgets` schema and the reclaim invariants are documented in
[`docs/ADMIN_GUIDE.md`](./docs/ADMIN_GUIDE.md) and
[`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md).

### External authorize/capture API (Layer 5)

The same atomic reserve that gates an LLM request is also exposed as a
**two-phase external charge** so a tenant can hold budget for a *non-LLM*
action — a batch job, a third-party API call, any billable unit — and settle it
later from its own workflow:

```
POST /api/mvp/billing/authorize          # hold $X (Idempotency-Key required)
POST /api/mvp/billing/authorizations/{id}/capture   # settle the actual amount (≤ authorized)
POST /api/mvp/billing/authorizations/{id}/void      # release without charge
GET  /api/mvp/billing/authorizations/{id}           # authorized | captured | voided | expired
```

The design rule is that **the money logic is not forked**: capture reuses the
exact settle path an inline request uses, and void reuses the exact release
path — only the reservation context's *construction* differs (rehydrated from
the credit ledger across two HTTP calls, rather than held in memory within
one). So on the transactional reserve path the ledger's "exactly one terminal per
hold" mutual exclusion and the frozen-rating guarantees carry over unchanged,
and the only genuinely new money code is one idempotency record and the
rehydrate. Under `STRATOCLAVE_RESERVE_PROTOCOL=pending` they do not yet carry
over: one replay path reads the intent's presence rather than the pool marker,
so a refused authorize can replay as authorized
([CONTRACTS.md](./docs/design/CONTRACTS.md) C5.4).

- **`authorization_id`** is an opaque token that self-describes its hold. It is
  addressing, not authorization — every ledger read is scoped to the
  authenticated tenant's partition, so a token can only ever reach the caller's
  own holds, and only holds this API itself created (an inline LLM hold's token
  is rejected). Idempotent authorize is enforced by an idempotency record
  written in the same transaction as the reserve, with a request fingerprint so
  reusing a key for a *different* body is a `422`, never a silent wrong replay.
- **Capture idempotency** is the ledger's single-terminal exclusion: a second
  capture, a capture-vs-void, or a capture racing the orphan-hold reaper all
  resolve deterministically (`200` replay / `409` / `410`). An expired
  (reaper-reclaimed) hold returns `410` and is deliberately **not** late-billed
  — an external capture window is unbounded, so late-billing a reclaimed hold
  could break the budget invariant.
- **The key identifies the operation, byte for byte.** The idempotency record is
  addressed by a digest of the raw `Idempotency-Key`, so two different keys are two
  different operations: an earlier version sanitised the key into a sort key, which
  merged `invoice/a` and `invoice?a` onto one record — the second authorize then
  either replayed the first, reporting success for an amount that was never held, or
  was refused as a reused key. A retry that crosses the billing period boundary
  still finds its original record (the read falls back one period, which the
  authorization's own 24-hour ceiling makes sufficient).
- **The write verbs are rate-limited per signed-in caller** (`authorize` / `capture` /
  `void`; `BILLING_WRITE_RATE_LIMIT`, default `60/minute`, backed by the same
  DynamoDB fixed-window limiter as the auth endpoints). Unlike an inline request
  these calls do no Bedrock work, so an un-capped `authorize → void` loop — even
  an accidental one from a buggy client that re-mints its `Idempotency-Key` each
  time — could saturate the single tenant-budget row's optimistic-concurrency
  retries and starve other users' inference in the same tenant. The cap bounds
  that contention while staying generous for legitimate programmatic use; the
  read-only `GET` is not capped.

The web console surfaces authorization status read-only (an `external` badge);
issuing authorize/capture stays programmatic (API/CLI:
`stratoclave billing authorize | capture | void | get`), since a money mutation
from a human form is a typo risk.

## API compatibility

| Endpoint                               | Behavior                                                            |
|----------------------------------------|---------------------------------------------------------------------|
| `POST /v1/messages`                    | Anthropic `Messages API` payload; translated to Bedrock `converse` / `converseStream`. Tools, vision (base64), prompt caching, extended thinking (`thinking` / `redacted_thinking` blocks). Requires the `messages:send` scope. |
| `POST /v1/chat/completions`            | OpenAI `Chat Completions` payload on the **same** Bedrock converse backend. Streaming + tool calls. Unsupported params (`n>1`, `logprobs`, `response_format`, `image_url`) rejected with `400`, never silently dropped. Requires the `messages:send` scope. |
| `GET  /v1/models`                      | Returns the Claude-family inference profiles mapped by the backend. |
| `POST /openai/v1/responses`            | OpenAI Responses API payload; forwarded to `bedrock-runtime.{region}.amazonaws.com/openai/v1`. Requires the `responses:send` scope. Gated by the `STRATOCLAVE_CODEX_ENABLED` ECS env flag. |
| `GET  /openai/v1/models`               | Returns OpenAI-family entries from the model registry, in the OpenAI `/v1/models` shape. Requires the `responses:send` scope. |
| `GET  /.well-known/stratoclave-config` | Unauthenticated discovery document; drives `stratoclave setup`.    |
| `POST /api/mvp/auth/sso-exchange`      | Vouch-by-STS entry point for CLI SSO login.                         |
| `POST /api/mvp/me/api-keys/derive`     | A key mints a narrower child key. See [For agents](#for-agents). Requires `apikeys:derive-self`. |
| `GET  /api/mvp/me/api-keys/by-key-id/{key_id}` | One key's scopes, expiry, dollar cap and the amount charged to it. |
| `GET  /api/mvp/me/billing/runs/{run_id}` | The caller's own per-run charge breakdown (frozen rating from the credit ledger; **no** provider cost / margin — redacted by response type). Requires `usage:read-self`. |
| `POST /api/mvp/billing/authorize`      | [External authorize](#external-authorizecapture-api-layer-5): reserve a fixed micro-USD amount from the tenant pool for a non-LLM action. `Idempotency-Key` header required. Requires `billing:write`. |
| `POST /api/mvp/billing/authorizations/{id}/{capture,void}` | Capture (settle, ≤ authorized) or void (release) an open authorization. Requires `billing:write`. |
| `GET  /api/mvp/billing/authorizations/{id}` | Authorization status (authorized / captured / voided / expired). Requires `billing:read`. |
| `/api/mvp/admin/*`                     | Admin and team-lead operations (user, tenant, credit, usage, trusted accounts, invites). |
| `/api/mvp/team-lead/*`                 | A team lead's operations on the tenants they own (members, credit, pool budget, usage, limit raises). |

The shipped registry, [`backend/mvp/defaults/models.json`](./backend/mvp/defaults/models.json),
covers the Claude family, NVIDIA Nemotron Super 3, Qwen3 Next 80B and Amazon Ergo 1.0
via Bedrock `converse`, and the OpenAI GPT-5.6, GPT-6 and later models and xAI Grok 4.6 via
the bedrock-runtime Responses API. Some entries need an entitlement grant before a tenant can call them. Another Bedrock model that speaks `converse` or the Responses API is
added at runtime once an admin discovers, prices and promotes it. Any model outside the registry is rejected with HTTP 400.

## Stratoclave vs. LiteLLM vs. a credential broker

Three different answers to "let my org use Claude/codex on Bedrock safely".
A **credential broker** (e.g. the AWS *Guidance for Claude Code with Amazon
Bedrock*) is not a proxy at all — it federates identities to short-lived STS
credentials and the client calls Bedrock directly. **LiteLLM** is a
general-purpose proxy across 100+ providers. **Stratoclave** is a focused,
AWS-native gateway that trades breadth for depth of per-tenant control.

> For **how far each differentiating claim below is actually verified today**
> (formal proof / gateway-live / direct baseline / moto·in-process / unverified),
> with commit SHAs and the exact limits of every measurement, see the reach-map:
> [`docs/EVIDENCE.md`](./docs/EVIDENCE.md).

| Dimension | Stratoclave | LiteLLM Proxy | AWS credential broker |
|---|---|---|---|
| Sits in the data path? | **Yes** (gateway) | **Yes** (gateway) | **No** (client → Bedrock direct) |
| Providers | Amazon Bedrock — Claude (incl. Opus 5 / Fable 5), NVIDIA Nemotron Super 3, Qwen3 Next 80B and Amazon Ergo 1.0 via `converse`; OpenAI GPT-5.6 and GPT-6 models and xAI Grok 4.6 via the OpenAI-compatible endpoint on bedrock-runtime; other Bedrock models that speak `converse` or the Responses API, once an admin discovers, prices and promotes them **+ a `served_by="vllm"` transport seam that binds a self-hosted GPU / any OpenAI-compatible endpoint to the same reserve/rating/settle ledger** (ships dark). **Still fewer providers than LiteLLM — a breadth loss today**, and a deliberate trade: breadth is capped by what Stratoclave can *execute and bill first-party*. The planned vLLM Semantic Router delegation (dark, unwired) improves *which* model is chosen *within* that set — it does not widen the set | **100+** (OpenAI, Anthropic, Bedrock, Vertex, Azure, Gemini, …) — clear breadth win | Amazon Bedrock, Anthropic models only |
| API surfaces | Anthropic Messages **+ OpenAI Chat Completions** (shared converse core) + OpenAI Responses | OpenAI Chat/Responses/Embeddings across providers | Native Anthropic Messages only |
| Tenants as a managed object | **Yes** — create / assign / reassign as a first-class object (reassignment is a `TransactWriteItems`) | Teams / orgs (global/team/user/key budgets) | **No** — only the IdP identity |
| Budget: bypass-proof? | **No client bypass** *and* **no overspend race** — pool + per-user tokens + per-model quota reserved pre-flight in one `TransactWriteItems` (optimistic snapshot lock; overshoot loses the write → `402`). **Hard at admission**, and that is the claim: no request is admitted past the limit — the limit on the amount the request is admitted AT. Whether the settled charge stays under that amount depends on how it was priced: a byte-count bound dominates any usage the provider can report, the older token estimate does not, and the bound gates admission only where `STRATOCLAVE_HARD_CEILING_GATE` is on. It is also not a hard bound on the *bill*, because an outcome the gateway cannot observe — a read timeout, a killed process — is one the gateway cannot price. Those are now classified rather than assumed unbilled (`mvp/provider_outcome.py`), and `STRATOCLAVE_UNOBSERVED_HOLDS` **defaults on**, so such an outcome KEEPS its reservation rather than handing the budget back as though the call were free. An operator can set that flag falsy to get the weaker behaviour back. See the crash-safe row below. | **No client bypass**, and **pre-call reservation is shipped** — `litellm/proxy/spend_tracking/budget_reservation.py` (first committed 2026-04-30) reserves before the call, fails closed when the reservation cannot be written, clamps adversarial `max_tokens`, and covers seven scopes. The admission counter is a `DualCache` (in-process + Redis) with the DB as an authority that catches up; the code documents recovery paths for Redis restart / cross-pod reset. **We have not tested whether the ceiling holds through cache loss, and we do not claim it fails.** The honest difference is the guarantee level, not the presence of a reservation. Verify against the version you deploy | **Soft** — enforcement lives in IAM/SCP (model-ARN allow/deny); the dollar/usage counter is telemetry-based (checked at STS refresh, ~1 h), so it caps identity/model access, not spend at request time |
| Budget granularity | Dollar pool **+** per-user token **+** per-model micro-USD quota, priced per model | Per key/user/team `max_budget`, rpm/tpm | Per-user/team counter |
| Rate basis (and what a failed price fetch does) | **Provider-read, downward-only**: a rate resolves `admin override` > a live fetch of AWS's own price APIs (`bedrock:ListFoundationModelAgreementOffers` + the Price List API, per region, four legs) > a digest-versioned snapshot in DynamoDB > the bundled **measured floor** (whose exceptions are declared in the document's own `notes`) — and **absence never lowers a price**: every feed failure, from a permission error to a renamed field, falls through to the rung below rather than charging less. `mvp.reprice` re-prices a past period against the frozen version a charge was rated under, but **reports the difference, it does not correct the ledger**. Feeds are **opt-in** (a floor-only deployment is valid), and a rate holds one price per leg, so a long-context band is not charged | Runtime fetch of **`model_prices_and_context_window.json` from LiteLLM's own repo** — retried, integrity-checked (non-empty, no large shrink against the bundled backup, which is the fallback; `LITELLM_LOCAL_MODEL_COST_MAP=True` pins local), and overridable per deployment via `input_cost_per_token`. A **community-maintained map keyed by model name**, shipped and updated with the project — which is also how it covers every provider LiteLLM routes to, something a per-provider API read does not give | **The broker needs no request-time price at all**: its quota is a token count checked at the credential layer, from client-emitted telemetry rather than AWS-metered cost (per its guidance README), and the dollars arrive **post-facto from the bill** — per-IAM-principal via CUR 2.0 in Cost Explorer. Exact and AWS-authoritative, but never pre-flight |
| Crash-safe budget accounting | **The reservations, yes; the charge, no** — a killed request's reservations self-heal via an *inline lazy* sweep on the reserve path (no separate reaper): the pool amount, and the per-user token and per-model quota counters, whose amounts and subjects the hold freezes at reserve time so the reclaim can reverse all three in the transaction that restores the pool. What can still leave the ledger is the spend the provider billed (see [CONTRACTS.md](./docs/design/CONTRACTS.md) C3.2b, C3.2c and C3.5). Not instant: reclaim happens on the next reserve (≥ a 1800s TTL floor before a hold is sweep-eligible), so an idle tenant with no further traffic reclaims late, and a burst of crashes drains a few holds per reserve. **The reclaim records `actual = 0`, which asserts the provider charged nothing — and that assertion is measurably false for a request that died after its bytes left.** Measured on real Bedrock: a Converse call abandoned at a 2 s client read timeout was billed 1,493 output tokens while its caller received nothing. The reclaim therefore returns budget the account may have spent. Every reclaim now records whether the hold backed a provider call, so the size of that exposure is derivable from the ledger; holding it instead of returning it is not yet built | Durable via its Postgres/Redis (more ops, but a real datastore) | N/A (no server-side reservation) |
| Resilience / routing | **Streaming:** retry + cross-region failover, first-event commit, staged breaker, and per-model fallback driven by the *same atomic budget reservation* (LiteLLM has budget-aware routing too; the distinctive part is the cascade being inside the pre-flight reserve). **Non-streaming: single-region, no failover** | Retries, fallbacks, latency/usage load-balancing, cooldowns — on **all** paths, across deployments *and* providers; battle-tested | None (client calls Bedrock; Bedrock CRIS only) |
| OpenAI codex on Bedrock | **Yes** — `stratoclave codex`, under the *same* budget/quota transaction (`responses:send` scope) | Via generic OpenAI routing (not budget-integrated the same way) | **No** |
| opencode (sst/opencode) | **Yes** — `stratoclave opencode`; a session can switch between Claude and OpenAI models, both under the budget/quota transaction (key scoped to `messages:send` + `responses:send`) | Via generic provider config (not budget-integrated the same way) | **No** |
| Per-request attribution / model pin | **Yes** — `x-sc-group-id` / `x-sc-workflow-run-id` correlation + hard `x-sc-model-pin`, on wrappers *and* pipe/chat; surfaced in usage as requested-vs-effective model | Tags/metadata + routing model choice | No (no request-time hook) |
| Model / capability policy | App-layer allowlist + per-tenant/user fallback chains (+ effort/tool caps on roadmap) | Per-key model list | IAM model-ARN allow/deny only |
| Identity (OSS, no paywall) | Cognito email/password + **Vouch-by-STS** (aws sso / saml2aws / IAM user): your existing AWS SSO / IdP federation authenticates the user, in the **OSS** build — AWS *identity attestation*, not a SAML assertion terminated by Stratoclave, but it does satisfy "only IdP-authenticated users may call". Plus `sk-stratoclave-*` keys | **SAML/OIDC SSO is Enterprise (paid)** — the OSS proxy has no SSO, only API keys | **Native OIDC/SAML federation**, free (this is the broker's core job) |
| Audit | **Structured JSON to CloudWatch** (correlation-id keyed, PII-hashed; queryable via Logs Insights) — not yet an immutable, purpose-built audit store (dedicated table on the roadmap) | Commercial tier: dedicated audit logs | **CloudTrail + Bedrock invocation logging** — AWS-native, tamper-evident, compliance-grade (every InvokeModel is recorded by the platform; strong for regulated audits) |
| State / ops footprint | **DynamoDB only** (serverless, pay-per-request), multi-task Fargate across AZs, **no Postgres, no Redis** | Stateless routing needs no DB, but **the budget / virtual-key / team features compared here require Postgres** (Redis recommended) | No data-path infra (just optional OTEL + quota Lambda) |
| Admin surface | **React web console** (tenants, users, credit, keys w/ revoke, routing config, read-only pricing) + CLI | Web UI + CLI | CLI (`ccwb`) |
| Fleet distribution (MDM, Claude Desktop) | Not built-in | Not built-in | **Yes** — MDM (Jamf/Intune/GPO), bootstrap server |
| Data residency / GovCloud | **Deploy region is operator-chosen** (`STRATOCLAVE_REGION`; only the CLOUDFRONT-scope WAF is pinned to us-east-1). **Bedrock model region is independent** (`BEDROCK_PRIMARY_REGION`). Streaming failover is configurable (`STRATOCLAVE_FAILOVER_REGIONS`), and the default set is jurisdiction-filtered so a non-US primary never back-doors to the US. `STRATOCLAVE_RESIDENCY=strict` fails the synth if any Bedrock call region (model + failover + codex) leaves the deploy region, or if the model is a geo inference profile. **aws partition only** (GovCloud/China rejected) | Wherever you host it | **US / EU / AU inference profiles, GovCloud** |
| Availability of inference | Multi-task, multi-AZ gateway in **one region** (no single-task/single-AZ SPOF); **streaming** calls also get cross-region Bedrock failover (demonstrated end-to-end on real Bedrock via fault injection: a throttled primary commits to a healthy failover region), **non-streaming do not** — still an in-path SPOF at the regional level | Depends on the proxy you run | **No added SPOF** (direct to Bedrock); Bedrock cross-region inference profiles give free geography-level failover |
| Guardrails / prompt caching / embeddings | Not built-in (roadmap) | **Guardrails hooks, prompt caching, embeddings/rerank/batch** | Delegated to Bedrock (Guardrails usable directly) |
| Observability integrations | CloudWatch Logs + dual-track span/`workflow_run` cost telemetry (no third-party exporters yet) | **Langfuse / Datadog / Prometheus / OTEL** callbacks, dashboard | OTEL |
| Advanced routing | Budget-/quota-driven per-model cascade + cross-region failover (streaming), all live. **Semantic routing** is being delegated to the real [vLLM Semantic Router](https://github.com/vllm-project/semantic-router) (its 16-signal classifier is the meaning-based decide layer) rather than re-implemented; the integration (architecture A': consult SR's decision-only `/api/v1/eval`, then Stratoclave reserves + executes the chosen model on its own transport) is **built but dark** — the eval client is not yet wired (see "Semantic routing via the real SR" below). Routing is fail-open, which means **when SR is unreachable the cost optimization silently degrades** to the normal resolver — visible only via the coverage metric. A home-grown session-sticky router (SAAR) and an external advisor also ship dark as the superseded interim | **Latency-based LB, cross-provider fallback, cooldowns on all paths** — clear win today | None (client → Bedrock; CRIS only) |
| Routing-savings **proof** | **Reproducible Savings Report** (`mvp.learning.savings`; renamed from "Savings Certificate" in [docs/SCOPE.md](docs/SCOPE.md) — "certificate" overstates what the retention and export story currently support): a per-`(tenant, day)` **counterfactual** "if you'd followed the routing advice" figure over each request's REAL billed tokens (joined to the ledger by `span_id`), escalation loss **subtracted not hidden** (`net` can be negative), coverage spend-weighted. Reproducible means replayable, not merely recomputable: the report embeds the four rate legs it priced each key at and the model resolutions it used, so `savings_cli --replay` reproduces the same figure at any later date and a rate change since issue cannot move it. A replay whose embedded basis is missing a key refuses rather than quietly pricing that row at today's rate. Detail rows beyond the stored cap are not retained, so a replay reproduces the figure and the classes, not every per-request line. Quality parity is a separate tenant eval; no saving is claimed until measured. Shadow mode emits it with zero behaviour change. Reproducible one-command demo: [`docs/demo/savings-vs-litellm.md`](docs/demo/savings-vs-litellm.md) | LiteLLM logs spend per request, but there is **no decision↔charge join contract** to make a routing counterfactual auditable (which cheaper model would have sufficed, priced against the *same* request's real billed tokens) | None |
| Proxy latency overhead | One in-region hop (ALB → Fargate) + a synchronous DynamoDB reserve per call — the cost of a hard pre-flight budget | One proxy hop (+ cache/DB lookups) | **Zero** (no proxy in the path) |
| License | **Apache 2.0 — all features OSS**, incl. the Vouch-by-STS identity path and JSON audit logging (framed honestly: identity *attestation* + *logging*, not a SAML-terminating SSO + an immutable audit store) | MIT core **+ Commercial** — SSO/SAML and audit logs are paid Enterprise | MIT (AWS Solutions sample) |

The single thing neither competitor can easily replicate is the **atomic
pre-flight reserve/settle with crash-safe HOLD rows and a quota-driven model
cascade wired into it**. A broker cannot do it *by construction* — it is not in
the data path, so there is no request-time point to enforce at. Comparing only
*shipped* capability (not "could be built" — by that logic every product's
features are possible in every other, which decides nothing), the broker's cap is a
soft IAM/telemetry one because it has no request-time choke point at all, while
LiteLLM and Stratoclave both reserve before the call. Between those two the
difference is *where the enforcing state lives* — a cache with a catching-up
database, versus a single authoritative store whose transition carries a
machine-checked proof that double-counting cannot occur.

> **Maturity, stated plainly:** Stratoclave is young and maintained by one person;
> LiteLLM is a large, widely-deployed project. Leaving `0.x` says the interface is now
> stable, not that the project is battle-tested. This table judges *capability*, not
> adoption — weigh maturity separately for your own risk tolerance.

**Pick Stratoclave** for an AWS-committed, Bedrock-first (self-hosted GPU / any
OpenAI-compatible backend bindable to the same machine-checked transition model),
single-region
(operator-chosen) shop that needs hard per-tenant dollar caps enforced pre-flight
so a request cannot be ADMITTED past them, and — unlike a post-hoc counter —
cannot even transiently overshoot under concurrency (an application-level
invariant: an atomic snapshot-locked reservation, not a database
`ConditionExpression`) —
e.g. an internal platform team reselling Claude/codex with chargeback, without
running Postgres or paying for LiteLLM Enterprise. **Pick a credential broker** when you must distribute to a large
fleet via MDM, need GovCloud / EU or multi-region data residency, or cannot
accept any new component on the inference availability path — and post-hoc
audit (Bedrock invocation logging + CloudTrail) is sufficient. **Pick LiteLLM**
when you need one proxy across many non-Bedrock providers, real SAML/OIDC SSO
and an audit store today, path-agnostic failover, or already operate Postgres.

## Roadmap: toward a complete AI-SaaS billing gateway

Stratoclave now ships all five layers of the billing gateway (above). The four
P0 items below — the credit ledger, the rating engine, the external
authorize/capture API, and the routing decision log — are **shipped**; the
remaining router work (P1/P2) turns "converts usage to money" into "steers cost
per request". The gating insight held: **semantic routing only *proves* a cost
saving once the ledger and rating layers exist** — an un-provable saving cannot
be billed — so the ledger/rating work was P0 and shipped first; the router is P1.
For the router itself the strategy shifted from *build* to *delegate*: rather than
grow a home-grown classifier, Stratoclave adopts the real
[vLLM Semantic Router](https://github.com/vllm-project/semantic-router) as the
decide layer (architecture A' — consult its decision-only `/api/v1/eval`, then
reserve + execute the chosen model first-party) and keeps only the money. The
port, `sr_mode` plumbing, canary/breaker, divergence evidence, and the Z3/property
money proofs are built and dark; the remaining step is wiring the eval client.

| Feature | Layer / router role | Why it matters (cost control) | Foundation | Status |
| --- | --- | --- | --- | --- |
| **Credit ledger** (event-sourced, idempotent) | Layer 4 body | Disputes, refunds, and idempotent external billing need an auditable event history, not just a current balance | Crash-safe HOLD + settle; single TERMINAL sk per hold is the idempotency key | **Shipped** |
| **Rating engine** (usage → money) | Layer 5 front | Pins "which price, when" so a price change never breaks past invoices; also the basis for "how much the router saved" | Versioned per-model micro-USD config; rate frozen at reserve, versioned rating on the terminal | **Shipped** |
| **authorize/capture as an external API** | Layer 3 complete | Exposes the atomic reserve as a contract so tenants can authorize→capture non-LLM actions inside their own workflows | `TransactWriteItems` reserve = authorize; the unmodified settle = capture | **Shipped** |
| **Routing decision log** | Bridge to Layer 5 + router | Records chosen vs rejected models + cost delta, so router savings are *provable* (a partial-sum estimate, honestly labeled), not a black box | `resolve_model` is deterministic; the routing-signals append log is the sink | **Shipped** |
| **Semantic routing via the real vLLM Semantic Router** (architecture A') | The meaning/difficulty decide axis | Delegate *which model* to the real [vLLM Semantic Router](https://github.com/vllm-project/semantic-router) (16-signal classifier, incl. its own session-aware policy) via its **decision-only** `/api/v1/eval`, then Stratoclave reserves + executes the chosen model on its **own** transport and settles from first-party usage. SR decides; the ledger stays the sole charge of record; routing fails open, money fails closed | Source-agnostic `RouteDecision` port (`mvp/sr/`), per-tenant `sr_mode` tri-state (off/canary/active), deterministic session-sticky canary + breaker, SR-vs-ledger divergence evidence; money invariants proven (Z3 + Hypothesis) against a fake-SR harness | **Built, dark** — the `/api/v1/eval` client is **not yet wired** (`decide()` returns `NO_DECISION`); ships behind `SEMANTIC_ROUTER_ENABLED` + `sr_mode`, both default off. See [`backend/mvp/sr/CONTRACT.md`](./backend/mvp/sr/CONTRACT.md) for the preconditions before enabling |
| **Session-aware routing (SAAR, home-grown interim)** | Router's session axis | Sticky per-session model choice + tool-loop hard-lock so an agentic loop doesn't thrash models mid-task; plus idle/drift reset and a verified, bounded provider-state lock for continuation ids; switch cost recorded on the decision as a comparison, never discounted off the reservation. Superseded by the real SR's own session-aware policy above; retained for its provider-state lock, which the replacement does not cover ([EVIDENCE.md](docs/EVIDENCE.md)) | Session key + a DynamoDB memory table; decision gated inside `resolve_model`/reserve; blog-scenario harness runs per commit | **Shipped, dark** (`SAAR_ENABLED`) |
| **Hybrid serving (self-hosted vLLM)** | Transport axis | Route selected models to an internal vLLM endpoint instead of Bedrock, priced as operator cost-recovery, so the *same* budget/rating/settle path covers self-hosted inference | `served_by` seam on the target; one transport binding at `_attempt_invoke`; SSE→converse translation | **Shipped, dark** (`HYBRID_SERVING_ENABLED`) |
| **External advisor consult** (version-pinned, home-grown interim) | Router's central-advice axis | A central, external advisor can *suggest* a routing pin; the suggestion passes the same allowlist as a client pin, so it can never expand access or touch money. Predates the real-SR integration; the eval-decide path above replaces it | Fail-open consult (150 ms); version-pin handshake; per-tenant opaque config in S3, validated by the advisor itself | **Shipped, dark** (`EXTERNAL_VSR_ENABLED`) |
| **Shadow judge** (local advisory, home-grown) | Feeds the Savings Certificate | A local, rule-based judge records whether a cheaper same-family model would have sufficed — advisory only, never steering execution/routing/money — so the certificate reports a *potential* saving with no behaviour change | Per-tenant tri-state toggle (UI + routing config), **on by default for new tenants**; per-request operator kill-switch (`STRATOCLAVE_SHADOW_VSR_FORCE_OFF`); advisory logged to the decision record, classified potential-only | **Shipped**, per-tenant (default-on for new tenants) |
| **Routing billing reconciliation** | Boundary observability | Joins each routing-acted request's decision record to its billed usage by `span_id` — what it cost, whether a hard pin was honored against the *billed* model, coverage — without re-implementing the router's own quality metrics | `vsr_consult_decision` log + `x-sc-vsr-*` headers + config-skew echo; offline join in `mvp.learning.vsr_reconcile` | **Shipped** (internal ops CLI) |
| **Latency/SLO-driven routing** (signals consumer) | Router's latency axis | Without a latency feedback loop, semantic routing collapses onto the cheap model and breaks SLOs | `attempt_facts.latency_ms` per attempt; signals writer already live | **P1** |
| **Semantic routing** (meaning/difficulty → model) | The 4th routing axis | The "cheaper the more you use" curve — route the easy 60–80% to a 1/10-cost model. **Now delegated to the real vLLM Semantic Router** (see the row above) rather than a home-grown classifier: SR classifies, Stratoclave reserves + executes + settles | Source-agnostic `RouteDecision` port + `sr_mode` (`mvp/sr/`); wiring the `/api/v1/eval` client is the remaining step | **P1 (built, dark)** |
| **Prompt-cache passthrough** | Layer 5 cost side | Bedrock prompt-cache reads are heavily discounted; direct margin win when tenants share a system prompt | Micro-USD pricing config; per-attempt token stats | **P1** |
| **External billing export** (Lago/Metronome/Stripe) | Layer 5 revenue recognition | Invoicing/tax/collection is best delegated; the ledger's idempotent events export as usage events | Ledger (P0) + `workflow_run` rollup as the invoice-line grain | **P1** |
| **Per-tenant cost / margin dashboard** | Layer 5 visibility | Makes "this tenant is unprofitable" and "the router saved $X" visible for pricing and upsell | Dual-track observability; read-only pricing UI skeleton | **P2** |
| **Bedrock Guardrails integration** | Enterprise procurement | Tenant-scoped guardrails; guardrail invocations are themselves billable (feed rating) | RBAC/allowlist tenant config; all I/O already proxied | **P2** |

**Semantic routing — delegate, don't re-implement (architecture A'):**
The earlier plan was a home-grown embedding classifier at `resolve_model`. That is
superseded: rather than build (and forever maintain) a classifier, Stratoclave
delegates the *decide* to the real [vLLM Semantic Router](https://github.com/vllm-project/semantic-router)
and keeps only the money. The steps to make it real (not a demo):
1. **Consult the decision-only surface** — call SR's `/api/v1/eval` (returns the
   chosen model + signals *without* running inference), map its decision namespace
   to a Stratoclave registry `model_id` (unmapped ⇒ `NO_DECISION` + alert), with a
   latency deadline after which `decide()` fails open to the normal resolver.
2. **Reserve + execute the single chosen model on Stratoclave's own transport** —
   at the model's exact price via the existing atomic reserve; no pool-max, no
   money-bearing forward to SR. The ledger is the sole charge of record.
3. **Join SR's decision to the ledger by `span_id`** for the divergence metric and
   the Savings Certificate — SR's cost figure is evidence, never the charge.

Money invariants for this path are proven (Z3 + Hypothesis) against a fake-SR
harness, which establishes the reserve/settle behaviour for every decision the port
can return — including a refusal and a timeout — and establishes nothing about the
real router, whose client is unwritten ([EVIDENCE.md](docs/EVIDENCE.md) states where
that boundary sits). The decision→registry CI gate is the other unwritten piece. Surface any routing savings to customers only after they are joined to the
ledger — a saving without a ledger behind it is a billing dispute waiting to happen.

## Documentation

| Document                                                        | For                                                          |
|-----------------------------------------------------------------|--------------------------------------------------------------|
| [`docs/MEASUREMENTS.md`](./docs/MEASUREMENTS.md) ([日本語](./docs/MEASUREMENTS.ja.md)) | **What a failed Bedrock call actually costs** — measured against the provider's own counters, each finding with the point where its evidence stops, plus the harness. Useful whether or not you run Stratoclave. |
| [Project page](https://littlemex.github.io/stratoclave/?lang=en) ([日本語](https://littlemex.github.io/stratoclave/?lang=ja)) | The overview, with screenshots of the console. |
| [`docs/LOCAL.md`](./docs/LOCAL.md)                              | Run the whole gateway on one machine against real Bedrock, and what that mode does and does not prove. |
| [`docs/LOCAL_MODELS.md`](./docs/LOCAL_MODELS.md)                | Put a self-hosted model (Ollama, vLLM, llama.cpp) behind the gateway. |
| [`docs/GETTING_STARTED.md`](./docs/GETTING_STARTED.md)          | Deployed-stack walkthrough: install the CLI, sign in, make a call. |
| [`docs/SCOPE.md`](./docs/SCOPE.md)                              | What Stratoclave is / is NOT, and the rules for deciding whether a feature belongs. |
| [`docs/EVIDENCE.md`](./docs/EVIDENCE.md)                        | Reach-map: each differentiating claim, its strongest evidence today, and what that evidence does not cover (with commit SHAs). |
| [`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md)                | Components, data model, auth flows, invariants.              |
| [`docs/DEPLOYMENT.md`](./docs/DEPLOYMENT.md)                    | CDK stacks, environment variables, day-2 operations.         |
| [`docs/ADMIN_GUIDE.md`](./docs/ADMIN_GUIDE.md)                  | Tenant / user / credit / trusted-account management.         |
| [`docs/CLI_GUIDE.md`](./docs/CLI_GUIDE.md)                      | `stratoclave` subcommand reference.                          |
| [`docs/CODEX_GUIDE.md`](./docs/CODEX_GUIDE.md)                  | OpenAI codex CLI setup via `stratoclave codex` and Path B (long-lived key). |
| [`docs/OPENCODE_GUIDE.md`](./docs/OPENCODE_GUIDE.md)            | opencode (sst/opencode) setup via `stratoclave opencode`.    |
| [`docs/COWORK_INTEGRATION.md`](./docs/COWORK_INTEGRATION.md)    | Claude Desktop Cowork (Gateway mode) setup.                  |

### Design notes — the normative source for a behaviour

Where a rule is stated as a property rather than as code, the code cites the
section. Changing the behaviour means changing the document first.

| Document | Governs |
|---|---|
| [`CHANGELOG.md`](./CHANGELOG.md) | What changed in each release, and what the current major version promises: which guarantees may not weaken without a major bump, and which surfaces are deliberately not covered. |
| [`docs/design/CONTRACTS.md`](./docs/design/CONTRACTS.md) | The contract this gateway is judged against: every clause, the level it holds at, the test that fails if a proven or enforced clause stops holding (or, for a clause that holds only inside a configuration, that configuration), and the clauses it does not satisfy yet. Start here to know what is guaranteed and what is merely true today. |
| [`docs/design/hard-ceiling.md`](./docs/design/hard-ceiling.md) | The dollar ceiling for strict-mode traffic: the reservation bound, what strict mode refuses, the assumptions the guarantee rests on, and the reaper's part in it. |
| [`docs/design/calibrated-mode.md`](./docs/design/calibrated-mode.md) | Calibrated mode — a tighter bound that trades a stated margin for admission headroom — and how a shortage is told from a sizing problem. |
| [`docs/design/charge-loss.md`](./docs/design/charge-loss.md) | Attempts, evidence and liability: what a provider call may have cost when the gateway did not observe its outcome. The measurements behind it are in [`docs/MEASUREMENTS.md`](./docs/MEASUREMENTS.md). |
| [`docs/design/ledger-hot-path.md`](./docs/design/ledger-hot-path.md) | The ledger's place on the request path, and the latency it is allowed to add. |
| [`docs/design/price-feeds.md`](./docs/design/price-feeds.md) | Where a rate comes from: the resolution ladder, what each Bedrock price API actually publishes (measured), how a self-hosted rate joins the same pipeline, and where each promise stops. |
| [`docs/design/pending-protocol.md`](./docs/design/pending-protocol.md) | The PENDING-protocol migration for hold records, and the gate conditions for deleting the old shape. |
| [`docs/design/gateway-capacity.md`](./docs/design/gateway-capacity.md) | How many requests the gateway holds at once, what limits it, and how to size it. |
| [`docs/design/vsr-savings-certificate.md`](./docs/design/vsr-savings-certificate.md) | The counterfactual savings report: what is potential, what is realised, and why they are never added. |

Measured runs live in [`docs/benchmarks/`](./docs/benchmarks) and demo assets in
[`docs/demo/`](./docs/demo) — the synthetic ones carry a `SYNTHETIC` banner.

Diagram sources are the JSON specs in [`docs/diagrams/src/`](./docs/diagrams/src); each
`docs/diagrams/<name>.png` is drawn from `src/<name>.json`.

## Security

Do **not** open a public issue for suspected vulnerabilities. Use the
private channels described in [`SECURITY.md`](./SECURITY.md) — preferably the
repository's **Security → Report a vulnerability** tab.

In short: Stratoclave's backend task role holds no `iam:*`, no
`sts:AssumeRole`, no `ec2:*`, and no S3 permissions beyond its own
deployment artifacts. It does not store IdP refresh tokens. A full backend
compromise is bounded to this deployment — Bedrock overspend, DynamoDB
tampering, impersonation within this User Pool — and does not reach the
customer's identity source or other AWS services.

Infrastructure-level hardening is enforced at synth time by `cdk-nag`
(CommonSolutionsChecks) and, at runtime, by:

- WAFv2 managed rules + per-IP rate limit on the CloudFront distribution,
- CloudFront OAC with a `aws:SourceArn`-scoped S3 bucket policy,
- an internal ALB behind CloudFront in the default configuration,
- DynamoDB `RETAIN` on audit-critical tables (`usage-logs`, `api-keys`); PITR
  is always on for `api-keys` and enabled for `usage-logs` in production,
- Vouch-by-STS replay defence via the `sso-nonces` TTL table,
- VPC Flow Logs (CloudWatch, 30 d),
- structured-log PII redaction (emails → SHA-256 markers),
- Bedrock bearer tokens minted with a 15-minute TTL (capped in
  `openai_responses.py`); the token lives only in the ECS task heap for
  the duration of one request and is never persisted to DynamoDB or logs,
- a dedicated `responses:send` scope on `POST /openai/v1/responses` and
  `GET /openai/v1/models`; all three identity paths (Cognito, STS vouch,
  `sk-stratoclave-*`) must carry this scope to reach the OpenAI routes.

Vouch-by-STS replay is closed by the `sso-nonces` table: each signed
`GetCallerIdentity` request is consumed once (`attribute_not_exists(nonce)`,
10-minute TTL) and the check is fail-closed — if the nonce store is
unreachable the exchange returns `401` rather than trusting the request. See
the *Security considerations* section of
[`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md) for the detailed attack model
and the residual risks that are explicitly called out (unauthenticated
availability of the SSO exchange endpoint, invite-policy edge cases).

## Non-goals and honest limitations

Stratoclave is opinionated, and the gateway model has real costs. What it
deliberately does **not** do today:

- **It is not a fleet-distribution tool.** There is no MDM integration and no
  managed Claude Desktop rollout. If your primary need is pushing Claude Code /
  Claude Desktop to thousands of managed laptops with per-device policy, a
  credential broker with MDM support fits that better; Stratoclave governs the
  *inference*, not the *endpoint fleet*.
- **One region at a time (though multi-AZ within it).** The deploy region is
  yours to choose (`STRATOCLAVE_REGION`; only the CLOUDFRONT-scope WAF stack is
  pinned to `us-east-1`, because AWS requires it), and the gateway runs multiple
  Fargate tasks across availability zones inside it, so a single task or AZ is not
  a point of failure. What it does not do is run in two regions at once: there is
  no GovCloud partition support, and because the gateway is in the data path, a
  full-region outage takes your inference with it — a broker that lets clients
  call Bedrock directly has no such in-path dependency. Bedrock model regions are
  configured separately, and cross-region failover for streaming calls goes only
  to regions you listed — an empty list means no prompt byte leaves the primary,
  and an unset list is filtered to the primary's jurisdiction rather than
  defaulting to US (C11.1, C11.2). A `strict` residency setting refuses the CDK
  synth outright if any Bedrock call region leaves the deploy region (C11.4).
  An inference boundary (`STRATOCLAVE_INFERENCE_REGIONS`, for example Tokyo and
  Osaka) keeps every model call inside a set of regions: only models whose every
  destination lies inside it are served, the model names clients already use keep
  working through the in-region variant, and the serving role's Bedrock
  permissions are generated from the same list (C11.5).
- **The gateway sees prompt text.** Every request transits the FastAPI service,
  which is what makes pre-flight DLP and enforcement possible — but it also
  means the operator is in scope as a data processor. Weigh this for regulated
  workloads. (Note: full-fidelity *audit* does not require a proxy — Bedrock
  model invocation logging + CloudTrail give you that with a broker too. A
  proxy is for *intervention before the call*, not merely observation.)
- **Rate limiting is coarse.** The auth endpoints and the external billing
  write verbs (`authorize` / `capture` / `void`) carry per-IP fixed-window
  counters in DynamoDB (shared across all tasks, no Redis) — enough to blunt
  credential stuffing and budget-row contention, but not a token-bucket or a
  per-tenant inference quota, and the inline LLM endpoints themselves are not
  IP-capped. Credit reservation is the ADMISSION ceiling — the amount a request is
  admitted at — and is always atomic in DynamoDB.
- **Single-maintainer, no external audit.** The 2.0 line commits to a compatibility
  surface, not to having been reviewed by anyone outside this repository. Treat it
  accordingly: pin a tag, run it in an account you control, and read the threat model in
  [`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md) before production use.

If these are dealbreakers, the honest recommendation is a credential broker
for distribution plus (if you need inline control) a supported commercial
gateway — and to treat Stratoclave's design as a reference for what that
control plane should enforce.

## Project status

Stratoclave is on the **2.0** line. Upgrading from 1.x needs action; read the
2.0.0 upgrade notes in [`CHANGELOG.md`](./CHANGELOG.md) first. What that commits to, and what it deliberately
does not, is written out under *What 2.0 promises* in
[`CHANGELOG.md`](./CHANGELOG.md): the clause levels in
[`docs/design/CONTRACTS.md`](./docs/design/CONTRACTS.md) are the compatibility surface
and are not lowered without a major bump — which is clause C10.5 there, with a test that
fails on a quiet downgrade rather than a sentence asking you to trust one — and the three
inference routes and their scope names do not change incompatibly within `2.x`. DynamoDB item shapes, internal
storage layout, and anything already named in that document's open items are outside
that promise and are expected to move. Defaults may change in a minor release, with the
variable that restores the previous behaviour named in the release notes. Issues and
pull requests are welcome; see [`CONTRIBUTING.md`](./CONTRIBUTING.md).

**Shipped today:** dollar-pool + per-user-token budgets reserved pre-flight in
one atomic `TransactWriteItems`; per-model micro-USD pricing; **per-model quotas
+ quota-driven cascading fallback** (Opus → Sonnet → Haiku, priced and settled
per candidate, across all three API surfaces); crash-safe hold sweep; staged
budget breaker (tier cap at ≤25%, `402` at ≤5%); InfraRouter retry + cross-region
failover with first-event commit; OpenAI Chat Completions and Responses (codex)
surfaces; multi-task / multi-AZ ECS with DynamoDB-backed per-IP rate limiting;
**request correlation** (client-supplied `x-sc-group-id` / `x-sc-workflow-run-id`
headers, server-minted span id, echoed on the response); **dual-track
observability** (per-request span records + per-workflow-run rollups, with a
`canceled_by_client` flag) and a **write-only routing-signals log** for offline
routing evaluation — all three fire-and-forget, DynamoDB-only, and money-neutral.

**Shipped dark (wired into the request path, gated by a feature flag — for the
execution-affecting ones the flag defaults off, and with it off the invoke path
is byte-behaviour-identical to Bedrock-only; the one advisory-only judge that
touches neither execution nor money is default-on for new tenants):**

> **Current state in one line:** the only routing features that *do something* when
> enabled today are **home-grown**: SAAR and the external advisor (both flag-gated,
> default off) and the shadow judge (default-on for new tenants — but *advisory
> only*: it records a counterfactual and never steers execution, routing, or
> money). The flagship **real vLLM Semantic Router** integration is *built but
> dark*: flipping `SEMANTIC_ROUTER_ENABLED` currently changes nothing because
> `decide()` returns `NO_DECISION` until the `/api/v1/eval` client is wired.

- **Session-aware routing (SAAR — home-grown interim)** (`SAAR_ENABLED`). Sticky
  per-session model choice with a tool-loop hard-lock, and the cost of switching
  recorded on the decision as a reproducible comparison; backed by a DynamoDB
  session-memory table. The switch cost is **not** a discount on the reservation:
  the provider decides at settle which leg each token bills at, so reserving the
  cheaper leg would reserve below the charge. Per-tenant opt-in on top of
  the flag. Beyond the sticky/tool-loop core, SAAR also implements
  **idle-timeout reset**, **decision-drift reset**, and a **provider-state lock**
  — a request carrying a non-portable continuation id (an OpenAI Responses
  `previous_response_id`) is hard-locked to the backend that minted it, verified
  against the id the session actually minted (a forged/foreign id never locks) and
  bounded by a hard cap so a retired backend can never strand a session. Coverage
  against every scenario in the vLLM SAAR blog is pinned by a deterministic
  scenario harness (`backend/tests/scenarios/saar/`, `pytest -m saar_scenario`)
  that runs each commit. **Note:** the real vLLM Semantic Router already has a
  session-aware policy of its own; this home-grown SAAR was built when "VSR" was
  mis-read as a self-hosted "Value/Session Router". It is the interim that the
  eval-decide integration below is designed to supersede.
- **Hybrid serving — self-hosted vLLM** (`HYBRID_SERVING_ENABLED`). A registry
  entry can declare `served_by="vllm"` + an `endpoint_key`; the target then
  routes to an internal vLLM endpoint (from an operator allowlist, `STRATOCLAVE_VLLM_ENDPOINTS`)
  instead of Bedrock, priced as operator cost-recovery so the same
  reserve/rating/settle path applies. The one transport seam is
  `infrarouter._attempt_invoke`; the OpenAI SSE stream is translated into the
  same Bedrock `converse_stream` events the rest of the pipeline already
  consumes. A vLLM entry is catalogued only when the flag is on **and** its
  endpoint is allowlisted (otherwise it resolves like an unknown model). Note:
  Fargate has no GPU, so the *self-hosted GPU backend itself* is not part of
  this deployment — this ships the client-side seam and its billing integration.
- **External advisor consult (home-grown interim)** (`EXTERNAL_VSR_ENABLED`). An
  optional, external, version-pinned advisor can be consulted for a routing
  suggestion (fail-open, 150 ms, no retry). The suggestion is fed into the
  **same** resolver inputs as a client `x-sc-model-pin`, so it passes the same
  tenant allowlist + servability enforcement and can never expand model access or
  touch money. A version-pin handshake (UNVERIFIED/VERIFIED/REFUSED) gates every
  consult; an unreachable or unpinned advisor degrades to normal Bedrock routing.
  Per-tenant config is stored as an **opaque** S3 blob that Stratoclave never
  parses — save-time validation is delegated to the advisor's own
  `/v1/config/validate` (see [`docs/VSR_CONFIG_CONTRACT.md`](./docs/VSR_CONFIG_CONTRACT.md)).
  This advisor predates the decision to adopt the real vLLM Semantic Router and is
  the interim the eval-decide integration below replaces.

  Observability keeps to the same boundary — **routing quality is the advisor's
  own Prometheus/Grafana; Stratoclave records only what happened to the advice at
  its trust boundary and what it billed.** Per consult it logs a structured
  `vsr_consult_decision`, echoes `x-sc-vsr-decision` / `x-sc-vsr-suggested` /
  `x-sc-vsr-config-version` response headers, and detects validate/serve config
  skew from the advisor's echoed effective-config id. An internal **offline
  billing reconciliation** (`mvp.learning.vsr_reconcile`, run via
  `vsr_reconcile_cli`) joins each advised request's decision record to its billed
  UsageLogs row by `span_id`, answering the three boundary questions Stratoclave
  owns: what it cost, whether a hard pin was honored **against the actually-billed
  model** (a hard pin whose billed model differs is flagged as a violation), and
  coverage. The advisor's own metrics are converged onto the same CloudWatch pane
  via an ADOT sidecar co-located in its task (dark-safe: absent when off).

- **Semantic routing via the real vLLM Semantic Router — architecture A'**
  (`SEMANTIC_ROUTER_ENABLED` + per-tenant `sr_mode`, both default off). This is
  the intended replacement for the two home-grown pieces above. "VSR" throughout
  this repository refers to the real
  [vLLM Semantic Router](https://github.com/vllm-project/semantic-router) — a
  16-signal classifier (domain, PII, jailbreak, complexity, tool-use, a
  session-aware policy, …) that decides *which model* a request should use.
  Stratoclave consults its **decision-only** `/api/v1/eval` endpoint (which
  returns the routing decision **without** running inference), maps the decision
  to a registry `model_id`, then **reserves and executes that single model on its
  own transport** and settles from **first-party** usage. SR decides; Stratoclave
  accounts and executes; the atomic ledger stays the sole charge of record.
  Routing fails open (SR down/slow ⇒ the normal resolver), money fails closed
  (no new spend path is created — the reserve gate is exactly today's). The
  package (`backend/mvp/sr/`) ships the source-agnostic `RouteDecision` port, the
  `sr_mode` tri-state (off/canary/active) with an operator kill-switch, a
  deterministic session-sticky canary + circuit breaker, and an SR-vs-ledger
  divergence evidence block; the money invariants (no forward without a reserve,
  final ≤ reserve, single settle) are proven with Z3 and Hypothesis against a
  fake-SR harness. **Status: built but dark — the `/api/v1/eval` client is not yet
  wired** (`decide()` returns `NO_DECISION`, so the request path is
  byte-identical), and the option-B "execute through SR" machinery is frozen (see
  the honest freeze/unfreeze rationale and the enable-preconditions —
  management-plane token scope, latency SLO, decision→registry CI gate, PII
  data-flow — in [`backend/mvp/sr/CONTRACT.md`](./backend/mvp/sr/CONTRACT.md)).

**On the roadmap (designed, not yet wired into the request path):**

- **Per-tenant reasoning-effort and tool caps.** App-layer policy hooks exist;
  enforcement is not wired.
- **Offline routing evaluator.** The routing-signals table is written today but
  nothing consumes it yet; the evaluator that feeds routing policy back is a
  later increment (the schema is day-bucketed + sharded + TTL'd for it).
- **Multi-region control plane, external audit.**
  See [Non-goals and honest limitations](#non-goals-and-honest-limitations).

## Contributing

- [`CONTRIBUTING.md`](./CONTRIBUTING.md) — build, test, and submit changes.
- [`CODE_OF_CONDUCT.md`](./CODE_OF_CONDUCT.md) — community expectations.

The codebase is three languages and one IaC framework (Python FastAPI, Rust
CLI, TypeScript + React frontend, TypeScript CDK). Each component has a
README and can be developed and tested in isolation; the Vite dev server
proxies to the same ALB paths as the production deployment, so you rarely
need the full stack running locally.

## License

Licensed under the [Apache License, Version 2.0](./LICENSE). All features of
Stratoclave are part of the OSS distribution; there is no enterprise tier.

## Acknowledgments

- **[Amazon Bedrock](https://aws.amazon.com/bedrock/)** — the upstream model
  runtime that Stratoclave proxies.
- **[HashiCorp Vault AWS auth method](https://developer.hashicorp.com/vault/docs/auth/aws)**
  — the origin of the signed `GetCallerIdentity` pattern used by Stratoclave's
  Vouch-by-STS flow.
- **[LiteLLM](https://github.com/BerriAI/litellm)** — the gold standard for
  multi-provider LLM proxies and the reference point for Stratoclave's
  design trade-offs.
- **[AWS CDK](https://aws.amazon.com/cdk/)** — the IaC foundation that makes
  `./scripts/deploy-all.sh` possible.
- **[Anthropic SDKs and Claude Code](https://github.com/anthropics)** — the
  client surface Stratoclave is wire-compatible with.
- **[shadcn/ui](https://ui.shadcn.com/)** — primitives used by the web
  console.
