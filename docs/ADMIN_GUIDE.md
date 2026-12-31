<!-- Last updated: 2026-07-10 -->
<!-- Applies to: Stratoclave main @ 48b9533 (or later) -->

# Administrator Guide

This guide is for operators holding the `admin` role on a Stratoclave deployment. It covers the day-to-day tasks an administrator is expected to perform: managing users and tenants, issuing API keys, allow-listing AWS accounts for SSO, inspecting usage, and locking down the control plane after bootstrap.

If you are a user who just wants to chat or run the CLI, start with [GETTING_STARTED.md](GETTING_STARTED.md). If you are **deploying** Stratoclave to your own AWS account, see [DEPLOYMENT.md](DEPLOYMENT.md) first and come back here once the bootstrap admin exists. For the authoritative CLI reference, see [CLI_GUIDE.md](CLI_GUIDE.md).

---

## Contents

1. [The RBAC model](#the-rbac-model)
2. [Logging in as administrator](#logging-in-as-administrator)
3. [Managing users](#managing-users)
4. [Managing tenants](#managing-tenants)
5. [SSO: trusted AWS accounts](#sso-trusted-aws-accounts)
6. [API keys](#api-keys)
7. [Viewing usage](#viewing-usage)
8. [Handing the web URL to CLI users](#handing-the-web-url-to-cli-users)
9. [Locking down after bootstrap](#locking-down-after-bootstrap)
10. [Audit log reference](#audit-log-reference)
11. [Password reset (administrator-assisted)](#password-reset-administrator-assisted)
12. [Troubleshooting](#troubleshooting)

---

## The RBAC model

Stratoclave ships three roles, stored in the `stratoclave-users` DynamoDB table and evaluated by the backend on every request.

| Role        | Scope |
| ----------- | ----- |
| `admin`     | Everything. Manage users, tenants, trusted accounts, SSO invites, API keys, view global usage, set credits. |
| `team_lead` | Create tenants and manage only those they own: see the members and the usage, and set what they may spend. Assigning a user to a tenant is an administrator's action. Cannot see other tenants. |
| `user`      | Send messages, view their own usage, rotate their own API keys. Cannot see other users. |

**Service users and seats.** In a seat-tracked tenant pool every member counts as a seat, except a user created with
`"kind": "service"` (`POST /api/mvp/admin/users`). The kind is set when the membership is first made and follows the
user between tenants; it is not changed by creating the same user again. Limits of this:
- Users who already exist keep their seat; there is no conversion.
- A user provisioned by SSO sign-up takes a seat, a machine identity included.
- A seat-tracked pool whose members are all service users has no seats, so its ceiling is $0: set a figure for it.
- The kind is in the audit record of the creation, not in the user list.
- Redeploy the backend and the quota reconciler together: older code counts service users as seats.

**Tenant isolation.** Every user belongs to exactly one active tenant at a time. A `team_lead` can only see the tenants they own. An `admin` can see all tenants. The `default-org` tenant is seeded automatically on first backend startup and cannot be deleted; it is the fallback for users with no explicit tenant assignment.

**Permissions seeding.** The `admin`, `team_lead`, and `user` permission rows in DynamoDB (`stratoclave-permissions`) are seeded idempotently on backend startup by `bootstrap/seed.py`. Administrators do **not** need to run any DynamoDB scripts manually.

---

## Logging in as administrator

Administrators log in through the web UI, the same as any other user. The bootstrap admin is created by [`scripts/bootstrap-admin.sh`](../scripts/bootstrap-admin.sh); see [DEPLOYMENT.md](DEPLOYMENT.md#post-deploy-first-admin) for how to create one.

1. Open your deployment URL (for example `https://<your-deployment>.cloudfront.net`) in the browser.
2. Enter the admin email and the password printed by `bootstrap-admin.sh`.
3. The header now shows the admin-only navigation items: **Users**, **Tenants**, **Trusted Accounts**, **Usage**.

You can also drive every admin operation from the CLI once you have set `STRATOCLAVE_API_ENDPOINT`:

```bash
export STRATOCLAVE_API_ENDPOINT="https://<your-deployment>.cloudfront.net"   # your deployment URL
stratoclave setup https://<your-deployment>.cloudfront.net
stratoclave auth login --email admin@example.com
stratoclave admin user list
```

> **CLI noun is singular.** The CLI subcommand is `stratoclave admin user ...` and `stratoclave admin tenant ...`. The plural forms `admin users` / `admin tenants` do **not** exist.

---

## Managing users

### Provisioning a new user

The Stratoclave `user create` flow intentionally does **not** issue a first-login password. You create the user record, then set a temporary password on the Cognito side and deliver it to them over a secure channel.

#### From the CLI (recommended)

```bash
# 1. Create the Stratoclave user record.
stratoclave admin user create \
  --email newuser@example.com \
  --role user \
  --tenant default-org

# 2. Set a temporary password in Cognito. `--no-permanent` puts the user into
#    the FORCE_CHANGE_PASSWORD state so their next login requires a new password.
aws cognito-idp admin-set-user-password \
  --user-pool-id us-east-1_EXAMPLE \
  --username newuser@example.com \
  --password 'TempPassword!23' \
  --no-permanent \
  --region us-east-1
```

Hand the temporary password to the user via a password manager share, a 1Password link, or another secure channel. At first login they will be required to set a permanent password.

> **Why two steps?** By default the `admin user create` response does **not** include a `temporary_password` field. The backend sets it to `null` so that creator logs, screenshots, and shell history never contain a reusable credential. If you need the legacy behaviour (the plaintext in the response), set `EXPOSE_TEMPORARY_PASSWORD=true` on the backend ECS task definition before deploying. This is not recommended for production.

#### From the web UI

Go to **Users -> New user**. Fill in:

| Field            | Notes |
| ---------------- | ----- |
| Email            | Used as the Cognito username. Must be unique in the deployment. |
| Role             | `user` or `team_lead`. The `admin` option is disabled unless `ALLOW_ADMIN_CREATION=true` is set on the backend. |
| Tenant           | Leave blank for `default-org`. |
| Credit override  | Leave blank to inherit the tenant's `default_credit`. |

The UI does **not** surface a temporary password either; after submitting the form, follow the same `aws cognito-idp admin-set-user-password --no-permanent` step described above.

### Listing users

```bash
stratoclave admin user list [--role R] [--tenant T] [--limit N]
```

`--limit` defaults to `50`. The command prints a fixed-width table of email, user_id, tenant, roles, total credit, and remaining credit.

### Inspecting a single user

```bash
stratoclave admin user show <user_id>
```

### Moving a user to another tenant

```bash
stratoclave admin user assign-tenant <user_id> \
  --tenant <new_tenant_id> \
  [--new-role user|team_lead] \
  [--total-credit N]
```

The backend:

1. Archives the current `user_tenants` row.
2. Creates a new `user_tenants` row with `status=active`, applying either `--total-credit` or the new tenant's `default_credit`.
3. Updates the Cognito attribute `custom:org_id`.
4. Calls `AdminUserGlobalSignOut` to invalidate all of the user's sessions, forcing them to re-authenticate.

### Adjusting a user's credit

```bash
stratoclave admin user set-credit <user_id> --total N        # set the per-user token cap
stratoclave admin user set-credit <user_id> --unlimited      # lift the per-user token cap
stratoclave admin user set-credit <user_id> --reset-used     # keep the cap, clear usage
```

Exactly one of `--total` / `--unlimited` / `--reset-used` is required (`--total` and `--unlimited` are mutually exclusive); `--reset-used` may accompany a cap change. `--reset-used` zeros `credit_used`, which is useful at the start of a new billing period. The change is immediate; the user's next request is evaluated against the new values.

**What `--unlimited` does — and does not — do.** It lifts only the *per-user token cap*. The **tenant dollar pool** and the **per-model quota** still apply, so an unlimited user can still be stopped with `402 tenant_pool_exhausted` or `402 model_quota_exhausted`. It is not an unlimited-spend grant. If a tenant has no dollar pool configured, the per-user cap is that tenant's only per-user guardrail — grant `--unlimited` there deliberately. In the CLI and API the lifted cap surfaces as `unlimited: true` rather than the raw sentinel integer.

Team leads can perform the same operation for plain `user`-role members of tenants they own — see [Team-lead delegation](#team-lead-delegation).

### Team-lead delegation

A team lead can set, reset, or lift the token cap of the plain users in a tenant they own, without admin involvement:

```bash
stratoclave team-lead tenant set-member-credit <tenant_id> --email user@example.com [--total N | --unlimited | --reset-used]
```

This is gated by a dedicated permission, `users:update-own-tenant`, held by the `team_lead` role (and by `admin` via the `users:*` wildcard). A team lead can only touch members whose role is `user`; targeting an admin or another team lead returns `403` (audited as `team_lead_member_credit_denied`), and an email that is not an active member of the owned tenant returns `404`. Successful changes are audited as `team_lead_member_credit_overwritten`; the admin equivalent is `credit_overwritten`.

Because `users:update-own-tenant` is new, the permissions seed version in `backend/permissions.json` was bumped; the backend re-seeds the `stratoclave-permissions` table for the `team_lead` role automatically on the next startup after deploy (no manual DynamoDB step).

### Removing a user

```bash
stratoclave admin user delete <user_id>
```

What happens:

1. The user is deleted from Cognito (they can no longer log in).
2. The row in `stratoclave-users` is removed.
3. Rows in `stratoclave-user-tenants` are archived (not deleted), preserving historical membership.
4. `stratoclave-usage-logs` entries are preserved, so audit history remains attributable.

Guardrails:

- Deleting yourself is rejected with HTTP `409`.
- Deleting the last remaining `admin` is rejected with HTTP `409`.

---

## Managing tenants

A **tenant** is an organizational unit that owns a credit pool. Tenants typically correspond to teams, departments, or customer accounts.

### Creating a tenant

```bash
stratoclave admin tenant create --name "Team A" \
  [--team-lead <user_id> | --team-lead-email lead@example.com] \
  [--default-credit N]
```

At most one of `--team-lead` or `--team-lead-email` may be provided. If both are omitted, ownership defaults to the sentinel string `admin-owned`, which means "shared, visible only to admins". The `--team-lead-email` form is resolved to a Cognito sub on the client side via `admin user list`.

### Listing and inspecting tenants

```bash
stratoclave admin tenant list [--limit N]
stratoclave admin tenant show <tenant_id>
stratoclave admin tenant members <tenant_id>
stratoclave admin tenant usage <tenant_id> [--since-days N]
```

Compared to the `team-lead` variant, `admin tenant members` includes `user_id` in the output.

### Reassigning ownership

```bash
stratoclave admin tenant set-owner <tenant_id> \
  [--team-lead <user_id> | --team-lead-email lead@example.com]
```

Critical operation: audit logs capture both actor and previous owner. The previous owner immediately loses visibility into the tenant.

### Archiving a tenant

```bash
stratoclave admin tenant delete <tenant_id>
```

Archiving is soft: the row is flagged `status=archived`, but usage logs and user-tenant history are preserved. The `default-org` tenant cannot be archived. Users who had the tenant as their active tenant are not automatically reassigned; archive only tenants that already have zero active members.

### Shadow VSR (Savings Certificate advisory)

**Shadow VSR** is a local, rule-based judge that, for each request, records whether a cheaper same-family model would plausibly have sufficed. It is **advisory only**: it never changes which model runs, how the request is routed, or what is billed — the client's model is always what executes and what is charged. The advisory is written to the decision log so the offline **Savings Certificate** can report the *potential* saving of having followed it. Because it never acts, it cannot overspend, mis-route, or corrupt the ledger.

It is a **per-tenant** setting with a tri-state value:

| Stored value | Behaviour |
| ------------ | --------- |
| `true`       | Shadow judge runs for this tenant (advisories recorded). |
| `false`      | Shadow judge is off for this tenant. |
| unset (`null`) | Follow the global default (`STRATOCLAVE_SHADOW_VSR`, dark unless set to a truthy value). |

**New tenants are provisioned with `shadow_vsr = true` by default**, so a Savings Certificate begins accruing from week one. Set `STRATOCLAVE_SHADOW_VSR_NEW_TENANT_DEFAULT` to a falsy value (`false`/`0`/`no`/`off`) to disable that default fleet-wide. The provisioning write is an explicit, audited, non-clobbering single-attribute update — it never overwrites an existing routing config.

Toggle it per tenant on the tenant's routing config (web UI **Tenant → Routing config**, or the routing-config PUT). The routing-config editor round-trips `shadow_vsr`, so saving other routing changes does not drop it; a **non-UI** automation that PUTs a routing config **without** `shadow_vsr` resets it to `null` (follow-the-global-default) — include `shadow_vsr` in scripted payloads exactly as you include `chain`/`quotas`.

**Operator kill-switch.** `STRATOCLAVE_SHADOW_VSR_FORCE_OFF` set to a truthy value (`true`/`1`/`yes`/`on`) forces the judge dark for **every** tenant regardless of stored preference. It is read per request, so it stops the fleet immediately with no redeploy or per-tenant config rewrite — use it if the judge ever misbehaves.

---

## SSO: trusted AWS accounts

Stratoclave accepts federated logins from AWS-native identities: IAM Identity Center users, SAML-federated roles, IAM users, and EC2 instance profiles. You allow-list the AWS accounts that are permitted to federate and optionally specify per-account provisioning rules.

### Supported identity types

| Identity type        | `identity_type`    | Typical source |
| -------------------- | ------------------ | -------------- |
| SSO user             | `sso_user`         | IAM Identity Center (`session_name == email`). |
| Federated role       | `federated_role`   | SAML or enterprise IdP via `AssumeRoleWithSAML`. |
| IAM user             | `iam_user`         | Long-lived IAM user with access keys. |
| EC2 instance profile | `instance_profile` | Role assumed via EC2 instance metadata. |

Only `sso_user` and `federated_role` are accepted by default. `iam_user` and `instance_profile` must be explicitly opted in per trusted account because multiple humans can share them.

### Adding a trusted account

Administered through the web UI (**Trusted Accounts -> Add account**) or by calling `POST /api/mvp/admin/trusted-accounts` directly. A `stratoclave admin trusted-account ...` family of CLI subcommands is not yet available (see [Known limitations](CLI_GUIDE.md#known-limitations)).

| Field                   | Notes |
| ----------------------- | ----- |
| AWS Account ID          | 12-digit account number. |
| Provisioning policy     | `invite_only` (default, safest) or `auto_provision`. |
| Allowed role patterns   | Glob patterns matched against the assumed-role name. **Required: an empty list denies every assumed-role login.** Listing a pattern asserts that these roles' `RoleSessionName` is set by an identity provider (`AWSReservedSSO_*`, or a SAML federation role whose trust policy admits only the identity provider) — every identity on this path is read out of that session name, and whoever can call `sts:AssumeRole` on a role directly chooses it. Do not list a role that a principal can assume directly. |
| Allow IAM user          | Off by default. Opt in only for break-glass or automation accounts. |
| Allow instance profile  | Off by default. Strongly discouraged for interactive use. |
| Default tenant / credit | Applied to auto-provisioned users unless an invite overrides it. |

> **Upgrading an existing deployment.** A trusted account created with no role
> patterns used to accept any role in that account; it now denies until patterns are
> set. If SSO logins start returning 403 with "has no allowed role patterns
> configured", add the pattern your identity provider uses — for IAM Identity Center
> that is `AWSReservedSSO_*`, and narrower is better (`AWSReservedSSO_Developer_*`).

### Invite-only vs. auto-provisioning

- `invite_only` (recommended): no user can log in until an administrator pre-registers their email. Safest for production.
- `auto_provision`: any caller from the account whose session name matches a valid email is created on demand with role `user`. Suitable for internal-only, IdP-backed accounts where every SSO user is trusted.

**Invites always win.** Even under `auto_provision`, if an invite exists for the incoming email, its role, tenant, and credit override the account-level default.

### Enterprise SAML where `session_name != email`

Some enterprise IdPs set the session name to an opaque identifier instead of the user's email. To map these:

1. Collect the session name (visible in CloudTrail after a failed login).
2. Create an invite with `Email = user@example.com` **and** `IAM user name = <session-name>`.
3. The next login from that session provisions a Stratoclave user keyed on the email.

### Disabling a trusted account

Deleting a trusted account also deletes its pending invites. Existing Stratoclave users that were provisioned from the account keep working until you delete them explicitly with `stratoclave admin user delete <user_id>`.

---

## API keys

Stratoclave issues long-lived API keys of the form `sk-stratoclave-...` for machine-to-machine access, CI jobs, and integrations including the bundled CLI and Claude Desktop Cowork.

Scopes carried by a key:

- `messages:send` -- call `POST /v1/messages` (Anthropic Messages API).
- `responses:send` -- call `POST /openai/v1/responses` (OpenAI Responses API on bedrock-runtime).
- `usage:read-self` -- read the owner's own usage.

Keys for codex users typically need `responses:send` only; keys for
Claude Code or Cowork need `messages:send` only. The two scopes are
independent — a key with one cannot reach the route gated by the other.

### Issuing a key for yourself

Web UI: **Account -> API keys -> New key.** Or on the CLI:

```bash
stratoclave api-key create \
  --name "my-ci-key" \
  --scope messages:send \
  --scope usage:read-self \
  --expires-days 30
```

The full secret is shown exactly once. Store it immediately; the backend retains only the SHA-256 hash.

### Issuing a key on behalf of another user

The backend exposes `POST /api/mvp/admin/users/{user_id}/api-keys` for proxy issuance, useful for onboarding a headless service account that will never log in interactively. The audit log records both the actor and the `on_behalf_of` user.

A dedicated CLI subcommand is not yet available; until then, call the HTTP API directly:

```bash
curl -X POST "https://<your-deployment>.cloudfront.net/api/mvp/admin/users/$USER_ID/api-keys" \
  -H "Authorization: Bearer $(jq -r .access_token ~/.stratoclave/mvp_tokens.json)" \
  -H 'Content-Type: application/json' \
  -d '{"name": "pipeline-prod", "scopes": ["messages:send"], "expires_in_days": 90}'
```

Hand the returned plaintext to the user via a secure channel.

### Revoking a key

Revocation is immediate: the next request using the key returns `401 Unauthorized`.

- Self-service: **Account -> API keys -> Revoke**, or `stratoclave api-key revoke <key_id>` with the masked `key_id` that `stratoclave api-key list` prints.
- Admin override: **Admin -> API keys -> Revoke any key**, or `stratoclave api-key admin-revoke <key_id>` with the `key_id` from `stratoclave api-key admin-list`.

### Viewing all API keys (admin only)

```bash
stratoclave api-key admin-list [--include-revoked]
```

Each row includes the masked `key_id`, the `owner=<user_id>`, and the key's name.

---

## Viewing usage

### Global usage

`stratoclave admin usage show` (or the Admin Usage page in the web UI) queries `stratoclave-usage-logs`:

```bash
stratoclave admin usage show \
  [--tenant T] \
  [--user U] \
  [--since 2026-04-01T00:00:00Z] \
  [--until 2026-04-30T23:59:59Z] \
  [--limit N]
```

The backend picks an index in the order `tenant_id > user_id > full scan`. Always pass `--tenant` or `--user` when possible to avoid table scans.

### Per-tenant summary

```bash
stratoclave admin tenant usage <tenant_id> [--since-days N]
```

The web UI tenant detail page renders the same data as two bar charts (by model, by user) plus a CSV export.

### Per-user summary

Each user detail page in the web UI shows `credit_remaining`, `credit_used`, and a sparkline of the last 30 days of activity. The user list surfaces the same columns for at-a-glance review.

### Where prompts and responses go

The usage records above hold counts, ids and costs, not prompt or completion text (C12.7). [request-bodies.md](design/request-bodies.md) lists every table the deployment creates and what each holds, says which part is checked, and says where a body can be found instead.

If your organisation needs prompt history, turn on Amazon Bedrock model invocation logging with text delivery. That is a setting of the AWS account and region, not of this gateway: it records the bodies of each tenant served from that account and region at once, and it has to be set in each region the gateway calls. What those records say about which tenant and which user sent a request is in the same document.

---

## Handing the web URL to CLI users

Once you have deployed and bootstrapped an admin, share the deployment URL with your users:

```bash
stratoclave setup https://<your-deployment>.cloudfront.net    # your deployment URL
export STRATOCLAVE_API_ENDPOINT="https://<your-deployment>.cloudfront.net"
stratoclave auth login --email user@example.com
```

`stratoclave setup` fetches `/.well-known/stratoclave-config` from the backend and writes `~/.stratoclave/config.toml`. Users do **not** need to know the Cognito pool ID or client ID; `setup` discovers them automatically.

---

## Locking down after bootstrap

`scripts/bootstrap-admin.sh` requires the backend to be running with `ALLOW_ADMIN_CREATION=true`. This exposes `POST /api/mvp/admin/users` with `roles=['admin']` to any caller, which is intentional for the zero-state case but **must not remain enabled in production**.

After the first admin can log in, disable the flag:

1. In the environment used to run CDK, set `ALLOW_ADMIN_CREATION=false` (or unset it).
2. Redeploy the ECS stack:

   ```bash
   cd iac && npx cdk deploy <Prefix>EcsStack
   ```

3. (Optional) Force a new task to pick up the environment variable immediately:

   ```bash
   aws ecs update-service \
     --cluster <PREFIX>-cluster \
     --service <PREFIX>-backend \
     --force-new-deployment
   ```

From this point on, new admins can only be promoted by an existing admin via the Web UI.

---

## Audit log reference

The backend emits structured JSON logs to CloudWatch Logs group `/ecs/<prefix>-backend` for every privileged action. Logs are retained for **90 days** (three months) — this covers the typical SOC2/ISO27001 audit window. The log group is set to `RemovalPolicy.RETAIN` so it survives a `cdk destroy`. VPC Flow Logs are retained separately for **30 days** in CloudWatch.

Useful CloudWatch Logs Insights query:

```
fields @timestamp, event, actor_id, actor_email_hash, target_id, target_type, tenant_id
| filter event like /^admin_|^user_|^tenant_|^sso_|^trusted_account_|^api_key_|^credit_/
| sort @timestamp desc
```

Every field named there is one the writer emits, and
`backend/tests/test_audit_query_names_real_fields.py` compares the list against the
writer's own payload so this query cannot go stale without a test failing.

An audit line identifies the actor two ways and carries the address neither time.
`actor_id` is the identity to resolve against the Users table, and
`actor_email_hash` is a marker for the actor's address, and it is the same digest a
usage row carries as `user_email_hash`, so one actor can be matched across the audit
trail and the usage ledger. Searching by a known address therefore means computing
the marker first:

```bash
python3 -c "import sys; sys.path.insert(0, 'backend'); from dynamo.usage_logs import hash_user_email; print(hash_user_email('someone@example.com'))"
```

Then filter on the value it prints. Going the other way is not possible and is not
meant to be: the marker is what a line carries instead of the address. It is a
one-way digest with no key, so a reader holding a list of candidate addresses can
confirm which one produced a marker by computing each — that is pseudonymisation and
a log-hygiene measure, not anonymisation, and it should not be described as the
latter to an auditor. What it does buy is that an address is not sitting in plaintext
in a log group retained for 90 days.

For an SSO invite the invited address is the subject rather than the actor, so
`target_id` is a marker too. The invite record itself still holds the address, so
"who was invited" is answered from the invite, not from the log line.

| Event                                                                           | Emitted by |
| ------------------------------------------------------------------------------- | ---------- |
| `admin_created`, `user_created`, `user_deleted`                                 | `POST /DELETE /api/mvp/admin/users` |
| `tenant_created`, `tenant_updated`, `tenant_archived`, `tenant_owner_changed`   | `/api/mvp/admin/tenants[*]` |
| `tenant_shadow_vsr_provisioned_default`                                         | tenant creation (new-tenant shadow default) |
| `user_tenant_switched`, `credit_overwritten`                                    | user mutation endpoints |
| `sso_login_success`, `sso_login_denied`, `sso_user_provisioned`                 | `POST /api/mvp/auth/sso-exchange` |
| `sso_invite_created`, `sso_invite_deleted`                                      | `/api/mvp/admin/sso-invites[*]` |
| `trusted_account_created`, `trusted_account_updated`, `trusted_account_deleted` | `/api/mvp/admin/trusted-accounts[*]` |
| `api_key_created`, `api_key_revoked`                                            | `/api/mvp/{me,admin}/api-keys[*]` |

Every event carries `request_id` (propagated from the ALB header) so you can correlate a UI or CLI action with the exact backend log line.

---

## Password reset (administrator-assisted)

If a user forgets their password, force a reset via the AWS CLI:

```bash
aws cognito-idp admin-set-user-password \
  --user-pool-id <YOUR_USER_POOL_ID> \
  --username 'user@example.com' \
  --password 'TempPassword!23' \
  --no-permanent \
  --region us-east-1
```

`--no-permanent` returns the user to the `FORCE_CHANGE_PASSWORD` state; their next `stratoclave auth login` prompts for a new permanent password.

---

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| `stratoclave admin user create` returns an object where `temporary_password` is `null` | This is the intentional default. See [Provisioning a new user](#provisioning-a-new-user) and follow up with `aws cognito-idp admin-set-user-password --no-permanent`. |
| `stratoclave admin user create ... --role admin` returns `403` | `ALLOW_ADMIN_CREATION` is not `true` on the running backend task. Re-enable it for the duration of the bootstrap, then turn it back off. See [Locking down after bootstrap](#locking-down-after-bootstrap). |
| `stratoclave admin users list` returns a `clap` parse error | The noun is singular; run `stratoclave admin user list`. Same for `admin tenant list`. |
| `stratoclave api-key revoke` fails with "key not found" | Pass the masked `key_id` exactly as `api-key list` prints it (`sk-stratoclave-XXXX...YYYY`). A key owned by another user is revoked with `api-key admin-revoke`. The HTTP routes take the same `key_id`: `DELETE /api/mvp/me/api-keys/by-key-id/{key_id}` and `DELETE /api/mvp/admin/api-keys/by-key-id/{key_id}`; the older routes keyed by hash answer `410 Gone`. |
| Admin UI tiles look wrong after the initial deploy | Hard-reload with `Cmd+Shift+R` / `Ctrl+Shift+R` to bust CloudFront's cache of the SPA bundle. |
| Admin actions return `403` while other requests succeed | Your user record still has `roles=["user"]`. Use the web UI or call `PATCH /api/mvp/admin/users/{user_id}/roles` to add `admin`. |
| SSO login is rejected with `sso_login_denied` | Inspect the `reason` field in the matching `sso_login_denied` audit event. Common causes: trusted-account entry missing, role pattern mismatch, or identity type not opted in. |
| Inference returns `503 budget_unavailable` with `reason: routing_config_unavailable` | The task could not read the tenant's routing config and had no previously-read copy to fall back on. Requests fail closed rather than run without the tenant's allowlist and per-model quotas, so check the user-tenants table's health (throttling, IAM) — the condition clears on its own once reads succeed. Tasks that had already read the config keep serving from that copy and log `routing_config_read_failed_serving_stale`. |

Still stuck? Open an issue at [`littlemex/stratoclave`](https://github.com/littlemex/stratoclave/issues) with the `request_id` from the relevant audit event.

---

## Related documents

- [GETTING_STARTED.md](GETTING_STARTED.md) -- for end users.
- [CLI_GUIDE.md](CLI_GUIDE.md) -- reference for every `stratoclave` subcommand.
- [DEPLOYMENT.md](DEPLOYMENT.md) -- how to stand up a new Stratoclave deployment.
- [ARCHITECTURE.md](ARCHITECTURE.md) -- how the pieces fit together.
- [SECURITY.md](../SECURITY.md) -- reporting vulnerabilities and threat model.
