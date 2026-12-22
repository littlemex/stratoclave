//! Token persistence for the MVP path.
//!
//! Uses `~/.stratoclave/mvp_tokens.json` separately from the legacy `SavedTokens`.
//! File permissions are set to 0600.

use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};
use std::fs;
use std::path::PathBuf;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MvpTokens {
    pub access_token: String,
    pub id_token: Option<String>,
    pub refresh_token: Option<String>,
    pub expires_at: u64,
    pub email: String,
}

impl MvpTokens {
    /// Whether `access_token` is expired (or expires within 60s), checked
    /// LOCALLY against the clock on disk — no network round trip.
    ///
    /// Added so a caller that is about to make several network calls under
    /// this token (`stratoclave opencode`'s model-catalog listing fetches,
    /// one per provider, each a separate chance to fail) can fail once,
    /// before any of them, instead of once PER call: every one of those
    /// calls would otherwise return the SAME 401 for the SAME reason, each
    /// logged as its own warning. Mirrors `auth::token::is_token_valid`'s
    /// 60-second buffer for the legacy `SavedTokens` path.
    pub fn is_expired(&self) -> bool {
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_secs())
            .unwrap_or(u64::MAX);
        self.expires_at <= now + 60
    }
}

fn token_path() -> Result<PathBuf> {
    let home = dirs::home_dir().context("Cannot resolve home directory")?;
    let dir = home.join(".stratoclave");
    fs::create_dir_all(&dir).context("Create ~/.stratoclave")?;
    Ok(dir.join("mvp_tokens.json"))
}

pub fn save(tokens: &MvpTokens) -> Result<()> {
    let path = token_path()?;
    let body = serde_json::to_string_pretty(tokens)?;
    fs::write(&path, body).context("Write mvp_tokens.json")?;
    set_secure_permissions(&path)?;
    Ok(())
}

pub fn load() -> Result<MvpTokens> {
    let path = token_path()?;
    let body = fs::read_to_string(&path).context(format!(
        "Cannot read {}. Run `stratoclave auth login-mvp` first.",
        path.display()
    ))?;
    let parsed: MvpTokens = serde_json::from_str(&body).context("Parse mvp_tokens.json")?;
    Ok(parsed)
}

pub fn clear() -> Result<()> {
    let path = token_path()?;
    if path.exists() {
        fs::remove_file(&path)?;
    }
    Ok(())
}

#[cfg(unix)]
fn set_secure_permissions(path: &std::path::Path) -> Result<()> {
    use std::os::unix::fs::PermissionsExt;
    let perms = fs::Permissions::from_mode(0o600);
    fs::set_permissions(path, perms)?;
    Ok(())
}

#[cfg(not(unix))]
fn set_secure_permissions(_path: &std::path::Path) -> Result<()> {
    Ok(())
}

#[cfg(test)]
mod tests {
    //! Tests for the MVP token persistence layer. These mutate $HOME and
    //! therefore run sequentially under a shared mutex.
    use super::*;
    use crate::test_env::env_lock;
    use std::env;

    struct HomeGuard {
        _tmp: tempfile::TempDir,
        orig_home: Option<std::ffi::OsString>,
    }

    impl Drop for HomeGuard {
        fn drop(&mut self) {
            match self.orig_home.take() {
                Some(v) => env::set_var("HOME", v),
                None => env::remove_var("HOME"),
            }
        }
    }

    fn with_temp_home() -> (HomeGuard, std::sync::MutexGuard<'static, ()>) {
        let lock = env_lock();
        let tmp = tempfile::TempDir::new().unwrap();
        let guard = HomeGuard {
            orig_home: env::var_os("HOME"),
            _tmp: tmp,
        };
        env::set_var("HOME", guard._tmp.path());
        (guard, lock)
    }

    fn sample() -> MvpTokens {
        MvpTokens {
            access_token: "eyJaccess".into(),
            id_token: Some("eyJid".into()),
            refresh_token: Some("eyJrefresh".into()),
            expires_at: 1_700_000_000,
            email: "u@example.com".into(),
        }
    }

    #[test]
    fn save_then_load_roundtrip() {
        let (_h, _lock) = with_temp_home();
        save(&sample()).unwrap();
        let got = load().unwrap();
        assert_eq!(got.access_token, "eyJaccess");
        assert_eq!(got.email, "u@example.com");
        assert_eq!(got.refresh_token.as_deref(), Some("eyJrefresh"));
    }

    #[test]
    fn clear_removes_the_token_file() {
        let (_h, _lock) = with_temp_home();
        save(&sample()).unwrap();
        clear().unwrap();
        let err = match load() {
            Ok(_) => panic!("expected load to fail after clear"),
            Err(e) => e,
        };
        assert!(err.to_string().contains("Cannot read"));
    }

    #[test]
    fn clear_when_absent_is_idempotent() {
        let (_h, _lock) = with_temp_home();
        // No prior save: clear should be a no-op.
        clear().unwrap();
        clear().unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn save_applies_0600_permissions() {
        use std::os::unix::fs::PermissionsExt;
        let (_h, _lock) = with_temp_home();
        save(&sample()).unwrap();
        let path = token_path().unwrap();
        let mode = fs::metadata(&path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600, "token file must be mode 0600");
    }

    fn now_secs() -> u64 {
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs()
    }

    // Regression: `stratoclave opencode` checked whether the session's token
    // was still valid only by making network calls that USE it (the two
    // model-catalog listing fetches, one per provider), so an already-expired
    // session produced one 401-driven `[WARN]` per fetch before the eventual
    // key-mint failure. `is_expired` makes this a local, zero-network check a
    // caller can run first and fail once on, instead of once per call that
    // would have hit the same wall for the same reason.
    #[test]
    fn is_expired_true_for_a_timestamp_already_in_the_past() {
        let mut t = sample();
        t.expires_at = now_secs().saturating_sub(3600);
        assert!(t.is_expired());
    }

    #[test]
    fn is_expired_false_for_a_timestamp_well_in_the_future() {
        let mut t = sample();
        t.expires_at = now_secs() + 3600;
        assert!(!t.is_expired());
    }

    #[test]
    fn is_expired_true_within_the_sixty_second_buffer() {
        // Matches `auth::token::is_token_valid`'s buffer: a token that is
        // technically still valid for a few more seconds is treated as
        // expired, because it would not survive the round trip to Bedrock.
        let mut t = sample();
        t.expires_at = now_secs() + 30;
        assert!(t.is_expired());
    }

    #[test]
    fn is_expired_false_just_outside_the_buffer() {
        let mut t = sample();
        t.expires_at = now_secs() + 61;
        assert!(!t.is_expired());
    }
}
