//! `stratoclave opencode -- [args]` subcommand.
//!
//! Launches [opencode](https://opencode.ai) (`sst/opencode`) as a child
//! process with `OPENCODE_CONFIG_CONTENT` pointing at `stratoclave`-owned
//! provider configuration, so model calls flow through the gateway instead
//! of a direct provider.
//!
//! ## Why this wrapper differs from `claude_cmd` / `codex_cmd`
//!
//! `claude` and `codex` are each locked to one wire format for the life of
//! the process (Anthropic Messages, OpenAI Responses respectively), so each
//! wrapper mints exactly one scope and points the child at exactly one
//! route. opencode is not: a single session can hold several providers at
//! once and switch models interactively (`/models`). Verified directly
//! against the source opencode actually ships on npm —
//! `opencode-ai@1.19.6` / `sst/opencode` tag `v1.19.6`
//! (`packages/opencode/src/config/config.ts`,
//! `packages/core/src/v1/config/provider.ts`,
//! `packages/opencode/src/provider/provider.ts`,
//! `packages/opencode/src/plugin/index.ts`,
//! `packages/opencode/src/plugin/openai/codex.ts`) — not against docs or the
//! `main` branch, which has already diverged to an unreleased 2.x rewrite
//! with a different config package layout.
//!
//!   * Config injection: `OPENCODE_CONFIG_CONTENT` (an env var opencode
//!     parses as a JSONC document). Entries from this source load after
//!     every file-based config (project, global, explicit `--config`) and
//!     only a managed/MDM policy outranks it for the KEYS it sets — it does
//!     not exclusively lock the session to our two providers by itself (see
//!     "What this does and does not prevent" below), so no temp
//!     `CODEX_HOME`-style directory is needed, but it is not a sandbox
//!     either.
//!   * Two provider entries are declared under our own ids:
//!     `stratoclave-anthropic` (`@ai-sdk/anthropic`, `<api_endpoint>/v1`,
//!     `messages:send`) and `stratoclave-openai` (`@ai-sdk/openai`,
//!     `<api_endpoint><codex_openai_base_path>`, `responses:send` — the same
//!     Bedrock OpenAI Responses endpoint `stratoclave codex` already uses).
//!     Both are present so a session can switch between a Claude and an
//!     OpenAI model without relaunching the wrapper, unless key minting can
//!     only get one scope (see "Partial scope" in `run`).
//!   * Deliberately NOT using opencode's own well-known provider id `openai`
//!     for the OpenAI-family provider, even though reusing it was an earlier
//!     draft of this wrapper: `packages/opencode/src/plugin/index.ts`'s
//!     `internalPlugins()` always loads `CodexAuthPlugin`
//!     (`packages/opencode/src/plugin/openai/codex.ts`), which registers an
//!     `auth` hook keyed on the literal provider id `openai` — line `auth: {
//!     provider: "openai", ... }`. That hook activates whenever the user has
//!     a stored ChatGPT OAuth login for that id (`ctx.auth?.type ===
//!     "oauth"`) and supplies its own `fetch` that redirects `/responses`
//!     calls to `https://chatgpt.com/backend-api/codex/responses` — on top
//!     of, not instead of, whatever `options.apiKey`/`baseURL` our config
//!     sets. For any user who has ever run opencode's ChatGPT login for the
//!     `openai` provider, reusing that id would silently send OpenAI-family
//!     traffic (plus our own `x-sc-*` headers) to a third party instead of
//!     the gateway. Using our own id avoids this entirely.
//!   * Forcing the Responses API (instead of Chat Completions, which the
//!     gateway's OpenAI route does not serve) therefore does not rely on
//!     opencode's well-known-id special case at all. It relies on
//!     `@ai-sdk/openai`'s OWN default behavior: verified by installing the
//!     exact version opencode 1.19.6 bundles (`@ai-sdk/openai@3.0.88`, per
//!     `packages/opencode/package.json`) and reading
//!     `node_modules/@ai-sdk/openai/dist/index.js` — `createOpenAI()`'s
//!     `languageModel`/default-call accessor (`createLanguageModel`) calls
//!     `createResponsesModel`, which issues `path: "/responses"`. So
//!     `getLanguage`'s generic fallback for a provider with no
//!     `modelLoaders` entry (`sdk.languageModel(model.api.id)`, in
//!     `provider.ts`) already reaches the Responses API for ANY provider id
//!     using this npm package — no well-known-id trick needed, and none of
//!     the auth-plugin risk above.
//!   * `x-sc-*` headers: `packages/opencode/src/provider/provider.ts`'s
//!     `resolveSDK` spreads provider-level `options.headers` straight into
//!     the `@ai-sdk/*` factory call, the same mechanism `stratoclave claude`
//!     (`ANTHROPIC_CUSTOM_HEADERS`) and `stratoclave codex` (the
//!     `http_headers` TOML key) already rely on, just reached a different
//!     way.
//!
//! Because opencode is multi-provider, the ephemeral key this wrapper mints
//! carries BOTH `messages:send` and `responses:send` rather than one — the
//! one place this wrapper intentionally asks for more than a single-purpose
//! wrapper would. If the caller's role can only be granted one of the two
//! (a scope-denied, HTTP 403 mint failure) AND the resolved starting model
//! does not itself need the missing scope, minting retries once with just
//! `messages:send` and the `stratoclave-openai` provider is omitted; any
//! other mint failure (timeout, 401, 5xx) is NOT retried under a reduced
//! scope — it is returned as-is, so a transient failure is reported as what
//! it is rather than silently downgrading the session. See `run`.
//!
//! ## What this does and does not prevent
//!
//! `OPENCODE_CONFIG_CONTENT` wins over file-based config for the keys it
//! sets, but it does not turn opencode into a sandbox. This wrapper also
//! sets `enabled_providers` (so a provider opencode would otherwise
//! autoload from an env var or `auth.json`, e.g. a real `ANTHROPIC_API_KEY`,
//! is not reachable) and `small_model` (so background tasks like session
//! title generation do not pick a different provider by default). It does
//! NOT stop a user's own config from setting `agent.<name>.model` or a
//! per-command model override to a third provider, and it does not stop a
//! session from manually adding a provider at runtime. Whether
//! `enabled_providers` replaces or concatenates with a value a hostile
//! pre-existing config already set for that same key has not been verified
//! against `mergeConfigConcatArrays`'s implementation — if it concatenates,
//! a config that already enables some other provider could still do so
//! alongside ours. Treat all of this the same way `claude_cmd`/`codex_cmd`'s
//! own `bypass_hint` treats their respective override surfaces: a
//! best-effort default, not an enforcement boundary — the backend's own
//! scope check on the ephemeral key is the actual boundary.
//!
//! ## Key TTL (no mid-session refresh)
//!
//! This wrapper does not implement a credential refresh: the ephemeral key
//! is minted once, handed to the child via `OPENCODE_CONFIG_CONTENT`, and
//! revoked on exit, the same as `stratoclave claude` and `stratoclave codex`
//! (both mint a fixed 30-minute `sk-stratoclave-*` key —
//! `ephemeral_key::DEFAULT_TTL_MINUTES` — and never refresh it mid-run), so
//! `stratoclave opencode` does the same thing, not something worse. A
//! session that outlives the TTL starts getting 401s from the gateway on its
//! next request; this is not silent (opencode surfaces the HTTP error), but
//! it is also not specially explained to the user the way `codex_cmd`'s
//! stderr-rewriting does for codex's own misleading retry log — there is no
//! equivalent "looks like a network error" problem to fix here, so none was
//! added. (An opencode plugin could in principle customize how credentials
//! are read; this wrapper's own generated config does not do that.)

use anyhow::{Context, Result};
use std::collections::HashSet;
use std::process::ExitCode;

use super::child_launcher::ChildLauncher;
use super::config::MvpConfig;
use super::ephemeral_key::mint_ephemeral_key_scoped;
use super::sc_headers::{ScHeaders, H_GROUP_ID, H_TASK_TAG, H_WORKFLOW_RUN_ID};
use super::tokens::load as load_tokens;

/// Provider id for the Anthropic Messages route in the generated config.
const PROVIDER_ANTHROPIC: &str = "stratoclave-anthropic";
/// Provider id for the OpenAI Responses (Bedrock) route in the generated
/// config. A custom id, deliberately NOT opencode's well-known `openai` id
/// — see the module doc comment for why reusing that id is unsafe.
const PROVIDER_OPENAI: &str = "stratoclave-openai";

/// npm packages behind each provider, hardcoded (never inferred from a
/// URL). `@ai-sdk/openai`'s default accessor reaches the Responses API for
/// ANY provider id, verified against the exact version opencode 1.19.6
/// bundles — see the module doc comment.
const NPM_ANTHROPIC: &str = "@ai-sdk/anthropic";
const NPM_OPENAI: &str = "@ai-sdk/openai";

/// Context window for every Anthropic-family model this wrapper declares, a
/// flat constant rather than a lookup table: every Claude model Stratoclave
/// currently serves (Opus/Sonnet 4.x/5.x on Bedrock) advertises 200k tokens.
/// Declared separately from `codex_context_window_for` so a Claude model id
/// never silently inherits that table's OpenAI-oriented fallback.
const ANTHROPIC_CONTEXT_WINDOW: u64 = 200_000;
const ANTHROPIC_OUTPUT_LIMIT: u64 = 128_000;

/// An approximate max-output-tokens figure for the declared OpenAI-family
/// models, sourced from the same AWS model cards `codex_context_window_for`
/// cites. opencode does not use this for billing — only for its own
/// context-budget bookkeeping — so a slightly conservative number is fine;
/// what matters is that it is non-zero (an absent/zero limit can make
/// opencode skip auto-compaction and hit a hard context error instead).
fn openai_output_limit_for(model: &str) -> u64 {
    // See `codex_cmd::bare_openai_family`: strips a `us.openai.`/`openai.`
    // prefix first, so the fully-qualified inference-profile id form (now
    // reachable here via `ModelCatalog`) sizes the same as its short alias.
    match super::codex_cmd::bare_openai_family(model) {
        "gpt-6.2-sol" => 128_000,
        "gpt-6.3-astra" => 130_000,
        _ => 128_000,
    }
}

/// A LAST-RESORT guess for which route a bare model id belongs to, used
/// only when `ModelCatalog::classify` cannot find the id in either of the
/// gateway's own listings (catalog fetch failed, or the id is not yet
/// visible to this caller). It is deliberately narrow — `openai.*` / `gpt-*`
/// / any id containing `.openai.` (so a region-prefixed inference-profile
/// id like `us.openai.gpt-6-sol` is recognized too, round-2 review M1) —
/// and deliberately wrong for ids outside that shape: a private alias with
/// no family marker at all, such as `my-custom-openai-alias`, matches none
/// of those patterns, so this function alone would misroute it to the
/// Anthropic Messages route and the backend would answer `400
/// invalid_model` naming the wrong route. That misrouting is exactly the
/// defect `ModelCatalog` exists to close: the gateway's own `GET /v1/models`
/// / `GET
/// /openai/v1/models` already know, for certain, which ids belong to which
/// route (every alias, including the full profile-id form), because that is
/// what an SDK probing either endpoint would be told too. This heuristic
/// only covers the gap when that authoritative answer is unavailable.
pub(crate) fn is_openai_model(model: &str) -> bool {
    let lower = model.to_ascii_lowercase();
    // `.contains(".openai.")` — not just `starts_with("openai.")` — so a
    // region-prefixed inference-profile id (`us.openai.*`, `jp.openai.*`,
    // `global.openai.*`, ...) is recognized too, without having to
    // enumerate every region code AWS might ever use (round-2 review M1).
    lower.starts_with("openai.") || lower.contains(".openai.") || lower.starts_with("gpt-")
}

/// The Anthropic-family mirror of `is_openai_model`, used by `classify` so
/// an unambiguous family marker on EITHER side can override an elimination
/// result (round-2 review M2) — see `ModelCatalog::classify`.
fn is_anthropic_model(model: &str) -> bool {
    let lower = model.to_ascii_lowercase();
    lower.starts_with("anthropic.") || lower.contains(".anthropic.") || lower.starts_with("claude-")
}

/// What the gateway itself says its model catalog is, fetched from the SAME
/// two listing endpoints (`GET /v1/models`, `GET /openai/v1/models`) any
/// Anthropic- or OpenAI-flavored SDK would probe — one row per alias,
/// including the fully-qualified `us.<provider>.<model>` inference-profile
/// form, not just the short names. Provider routing for a bare id is
/// decided from confirmed membership here FIRST; `is_openai_model`'s
/// name-shape guess runs next and OUTRANKS elimination (round-2 review
/// M2) — it is not limited to the case where neither side says anything.
/// Only once membership is unconfirmed AND the id carries no family marker
/// does elimination (one side positively ruling itself out) get a say, and
/// after that, the plain Anthropic default. See `classify` below for the
/// four steps in order.
///
/// Each side is `Option<HashSet<String>>`, not a bare `HashSet`: `None`
/// means that side's fetch failed (timeout, non-2xx, bad JSON) and nothing
/// is known about it, which is a different fact from `Some(set)` where the
/// fetch succeeded and `set` is the complete, authoritative membership
/// (possibly empty, if the deployment genuinely has zero models under that
/// route). Collapsing "failed" into "empty" would make `classify` treat a
/// transient OpenAI-listing failure identically to "the gateway positively
/// confirms no OpenAI models exist" — which resurrects exactly the defect
/// this type exists to close (`us.openai.gpt-6-sol` falling through to the
/// Anthropic route) every time that one HTTP call has a bad day, EVEN
/// though the catalog fetch otherwise works.
#[derive(Default)]
pub(crate) struct ModelCatalog {
    anthropic: Option<HashSet<String>>,
    openai: Option<HashSet<String>>,
}

impl ModelCatalog {
    /// Precedence (round-2 review M2 — the straight "membership, then
    /// elimination, then default" order let elimination override an
    /// id's own unambiguous family marker, e.g. an OpenAI listing fetch
    /// failure sending a plain `claude-...` id to OpenAI):
    ///
    /// 1. Confirmed membership — a listing that was actually fetched and
    ///    actually contains the id. The strongest signal available.
    /// 2. An unambiguous family marker in the id itself
    ///    (`openai.`/`.openai.`/`gpt-`, `anthropic.`/`.anthropic.`/
    ///    `claude-`). A real id that simply is not (yet) listed — not
    ///    promoted, a stale cache, a fetch failure — still names its own
    ///    family; that beats inferring the opposite family from the OTHER
    ///    side's absence.
    /// 3. Elimination — one side's fetch succeeded and positively does
    ///    NOT list the id, while the other side's fetch failed outright.
    ///    Trusting the confirmed absence over a blind default is still
    ///    better than guessing, for an id with no family marker at all.
    /// 4. Default (Anthropic) — no signal from any of the above: both
    ///    fetches failed, or both succeeded without mentioning the id, and
    ///    it is not shaped like either family.
    fn classify(&self, model: &str) -> &'static str {
        // Case-insensitive on purpose: `is_openai_model`'s shape guess
        // already lowercases before matching, so a catalog that compared
        // case-sensitively would be inconsistent with its own fallback —
        // an id like `US.OPENAI.GPT-6-SOL` would miss an exact-case catalog
        // entry and then get classified by the (case-insensitive) shape
        // guess instead, even when the catalog actually has the answer.
        let member = |set: &HashSet<String>| set.iter().any(|m| m.eq_ignore_ascii_case(model));
        let in_openai = self.openai.as_ref().map(member);
        let in_anthropic = self.anthropic.as_ref().map(member);

        // 1. Confirmed membership. OpenAI checked first only because that
        // is the route being closed by this type; see the test
        // `an_id_listed_on_both_sides_prefers_openai` for the
        // (undefined-upstream, but tested) tie-break when an id is somehow
        // listed on both sides.
        if in_openai == Some(true) {
            return PROVIDER_OPENAI;
        }
        if in_anthropic == Some(true) {
            return PROVIDER_ANTHROPIC;
        }

        // 2. Unambiguous family marker overrides elimination.
        if is_openai_model(model) {
            return PROVIDER_OPENAI;
        }
        if is_anthropic_model(model) {
            return PROVIDER_ANTHROPIC;
        }

        // 3. Elimination, then 4. default.
        match (in_openai, in_anthropic) {
            (Some(false), None) => PROVIDER_ANTHROPIC,
            (None, Some(false)) => PROVIDER_OPENAI,
            _ => PROVIDER_ANTHROPIC,
        }
    }
}

#[derive(serde::Deserialize)]
struct ModelListEntry {
    id: String,
}

#[derive(serde::Deserialize)]
struct ModelListResponse {
    data: Vec<ModelListEntry>,
}

/// Fetch one listing endpoint's `data[].id` set. Used for both `/v1/models`
/// (Anthropic) and `/openai/v1/models` (OpenAI) — same shape, same auth: the
/// caller's own Cognito access_token as a bearer. A JWT is not
/// scope-narrowed the way an API key is (`user_has_permission` only checks
/// `user.roles` for JWT auth — see `backend/mvp/authz.py`), so this can run
/// BEFORE any ephemeral key is minted, with no chicken-and-egg between
/// "need a key to ask what models exist" and "need to know what models
/// exist to decide which key scopes to ask for".
async fn fetch_model_ids(
    client: &reqwest::Client,
    url: &str,
    bearer: &str,
) -> Result<HashSet<String>> {
    let resp = client
        .get(url)
        .bearer_auth(bearer)
        .send()
        .await
        .with_context(|| format!("Failed to reach {url}"))?;
    let status = resp.status();
    if !status.is_success() {
        anyhow::bail!("{url} answered HTTP {status}");
    }
    let parsed: ModelListResponse = resp
        .json()
        .await
        .with_context(|| format!("Failed to parse the {url} response"))?;
    Ok(parsed.data.into_iter().map(|entry| entry.id).collect())
}

/// Build the catalog used for this invocation's routing decisions. Each
/// half fails SOFT (an `eprintln` warning, `None`) rather than aborting the
/// whole command: a transient listing failure must not stop `--model` from
/// launching at all when `ModelCatalog::classify` can still make a reasonable
/// decision — either from the OTHER side's successful listing, or, lacking
/// that too, the name-shape guess — the same "best-effort default, not an
/// enforcement boundary" posture the module doc comment already describes
/// for `OPENCODE_CONFIG_CONTENT` itself. The two fetches run concurrently
/// (`tokio::join!`), sharing one client: sequential 10s-timeout calls would
/// otherwise add up to 20s of startup latency in the worst case for no
/// benefit, since neither fetch depends on the other's result.
async fn fetch_model_catalog(
    anthropic_base_url: &str,
    openai_base_url: &str,
    bearer: &str,
) -> ModelCatalog {
    let client = match reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(10))
        .user_agent(concat!("stratoclave-cli/", env!("CARGO_PKG_VERSION")))
        .build()
    {
        Ok(client) => client,
        Err(err) => {
            eprintln!(
                "[WARN] Could not build an HTTP client to list the gateway's model \
                 catalog ({err:#}); falling back to a name-shape guess for routing."
            );
            return ModelCatalog::default();
        }
    };
    let anthropic_url = format!("{anthropic_base_url}/models");
    let openai_url = format!("{openai_base_url}/models");
    let (anthropic_result, openai_result) = tokio::join!(
        fetch_model_ids(&client, &anthropic_url, bearer),
        fetch_model_ids(&client, &openai_url, bearer),
    );
    let anthropic = anthropic_result
        .inspect_err(|err| {
            eprintln!(
                "[WARN] Could not list Anthropic-family models from the gateway \
                 ({err:#}); routing for an id this call cannot confirm will fall \
                 back to its own family marker, or elimination from the OpenAI \
                 listing, or last-resort name-shape guessing — see ModelCatalog::classify."
            );
        })
        .ok();
    let openai = openai_result
        .inspect_err(|err| {
            eprintln!(
                "[WARN] Could not list OpenAI-family models from the gateway \
                 ({err:#}); routing for an id this call cannot confirm will fall \
                 back to its own family marker, or elimination from the Anthropic \
                 listing, or last-resort name-shape guessing — see ModelCatalog::classify."
            );
        })
        .ok();
    ModelCatalog { anthropic, openai }
}

/// Whether `model` already carries an explicit `stratoclave-anthropic/` or
/// `stratoclave-openai/` prefix — the same check `resolve_one` uses to
/// return before ever touching `catalog`. Shared so `run` can decide
/// whether fetching the catalog is worth doing at all BEFORE calling
/// `resolve_one`, rather than fetching unconditionally and discovering
/// afterward that the prefix made the fetch unnecessary.
fn has_explicit_provider_prefix(model: &str) -> bool {
    model.starts_with(&format!("{PROVIDER_ANTHROPIC}/"))
        || model.starts_with(&format!("{PROVIDER_OPENAI}/"))
}

/// Whether `run` needs to fetch the model catalog at all: only when at
/// least one of the given (non-`None`) values is a BARE id that would
/// actually reach `ModelCatalog::classify`. Two values that both carry an
/// explicit `provider/model` prefix — or no values at all — never consult
/// the catalog (`resolve_one` returns on the prefix branch without looking
/// at it, and `resolve_models` never calls `resolve_one` when neither flag
/// is given), so fetching it first would be a pure wasted round trip, and a
/// pure wasted risk of printing the "falling back to a name-shape guess"
/// warning for a classification nothing was going to use. This is the
/// `docs/OPENCODE_GUIDE.md`-documented "an explicit `provider/model` string
/// skips this lookup entirely" behavior.
fn needs_model_catalog(model_override: Option<&str>, model_pin: Option<&str>) -> bool {
    [model_override, model_pin]
        .into_iter()
        .flatten()
        .any(|value| !has_explicit_provider_prefix(value))
}

/// The actual decision `run` makes about whether to fetch the model
/// catalog at all, extracted so it is directly testable end-to-end against
/// a `wiremock` server (round-2 review M3) — unlike calling
/// `fetch_model_catalog` directly, a test against THIS function exercises
/// the exact decision+fetch pairing `run` relies on. That still does not
/// prove `run` itself goes on calling this function (no test drives `run`
/// end to end), so deleting the call from `run` would not fail any test
/// below — a known, accepted gap, not a claim this comment should make.
async fn catalog_for_invocation(
    model_override: Option<&str>,
    model_pin: Option<&str>,
    anthropic_base_url: &str,
    openai_base_url: &str,
    bearer: &str,
) -> ModelCatalog {
    if needs_model_catalog(model_override, model_pin) {
        fetch_model_catalog(anthropic_base_url, openai_base_url, bearer).await
    } else {
        ModelCatalog::default()
    }
}

/// The provider id and bare model id resolved for one requested model
/// string, which may already carry an explicit `provider/model` prefix (the
/// same format `--model`'s own help text documents) or may be a bare id to
/// classify against `catalog`. Used for `--model` AND to normalize
/// `--model-pin` before it is either used for routing decisions or placed
/// in the `x-sc-model-pin` header value sent to the backend — the pin
/// grammar allows `/`, so an unstripped prefix would otherwise reach the
/// backend as part of the pinned id.
fn resolve_one(model: &str, catalog: &ModelCatalog) -> (&'static str, String) {
    if let Some(rest) = model.strip_prefix(&format!("{PROVIDER_ANTHROPIC}/")) {
        return (PROVIDER_ANTHROPIC, rest.to_string());
    }
    if let Some(rest) = model.strip_prefix(&format!("{PROVIDER_OPENAI}/")) {
        return (PROVIDER_OPENAI, rest.to_string());
    }
    (catalog.classify(model), model.to_string())
}

/// Pure resolution of which models to declare under each provider and which
/// one opencode should start on, from `--model`, an optional (already
/// prefix-stripped) `--model-pin`, and the deployment's two defaults.
/// Extracted out of `run()` so the decision table is unit-testable without a
/// network call.
///
/// Precedence: an explicit `--model` always decides the starting model. With
/// no `--model` but a `--model-pin`, the pin decides the starting model too
/// (every request is forced onto the pin anyway, so starting anywhere else
/// is only a confusing first screen) and is additionally declared, avoiding
/// the inconsistency of opencode starting a session on a provider whose
/// pinned header names the other family. With both given AND naming
/// different families, the caller (`run`) rejects the combination before
/// this function is reached — see `families_conflict`. With neither, both
/// deployment defaults are declared and the session starts on the Anthropic
/// default.
pub(crate) fn resolve_models(
    model_override: Option<&str>,
    model_pin: Option<&str>,
    default_anthropic: &str,
    default_openai: &str,
    catalog: &ModelCatalog,
) -> (Vec<String>, Vec<String>, String) {
    let mut anthropic = vec![default_anthropic.to_string()];
    let mut openai = vec![default_openai.to_string()];

    let starting = model_override.or(model_pin);
    let default_ref = format!("{PROVIDER_ANTHROPIC}/{default_anthropic}");

    let Some(starting) = starting else {
        return (anthropic, openai, default_ref);
    };

    let (provider, bare) = resolve_one(starting, catalog);
    match provider {
        PROVIDER_OPENAI => {
            if !openai.contains(&bare) {
                openai.push(bare.clone());
            }
        }
        _ => {
            if !anthropic.contains(&bare) {
                anthropic.push(bare.clone());
            }
        }
    }
    (anthropic, openai, format!("{provider}/{bare}"))
}

/// Whether `--model` and `--model-pin` (both given) name conflicting
/// families — e.g. `--model <claude-id> --model-pin <openai-id>` — in which
/// case starting the session on one while every request is pinned to the
/// other's family would be silently inconsistent. `run` rejects this
/// combination outright rather than picking one. Classification goes
/// through `catalog` (see `resolve_one`), so a pair that a name-shape-only
/// guess would call "same family" because both happen to look
/// Anthropic-shaped — e.g. a bare Anthropic alias alongside a
/// fully-qualified `us.openai.*` profile id — is still caught when the
/// catalog actually knows the second one is OpenAI-family.
fn families_conflict(
    model_override: Option<&str>,
    model_pin: Option<&str>,
    catalog: &ModelCatalog,
) -> bool {
    match (model_override, model_pin) {
        (Some(m), Some(p)) => resolve_one(m, catalog).0 != resolve_one(p, catalog).0,
        _ => false,
    }
}

/// Build the JSON `OPENCODE_CONFIG_CONTENT` document.
///
/// `anthropic_models` / `openai` (when `Some`) are the model ids declared
/// under each provider (opencode only offers ids it has been told about —
/// unlike `codex`, which accepts any string and lets the backend reject it,
/// opencode needs each id present in its own `models` map to select it at
/// all). `default_model_ref` is the top-level `"provider/model"` string
/// opencode starts with. When `openai` is `None`, the `stratoclave-openai`
/// provider entry (and its scope) is omitted entirely — used when the
/// ephemeral key could only be minted with the `messages:send` scope.
pub(crate) fn opencode_config_json(
    anthropic_base_url: &str,
    openai: Option<(&str, &[String])>,
    anthropic_models: &[String],
    default_model_ref: &str,
    api_key: &str,
    headers: &ScHeaders,
) -> String {
    let mut header_map = serde_json::Map::new();
    for (name, value) in headers.iter() {
        header_map.insert(
            name.to_string(),
            serde_json::Value::String(value.to_string()),
        );
    }

    let models_object = |ids: &[String],
                         context_for: &dyn Fn(&str) -> u64,
                         output_for: &dyn Fn(&str) -> u64|
     -> serde_json::Value {
        serde_json::Value::Object(
            ids.iter()
                .map(|id| {
                    (
                        id.clone(),
                        serde_json::json!({
                            "tool_call": true,
                            "limit": {
                                "context": context_for(id),
                                "output": output_for(id),
                            },
                        }),
                    )
                })
                .collect(),
        )
    };

    let provider_entry =
        |npm: &str, base_url: &str, models: serde_json::Value| -> serde_json::Value {
            let mut options = serde_json::json!({
                "apiKey": api_key,
                "baseURL": base_url,
            });
            if !header_map.is_empty() {
                options["headers"] = serde_json::Value::Object(header_map.clone());
            }
            serde_json::json!({
                "npm": npm,
                "options": options,
                "models": models,
            })
        };

    let mut provider = serde_json::Map::new();
    let mut enabled_providers = vec![PROVIDER_ANTHROPIC.to_string()];
    provider.insert(
        PROVIDER_ANTHROPIC.to_string(),
        provider_entry(
            NPM_ANTHROPIC,
            anthropic_base_url,
            models_object(
                anthropic_models,
                &(|_: &str| ANTHROPIC_CONTEXT_WINDOW),
                &(|_: &str| ANTHROPIC_OUTPUT_LIMIT),
            ),
        ),
    );
    if let Some((openai_base_url, openai_models)) = openai {
        enabled_providers.push(PROVIDER_OPENAI.to_string());
        provider.insert(
            PROVIDER_OPENAI.to_string(),
            provider_entry(
                NPM_OPENAI,
                openai_base_url,
                models_object(
                    openai_models,
                    &super::codex_cmd::codex_context_window_for,
                    &openai_output_limit_for,
                ),
            ),
        );
    }

    let doc = serde_json::json!({
        "$schema": "https://opencode.ai/config.json",
        "model": default_model_ref,
        "small_model": default_model_ref,
        "enabled_providers": enabled_providers,
        "provider": provider,
    });
    // `to_string` (not pretty): this travels as a single environment variable
    // value, and compact JSON has no newlines to worry about surviving that.
    serde_json::to_string(&doc).expect("generated config is valid JSON by construction")
}

/// Whether a `mint_ephemeral_key_scoped` failure looks like a scope-denied
/// (HTTP 403) response rather than something retrying under a reduced scope
/// would not fix (timeout, 401, 5xx, network error). `ephemeral_key.rs`
/// does not expose a typed status code, so this matches the literal string
/// its 403 branch always includes ("HTTP 403") — brittle in the abstract,
/// but both sides of the match live in this one crate and a test below pins
/// the exact string.
fn looks_scope_denied(err: &anyhow::Error) -> bool {
    format!("{err:#}").contains("HTTP 403")
}

/// Verify `candidate` shares `expected_origin`'s origin (scheme + host +
/// port) before the caller's own Cognito bearer token — broader than any
/// ephemeral key, see `fetch_model_catalog` — is ever sent to it.
///
/// `openai_base_url` is built by string-concatenating `config.api_endpoint`
/// with `config.codex_openai_base_path`, a value that comes from local
/// configuration (`STRATOCLAVE_CODEX_OPENAI_BASE_PATH` or the config file),
/// not from the network. Plain concatenation keeps `api_endpoint`'s own
/// host as the URL's authority in the overwhelmingly common case, but a
/// `codex_openai_base_path` value starting with `@` (e.g. `@evil.example/x`)
/// concatenated right after a bare host with no existing path would, once
/// parsed as a URL, read as userinfo-before-`@`-then-host —
/// `http://real-host@evil.example/x` — redirecting the bearer to a
/// different origin entirely. This check closes that regardless of how
/// implausible the config value would have to be: it is cheap, and the
/// alternative is trusting string concatenation to always compose two
/// independently-sourced strings into the URL shape intended.
fn assert_same_origin(expected_origin: &str, candidate: &str) -> Result<()> {
    let expected = url::Url::parse(expected_origin)
        .with_context(|| format!("Not a valid URL: {expected_origin}"))?;
    let actual =
        url::Url::parse(candidate).with_context(|| format!("Not a valid URL: {candidate}"))?;
    if expected.origin() != actual.origin() {
        anyhow::bail!(
            "Refusing to send credentials to {candidate}: its origin does not match \
             the configured API endpoint ({expected_origin}). This should not happen \
             from normal configuration — check STRATOCLAVE_CODEX_OPENAI_BASE_PATH / \
             `codex_openai_base_path` for a value that reads as an absolute URL or \
             userinfo."
        );
    }
    Ok(())
}

pub async fn run(
    args: &[String],
    model_override: Option<&str>,
    headers: &ScHeaders,
) -> Result<ExitCode> {
    let config = MvpConfig::load()?;
    let tokens = load_tokens()?;

    // Checked LOCALLY, before anything that would spend this token, so an
    // expired session fails once instead of once per catalog listing fetch
    // below (`catalog_for_invocation` makes one request per provider —
    // Anthropic and OpenAI — each a separate 401 on an expired token,
    // logged as its own `[WARN]` before the eventual key-mint `ERROR`).
    // One check here replaces "2 WARN + 1 ERROR" with one ERROR that says
    // the actual problem outright.
    if tokens.is_expired() {
        anyhow::bail!(
            "Your Stratoclave session is no longer valid (expired). Run \
             `stratoclave auth login` (or `auth sso`) and retry."
        );
    }

    let anthropic_base_url = format!("{}/v1", config.api_endpoint.trim_end_matches('/'));
    let openai_base_url = format!(
        "{}{}",
        config.api_endpoint.trim_end_matches('/'),
        config
            .codex_openai_base_path
            .as_deref()
            .unwrap_or("/openai/v1"),
    );

    // Unconditional, even on the no-fetch path below: `openai_base_url` is
    // used again later for the MINTED ephemeral key's `baseURL`, not only
    // for the catalog fetch — a same-origin check that only ran inside the
    // `needs_model_catalog` branch would leave that second, broader-reach
    // use unchecked (round-2 review M4).
    assert_same_origin(&config.api_endpoint, &anthropic_base_url)?;
    assert_same_origin(&config.api_endpoint, &openai_base_url)?;

    let catalog = catalog_for_invocation(
        model_override,
        headers.model_pin(),
        &anthropic_base_url,
        &openai_base_url,
        &tokens.access_token,
    )
    .await;

    if families_conflict(model_override, headers.model_pin(), &catalog) {
        anyhow::bail!(
            "--model and --model-pin name different model families (one Anthropic, \
             one OpenAI). Pick one family, or pass only one of the two flags."
        );
    }

    // Normalize the pin BEFORE it is used for routing or re-emitted as a
    // header: the pin grammar allows `/`, so `openai/<id>` would otherwise
    // reach the backend with our own provider prefix still attached.
    let normalized_pin = headers.model_pin().map(|p| resolve_one(p, &catalog).1);
    let headers = match &normalized_pin {
        Some(p) if Some(p.as_str()) != headers.model_pin() => {
            let mut group = None;
            let mut workflow = None;
            let mut task_tag = None;
            for (name, value) in headers.iter() {
                match name {
                    n if n == H_GROUP_ID => group = Some(value.to_string()),
                    n if n == H_WORKFLOW_RUN_ID => workflow = Some(value.to_string()),
                    n if n == H_TASK_TAG => task_tag = Some(value.to_string()),
                    _ => {}
                }
            }
            std::borrow::Cow::Owned(
                ScHeaders::validated(group, workflow, Some(p.clone()), task_tag)
                    .expect("stripping a provider prefix off an already-validated pin cannot un-validate it"),
            )
        }
        _ => std::borrow::Cow::Borrowed(headers),
    };
    let headers = headers.as_ref();

    let (anthropic_models, openai_models, default_model_ref) = resolve_models(
        model_override,
        normalized_pin.as_deref(),
        &config.default_model,
        &config.default_codex_model,
        &catalog,
    );
    let wants_openai = default_model_ref.starts_with(&format!("{PROVIDER_OPENAI}/"));

    // Mint the dual-scope wrapper key LAST among fallible setup steps (same
    // ordering discipline as claude_cmd/codex_cmd: nothing fallible between
    // a successful mint and run_with_revoke — the branches below either
    // return before any mint succeeds, or proceed straight to launch after
    // one does, so a key is never minted and then abandoned unrevoked).
    let dual_scope_result = mint_ephemeral_key_scoped(
        &config.api_endpoint,
        &tokens.access_token,
        "stratoclave-opencode-wrapper",
        &["messages:send", "responses:send"],
    )
    .await;

    let (key, openai_available) = match dual_scope_result {
        Ok(key) => (key, true),
        Err(dual_scope_err) if !wants_openai && looks_scope_denied(&dual_scope_err) => {
            eprintln!(
                "[WARN] Could not mint a key scoped to both messages:send and \
                 responses:send ({dual_scope_err:#}); retrying with messages:send \
                 only. The stratoclave-openai provider (GPT-family models) will \
                 not be available this session."
            );
            let key = mint_ephemeral_key_scoped(
                &config.api_endpoint,
                &tokens.access_token,
                "stratoclave-opencode-wrapper",
                &["messages:send"],
            )
            .await
            .context("Failed to mint ephemeral wrapper key for opencode")?;
            (key, false)
        }
        // Either the request specifically needs the OpenAI route (retrying
        // under a reduced scope could not help), or the failure was not a
        // scope denial (a timeout/401/5xx would not be fixed by asking for
        // less either) — return the original error unchanged in both cases.
        Err(dual_scope_err) => {
            return Err(dual_scope_err)
                .context("Failed to mint ephemeral wrapper key for opencode");
        }
    };

    let config_content = opencode_config_json(
        &anthropic_base_url,
        openai_available.then_some((openai_base_url.as_str(), openai_models.as_slice())),
        &anthropic_models,
        &default_model_ref,
        &key.plaintext_key,
        headers,
    );

    eprintln!(
        "[INFO] Launching opencode via Stratoclave proxy (default_model={}, key={})",
        default_model_ref, key.key_id
    );
    eprintln!(
        "[INFO] Child process uses an ephemeral key{} (the Cognito bearer and your \
         AWS credentials are not exported into its environment).",
        if openai_available {
            " scoped to messages:send + responses:send (opencode can switch \
             between Claude and OpenAI models mid-session)"
        } else {
            " scoped to messages:send only"
        }
    );
    if headers.model_pin().is_some() {
        eprintln!(
            "[WARN] --model-pin forces EVERY request onto the pinned model with no \
             cascade, on whichever route (Anthropic or OpenAI) you select inside \
             opencode. Expect higher cost if the pin is a large model."
        );
    }
    if !headers.is_empty() {
        eprintln!(
            "[INFO] Injecting x-sc-* headers: {}",
            headers
                .iter()
                .map(|(n, _)| n)
                .collect::<Vec<_>>()
                .join(", ")
        );
    }

    ChildLauncher::new("opencode")
        .env("OPENCODE_CONFIG_CONTENT", &config_content)
        .env_remove("OPENAI_API_KEY")
        .scrub_stratoclave_tokens()
        .scrub_aws_identity()
        .bypass_hint(
            "Check for a project or global opencode.json/opencode.jsonc setting \
             `agent.<name>.model`, a per-command model override, or its own \
             `enabled_providers` — OPENCODE_CONFIG_CONTENT wins for the keys it \
             sets, but it is not a sandbox (see the module's \"What this does and \
             does not prevent\" note). A session that manually adds or switches \
             provider inside opencode (`/models`) can also leave this route.",
        )
        .run_with_revoke(
            args,
            &config.api_endpoint,
            &tokens.access_token,
            &key.key_id,
        )
        .await
}

#[cfg(test)]
mod tests {
    use super::*;

    fn headers_with_group(group: &str) -> ScHeaders {
        ScHeaders::validated(Some(group.to_string()), None, None, None).unwrap()
    }

    #[test]
    fn catalog_membership_is_case_insensitive_like_the_shape_guess_fallback() {
        // Deliberately an id with NO family marker (`my-custom-openai-alias`,
        // not `us.openai.gpt-6-sol`): the latter would now also match at
        // step 2 (the shape guess), via `is_openai_model`'s own
        // case-insensitive lowercasing, making the test pass even if the
        // catalog's own `eq_ignore_ascii_case` membership check were
        // deleted. An unmarked id can only be resolved by catalog
        // membership, so this is the one case that actually exercises
        // `ModelCatalog::classify`'s case-insensitive comparison.
        let catalog = catalog_with(&["my-custom-openai-alias"], &[]);
        assert_eq!(catalog.classify("MY-CUSTOM-OPENAI-ALIAS"), PROVIDER_OPENAI);
    }

    #[test]
    fn an_id_listed_on_both_sides_prefers_openai() {
        // Undefined upstream behavior (a listing bug), but `classify` must
        // make SOME documented, tested choice rather than an unexamined
        // accident of match-arm order.
        let catalog = catalog_with(&["ambiguous-id"], &["ambiguous-id"]);
        assert_eq!(catalog.classify("ambiguous-id"), PROVIDER_OPENAI);
    }

    #[test]
    fn assert_same_origin_accepts_a_matching_origin_with_a_different_path() {
        assert!(assert_same_origin(
            "https://api.example.com",
            "https://api.example.com/openai/v1/models"
        )
        .is_ok());
    }

    #[test]
    fn assert_same_origin_rejects_a_different_host() {
        assert!(
            assert_same_origin("https://api.example.com", "https://evil.example.com/v1").is_err()
        );
    }

    #[test]
    fn assert_same_origin_rejects_the_userinfo_confusion_case() {
        // `codex_openai_base_path` starting with `@` concatenated onto a
        // bare host with no existing path parses as userinfo, redirecting
        // the authority to a different host entirely — exactly the case
        // this check exists to catch.
        assert!(assert_same_origin(
            "http://api.example.com",
            "http://api.example.com@evil.example.com/openai/v1"
        )
        .is_err());
    }

    #[test]
    fn assert_same_origin_rejects_a_scheme_downgrade() {
        assert!(
            assert_same_origin("https://api.example.com", "http://api.example.com/v1").is_err()
        );
    }

    #[test]
    fn openai_output_limit_matches_the_full_inference_profile_id_too() {
        // Same Major-9 finding as `codex_context_window_for`: the fully-
        // qualified `us.openai.*` id must size the same as its short alias.
        assert_eq!(
            openai_output_limit_for("us.openai.gpt-6.3-astra"),
            openai_output_limit_for("gpt-6.3-astra")
        );
        assert_eq!(openai_output_limit_for("us.openai.gpt-6.3-astra"), 130_000);
    }

    /// Build a catalog as if BOTH listing fetches succeeded (`Some`), with
    /// the given membership. Covers the common case tests want: a fully
    /// known catalog. Tests exercising a partially- or fully-failed fetch
    /// construct `ModelCatalog` directly with `None` on the relevant side.
    fn catalog_with(openai: &[&str], anthropic: &[&str]) -> ModelCatalog {
        ModelCatalog {
            openai: Some(openai.iter().map(|s| s.to_string()).collect()),
            anthropic: Some(anthropic.iter().map(|s| s.to_string()).collect()),
        }
    }

    #[test]
    fn model_family_heuristic() {
        assert!(is_openai_model("openai.gpt-6-sol"));
        assert!(is_openai_model("OPENAI.GPT-6.3-ASTRA"));
        assert!(is_openai_model("gpt-5.4"));
        assert!(!is_openai_model("us.anthropic.claude-opus-4-7"));
        assert!(!is_openai_model("anthropic.claude-haiku"));
        // Round-2 review M1: the shape guess now recognizes a
        // region-prefixed inference-profile id too (`<region>.openai.*`),
        // not just a bare `openai.`/`gpt-` prefix — this is the exact
        // reported real-machine id, and the shape guess alone now gets it
        // right, as one more layer of defense alongside `ModelCatalog`.
        assert!(is_openai_model("us.openai.gpt-6-sol"));
        assert!(is_openai_model("jp.openai.gpt-6-sol"));
        // A custom/private alias with NO family marker at all is exactly
        // what the shape guess still cannot get right by construction —
        // this is the case `ModelCatalog`'s actual catalog membership
        // check (tested below) exists to close, not the region-prefixed
        // case above.
        assert!(!is_openai_model("my-custom-openai-alias"));
    }

    #[test]
    fn an_unlisted_id_with_no_family_marker_falls_back_to_the_default() {
        // An id the catalog has never heard of, and that carries no family
        // marker either (see `catalog_membership_wins_even_when_it_disagrees_
        // with_the_shape_guess` for the case where the catalog DOES know),
        // still falls back to the Anthropic default rather than hard-failing
        // — there is nothing better to do with it.
        let empty = ModelCatalog::default();
        assert_eq!(
            resolve_one("my-custom-openai-alias", &empty),
            (PROVIDER_ANTHROPIC, "my-custom-openai-alias".to_string())
        );
    }

    #[test]
    fn catalog_membership_wins_even_when_it_disagrees_with_the_shape_guess() {
        // A deliberately adversarial catalog: an id that LOOKS Anthropic by
        // shape (no "openai."/"gpt-" prefix) but the OpenAI listing actually
        // contains. Membership must win — the catalog is the authority, the
        // shape guess is only the fallback for an unlisted id.
        let catalog = catalog_with(&["my-custom-openai-alias"], &[]);
        assert_eq!(
            resolve_one("my-custom-openai-alias", &catalog),
            (PROVIDER_OPENAI, "my-custom-openai-alias".to_string())
        );
    }

    #[test]
    fn needs_model_catalog_skips_the_network_call_when_every_value_is_prefixed() {
        // Neither flag given at all: nothing to classify, no fetch needed.
        assert!(!needs_model_catalog(None, None));
        // Both given values already carry an explicit provider prefix:
        // `resolve_one` returns on the prefix branch for each one without
        // ever looking at the catalog, so fetching it would be pure waste —
        // this is the `docs/OPENCODE_GUIDE.md`-documented "skips this
        // lookup entirely" behavior.
        assert!(!needs_model_catalog(
            Some("stratoclave-openai/openai.gpt-6-sol"),
            None
        ));
        assert!(!needs_model_catalog(
            None,
            Some("stratoclave-anthropic/us.anthropic.claude-opus-5-6")
        ));
        assert!(!needs_model_catalog(
            Some("stratoclave-openai/openai.gpt-6-sol"),
            Some("stratoclave-anthropic/us.anthropic.claude-opus-5-6")
        ));
        // A bare (unprefixed) value on either side DOES need the catalog.
        assert!(needs_model_catalog(Some("openai.gpt-6-sol"), None));
        assert!(needs_model_catalog(None, Some("us.openai.gpt-6-sol")));
        assert!(needs_model_catalog(
            Some("stratoclave-openai/openai.gpt-6-sol"),
            Some("us.anthropic.claude-opus-5-6")
        ));
    }

    #[test]
    fn a_failed_listing_fetch_does_not_resurrect_the_original_misroute() {
        // Unmarked ids (no `openai.`/`gpt-`/`anthropic.` shape) throughout:
        // `us.openai.gpt-6-sol` now carries its own family marker (round-2
        // review M1), so it resolves at step 2 regardless of what the
        // catalog says and would make these assertions pass even with
        // elimination (step 3) deleted — see the round-3 review finding on
        // this test. An unmarked id can only be resolved by membership or
        // elimination, so it is the only way to actually exercise step 3.
        //
        // The OpenAI listing fetch failed outright (`None`) but the
        // Anthropic listing fetch succeeded and positively does NOT contain
        // this id. Before this fix, both failure and "fetched, not found"
        // collapsed to an empty `HashSet`, so this case was
        // indistinguishable from "neither listing says anything" and fell
        // through to the name-shape guess, which calls an OpenAI-family id
        // Anthropic (wrong) — reproducing the very bug this type exists to
        // close whenever the OpenAI listing call merely had a bad day.
        let openai_unreachable = ModelCatalog {
            openai: None,
            anthropic: Some(HashSet::new()),
        };
        assert_eq!(
            openai_unreachable.classify("my-custom-openai-alias"),
            PROVIDER_OPENAI
        );
        // Symmetric case: Anthropic listing fetch failed, OpenAI listing
        // fetch succeeded and positively does not contain this id.
        let anthropic_unreachable = ModelCatalog {
            openai: Some(HashSet::new()),
            anthropic: None,
        };
        assert_eq!(
            anthropic_unreachable.classify("my-custom-anthropic-alias"),
            PROVIDER_ANTHROPIC
        );
        // Both fetches failed: no catalog signal at all, but
        // `us.openai.gpt-6-sol` still carries its own unambiguous family
        // marker (round-2 review M1 — `is_openai_model` now recognizes a
        // region-prefixed `<region>.openai.*` id), so even a total catalog
        // outage still routes this one correctly. This assertion is
        // deliberately about step 2 surviving a total outage, not step 3.
        let both_unreachable = ModelCatalog::default();
        assert_eq!(
            both_unreachable.classify("us.openai.gpt-6-sol"),
            PROVIDER_OPENAI
        );
        // An id with NO family marker at all, and a total catalog outage,
        // is the one case nothing can save — falls to the plain default.
        assert_eq!(
            both_unreachable.classify("my-custom-openai-alias"),
            PROVIDER_ANTHROPIC
        );
    }

    #[test]
    fn mint_403_error_string_matches_looks_scope_denied() {
        // Pins the exact substring ephemeral_key.rs's 403 branch includes, so
        // a wording change there that drops "HTTP 403" fails this test
        // instead of silently breaking the single-scope fallback.
        let err = anyhow::anyhow!(
            "Stratoclave refused to mint a wrapper key (HTTP 403). If the response ..."
        );
        assert!(looks_scope_denied(&err));
        assert!(!looks_scope_denied(&anyhow::anyhow!(
            "HTTP 401: session expired"
        )));
        assert!(!looks_scope_denied(&anyhow::anyhow!("request timed out")));
    }

    #[test]
    fn resolve_one_honors_explicit_provider_prefix_without_double_prefixing() {
        let empty = ModelCatalog::default();
        assert_eq!(
            resolve_one("stratoclave-openai/openai.gpt-6-sol", &empty),
            (PROVIDER_OPENAI, "openai.gpt-6-sol".to_string())
        );
        assert_eq!(
            resolve_one("stratoclave-anthropic/us.anthropic.claude-opus-5-6", &empty),
            (
                PROVIDER_ANTHROPIC,
                "us.anthropic.claude-opus-5-6".to_string()
            )
        );
        // Bare ids still fall back to the heuristic when the catalog is empty.
        assert_eq!(
            resolve_one("openai.gpt-6-sol", &empty),
            (PROVIDER_OPENAI, "openai.gpt-6-sol".to_string())
        );
        // An explicit prefix wins even when it disagrees with what the
        // catalog would have said — the caller's own prefix is not a guess.
        let disagreeing = catalog_with(&[], &["openai.gpt-6-sol"]);
        assert_eq!(
            resolve_one("stratoclave-openai/openai.gpt-6-sol", &disagreeing),
            (PROVIDER_OPENAI, "openai.gpt-6-sol".to_string())
        );
    }

    #[test]
    fn families_conflict_detects_cross_family_model_and_pin() {
        let empty = ModelCatalog::default();
        assert!(families_conflict(
            Some("us.anthropic.claude-opus-5-6"),
            Some("openai.gpt-6-sol"),
            &empty
        ));
        assert!(!families_conflict(
            Some("openai.gpt-6-sol"),
            Some("openai.gpt-6.3-astra"),
            &empty
        ));
        assert!(!families_conflict(Some("openai.gpt-6-sol"), None, &empty));
        assert!(!families_conflict(None, None, &empty));
    }

    #[test]
    fn families_conflict_uses_catalog_not_just_shape() {
        // Unmarked ids on purpose: after round-2 review M1, both
        // "us.anthropic.claude-opus-5-6" and "us.openai.gpt-6-sol" now
        // carry a recognized family marker (`.anthropic.` / `.openai.`),
        // so the shape guess alone already tells them apart — using those
        // ids here would make this test pass even with catalog membership
        // deleted from `families_conflict`, exercising nothing beyond
        // `families_conflict_detects_cross_family_model_and_pin` above.
        // A name-shape-only check would call THIS pair "same family" (both
        // fail `is_openai_model` and `is_anthropic_model`). A catalog that
        // has actually seen the second id in the OpenAI listing must still
        // catch the real conflict.
        let catalog = catalog_with(&["my-custom-openai-alias"], &["my-custom-anthropic-alias"]);
        assert!(families_conflict(
            Some("my-custom-anthropic-alias"),
            Some("my-custom-openai-alias"),
            &catalog
        ));
    }

    #[test]
    fn resolve_models_default_declares_both_and_starts_on_anthropic() {
        let (a, o, default_ref) = resolve_models(
            None,
            None,
            "claude-default",
            "openai-default",
            &ModelCatalog::default(),
        );
        assert_eq!(a, vec!["claude-default".to_string()]);
        assert_eq!(o, vec!["openai-default".to_string()]);
        assert_eq!(default_ref, "stratoclave-anthropic/claude-default");
    }

    #[test]
    fn resolve_models_explicit_model_overrides_and_dedupes() {
        let empty = ModelCatalog::default();
        let (a, o, default_ref) = resolve_models(
            Some("openai.gpt-6-sol"),
            None,
            "claude-default",
            "openai-default",
            &empty,
        );
        assert_eq!(a, vec!["claude-default".to_string()]);
        assert_eq!(
            o,
            vec!["openai-default".to_string(), "openai.gpt-6-sol".to_string()]
        );
        assert_eq!(default_ref, "stratoclave-openai/openai.gpt-6-sol");

        // Overriding with the deployment's own default must not duplicate it.
        let (a2, _, _) = resolve_models(
            Some("claude-default"),
            None,
            "claude-default",
            "openai-default",
            &empty,
        );
        assert_eq!(a2, vec!["claude-default".to_string()]);
    }

    #[test]
    fn resolve_models_pin_alone_decides_the_starting_provider() {
        // No --model, but --model-pin names an OpenAI-family model: the
        // session must start there too, not on the Anthropic default while
        // carrying an OpenAI-targeted pin header.
        let (a, o, default_ref) = resolve_models(
            None,
            Some("openai.gpt-6-sol"),
            "claude-default",
            "openai-default",
            &ModelCatalog::default(),
        );
        assert_eq!(a, vec!["claude-default".to_string()]);
        assert_eq!(
            o,
            vec!["openai-default".to_string(), "openai.gpt-6-sol".to_string()]
        );
        assert_eq!(default_ref, "stratoclave-openai/openai.gpt-6-sol");
    }

    #[test]
    fn resolve_models_same_family_model_and_pin_both_apply() {
        // run() only rejects CROSS-family combinations; same-family model +
        // pin is legitimate (e.g. pinning a specific OpenAI model while also
        // passing --model for the same one, or a same-family pair).
        let (_, o, default_ref) = resolve_models(
            Some("openai.gpt-6-sol"),
            Some("openai.gpt-6.3-astra"),
            "claude-default",
            "openai-default",
            &ModelCatalog::default(),
        );
        // --model wins for the STARTING model; the pin's id is not separately
        // declared by resolve_models (run() would reject this pair anyway if
        // they disagreed in family, which they do not here).
        assert_eq!(default_ref, "stratoclave-openai/openai.gpt-6-sol");
        assert!(o.contains(&"openai.gpt-6-sol".to_string()));
    }

    #[test]
    fn resolve_models_uses_catalog_for_the_full_inference_profile_id() {
        // The exact real-machine reproduction, run through resolve_models
        // end to end: `--model us.openai.gpt-6-sol` with a catalog that
        // has actually seen that id in the OpenAI listing must start the
        // session on stratoclave-openai, not stratoclave-anthropic. Since
        // round-2 review M1, the shape guess alone already gets this
        // specific id right (it now recognizes `<region>.openai.*`), so
        // this half of the test is a regression check against the exact
        // reported id, not proof the catalog path is being used.
        let catalog = catalog_with(&["us.openai.gpt-6-sol"], &[]);
        let (_, o, default_ref) = resolve_models(
            Some("us.openai.gpt-6-sol"),
            None,
            "claude-default",
            "openai-default",
            &catalog,
        );
        assert_eq!(default_ref, "stratoclave-openai/us.openai.gpt-6-sol");
        assert!(o.contains(&"us.openai.gpt-6-sol".to_string()));

        // An unmarked alias the shape guess cannot help with at all: only
        // catalog membership can route this one, so this is the half of
        // the test that actually proves resolve_models consults the
        // catalog rather than relying on the name shape.
        let catalog2 = catalog_with(&["my-custom-openai-alias"], &[]);
        let (_, o2, default_ref2) = resolve_models(
            Some("my-custom-openai-alias"),
            None,
            "claude-default",
            "openai-default",
            &catalog2,
        );
        assert_eq!(default_ref2, "stratoclave-openai/my-custom-openai-alias");
        assert!(o2.contains(&"my-custom-openai-alias".to_string()));
    }

    /// The config is JSON, so this round-trips through `serde_json` (an
    /// independent oracle, as `codex_cmd`'s `toml` round-trip test does for
    /// its TOML) rather than a hand-grammar argument: whatever makes it in is
    /// exactly what a JSON parser reads back out, with no manual escaping
    /// pass to get wrong.
    #[test]
    fn generated_config_is_valid_json_with_both_providers() {
        let openai_models = vec!["openai.gpt-6.2-sol".to_string()];
        let json = opencode_config_json(
            "https://example.test/v1",
            Some(("https://example.test/openai/v1", &openai_models)),
            &["us.anthropic.claude-opus-4-7".to_string()],
            "stratoclave-anthropic/us.anthropic.claude-opus-4-7",
            "sk-stratoclave-test",
            &ScHeaders::none(),
        );
        let parsed: serde_json::Value = serde_json::from_str(&json).expect("valid JSON");
        assert_eq!(
            parsed["model"],
            "stratoclave-anthropic/us.anthropic.claude-opus-4-7"
        );
        assert_eq!(
            parsed["small_model"],
            "stratoclave-anthropic/us.anthropic.claude-opus-4-7"
        );
        assert_eq!(
            parsed["enabled_providers"],
            serde_json::json!(["stratoclave-anthropic", "stratoclave-openai"])
        );
        assert_eq!(
            parsed["provider"]["stratoclave-anthropic"]["npm"],
            "@ai-sdk/anthropic"
        );
        assert_eq!(
            parsed["provider"]["stratoclave-anthropic"]["options"]["baseURL"],
            "https://example.test/v1"
        );
        assert_eq!(
            parsed["provider"]["stratoclave-anthropic"]["options"]["apiKey"],
            "sk-stratoclave-test"
        );
        let anthropic_model =
            &parsed["provider"]["stratoclave-anthropic"]["models"]["us.anthropic.claude-opus-4-7"];
        assert!(anthropic_model.is_object());
        assert_eq!(anthropic_model["tool_call"], true);
        // Anthropic ids must use the Anthropic-specific constant, not the
        // OpenAI-oriented codex table (round-2 review blocker).
        assert_eq!(
            anthropic_model["limit"]["context"],
            ANTHROPIC_CONTEXT_WINDOW
        );
        assert_eq!(anthropic_model["limit"]["output"], ANTHROPIC_OUTPUT_LIMIT);
        assert_eq!(
            parsed["provider"]["stratoclave-openai"]["npm"],
            "@ai-sdk/openai"
        );
        assert_eq!(
            parsed["provider"]["stratoclave-openai"]["options"]["baseURL"],
            "https://example.test/openai/v1"
        );
        let openai_model =
            &parsed["provider"]["stratoclave-openai"]["models"]["openai.gpt-6.2-sol"];
        assert!(openai_model.is_object());
        assert_eq!(openai_model["limit"]["context"], 1_050_000);
        assert_eq!(openai_model["limit"]["output"], 128_000);
        // No headers were requested: the key must not even appear, so a
        // config dump never implies attribution that was never set.
        assert!(parsed["provider"]["stratoclave-anthropic"]["options"]
            .get("headers")
            .is_none());
    }

    #[test]
    fn openai_provider_entry_is_omitted_when_scope_unavailable() {
        let json = opencode_config_json(
            "https://example.test/v1",
            None,
            &["m".to_string()],
            "stratoclave-anthropic/m",
            "k",
            &ScHeaders::none(),
        );
        let parsed: serde_json::Value = serde_json::from_str(&json).unwrap();
        assert!(parsed["provider"].get("stratoclave-openai").is_none());
        assert_eq!(
            parsed["enabled_providers"],
            serde_json::json!(["stratoclave-anthropic"])
        );
    }

    #[test]
    fn no_http_headers_key_when_no_flags() {
        let openai_models = vec!["o".to_string()];
        let json = opencode_config_json(
            "https://example.test/v1",
            Some(("https://example.test/openai/v1", &openai_models)),
            &["m".to_string()],
            "stratoclave-anthropic/m",
            "k",
            &ScHeaders::none(),
        );
        assert!(
            !json.contains("\"headers\""),
            "unexpected headers key:\n{json}"
        );
    }

    #[test]
    fn headers_are_injected_identically_on_both_providers() {
        let headers = headers_with_group("team-a");
        let openai_models = vec!["o".to_string()];
        let json = opencode_config_json(
            "https://example.test/v1",
            Some(("https://example.test/openai/v1", &openai_models)),
            &["m".to_string()],
            "stratoclave-anthropic/m",
            "k",
            &headers,
        );
        let parsed: serde_json::Value = serde_json::from_str(&json).unwrap();
        for provider in [PROVIDER_ANTHROPIC, PROVIDER_OPENAI] {
            assert_eq!(
                parsed["provider"][provider]["options"]["headers"]["x-sc-group-id"], "team-a",
                "provider {provider} missing injected header"
            );
        }
    }

    /// P4: for any validated `ScHeaders`, the generated JSON parses and its
    /// `headers` object deserializes to exactly the input map, for BOTH
    /// providers — proves the generator never needs a hand-written escaping
    /// pass (serde_json does it), for the full grammar `ScHeaders` accepts
    /// (including the `/` and `:` characters a hand-rolled JSON string
    /// literal would be easy to mis-escape).
    #[test]
    fn prop_header_values_round_trip_through_json() {
        const ID_SET: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._:-";
        struct Rng(u64);
        impl Rng {
            fn next_u64(&mut self) -> u64 {
                let mut x = self.0;
                x ^= x >> 12;
                x ^= x << 25;
                x ^= x >> 27;
                self.0 = x;
                x.wrapping_mul(0x2545_F491_4F6C_DD1D)
            }
            fn range_incl(&mut self, lo: usize, hi: usize) -> usize {
                lo + (self.next_u64() % (hi - lo + 1) as u64) as usize
            }
            fn below(&mut self, n: usize) -> usize {
                (self.next_u64() % n as u64) as usize
            }
        }
        let mut rng = Rng(0x0c0d_e001);
        for _ in 0..200 {
            let mut gen = |max: usize, slash: bool| -> String {
                let len = rng.range_incl(1, max);
                (0..len)
                    .map(|_| {
                        if slash && rng.below(8) == 0 {
                            '/'
                        } else {
                            ID_SET[rng.below(ID_SET.len())] as char
                        }
                    })
                    .collect()
            };
            let (g, w, p, tt) = (
                gen(64, false),
                gen(64, false),
                gen(128, true),
                gen(64, false),
            );
            let headers = ScHeaders::validated(
                Some(g.clone()),
                Some(w.clone()),
                Some(p.clone()),
                Some(tt.clone()),
            )
            .expect("generated values must validate");
            let openai_models = vec!["o".to_string()];
            let json = opencode_config_json(
                "https://example.test/v1",
                Some(("https://example.test/openai/v1", &openai_models)),
                &["m".to_string()],
                "stratoclave-anthropic/m",
                "k",
                &headers,
            );
            let parsed: serde_json::Value = serde_json::from_str(&json).expect("must parse");
            for provider in [PROVIDER_ANTHROPIC, PROVIDER_OPENAI] {
                let h = &parsed["provider"][provider]["options"]["headers"];
                assert_eq!(h["x-sc-group-id"], g);
                assert_eq!(h["x-sc-workflow-run-id"], w);
                assert_eq!(h["x-sc-model-pin"], p);
                assert_eq!(h["x-sc-task-tag"], tt);
            }
        }
    }

    // --- HTTP-level coverage for `fetch_model_ids` / `fetch_model_catalog` ---
    //
    // Everything above this point hand-builds `ModelCatalog` directly and
    // never actually calls `fetch_model_ids`/`fetch_model_catalog` — none of
    // it would fail if `run()` were changed to always pass
    // `ModelCatalog::default()` instead of really fetching (Blocker-4
    // finding). These tests drive the real functions against a `wiremock`
    // server: URL construction, the bearer `Authorization` header, JSON
    // parsing, and non-2xx handling.
    mod http_wiring {
        use super::*;
        use wiremock::matchers::{header, method, path};
        use wiremock::{Mock, MockServer, ResponseTemplate};

        #[tokio::test]
        async fn fetch_model_ids_parses_the_listing_and_sends_the_bearer_header() {
            let server = MockServer::start().await;
            Mock::given(method("GET"))
                .and(path("/v1/models"))
                .and(header("authorization", "Bearer test-bearer-token"))
                .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                    "data": [
                        {"id": "us.anthropic.claude-opus-5-6"},
                        {"id": "claude-opus-5-6"},
                    ]
                })))
                .expect(1)
                .mount(&server)
                .await;

            let client = reqwest::Client::new();
            let ids = fetch_model_ids(
                &client,
                &format!("{}/v1/models", server.uri()),
                "test-bearer-token",
            )
            .await
            .expect("mocked 200 with valid JSON must parse");
            assert!(ids.contains("us.anthropic.claude-opus-5-6"));
            assert!(ids.contains("claude-opus-5-6"));
            assert_eq!(ids.len(), 2);
        }

        #[tokio::test]
        async fn fetch_model_ids_errors_on_a_non_2xx_status() {
            let server = MockServer::start().await;
            Mock::given(method("GET"))
                .and(path("/v1/models"))
                .respond_with(ResponseTemplate::new(403).set_body_string("forbidden"))
                .mount(&server)
                .await;

            let client = reqwest::Client::new();
            let result =
                fetch_model_ids(&client, &format!("{}/v1/models", server.uri()), "x").await;
            assert!(result.is_err());
            assert!(format!("{:#}", result.unwrap_err()).contains("403"));
        }

        #[tokio::test]
        async fn fetch_model_ids_errors_on_malformed_json() {
            let server = MockServer::start().await;
            Mock::given(method("GET"))
                .and(path("/v1/models"))
                .respond_with(ResponseTemplate::new(200).set_body_string("not json"))
                .mount(&server)
                .await;

            let client = reqwest::Client::new();
            let result =
                fetch_model_ids(&client, &format!("{}/v1/models", server.uri()), "x").await;
            assert!(result.is_err());
        }

        #[tokio::test]
        async fn fetch_model_catalog_fetches_both_sides_concurrently_and_merges_results() {
            let server = MockServer::start().await;
            Mock::given(method("GET"))
                .and(path("/v1/models"))
                .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                    "data": [{"id": "us.anthropic.claude-opus-5-6"}]
                })))
                .expect(1)
                .mount(&server)
                .await;
            Mock::given(method("GET"))
                .and(path("/openai/v1/models"))
                .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                    "data": [{"id": "us.openai.gpt-6-sol"}, {"id": "gpt-6-sol"}]
                })))
                .expect(1)
                .mount(&server)
                .await;

            let catalog = fetch_model_catalog(
                &format!("{}/v1", server.uri()),
                &format!("{}/openai/v1", server.uri()),
                "tok",
            )
            .await;

            // Real HTTP round trip through `fetch_model_catalog`, not a
            // hand-built `ModelCatalog` — this is what Blocker 4 asked for.
            assert_eq!(catalog.classify("us.openai.gpt-6-sol"), PROVIDER_OPENAI);
            assert_eq!(
                catalog.classify("us.anthropic.claude-opus-5-6"),
                PROVIDER_ANTHROPIC
            );
        }

        #[tokio::test]
        async fn fetch_model_catalog_treats_a_failed_side_as_unknown_not_empty() {
            let server = MockServer::start().await;
            Mock::given(method("GET"))
                .and(path("/v1/models"))
                .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                    "data": []
                })))
                .mount(&server)
                .await;
            // No mock registered for `/openai/v1/models` at all: wiremock
            // answers unmatched requests with 404, simulating a listing
            // fetch failure.
            let catalog = fetch_model_catalog(
                &format!("{}/v1", server.uri()),
                &format!("{}/openai/v1", server.uri()),
                "tok",
            )
            .await;

            // Anthropic's fetch succeeded and positively does not list this
            // id; OpenAI's fetch failed. Per Blocker 2, that must route
            // OpenAI (the confirmed-absent side rules itself out), not fall
            // through to the name-shape guess. Deliberately an unmarked id
            // (`my-custom-openai-alias`, not `us.openai.gpt-6-sol`): the
            // latter now carries its own family marker (round-2 review M1)
            // and would resolve at step 2 regardless of this elimination
            // logic, making the assertion pass even if step 3 were deleted.
            assert_eq!(catalog.classify("my-custom-openai-alias"), PROVIDER_OPENAI);
        }

        // --- `catalog_for_invocation` wiring (round-2 review M3) ---
        //
        // The HTTP-level tests above call `fetch_model_catalog` directly —
        // good coverage of the fetch layer, but a test that would not fail
        // if `run` stopped calling it at all. These drive
        // `catalog_for_invocation`, the actual function `run` calls.

        #[tokio::test]
        async fn catalog_for_invocation_fetches_both_sides_for_a_bare_id() {
            let server = MockServer::start().await;
            Mock::given(method("GET"))
                .and(path("/v1/models"))
                .and(header("authorization", "Bearer the-bearer"))
                .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                    "data": [{"id": "us.anthropic.claude-opus-4-7"}]
                })))
                .expect(1)
                .mount(&server)
                .await;
            Mock::given(method("GET"))
                .and(path("/openai/v1/models"))
                .and(header("authorization", "Bearer the-bearer"))
                .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                    "data": [{"id": "us.openai.gpt-6.2-sol"}]
                })))
                .expect(1)
                .mount(&server)
                .await;

            let catalog = catalog_for_invocation(
                Some("us.openai.gpt-6.2-sol"),
                None,
                &format!("{}/v1", server.uri()),
                &format!("{}/openai/v1", server.uri()),
                "the-bearer",
            )
            .await;
            assert_eq!(catalog.classify("us.openai.gpt-6.2-sol"), PROVIDER_OPENAI);
        }

        #[tokio::test]
        async fn catalog_for_invocation_makes_no_request_for_an_explicitly_prefixed_id() {
            let server = MockServer::start().await;
            // No mocks mounted at all: any request at all would 404 and,
            // since nothing expects a call, `MockServer::verify` below
            // would also fail if one had actually been made.
            let catalog = catalog_for_invocation(
                Some("stratoclave-openai/openai.gpt-6.2-sol"),
                None,
                &format!("{}/v1", server.uri()),
                &format!("{}/openai/v1", server.uri()),
                "unused-bearer",
            )
            .await;
            // `ModelCatalog::default()` — the no-fetch path — classifies
            // nothing (both sides `None`); this just confirms the function
            // returned without ever touching `server`, which mounting zero
            // mocks already forces (a real request would 404, not panic,
            // so the meaningful assertion is that `received_requests` is
            // empty).
            assert!(
                server
                    .received_requests()
                    .await
                    .expect("mock server tracks requests")
                    .is_empty(),
                "an explicitly prefixed id must not trigger any catalog fetch"
            );
            let _ = catalog;
        }

        #[tokio::test]
        async fn catalog_for_invocation_makes_no_request_with_neither_flag_given() {
            let server = MockServer::start().await;
            catalog_for_invocation(
                None,
                None,
                &format!("{}/v1", server.uri()),
                &format!("{}/openai/v1", server.uri()),
                "unused-bearer",
            )
            .await;
            assert!(server
                .received_requests()
                .await
                .expect("mock server tracks requests")
                .is_empty());
        }
    }

    // --- `run()` actually bails on an expired session BEFORE any network
    // call (round-1 review: "the Rust tests cover the predicate, not the
    // claimed behavior; nothing proves `run` bails before making a catalog
    // request"). The `tokens.rs` unit tests above pin `is_expired`'s own
    // logic; this drives `run()` itself with an expired token on disk and a
    // `wiremock` server with ZERO mocks mounted as `STRATOCLAVE_API_ENDPOINT`
    // -- any request at all, catalog fetch or key mint, would be visible in
    // `received_requests()`.
    mod expired_session_short_circuit {
        use super::*;
        use wiremock::MockServer;

        struct EnvRestore {
            home: Option<std::ffi::OsString>,
            endpoint: Option<std::ffi::OsString>,
        }

        impl Drop for EnvRestore {
            fn drop(&mut self) {
                match self.home.take() {
                    Some(v) => std::env::set_var("HOME", v),
                    None => std::env::remove_var("HOME"),
                }
                match self.endpoint.take() {
                    Some(v) => std::env::set_var("STRATOCLAVE_API_ENDPOINT", v),
                    None => std::env::remove_var("STRATOCLAVE_API_ENDPOINT"),
                }
            }
        }

        // A plain (sync) `#[test]`, not `#[tokio::test]`: the crate-wide
        // `env_lock()` is a `std::sync::Mutex`, and holding its guard across
        // an `.await` inside an async fn is denied by
        // `clippy::await_holding_lock` (for good reason -- it can stall the
        // whole runtime thread). Driving our own `current_thread` `Runtime`
        // from synchronous code keeps the ENTIRE body, async parts included,
        // inside one unbroken critical section with no `.await` point ever
        // visible to that lint, which is also the correctness property we
        // actually want: no other test may mutate `HOME` or
        // `STRATOCLAVE_API_ENDPOINT` while this one is using them.
        // `current_thread` (not the multi-threaded default `Runtime::new()`
        // would build) also keeps the TEST BODY on the one thread that holds
        // the lock, rather than spinning up a worker pool just to await a
        // local mock server (`wiremock`'s own server may still run on its
        // own background thread; that is fine -- only this body's code needs
        // to stay off any thread that might also touch `HOME`/
        // `STRATOCLAVE_API_ENDPOINT`).
        #[test]
        fn run_bails_on_an_expired_session_before_any_network_call() {
            let _lock = crate::test_env::env_lock();
            let tmp = tempfile::TempDir::new().unwrap();
            let _restore = EnvRestore {
                home: std::env::var_os("HOME"),
                endpoint: std::env::var_os("STRATOCLAVE_API_ENDPOINT"),
            };
            std::env::set_var("HOME", tmp.path());

            // An already-expired token, persisted the same way the real CLI
            // writes one (`stratoclave auth login`/`sso`).
            super::super::super::tokens::save(&super::super::super::tokens::MvpTokens {
                access_token: "expired-access-token".to_string(),
                id_token: None,
                refresh_token: None,
                expires_at: 1, // epoch second 1: always in the past
                email: "u@example.com".to_string(),
            })
            .unwrap();

            let runtime = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .unwrap();
            runtime.block_on(async {
                let server = MockServer::start().await; // zero mocks mounted on purpose
                std::env::set_var("STRATOCLAVE_API_ENDPOINT", server.uri());

                let headers = ScHeaders::validated(None, None, None, None).unwrap();
                let result = run(&[], None, &headers).await;

                let err = result.expect_err("an expired session must bail, not proceed to launch");
                assert!(
                    err.to_string().contains("no longer valid"),
                    "error should say the session is invalid, not something unrelated: {err:#}"
                );
                assert!(
                    server
                        .received_requests()
                        .await
                        .expect("mock server tracks requests")
                        .is_empty(),
                    "an expired session must fail before the catalog fetch or the key mint, \
                     not merely before launching opencode"
                );
            });
        }
    }
}
