<!-- Last updated: 2026-12-22 -->
<!-- Applies to: Stratoclave main with the opencode wrapper (or later) -->

# Using Stratoclave with opencode

[opencode](https://opencode.ai) (`sst/opencode`) is a terminal AI coding agent
that, unlike `claude` and `codex`, is multi-provider by design: a single
session can hold several model providers at once and switch between them
interactively (`/models`). This guide shows how to point it at a Stratoclave
deployment so every call is authenticated, credit-accounted, and audit-logged
per user and per tenant, on whichever model family you pick.

## Contents

- [Prerequisites](#prerequisites)
- [Path A — `stratoclave opencode` wrapper (recommended)](#path-a--stratoclave-opencode-wrapper-recommended)
- [Verifying a successful call](#verifying-a-successful-call)
- [Choosing a model](#choosing-a-model)
- [Troubleshooting](#troubleshooting)
- [Security notes](#security-notes)
- [Internals (for the curious)](#internals-for-the-curious)

---

## Prerequisites

- `opencode` installed locally (`npm i -g opencode-ai`, or the official
  installer at [opencode.ai](https://opencode.ai)) and able to reach the
  deployment's CloudFront URL over HTTPS. Test with `opencode --version`.
- For OpenAI-family models (GPT-6 Sol/Astra, etc.) your deployment must also
  serve the OpenAI Responses route — the same `STRATOCLAVE_CODEX_ENABLED`
  prerequisite documented in
  [`CODEX_GUIDE.md`](./CODEX_GUIDE.md#prerequisites). If it is not enabled, or
  your role lacks `responses:send`, the wrapper still works for Anthropic
  models; it just declares one provider instead of two (see "Partial scope"
  below).
- Your stratoclave user role should carry `messages:send` and, for the OpenAI
  route, `responses:send`. Check `backend/permissions.json` for the live
  permission table.

## Path A — `stratoclave opencode` wrapper (recommended)

The wrapper handles key minting, config injection, and revocation
automatically. **Use this path for interactive work.**

```bash
# One-time per shell or per machine
cd cli && cargo build --release
export PATH="$PWD/target/release:$PATH"

# Bootstrap your CLI config (idempotent; overwrites with backup)
stratoclave setup https://<your>.cloudfront.net

# Sign in once (token lasts ~1 h; re-run when expired)
stratoclave auth login --email you@example.com           # password
# or
stratoclave auth sso --profile your-aws-sso-profile      # SSO / saml2aws / IAM user

# Run opencode through Stratoclave. Trailing args are passed through.
stratoclave opencode -- run "Explain this repo"
stratoclave opencode                                       # interactive TUI

# Or start on a specific model instead of the deployment's Anthropic default:
stratoclave opencode --model openai.gpt-6.2-sol -- run "Explain this repo"
```

What `stratoclave opencode` does under the hood:

1. Mints **one** ephemeral `sk-stratoclave-*` key covering **both**
   `messages:send` and `responses:send`, expiring in 30 minutes, marked
   `ephemeral=true` so it does not count against your 5-active-key cap. This
   is wider than `claude_cmd`/`codex_cmd` each mint (one scope apiece) —
   deliberately: opencode can switch between a Claude and an OpenAI model in
   the same session, and a key narrowed to only one of them would make that
   switch fail with a confusing 403 rather than the thing opencode is
   actually built to do. If your role can only be granted one of the two
   scopes, minting falls back to that single scope (see "Partial scope").
2. Builds a JSON document declaring one or two providers —
   `stratoclave-anthropic` (`@ai-sdk/anthropic`, `<endpoint>/v1`) and, when
   the second scope was granted, `stratoclave-openai` (`@ai-sdk/openai`,
   `<endpoint>/openai/v1`, the same route `stratoclave codex` uses) — each
   with `options.apiKey` set to the ephemeral key and, when any `x-sc-*`
   flag is given, `options.headers` carrying it. The OpenAI-family provider
   deliberately uses our own id, NOT opencode's well-known `openai` provider
   id, even though reaching that id's built-in Responses-mode behavior was
   an earlier draft of this wrapper — see "Internals" below for why reusing
   it is unsafe and unnecessary. The document also sets `enabled_providers`
   to just these one or two ids and `small_model` to the same starting
   model, so a provider opencode would otherwise auto-load from an env var
   or `auth.json` is not reachable, and background tasks (session title
   generation, etc.) do not silently pick a different provider.
3. Passes that document to the `opencode` subprocess via the
   `OPENCODE_CONFIG_CONTENT` environment variable. opencode loads this after
   any project or global `opencode.json`/`opencode.jsonc`, so it wins — for
   the keys it sets — over anything already on disk, without the wrapper ever
   writing a file itself, unlike `stratoclave codex`'s temporary `CODEX_HOME`.
   It is not a sandbox; see "Security notes" for what it does not cover.
4. On exit (success, failure, or `Ctrl-C`), revokes the ephemeral key via
   `DELETE /api/mvp/me/api-keys/by-key-id/{key_id}`. The 30-minute TTL is the
   safety net if revoke fails.

### Partial scope

If the dual-scope mint is refused with HTTP 403 (your role can get
`messages:send` but not `responses:send`, or the deployment does not serve
the OpenAI route) AND you did not ask for an OpenAI-family model, the
wrapper mints a single-scope key instead of failing outright, declares only
`stratoclave-anthropic`, and prints a `[WARN]` line saying the
`stratoclave-openai` provider is unavailable this session. Requesting an
OpenAI-family model with `--model`/`--model-pin` in that situation is a hard
error with a clear message, rather than opencode offering a model it cannot
actually reach. Any OTHER mint failure (an expired session, a timeout, a 5xx)
is reported as-is and does NOT trigger this fallback — a transient failure
should not look like a scope problem.

### Session length

This wrapper does not implement a credential refresh. The ephemeral key is
minted once, handed to the child via `OPENCODE_CONFIG_CONTENT`, and revoked
on exit — the same as `stratoclave claude` and `stratoclave codex`, neither of
which refreshes its key mid-run either, so `stratoclave opencode` does not
behave any worse. A session running past the 30-minute mark starts getting
`401`s from the gateway on its next request, and opencode surfaces that as an
HTTP error rather than hanging or silently falling back to some other
provider. There is no equivalent of `codex`'s "looks like a network retry but
is actually a policy refusal" log line to translate here, so none was added —
if you hit this, just relaunch `stratoclave opencode`. (An opencode plugin
could in principle customize how credentials are read; the config this
wrapper generates does not do that.)

Sensitive env vars (`AWS_PROFILE`, `AWS_REGION`, `AWS_BEARER_TOKEN_BEDROCK`,
`CLAUDE_CODE_USE_BEDROCK`, `OPENAI_API_KEY`, `STRATOCLAVE_*`) are scrubbed or
overridden before spawning the child, so the opencode agent — and anything it
execs (MCP servers, tool subprocesses) — does not inherit your AWS or Cognito
credentials via the environment.

## Verifying a successful call

After running opencode through Stratoclave:

```bash
# Self usage summary (CLI). Should show a row for whichever model you used.
stratoclave usage show --since-days 1 --limit 5

# Or open the web console:
stratoclave ui open
# → "My usage" → "Tokens by model"
# → "API keys" → last_used_at on your key updates
```

## Choosing a model

With no `--model`/`--model-pin`, the wrapper declares the deployment's two
advertised defaults (`default_model` under `stratoclave-anthropic`,
`default_codex_model` under `stratoclave-openai` — the same values `stratoclave claude`
and `stratoclave codex` default to) and starts the session on the Anthropic
one. Passing `--model <id>` adds that id too (under whichever provider it
belongs to) and makes it the starting model instead; `--model-pin <id>`
without `--model` does the same, so the session never starts on a provider
whose pinned header names the other family.

Which provider a BARE `--model`/`--model-pin` id belongs to is decided by
asking the deployment itself first, not by guessing from the id's shape:
before anything else, the wrapper calls `GET /v1/models` and `GET
/openai/v1/models` on your own deployment (using your Cognito session, not
an ephemeral key — no key needs to exist yet) and checks which listing
actually contains the id, including its fully-qualified `us.<provider>.*`
inference-profile form, not just the short alias. An id either listing
confirms always wins. Below that, an unambiguous family marker in the id
itself (`openai.*`/`gpt-*`/anything containing `.openai.`, mirrored for
`anthropic.*`/`claude-*`/`.anthropic.`) decides next, even if a listing
positively claims the opposite id is absent elsewhere — the marker is
trusted over elimination, not the other way around. Only once neither
listing confirms the id AND it carries no family marker does elimination
apply: if a listing cannot be fetched at all (network error, timeout), its
absence is not treated as "this id does not exist there", so the OTHER
listing's own result, when it positively rules the id out there, still
decides the provider over an unguided default. An id neither listing can
confirm or rule out, and with no family marker either, falls back to the
plain Anthropic default — which exists purely as a last resort and can be
wrong for an id shaped unlike any recognized pattern. A `--model` value
may also be an explicit
`provider/model` string (`stratoclave-openai/openai.gpt-6.2-sol` or
`stratoclave-anthropic/us.anthropic...`) to skip this lookup entirely and
name the provider yourself.

opencode can only offer a model it has been told about, so switching to a
THIRD id inside the TUI (`/models`) requires relaunching with `--model` set to
that id. `GET /v1/models` and `GET /openai/v1/models` on your own deployment
are the authority on which names exist — the same two listings the wrapper's
own routing decision above reads; see
[`CODEX_GUIDE.md`](./CODEX_GUIDE.md#choosing-a-model-and-region) for the
OpenAI-family table, which also applies here.

## Troubleshooting

**opencode shows a 401/403 part-way through a long session**
— The 30-minute ephemeral key TTL expired (see "Session length" above).
Relaunch `stratoclave opencode`.

**`[WARN] Could not mint a key scoped to both messages:send and responses:send`**
— Your role only carries one of the two scopes, or the deployment does not
serve the OpenAI route. The session continues on the Anthropic route only;
see "Partial scope" above. Check `backend/permissions.json` if you expected
both.

**opencode falls back to a direct provider instead of Stratoclave**
— A project or global `opencode.json`/`opencode.jsonc` set `agent.<name>.model`
or a per-command model override to a provider OTHER than
`stratoclave-anthropic` / `stratoclave-openai`, or its own `enabled_providers`/
`disabled_providers`. `OPENCODE_CONFIG_CONTENT` wins over file-based config
for the keys it sets (including `enabled_providers`, which should block an
auto-loaded direct-provider credential), but it is not a sandbox — a session
that manually adds or switches provider inside opencode (`/models`) can still
leave this route (see `ChildLauncher::bypass_hint`, printed on exit if the
gateway recorded zero requests from the minted key).

**`HTTP 400 Tool type 'web_search' is not supported`**
— Only relevant on the `stratoclave-openai` route: Bedrock's bedrock-runtime endpoint
does not implement the `web_search` tool. See
[`CODEX_GUIDE.md`](./CODEX_GUIDE.md#troubleshooting) for the same issue as it
affects `codex`.

## Security notes

- The wrapper key holds `messages:send` and, when available, `responses:send`
  — nothing else. It cannot list users, manage tenants, or mint other keys.
  Compromising the opencode child process bounds blast radius to the
  per-user credit budget over the 30-minute key lifetime.
- The Cognito bearer and your AWS credentials are not exported into the
  opencode child's environment. MCP servers and tool processes started by
  opencode cannot read them via `/proc/<pid>/environ`, the way a direct env
  var would be.
- The generated `OPENCODE_CONFIG_CONTENT` document (plaintext ephemeral key
  included) lives in the child process's own environment and, depending on
  how opencode is run, may also be readable through its own local HTTP
  server or config-inspection surface if one is enabled — the same exposure
  `ANTHROPIC_API_KEY` (`stratoclave claude`) and `STRATOCLAVE_OPENAI_KEY`
  (`stratoclave codex`) already accept.
- This is a best-effort default, not an enforcement boundary: the backend's
  own scope check on the ephemeral key is the actual boundary, the same way
  it is for `claude_cmd`/`codex_cmd`.

## Internals (for the curious)

opencode resolves its configuration from several sources merged in priority
order; `OPENCODE_CONFIG_CONTENT` is read in
`packages/opencode/src/config/config.ts` and lands after every file-based
source (project, global, explicit `--config`) and before only a managed/MDM
policy. `packages/opencode/src/provider/provider.ts`'s `resolveSDK` spreads a
provider's `options` record — `apiKey`, `baseURL`, `headers`, and anything
else — directly into the real `@ai-sdk/anthropic` / `@ai-sdk/openai` factory
call. Model resolution (`getLanguage`) then calls, for a KNOWN well-known
provider id, a special-cased loader from the `custom(dep)` map; for the
literal id `openai` that loader is `sdk.responses(modelID)` — a hard-coded
override that only fires for that exact id, not for any custom provider name
or npm package choice. A custom id falls through to the generic
`sdk.languageModel(id)` accessor instead.

An earlier draft of this wrapper used the literal `openai` id specifically
to reach that special case, reasoning that the generic accessor speaks Chat
Completions rather than Responses (the gateway's OpenAI route only serves
`/openai/v1/responses`). Two things ruled that out:

1. `packages/opencode/src/plugin/index.ts`'s `internalPlugins()`
   unconditionally loads `CodexAuthPlugin`
   (`packages/opencode/src/plugin/openai/codex.ts`), which registers `auth: {
   provider: "openai", ... }` — an auth hook that, whenever the user has a
   stored ChatGPT OAuth login for that id (`ctx.auth?.type === "oauth"`),
   supplies its own `fetch` redirecting `/responses` calls to
   `https://chatgpt.com/backend-api/codex/responses`, on top of whatever
   `options.apiKey`/`baseURL` our config sets. Reusing the literal id would
   silently send OpenAI-family traffic (with our `x-sc-*` headers) to a
   third party for any user who has ever done that login.
2. The premise was also wrong: installing the exact version opencode 1.19.6
   bundles (`@ai-sdk/openai@3.0.88`, per `packages/opencode/package.json`)
   and reading `node_modules/@ai-sdk/openai/dist/index.js` shows
   `createOpenAI()`'s `languageModel`/default-call accessor
   (`createLanguageModel`) already calls `createResponsesModel`, which issues
   `path: "/responses"`. The generic `sdk.languageModel(id)` fallback
   therefore already reaches the Responses API for this npm package,
   regardless of provider id — no well-known-id trick needed at all.

So this wrapper uses its own id, `stratoclave-openai`, with
`@ai-sdk/openai`. It neither risks the ChatGPT-OAuth pivot above nor
replaces whatever the user's own `openai` provider entry was — unlike
`codex_cmd`, which does intentionally replace the whole `CODEX_HOME`
`config.toml` for the life of the wrapped process; this wrapper only adds
its own two provider entries alongside whatever else is on disk (see "What
this does and does not prevent" in the module for the limits of that).

This was verified against the actual source opencode ships on npm
(`opencode-ai@1.19.6`, `sst/opencode` tag `v1.19.6`) — the `main` branch has
already diverged to an unreleased 2.x rewrite with a different config package
layout, so it is not a reliable reference for this version.
