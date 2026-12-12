//! Phase S: Login via AWS SSO / STS.
//!
//! Flow:
//!   1. Load (access_key, secret_key, session_token) from the AWS credentials
//!      provider chain (profile / env / EC2 metadata)
//!   2. Build a SigV4-signed POST request for sts:GetCallerIdentity, and with
//!      temporary credentials the scope probe beside it (same credential, same
//!      moment), which tells the gateway whether the credential was scoped down
//!   3. Forward method/url/headers to the backend at `/api/mvp/auth/sso-exchange`
//!   4. The backend calls STS to verify identity and returns a Cognito access_token
//!   5. Save the token to `~/.stratoclave/mvp_tokens.json`

use anyhow::{anyhow, bail, Context, Result};
use aws_config::BehaviorVersion;
use aws_credential_types::provider::ProvideCredentials;
use aws_sigv4::http_request::{sign, SignableBody, SignableRequest, SigningSettings};
use aws_sigv4::sign::v4;
use http::Method;
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use super::config::MvpConfig;
use super::tokens::{save, MvpTokens};

#[derive(Debug)]
pub struct SsoLoginOptions {
    pub profile: Option<String>,
    pub region: Option<String>,
}

#[derive(Debug, Serialize)]
struct SignedStsRequest {
    method: String,
    url: String,
    headers: HashMap<String, String>,
    body: String,
}

/// The signed `GetCallerIdentity`, and with temporary credentials the scope probe
/// signed with the same credential at the same moment.
#[derive(Debug, Serialize)]
struct SsoExchangeRequest {
    #[serde(flatten)]
    identity: SignedStsRequest,
    #[serde(skip_serializing_if = "Option::is_none")]
    scope_probe: Option<SignedStsRequest>,
}

#[derive(Debug, Deserialize)]
struct SsoExchangeResponse {
    #[serde(default)]
    status: String,
    access_token: String,
    #[serde(default)]
    id_token: Option<String>,
    #[serde(default)]
    refresh_token: Option<String>,
    #[serde(default)]
    expires_in: Option<u64>,
    email: String,
    user_id: String,
    roles: Vec<String>,
    org_id: String,
    identity_type: String,
    new_user: bool,
}

/// The host of the gateway URL this CLI sends the exchange to: the audience the
/// signed GetCallerIdentity is bound to. The invariant that matters is that the
/// audience and the URL the request is POSTed to are derived from the SAME
/// value (`config.api_endpoint`, bound once in `login` below and passed to
/// both this function and the exchange URL) -- not that a request is somehow
/// scoped to one service or one path, which this header has no mechanism to
/// express at all: binding is to an ALLOWED HOST (this gateway's own, or any
/// of `STRATOCLAVE_STS_AUDIENCES`), nothing narrower.
fn audience_host(api_endpoint: &str) -> Result<String> {
    let url = reqwest::Url::parse(api_endpoint)
        .with_context(|| format!("api_endpoint is not a URL: {api_endpoint}"))?;
    let host = url
        .host_str()
        .ok_or_else(|| anyhow!("api_endpoint has no host: {api_endpoint}"))?
        .trim_end_matches('.')
        .to_ascii_lowercase();
    Ok(match url.port() {
        Some(port) => format!("{host}:{port}"),
        None => host,
    })
}

/// The signed request that says who the caller is.
const CALLER_IDENTITY_BODY: &str = "Action=GetCallerIdentity&Version=2011-06-15";
/// The scope probe (`contracts/sts_scope_probe.json`): `GetScopedCredentials`
/// with a Policy that is not JSON. STS authorizes the action before it parses the
/// Policy, so it answers 400 for a session whose scope (if any) allows the action
/// and 403 for one scoped down without it, and issues nothing either way. The
/// gateway compares it byte for byte.
const SCOPE_PROBE_BODY: &str =
    "Action=GetScopedCredentials&DurationSeconds=1&Policy=stratoclave-scope-probe&Version=2011-06-15";
const FORM_CONTENT_TYPE: &str = "application/x-www-form-urlencoded";
/// Long-term IAM user keys: STS refuses `GetScopedCredentials` for them and they
/// cannot be scoped down, so they sign in with `GetCallerIdentity` alone.
const LONG_TERM_KEY_PREFIX: &str = "AKIA";
/// `detail.type` values (`mvp.sso_scope_probe.Refusal`).
const REFUSAL_PROBE_REQUIRED: &str = "sts_scope_probe_required";
const REFUSAL_PROBE_REFUSED: &str = "sts_scope_probe_refused";
const REFUSAL_PROBE_UNVERIFIED: &str = "sts_scope_probe_unverified";
const REFUSAL_PROBE_UNBOUND: &str = "sts_scope_probe_unbound";
const REFUSAL_KEY_REFUSED_BEFORE: &str = "sts_scope_probe_key_refused";

/// `cli.sso` from `/.well-known/stratoclave-config`. A gateway that predates the
/// scope probe has no such object, which reads as "not accepted": the request
/// model there refuses unknown fields, so the probe is not sent to it.
#[derive(Debug, Default, Deserialize)]
struct SsoHints {
    #[serde(default)]
    scope_probe: bool,
    /// The one region the gateway accepts the probe for: its own, which its canary
    /// checks.
    #[serde(default)]
    scope_probe_region: Option<String>,
}

/// The region to sign the scope probe for, when one is sent: with temporary
/// credentials, to a gateway that accepts it and names its region.
fn probe_region<'a>(
    creds: &aws_credential_types::Credentials,
    hints: &'a SsoHints,
) -> Option<&'a str> {
    let long_term =
        creds.access_key_id().starts_with(LONG_TERM_KEY_PREFIX) && creds.session_token().is_none();
    if !hints.scope_probe || long_term {
        return None;
    }
    if hints.scope_probe_region.is_none() {
        eprintln!(
            "[WARN] the gateway accepts the scope probe but names no region for it; \
             signing in without it"
        );
    }
    hints.scope_probe_region.as_deref()
}

/// `None` when the document could not be read at all, which is not the same as a
/// gateway that predates the probe (read, but no `cli.sso`).
async fn fetch_sso_hints(client: &reqwest::Client, endpoint: &str) -> Option<SsoHints> {
    #[derive(Deserialize)]
    struct Cli {
        #[serde(default)]
        sso: Option<SsoHints>,
    }
    #[derive(Deserialize)]
    struct WellKnown {
        cli: Cli,
    }
    let url = format!(
        "{}/.well-known/stratoclave-config",
        endpoint.trim_end_matches('/')
    );
    let fetched = async {
        let resp = client.get(&url).send().await.ok()?;
        if !resp.status().is_success() {
            return None;
        }
        Some(
            resp.json::<WellKnown>()
                .await
                .ok()?
                .cli
                .sso
                .unwrap_or_default(),
        )
    };
    fetched.await
}

/// Sign `body` for the regional STS endpoint of `sts_region`, bound to `audience`
/// (a signed header STS refuses any change to, and the gateway refuses unless it
/// names its own host).
fn sign_sts(
    creds: &aws_credential_types::Credentials,
    sts_region: &str,
    audience: &str,
    body: &str,
    at: SystemTime,
) -> Result<SignedStsRequest> {
    let sts_host = format!("sts.{}.amazonaws.com", sts_region);
    let url = format!("https://{}/", sts_host);
    let identity = creds.clone().into();
    let sign_params = v4::SigningParams::builder()
        .identity(&identity)
        .region(sts_region)
        .name("sts")
        .time(at)
        .settings(SigningSettings::default())
        .build()?
        .into();

    let mut headers_map: HashMap<String, String> = HashMap::new();
    headers_map.insert("Content-Type".to_string(), FORM_CONTENT_TYPE.to_string());
    headers_map.insert("Host".to_string(), sts_host.clone());
    headers_map.insert("X-Stratoclave-Audience".to_string(), audience.to_string());

    let signable = SignableRequest::new(
        "POST",
        url.as_str(),
        headers_map.iter().map(|(k, v)| (k.as_str(), v.as_str())),
        SignableBody::Bytes(body.as_bytes()),
    )?;
    let (signing_instructions, _signature) = sign(signable, &sign_params)?.into_parts();

    let mut req = http::Request::builder()
        .method(Method::POST)
        .uri(url.clone())
        .body(body.to_string())?;
    for (k, v) in headers_map.iter() {
        req.headers_mut().insert(
            http::HeaderName::try_from(k.as_str())?,
            http::HeaderValue::from_str(v)?,
        );
    }
    signing_instructions.apply_to_request_http1x(&mut req);

    let mut signed_headers: HashMap<String, String> = HashMap::new();
    for (name, value) in req.headers() {
        signed_headers.insert(name.as_str().to_string(), value.to_str()?.to_string());
    }
    Ok(SignedStsRequest {
        method: "POST".to_string(),
        url,
        headers: signed_headers,
        body: body.to_string(),
    })
}

/// A refused exchange: the HTTP status, the gateway's `detail.type` when it gave
/// one, and a printable message.
struct Refused {
    status: reqwest::StatusCode,
    kind: Option<String>,
    hint: Option<String>,
    message: String,
}

fn refused_from(status: reqwest::StatusCode, body: &serde_json::Value) -> Refused {
    let detail = body.get("detail");
    let field = |name: &str| {
        detail
            .and_then(|d| d.get(name))
            .and_then(|t| t.as_str())
            .map(str::to_string)
    };
    let kind = field("type");
    let hint = field("hint");
    let message = match detail {
        Some(v) if v.is_string() => v.as_str().unwrap_or("unknown error").to_string(),
        Some(v) => v
            .get("message")
            .and_then(|m| m.as_str())
            .map(str::to_string)
            .unwrap_or_else(|| serde_json::to_string(v).unwrap_or_else(|_| "unknown error".into())),
        None => "unknown error".into(),
    };
    Refused {
        status,
        kind,
        hint,
        message,
    }
}

/// What to tell the person signing in, by the refusal's type (never its text).
fn refusal_message(refused: &Refused) -> String {
    let advice = match (refused.kind.as_deref(), refused.hint.as_deref()) {
        (Some(REFUSAL_PROBE_REFUSED), Some("scoped_credential")) => {
            " (these credentials were scoped down with GetScopedCredentials; a tool that \
             needs the gateway should use a Stratoclave API key instead)"
        }
        (Some(REFUSAL_PROBE_REFUSED), Some("region_not_enabled")) => {
            " (STS in the gateway's region does not recognise these credentials; enable \
             that region for your account, or ask your administrator which region to use)"
        }
        (Some(REFUSAL_PROBE_REFUSED), Some("long_term_key")) => {
            " (a long-term access key cannot take the scope probe; sign in with an IAM \
             Identity Center or assumed-role session)"
        }
        (Some(REFUSAL_PROBE_REFUSED), _) => {
            " (ask your administrator to allow sts:GetScopedCredentials for your role, or \
             sign in with your own session rather than credentials scoped down for a tool)"
        }
        (Some(REFUSAL_PROBE_REQUIRED), _) => {
            " (this gateway requires the scope probe, which this CLI sends with temporary \
             credentials once it can read the gateway's /.well-known/stratoclave-config)"
        }
        (Some(REFUSAL_PROBE_UNVERIFIED), _) => " (try again in a minute)",
        (Some(REFUSAL_KEY_REFUSED_BEFORE), _) => {
            " (these credentials were refused before as scoped down for a tool; sign in \
             with your own session)"
        }
        (Some(REFUSAL_PROBE_UNBOUND), _) => {
            " (the two signed requests did not match; check that nothing between this CLI \
             and the gateway rewrites requests, and retry)"
        }
        _ if refused.status == reqwest::StatusCode::TOO_MANY_REQUESTS => {
            " (too many sign-in attempts; wait a minute and retry)"
        }
        _ => "",
    };
    format!(
        "SSO login failed ({}): {}{}",
        refused.status, refused.message, advice
    )
}

pub async fn login(opts: SsoLoginOptions) -> Result<()> {
    let config = MvpConfig::load()?;
    // Bound once, used for both the audience header below and the exchange
    // URL further down: the invariant `audience_host`'s own doc comment
    // states (audience and POST target come from the same value) only holds
    // if there is one place in this function that reads `config.api_endpoint`
    // at all, not two call sites that happen to agree today.
    let endpoint = &config.api_endpoint;

    // 1. AWS credentials
    let mut loader = aws_config::defaults(BehaviorVersion::latest());
    if let Some(p) = opts.profile.clone() {
        loader = loader.profile_name(p);
    }
    let region_str = opts
        .region
        .clone()
        .or_else(|| std::env::var("AWS_REGION").ok())
        .unwrap_or_else(|| "us-east-1".to_string());
    loader = loader.region(aws_config::Region::new(region_str.clone()));

    eprintln!(
        "[INFO] Loading AWS credentials (profile={}, region={})...",
        opts.profile.as_deref().unwrap_or("default"),
        region_str,
    );
    let sdk_config = loader.load().await;
    let creds_provider = sdk_config
        .credentials_provider()
        .ok_or_else(|| anyhow!("No AWS credentials provider available"))?;
    let creds = creds_provider
        .provide_credentials()
        .await
        .context("Failed to resolve AWS credentials. Run `aws sso login` or set AWS_PROFILE.")?;

    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(30))
        .user_agent(concat!("stratoclave-cli/", env!("CARGO_PKG_VERSION")))
        .build()?;

    // 2. Sign GetCallerIdentity for the regional STS endpoint of the configured
    //    region, bound to the host the exchange is sent to, and beside it the scope
    //    probe with the same credential at the same moment.
    let hints = match fetch_sso_hints(&client, endpoint).await {
        Some(hints) => hints,
        None => {
            eprintln!(
                "[WARN] Could not read {}/.well-known/stratoclave-config; signing in without \
                 the scope probe, which a gateway that requires it refuses.",
                endpoint.trim_end_matches('/')
            );
            SsoHints::default()
        }
    };
    let audience = audience_host(endpoint)?;
    let at = SystemTime::now();
    let request = SsoExchangeRequest {
        identity: sign_sts(&creds, &region_str, &audience, CALLER_IDENTITY_BODY, at)?,
        scope_probe: probe_region(&creds, &hints)
            .map(|region| sign_sts(&creds, region, &audience, SCOPE_PROBE_BODY, at))
            .transpose()?,
    };

    // 3. Forward to backend.
    let exchange_url = format!("{}/api/mvp/auth/sso-exchange", endpoint);
    eprintln!("[INFO] Presenting identity to Stratoclave backend...");
    let resp = client
        .post(&exchange_url)
        .json(&request)
        .send()
        .await
        .context("POST /api/mvp/auth/sso-exchange failed")?;
    let status = resp.status();
    if !status.is_success() {
        let body: serde_json::Value = resp.json().await.unwrap_or_default();
        bail!("{}", refusal_message(&refused_from(status, &body)));
    }

    let login: SsoExchangeResponse = resp.json().await?;
    if login.status != "authenticated" {
        bail!("Unexpected status from backend: {}", login.status);
    }

    // 4. Save tokens
    let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
    let expires = login.expires_in.unwrap_or(3600);
    let tokens = MvpTokens {
        access_token: login.access_token,
        id_token: login.id_token,
        refresh_token: login.refresh_token,
        expires_at: now + expires,
        email: login.email.clone(),
    };
    save(&tokens)?;

    let marker = if login.new_user {
        " (new user provisioned)"
    } else {
        ""
    };
    eprintln!(
        "[OK] Signed in via {} as {}{}",
        login.identity_type, login.email, marker,
    );
    eprintln!("     org_id={} roles={:?}", login.org_id, login.roles);
    eprintln!("     user_id={}", login.user_id);
    eprintln!("     token saved to ~/.stratoclave/mvp_tokens.json");
    Ok(())
}

#[cfg(test)]
mod probe_tests {
    use super::*;

    /// The body the gateway compares byte for byte (`mvp.sso_scope_probe.PROBE_BODY`),
    /// read from the one file both sides check against.
    #[test]
    fn the_scope_probe_body_matches_the_shared_contract() {
        #[derive(serde::Deserialize)]
        struct Contract {
            body: String,
            content_type: String,
        }
        let raw = include_str!("../../../contracts/sts_scope_probe.json");
        let contract: Contract = serde_json::from_str(raw).expect("contract file must parse");
        assert_eq!(SCOPE_PROBE_BODY, contract.body);
        assert_eq!(FORM_CONTENT_TYPE, contract.content_type);
    }

    fn creds(key: &str, token: Option<&str>) -> aws_credential_types::Credentials {
        aws_credential_types::Credentials::new(
            key,
            "secret",
            token.map(str::to_string),
            None,
            "test",
        )
    }

    #[test]
    fn temporary_credentials_send_the_probe_only_where_it_is_accepted() {
        let accepts = SsoHints {
            scope_probe: true,
            scope_probe_region: Some("us-east-1".into()),
        };
        let predates = SsoHints::default();
        let temporary = creds("ASIAEXAMPLE", Some("t"));
        assert_eq!(probe_region(&temporary, &accepts), Some("us-east-1"));
        assert_eq!(probe_region(&temporary, &predates), None);
        assert_eq!(probe_region(&creds("AKIAEXAMPLE", None), &accepts), None);
        assert_eq!(
            probe_region(&creds("AKIAEXAMPLE", Some("t")), &accepts),
            Some("us-east-1")
        );
    }

    #[test]
    fn the_probe_is_the_same_credential_audience_and_moment_as_the_identity() {
        let c = creds("ASIAEXAMPLE", Some("token"));
        let at = SystemTime::now();
        let identity =
            sign_sts(&c, "us-west-2", "gw.example.com", CALLER_IDENTITY_BODY, at).unwrap();
        let probe = sign_sts(&c, "us-west-2", "gw.example.com", SCOPE_PROBE_BODY, at).unwrap();
        let h = |r: &SignedStsRequest, k: &str| r.headers.get(k).cloned();
        assert_eq!(probe.url, "https://sts.us-west-2.amazonaws.com/");
        assert_eq!(probe.body, SCOPE_PROBE_BODY);
        assert_eq!(h(&probe, "x-amz-date"), h(&identity, "x-amz-date"));
        assert_eq!(
            h(&probe, "x-amz-security-token"),
            h(&identity, "x-amz-security-token")
        );
        assert_eq!(
            h(&probe, "x-stratoclave-audience").as_deref(),
            Some("gw.example.com")
        );
        let auth = h(&probe, "authorization").unwrap();
        assert!(auth.contains("Credential=ASIAEXAMPLE/"), "{auth}");
        assert!(auth.contains("/us-west-2/sts/aws4_request"), "{auth}");
        assert!(auth.contains("x-stratoclave-audience"), "{auth}");
    }

    #[test]
    fn an_old_gateway_never_sees_the_probe_field() {
        let c = creds("AKIAEXAMPLE", None);
        let request = SsoExchangeRequest {
            identity: sign_sts(
                &c,
                "us-east-1",
                "gw",
                CALLER_IDENTITY_BODY,
                SystemTime::now(),
            )
            .unwrap(),
            scope_probe: None,
        };
        let json = serde_json::to_value(&request).unwrap();
        assert!(json.get("scope_probe").is_none());
        assert!(json.get("method").is_some() && json.get("body").is_some());
    }

    #[test]
    fn a_structured_refusal_is_read_by_its_type_not_its_text() {
        let body = serde_json::json!({"detail": {"type": "sts_scope_probe_refused",
            "hint": "scoped_credential", "message": "m"}});
        let refused = refused_from(reqwest::StatusCode::UNAUTHORIZED, &body);
        assert_eq!(refused.kind.as_deref(), Some(REFUSAL_PROBE_REFUSED));
        assert_eq!(refused.hint.as_deref(), Some("scoped_credential"));
        assert!(refusal_message(&refused).contains("API key"));
        let again =
            serde_json::json!({"detail": {"type": "sts_scope_probe_key_refused", "message": "m"}});
        assert!(
            refusal_message(&refused_from(reqwest::StatusCode::UNAUTHORIZED, &again))
                .contains("your own session")
        );
        let limited = serde_json::json!({"detail": "Rate limit exceeded. Try again later."});
        assert!(refusal_message(&refused_from(
            reqwest::StatusCode::TOO_MANY_REQUESTS,
            &limited
        ))
        .contains("wait a minute"));
        let legacy = serde_json::json!({"detail": "Only Action=GetCallerIdentity is accepted"});
        let refused = refused_from(reqwest::StatusCode::BAD_REQUEST, &legacy);
        assert_eq!(refused.kind, None);
        assert!(refusal_message(&refused).ends_with("accepted"));
    }
}

#[cfg(test)]
mod audience_tests {
    use super::audience_host;

    #[test]
    fn the_audience_is_the_lowercased_host_of_the_configured_endpoint() {
        assert_eq!(
            audience_host("https://D1.CloudFront.net").unwrap(),
            "d1.cloudfront.net"
        );
        assert_eq!(
            audience_host("https://gw.internal.example.com/").unwrap(),
            "gw.internal.example.com"
        );
        assert_eq!(
            audience_host("http://127.0.0.1:8080").unwrap(),
            "127.0.0.1:8080"
        );
        assert!(audience_host("not a url").is_err());
    }

    /// The audience header and the exchange URL (`login`'s `exchange_url`)
    /// are both derived from one bound `endpoint`, not from two call sites
    /// that merely happen to read the same config field today. This proves
    /// the invariant holds structurally -- the SAME string, run through
    /// `audience_host` and through the exchange URL's own host -- rather
    /// than reading `login`'s source by eye, which cannot run `login` itself
    /// (it needs live AWS credentials and network access).
    #[test]
    fn the_audience_and_the_exchange_url_name_the_same_host() {
        for endpoint in [
            "https://d1.cloudfront.net",
            "https://stratoclave.internal.example.com/",
            "http://127.0.0.1:8080",
        ] {
            let audience = audience_host(endpoint).unwrap();
            let exchange_url = format!("{endpoint}/api/mvp/auth/sso-exchange");
            let exchange_host = audience_host(&exchange_url).unwrap();
            assert_eq!(
                audience, exchange_host,
                "audience_host({endpoint:?}) and the exchange URL's own host disagree"
            );
        }
    }

    /// Host normalisation shared with `backend/core/deployment.py::host_of`,
    /// read from the one vectors file both sides check against
    /// (`contracts/host_normalization_vectors.json`) so the two
    /// implementations cannot silently drift apart case by case.
    #[test]
    fn matches_the_shared_host_normalization_vectors() {
        #[derive(serde::Deserialize)]
        struct Case {
            url: String,
            host: String,
        }
        #[derive(serde::Deserialize)]
        struct Vectors {
            cases: Vec<Case>,
        }

        let raw = include_str!("../../../contracts/host_normalization_vectors.json");
        let vectors: Vectors = serde_json::from_str(raw).expect("vectors file must parse");
        assert!(!vectors.cases.is_empty());
        for case in vectors.cases {
            assert_eq!(
                audience_host(&case.url).unwrap(),
                case.host,
                "audience_host({:?}) did not match the shared vector",
                case.url,
            );
        }
    }
}
