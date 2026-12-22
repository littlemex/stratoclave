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
    match model {
        "openai.gpt-6.2-sol" | "gpt-6.2-sol" => 128_000,
        "openai.gpt-6.3-astra" | "gpt-6.3-astra" => 130_000,
        _ => 128_000,
    }
}

/// A model id is served by the OpenAI-compatible Responses route when it
/// looks like one of the `openai.*` / `gpt-*` ids `codex_cmd` already
/// recognizes (see its `codex_context_window_for` table) — everything else
/// goes through the Anthropic Messages route. This is a heuristic, not a
/// registry lookup: the backend's own allowlist is still the authority on
/// whether a given id is actually servable, same as `claude_cmd`/`codex_cmd`.
/// Only applied to a BARE model id (no `provider/` prefix) — see
/// `resolve_one`, which strips and honors an explicit prefix first so this
/// heuristic never sees (and cannot double-prefix) a string the caller
/// already qualified.
pub(crate) fn is_openai_model(model: &str) -> bool {
    let lower = model.to_ascii_lowercase();
    lower.starts_with("openai.") || lower.starts_with("gpt-")
}

/// The provider id and bare model id resolved for one requested model
/// string, which may already carry an explicit `provider/model` prefix (the
/// same format `--model`'s own help text documents) or may be a bare id to
/// classify with `is_openai_model`. Used for `--model` AND to normalize
/// `--model-pin` before it is either used for routing decisions or placed
/// in the `x-sc-model-pin` header value sent to the backend — the pin
/// grammar allows `/`, so an unstripped prefix would otherwise reach the
/// backend as part of the pinned id.
fn resolve_one(model: &str) -> (&'static str, String) {
    if let Some(rest) = model.strip_prefix(&format!("{PROVIDER_ANTHROPIC}/")) {
        return (PROVIDER_ANTHROPIC, rest.to_string());
    }
    if let Some(rest) = model.strip_prefix(&format!("{PROVIDER_OPENAI}/")) {
        return (PROVIDER_OPENAI, rest.to_string());
    }
    if is_openai_model(model) {
        (PROVIDER_OPENAI, model.to_string())
    } else {
        (PROVIDER_ANTHROPIC, model.to_string())
    }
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
) -> (Vec<String>, Vec<String>, String) {
    let mut anthropic = vec![default_anthropic.to_string()];
    let mut openai = vec![default_openai.to_string()];

    let starting = model_override.or(model_pin);
    let default_ref = format!("{PROVIDER_ANTHROPIC}/{default_anthropic}");

    let Some(starting) = starting else {
        return (anthropic, openai, default_ref);
    };

    let (provider, bare) = resolve_one(starting);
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
/// combination outright rather than picking one.
fn families_conflict(model_override: Option<&str>, model_pin: Option<&str>) -> bool {
    match (model_override, model_pin) {
        (Some(m), Some(p)) => resolve_one(m).0 != resolve_one(p).0,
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

pub async fn run(
    args: &[String],
    model_override: Option<&str>,
    headers: &ScHeaders,
) -> Result<ExitCode> {
    if families_conflict(model_override, headers.model_pin()) {
        anyhow::bail!(
            "--model and --model-pin name different model families (one Anthropic, \
             one OpenAI). Pick one family, or pass only one of the two flags."
        );
    }

    let config = MvpConfig::load()?;
    let tokens = load_tokens()?;

    let anthropic_base_url = format!("{}/v1", config.api_endpoint.trim_end_matches('/'));
    let openai_base_url = format!(
        "{}{}",
        config.api_endpoint.trim_end_matches('/'),
        config
            .codex_openai_base_path
            .as_deref()
            .unwrap_or("/openai/v1"),
    );

    // Normalize the pin BEFORE it is used for routing or re-emitted as a
    // header: the pin grammar allows `/`, so `openai/<id>` would otherwise
    // reach the backend with our own provider prefix still attached.
    let normalized_pin = headers.model_pin().map(|p| resolve_one(p).1);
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
    fn model_family_heuristic() {
        assert!(is_openai_model("openai.gpt-6.2-sol"));
        assert!(is_openai_model("OPENAI.GPT-6.3-ASTRA"));
        assert!(is_openai_model("gpt-5.4"));
        assert!(!is_openai_model("us.anthropic.claude-opus-5-6-v1:0"));
        assert!(!is_openai_model("anthropic.claude-haiku"));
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
        assert_eq!(
            resolve_one("stratoclave-openai/openai.gpt-6.2-sol"),
            (PROVIDER_OPENAI, "openai.gpt-6.2-sol".to_string())
        );
        assert_eq!(
            resolve_one("stratoclave-anthropic/us.anthropic.claude-opus-5-6-v1:0"),
            (
                PROVIDER_ANTHROPIC,
                "us.anthropic.claude-opus-5-6-v1:0".to_string()
            )
        );
        // Bare ids still fall back to the heuristic.
        assert_eq!(
            resolve_one("openai.gpt-6.2-sol"),
            (PROVIDER_OPENAI, "openai.gpt-6.2-sol".to_string())
        );
    }

    #[test]
    fn families_conflict_detects_cross_family_model_and_pin() {
        assert!(families_conflict(
            Some("us.anthropic.claude-opus-5-6-v1:0"),
            Some("openai.gpt-6.2-sol")
        ));
        assert!(!families_conflict(
            Some("openai.gpt-6.2-sol"),
            Some("openai.gpt-6.3-astra")
        ));
        assert!(!families_conflict(Some("openai.gpt-6.2-sol"), None));
        assert!(!families_conflict(None, None));
    }

    #[test]
    fn resolve_models_default_declares_both_and_starts_on_anthropic() {
        let (a, o, default_ref) = resolve_models(None, None, "claude-default", "openai-default");
        assert_eq!(a, vec!["claude-default".to_string()]);
        assert_eq!(o, vec!["openai-default".to_string()]);
        assert_eq!(default_ref, "stratoclave-anthropic/claude-default");
    }

    #[test]
    fn resolve_models_explicit_model_overrides_and_dedupes() {
        let (a, o, default_ref) = resolve_models(
            Some("openai.gpt-6.2-sol"),
            None,
            "claude-default",
            "openai-default",
        );
        assert_eq!(a, vec!["claude-default".to_string()]);
        assert_eq!(
            o,
            vec![
                "openai-default".to_string(),
                "openai.gpt-6.2-sol".to_string()
            ]
        );
        assert_eq!(default_ref, "stratoclave-openai/openai.gpt-6.2-sol");

        // Overriding with the deployment's own default must not duplicate it.
        let (a2, _, _) = resolve_models(
            Some("claude-default"),
            None,
            "claude-default",
            "openai-default",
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
            Some("openai.gpt-6.2-sol"),
            "claude-default",
            "openai-default",
        );
        assert_eq!(a, vec!["claude-default".to_string()]);
        assert_eq!(
            o,
            vec![
                "openai-default".to_string(),
                "openai.gpt-6.2-sol".to_string()
            ]
        );
        assert_eq!(default_ref, "stratoclave-openai/openai.gpt-6.2-sol");
    }

    #[test]
    fn resolve_models_same_family_model_and_pin_both_apply() {
        // run() only rejects CROSS-family combinations; same-family model +
        // pin is legitimate (e.g. pinning a specific OpenAI model while also
        // passing --model for the same one, or a same-family pair).
        let (_, o, default_ref) = resolve_models(
            Some("openai.gpt-6.2-sol"),
            Some("openai.gpt-6.3-astra"),
            "claude-default",
            "openai-default",
        );
        // --model wins for the STARTING model; the pin's id is not separately
        // declared by resolve_models (run() would reject this pair anyway if
        // they disagreed in family, which they do not here).
        assert_eq!(default_ref, "stratoclave-openai/openai.gpt-6.2-sol");
        assert!(o.contains(&"openai.gpt-6.2-sol".to_string()));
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
            &["us.anthropic.claude-opus-5-6-v1:0".to_string()],
            "stratoclave-anthropic/us.anthropic.claude-opus-5-6-v1:0",
            "sk-stratoclave-test",
            &ScHeaders::none(),
        );
        let parsed: serde_json::Value = serde_json::from_str(&json).expect("valid JSON");
        assert_eq!(
            parsed["model"],
            "stratoclave-anthropic/us.anthropic.claude-opus-5-6-v1:0"
        );
        assert_eq!(
            parsed["small_model"],
            "stratoclave-anthropic/us.anthropic.claude-opus-5-6-v1:0"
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
        let anthropic_model = &parsed["provider"]["stratoclave-anthropic"]["models"]
            ["us.anthropic.claude-opus-5-6-v1:0"];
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
}
