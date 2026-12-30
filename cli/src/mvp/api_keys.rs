//! Phase C: CLI operations for long-lived API keys.
//!
//! `stratoclave api-key create [--name N] [--scope S]... [--expires-days D]`
//! `stratoclave api-key list [--include-revoked]`
//! `stratoclave api-key revoke <key_hash>`
//!
//! On creation, the plaintext key is returned exactly once. The CLI prints it
//! with emphasis so the user can paste it into the gateway API key field
//! (e.g. Claude Desktop cowork).

use std::collections::HashSet;

use anyhow::{Context, Result};
use serde_json::{json, Value};

use super::api::ApiClient;

pub async fn create(
    name: Option<String>,
    scopes: Vec<String>,
    expires_days: Option<u32>,
) -> Result<()> {
    let client = ApiClient::new()?;
    let mut body = json!({
        "name": name.unwrap_or_default(),
    });
    if !scopes.is_empty() {
        body["scopes"] = json!(scopes);
    }
    if let Some(d) = expires_days {
        body["expires_in_days"] = json!(d);
    }
    let res: Value = client
        .post_json("/api/mvp/me/api-keys", &body)
        .await
        .context("POST /api/mvp/me/api-keys failed")?;
    let plain = res
        .get("plaintext_key")
        .and_then(|v| v.as_str())
        .ok_or_else(|| anyhow::anyhow!("response missing plaintext_key"))?;
    let key_id = res.get("key_id").and_then(|v| v.as_str()).unwrap_or("");
    let expires_at = res
        .get("expires_at")
        .and_then(|v| v.as_str())
        .unwrap_or("no expiration");
    let scopes = res
        .get("scopes")
        .and_then(|v| v.as_array())
        .map(|a| {
            a.iter()
                .filter_map(|s| s.as_str())
                .collect::<Vec<_>>()
                .join(", ")
        })
        .unwrap_or_default();

    println!();
    println!("  ==========================================================");
    println!("   API Key created (save this now — it won't be shown again)");
    println!("  ==========================================================");
    println!();
    println!("   {plain}");
    println!();
    println!("   key_id     : {key_id}");
    println!("   scopes     : {scopes}");
    println!("   expires_at : {expires_at}");
    println!();
    println!("  Paste this value into `Gateway API key` (Claude Desktop cowork)");
    println!("  or use it directly as `Authorization: Bearer <key>`.");
    println!();
    Ok(())
}

/// `base` with the query of one page of a key listing (#463).
fn page_path(base: &str, include_revoked: bool, cursor: Option<&str>) -> String {
    let mut query = Vec::new();
    if include_revoked {
        query.push("include_revoked=true".to_string());
    }
    if let Some(c) = cursor {
        query.push(format!("cursor={}", urlencoding::encode(c)));
    }
    if query.is_empty() {
        base.to_string()
    } else {
        format!("{base}?{}", query.join("&"))
    }
}

pub async fn list(include_revoked: bool) -> Result<()> {
    let client = ApiClient::new()?;
    let mut keys: Vec<Value> = Vec::new();
    let mut cursor: Option<String> = None;
    let mut seen = HashSet::new();
    let res: Value = loop {
        let path = page_path("/api/mvp/me/api-keys", include_revoked, cursor.as_deref());
        let page: Value = client.get_json(&path).await?;
        if let Some(items) = page.get("keys").and_then(|v| v.as_array()) {
            keys.extend(items.iter().cloned());
        }
        let next = page
            .get("next_cursor")
            .and_then(|v| v.as_str())
            .map(String::from);
        cursor = next_page(&mut seen, next)?;
        if cursor.is_none() {
            break page;
        }
    };
    let active = res
        .get("active_count")
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    let max = res.get("max_per_user").and_then(|v| v.as_u64()).unwrap_or(5);
    println!("active: {active} / {max}");
    if keys.is_empty() {
        println!("  (no api keys)");
        return Ok(());
    }
    for k in keys {
        let key_id = k.get("key_id").and_then(|v| v.as_str()).unwrap_or("");
        let name = k.get("name").and_then(|v| v.as_str()).unwrap_or("");
        let expires = k
            .get("expires_at")
            .and_then(|v| v.as_str())
            .unwrap_or("no-expiration");
        let revoked = k
            .get("revoked_at")
            .and_then(|v| v.as_str())
            .unwrap_or("");
        let last_used = k
            .get("last_used_at")
            .and_then(|v| v.as_str())
            .unwrap_or("never");
        let scopes = k
            .get("scopes")
            .and_then(|v| v.as_array())
            .map(|a| {
                a.iter()
                    .filter_map(|s| s.as_str())
                    .collect::<Vec<_>>()
                    .join(",")
            })
            .unwrap_or_default();
        let status_tag = if revoked.is_empty() { "" } else { " [REVOKED]" };
        println!(
            "  {key_id}{status_tag}\n    name: {name}\n    scopes: {scopes}\n    expires_at: {expires}\n    last_used_at: {last_used}"
        );
    }
    Ok(())
}

/// Revoke one of the caller's own keys by its `key_id` (the value shown by
/// `api-key list`). The bare `/api/mvp/me/api-keys/{key_hash}` route was removed
/// (returns 410 Gone) for log-hygiene + ownership-race reasons, so this MUST
/// target `/by-key-id/{key_id}` — the previous path silently 410'd, leaving a
/// "revoked" key live (Fable contract audit A2b). The backend declares the
/// segment as `{key_id:path}`, so a key_id is passed verbatim.
pub async fn revoke(key_id: String) -> Result<()> {
    let client = ApiClient::new()?;
    client
        .delete(&format!("/api/mvp/me/api-keys/by-key-id/{}", key_id))
        .await?;
    println!("[OK] revoked {key_id}");
    Ok(())
}

/// The cursor to ask with next. A server that hands one out twice would be followed for ever, and
/// stopping in silence would show a part of the keys as all of them: it is an error.
fn next_page(seen: &mut HashSet<String>, next: Option<String>) -> Result<Option<String>> {
    if let Some(cursor) = &next {
        if !seen.insert(cursor.clone()) {
            anyhow::bail!("the server returned the same page cursor twice: the listing is not complete");
        }
    }
    Ok(next)
}

/// Every key of a listing answered as `{keys, next_cursor}`. A page can be empty and still have a
/// next one: the server drops revoked rows after reading it.
async fn every_page<F, Fut>(base: &str, include_revoked: bool, mut get: F) -> Result<Vec<Value>>
where
    F: FnMut(String) -> Fut,
    Fut: std::future::Future<Output = Result<Value>>,
{
    let mut keys: Vec<Value> = Vec::new();
    let mut cursor: Option<String> = None;
    let mut seen = HashSet::new();
    loop {
        let page = get(page_path(base, include_revoked, cursor.as_deref())).await?;
        if let Some(items) = page.get("keys").and_then(|v| v.as_array()) {
            keys.extend(items.iter().cloned());
        }
        let next = page
            .get("next_cursor")
            .and_then(|v| v.as_str())
            .map(String::from);
        cursor = next_page(&mut seen, next)?;
        if cursor.is_none() {
            return Ok(keys);
        }
    }
}

// Admin-proxy issuance / management subcommands (reserved for future extension; listed in CLI help)
pub async fn admin_list_all(include_revoked: bool) -> Result<()> {
    let client = &ApiClient::new()?;
    let keys = every_page("/api/mvp/admin/api-keys", include_revoked, |path| async move {
        client.get_json::<Value>(&path).await
    })
    .await?;
    if keys.is_empty() {
        println!("(no api keys in system)");
        return Ok(());
    }
    for k in keys {
        let key_id = k.get("key_id").and_then(|v| v.as_str()).unwrap_or("");
        let user_id = k.get("user_id").and_then(|v| v.as_str()).unwrap_or("");
        let name = k.get("name").and_then(|v| v.as_str()).unwrap_or("");
        let revoked = k.get("revoked_at").and_then(|v| v.as_str()).unwrap_or("");
        let status_tag = if revoked.is_empty() { "" } else { " [REVOKED]" };
        println!("  {key_id}{status_tag}  owner={user_id}  name={name}");
    }
    Ok(())
}

/// Admin-revoke ANY key by its `key_id`. The admin bare-`{key_hash}` route is
/// 410 Gone (there was never a working fallback), so this targets
/// `/by-key-id/{key_id}` — the only live admin revoke route (Fable contract
/// audit A2a: the previous path was a guaranteed 404/410, so admin revoke never
/// worked at all).
pub async fn admin_revoke(key_id: String) -> Result<()> {
    let client = ApiClient::new()?;
    client
        .delete(&format!("/api/mvp/admin/api-keys/by-key-id/{}", key_id))
        .await?;
    println!("[OK] admin-revoked {key_id}");
    Ok(())
}

/// List the API keys owned by a specific user (admin view).
/// GET /api/mvp/admin/users/{user_id}/api-keys
pub async fn admin_list_user(user_id: &str, include_revoked: bool) -> Result<()> {
    let client = ApiClient::new()?;
    let base = format!("/api/mvp/admin/users/{user_id}/api-keys");
    let mut keys: Vec<Value> = Vec::new();
    let mut cursor: Option<String> = None;
    let mut seen = HashSet::new();
    loop {
        let path = page_path(&base, include_revoked, cursor.as_deref());
        let (page, next): (Value, _) = client.get_json_and_header(&path, "x-next-cursor").await?;
        // The endpoint returns a bare list of key summaries.
        keys.extend(page.as_array().cloned().unwrap_or_default());
        cursor = next_page(&mut seen, next)?;
        if cursor.is_none() {
            break;
        }
    }
    if keys.is_empty() {
        println!("(user {user_id} has no api keys)");
        return Ok(());
    }
    for k in keys {
        let key_id = k.get("key_id").and_then(|v| v.as_str()).unwrap_or("");
        let name = k.get("name").and_then(|v| v.as_str()).unwrap_or("");
        let revoked = k.get("revoked_at").and_then(|v| v.as_str()).unwrap_or("");
        let scopes = k
            .get("scopes")
            .and_then(|v| v.as_array())
            .map(|a| {
                a.iter()
                    .filter_map(|s| s.as_str())
                    .collect::<Vec<_>>()
                    .join(",")
            })
            .unwrap_or_default();
        let status_tag = if revoked.is_empty() { "" } else { " [REVOKED]" };
        println!("  {key_id}{status_tag}  name={name}  scopes={scopes}");
    }
    Ok(())
}

/// Issue an API key ON BEHALF OF a user (admin). The backend clips the scopes
/// to the target user's role grants; requesting more than the user can hold is
/// rejected. Requires an interactive (Cognito) session — an API key cannot mint
/// keys (privilege-escalation guard, enforced server-side too).
/// POST /api/mvp/admin/users/{user_id}/api-keys
pub async fn admin_create_on_behalf(
    user_id: &str,
    name: Option<String>,
    scopes: Vec<String>,
    expires_days: Option<u32>,
) -> Result<()> {
    let client = ApiClient::new()?;
    let mut body = json!({ "name": name.unwrap_or_default() });
    if !scopes.is_empty() {
        body["scopes"] = json!(scopes);
    }
    if let Some(d) = expires_days {
        body["expires_in_days"] = json!(d);
    }
    let path = format!("/api/mvp/admin/users/{user_id}/api-keys");
    let res: Value = client
        .post_json(&path, &body)
        .await
        .context("POST /api/mvp/admin/users/{user_id}/api-keys failed")?;
    let plain = res
        .get("plaintext_key")
        .and_then(|v| v.as_str())
        .ok_or_else(|| anyhow::anyhow!("response missing plaintext_key"))?;
    let key_id = res.get("key_id").and_then(|v| v.as_str()).unwrap_or("");
    let granted = res
        .get("scopes")
        .and_then(|v| v.as_array())
        .map(|a| {
            a.iter()
                .filter_map(|s| s.as_str())
                .collect::<Vec<_>>()
                .join(", ")
        })
        .unwrap_or_default();
    let expires_at = res
        .get("expires_at")
        .and_then(|v| v.as_str())
        .unwrap_or("no expiration");
    println!();
    println!("  API key issued for user {user_id} (shown once):");
    println!("   {plain}");
    println!("   key_id     : {key_id}");
    println!("   scopes     : {granted}");
    println!("   expires_at : {expires_at}");
    println!();
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::{every_page, next_page, page_path};
    use serde_json::json;

    #[test]
    fn a_cursor_that_comes_back_ends_the_walk_with_an_error() {
        let mut seen = std::collections::HashSet::new();
        assert_eq!(next_page(&mut seen, Some("a".into())).unwrap(), Some("a".into()));
        assert!(next_page(&mut seen, Some("a".into())).is_err());
        assert_eq!(next_page(&mut seen, None).unwrap(), None);
    }

    #[tokio::test]
    async fn every_page_follows_the_cursor_past_an_empty_page() {
        let mut asked = Vec::new();
        let keys = every_page("/k", false, |path| {
            let page = match asked.len() {
                0 => json!({"keys": [], "next_cursor": "a"}),
                1 => json!({"keys": [{"key_id": "one"}], "next_cursor": "b"}),
                _ => json!({"keys": [{"key_id": "two"}], "next_cursor": null}),
            };
            asked.push(path);
            async move { Ok(page) }
        })
        .await
        .unwrap();
        assert_eq!(asked, ["/k", "/k?cursor=a", "/k?cursor=b"]);
        assert_eq!(keys, [json!({"key_id": "one"}), json!({"key_id": "two"})]);
    }

    #[test]
    fn page_path_carries_the_filter_and_the_encoded_cursor() {
        assert_eq!(page_path("/k", false, None), "/k");
        assert_eq!(page_path("/k", true, None), "/k?include_revoked=true");
        assert_eq!(
            page_path("/k", true, Some("a=+b")),
            "/k?include_revoked=true&cursor=a%3D%2Bb"
        );
    }
}
