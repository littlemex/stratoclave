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

/// Buffer subtracted from `expires_at`: a token that is technically still
/// valid for a few more seconds does not survive the round trip to the
/// catalog/key-mint calls that follow this check, so it is treated as already
/// expired. Matches `auth::token::is_token_valid`'s buffer for the legacy
/// `SavedTokens` path.
const EXPIRY_BUFFER_SECS: u64 = 60;

impl MvpTokens {
    /// Whether `access_token` is expired (or expires within
    /// `EXPIRY_BUFFER_SECS`), checked LOCALLY against the clock on disk — no
    /// network round trip.
    ///
    /// Added so a caller that is about to make several network calls under
    /// this token (`stratoclave opencode`'s model-catalog listing fetches,
    /// one per provider, each a separate chance to fail) can fail once,
    /// before any of them, instead of once PER call: every one of those
    /// calls would otherwise return the SAME 401 for the SAME reason, each
    /// logged as its own warning.
    pub fn is_expired(&self) -> bool {
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_secs())
            // A clock that reads before the Unix epoch cannot happen on real
            // hardware, but if it ever did, failing CLOSED (treat the token
            // as expired) is the safe default -- `u64::MAX` below.
            .unwrap_or(u64::MAX);
        self.is_expired_at(now)
    }

    /// The deterministic core of `is_expired`, taking `now` as a parameter so
    /// tests can pin exact boundaries instead of racing the real clock (a
    /// test that computes `now` once and `is_expired` recomputes it a moment
    /// later can disagree by a second at the buffer's exact edge).
    ///
    /// `saturating_add`, not `+`: when `is_expired` falls back to
    /// `now = u64::MAX` after a clock read failure, `u64::MAX + 60` would
    /// overflow -- panicking in a debug build, and in a release build
    /// (overflow checks off) silently wrapping to 59, which `expires_at`
    /// would almost never be at or below. That turns the intended fail-CLOSED
    /// behavior (treat an unreadable clock as expired) into fail-OPEN
    /// (treat nearly every token as still valid) through nothing but
    /// unsigned wraparound. `saturating_add` keeps the sum pinned at
    /// `u64::MAX`, so `expires_at <= u64::MAX` is true for any real
    /// timestamp and the fail-closed intent holds.
    fn is_expired_at(&self, now: u64) -> bool {
        self.expires_at <= now.saturating_add(EXPIRY_BUFFER_SECS)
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
    //
    // These pin `is_expired_at` with a fixed `now`, not `is_expired` against
    // the real clock: a test that computes `now_secs()` once and `is_expired`
    // recomputes it a moment later can disagree by a second at the buffer's
    // exact edge (`EXPIRY_BUFFER_SECS`), which is exactly the boundary two of
    // these tests exist to pin.
    #[test]
    fn is_expired_true_for_a_timestamp_already_in_the_past() {
        let mut t = sample();
        t.expires_at = 1_000;
        assert!(t.is_expired_at(1_000_000));
    }

    #[test]
    fn is_expired_false_for_a_timestamp_well_in_the_future() {
        let mut t = sample();
        t.expires_at = 1_000_000 + 3_600;
        assert!(!t.is_expired_at(1_000_000));
    }

    #[test]
    fn is_expired_true_at_exactly_the_buffer_edge() {
        let mut t = sample();
        t.expires_at = 1_000_000 + EXPIRY_BUFFER_SECS;
        assert!(
            t.is_expired_at(1_000_000),
            "exactly at the buffer counts as expired"
        );
    }

    #[test]
    fn is_expired_false_one_second_past_the_buffer_edge() {
        let mut t = sample();
        t.expires_at = 1_000_000 + EXPIRY_BUFFER_SECS + 1;
        assert!(!t.is_expired_at(1_000_000));
    }

    // Regression (round-1 review): `now.saturating_add(EXPIRY_BUFFER_SECS)`,
    // not `now + EXPIRY_BUFFER_SECS`. `is_expired`'s fallback of
    // `now = u64::MAX` on an unreadable clock is meant to fail CLOSED (treat
    // the token as expired); plain `+` would overflow there -- panicking in
    // debug, and in release (checks off) wrapping to `EXPIRY_BUFFER_SECS - 1`,
    // which flips the intent to fail OPEN (nearly every `expires_at` would
    // then read as still valid).
    #[test]
    fn is_expired_at_u64_max_does_not_overflow_and_stays_fail_closed() {
        let mut t = sample();
        t.expires_at = now_secs() + 3_600; // an ordinary, far-future token
        assert!(
            t.is_expired_at(u64::MAX),
            "an unreadable clock must still read as expired, not panic or wrap to 'valid'"
        );
    }

    // `is_expired` itself, against the real clock, once -- the deterministic
    // tests above cover the boundary; this covers that `is_expired` actually
    // calls through to `is_expired_at` with a real `now`.
    #[test]
    fn is_expired_against_the_real_clock() {
        let mut t = sample();
        t.expires_at = now_secs().saturating_sub(3_600);
        assert!(t.is_expired());
        t.expires_at = now_secs() + 3_600;
        assert!(!t.is_expired());
    }
}
