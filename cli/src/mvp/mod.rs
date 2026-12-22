//! Phase 2: Stratoclave CLI subcommands (clap derive).
//!
//!   stratoclave auth   { login | logout | whoami }
//!   stratoclave claude   -- [args]
//!   stratoclave codex    -- [args]
//!   stratoclave usage    show
//!   stratoclave limit-raise { request | list | withdraw }
//!   stratoclave admin    user|tenant|usage ...
//!   stratoclave team-lead tenant ...

pub mod admin;
pub mod admin_cmd;       // Legacy single-shot create; preserved but unused in Phase 2.
pub mod api;
pub mod billing;         // L5-d: per-run charge breakdown (frozen ledger rating).
pub mod api_keys;
pub mod auth;
pub mod child_launcher;  // Shared spawner used by claude_cmd and codex_cmd.
pub mod claude_cmd;
pub mod codex_cmd;
pub mod codex_home;      // CODEX_HOME placement: durable state vs --ephemeral-codex-state.
pub mod config;
pub mod ephemeral_key;   // Scope-parameterized ephemeral sk-stratoclave-* mint/revoke.
pub mod limits;          // Money-ceiling raises: request, decide, revoke.
pub mod opencode_cmd;    // OPENCODE_CONFIG_CONTENT-based wrapper for sst/opencode.
pub mod sc_headers;      // Validation + carrier for x-sc-* attribution/pin headers.
pub mod sso;
pub mod team_lead;
pub mod tokens;
pub mod usage;
