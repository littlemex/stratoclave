#!/usr/bin/env node
import * as cdk from 'aws-cdk-lib';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import { AwsSolutionsChecks, NagSuppressions } from 'cdk-nag';
import {
  capacityPlan,
  getPrefix,
  impliedRatePer5Min,
  workersForCpuUnits,
  optionalPositiveIntFromEnv,
  pinnedStackName,
  stackName,
  paramPath,
  positiveIntFromEnv,
  putStringParameter,
  BOTH_MODE_CLOUDFRONT_LISTENER_PORT,
  BOTH_MODE_CLOUDFRONT_TRUSTED_HOPS,
  ALB_IDLE_TIMEOUT_SECONDS,
  APIGW_STREAM_MAX_SECONDS,
} from '../lib/_common';
import {
  applyIamGuardrails,
  resolveIamGuardrails,
  synthWithIamGuardrails,
} from '../lib/iam-guardrails';
import { resolveRegionConfig } from '../lib/region-config';
import {
  resolveEntryConfig,
  resolveCloudfrontOriginConfig,
  hasCloudFrontLeg,
  hasPrivateLinkLeg,
} from '../lib/entry-config';
import { resolveEcsEgressMode } from '../lib/egress-config';
import { NetworkStack } from '../lib/network-stack';
import { EcrStack } from '../lib/ecr-stack';
import { AlbStack } from '../lib/alb-stack';
import { EcsStack } from '../lib/ecs-stack';
import { FrontendStack } from '../lib/frontend-stack';
import { CognitoStack } from '../lib/cognito-stack';
import { PrivateLinkStack } from '../lib/private-link-stack';
import { ApiGatewayIngressStack } from '../lib/api-gateway-ingress-stack';
import { DynamoDBStack } from '../lib/dynamodb-stack';
import { LedgerProjectorStack } from '../lib/ledger-projector-stack';
import { CertificateSchedulerStack } from '../lib/certificate-scheduler-stack';
import { QuotaReconcilerStack } from '../lib/quota-reconciler-stack';
import { QuotaGrantsStack } from '../lib/quota-grants-stack';
import { WafStack } from '../lib/waf-stack';
import { limitEnvFromContext } from '../lib/limit-context';
import { Stack } from 'aws-cdk-lib';
import { Construct } from 'constructs';

/**
 * Stratoclave IaC entrypoint (Phase 2 v2.1)
 *
 * Topology (9 stacks):
 *   - Network (Public Subnet, 2 AZ, no NAT)
 *   - DynamoDB (17 tables; Tenants/Permissions added in Phase 2, TrustedAccounts/SsoPreRegistrations/SsoNonces in Phase S, ApiKeys in Phase C, UiTickets in P0-8 follow-up, TenantBudgets/PricingConfig in A-1/A-2)
 *   - ECR
 *   - ALB (internet-facing, HTTP only)
 *   - WAF (CloudFront-scope WebACL; opt-out with ENABLE_WAF=false)
 *   - Frontend (S3 + CloudFront + CloudFront Function SPA fallback)
 *   - Cognito User Pool (cross-stack references the Frontend domain)
 *   - ECS Fargate (placed directly in the public subnet)
 *   - BackendConfig (static Parameter Store values)
 *
 * Dependency order (v2.1): network → dynamodb → ecr → alb → frontend
 *   → cognito → ecs → config. Cognito reads the CloudFront domain via
 *   a cross-stack reference, hence the Frontend dependency.
 *
 * Region layout (v2.2): the body stacks deploy to an operator-chosen region R
 *   (STRATOCLAVE_REGION, default us-east-1); only WafStack is pinned to
 *   us-east-1 (CLOUDFRONT-scope WebACL requirement). When R != us-east-1 the
 *   WAF→Frontend edge crosses regions (crossRegionReferences); everything else,
 *   including Cognito↔Frontend, is same-region. The Bedrock model primary
 *   region (BEDROCK_PRIMARY_REGION) is independent of R.
 *
 * Retired stacks (kept under iac/lib/_archived/): RdsStack, RedisStack,
 *   WafStack (now re-introduced under a different layout), CodeBuildStack,
 *   FrontendCodeBuildStack, VerifiedPermissionsStack.
 */

const app = new cdk.App();
const prefix = getPrefix();

// v2.2 region decoupling: the *body* stacks (Network/DynamoDB/Ecr/Alb/
// Frontend/Cognito/Ecs/Config) deploy to an operator-chosen region R; only
// WafStack is pinned to us-east-1 because AWS requires CLOUDFRONT-scope
// WAFv2 WebACLs to live there. CloudFront itself is global and uses the
// default *.cloudfront.net certificate (no custom ACM), so WAF is the ONLY
// genuine us-east-1 dependency. Cognito is region-agnostic (it builds its
// Hosted UI / issuer URLs from `this.region`), so Cognito↔Frontend stays a
// same-region (R) edge and needs no crossRegionReferences. Only the
// WAF→Frontend edge crosses regions when R != us-east-1. See
// docs/DEPLOYMENT.md ("Region decoupling") for the residency recipe.
// Region / residency resolution lives in a pure, in-process-testable module
// (lib/region-config.ts). It throws with an actionable message on any invalid
// or residency-unsafe configuration, and returns the resolved regions + the
// warnings to surface as CDK Annotations. See region-decoupling.test.ts.
const regionCfg = resolveRegionConfig(process.env);
const bodyRegion = regionCfg.bodyRegion;
const bedrockPrimaryRegion = regionCfg.bedrockPrimaryRegion;
const defaultBedrockModel = regionCfg.defaultBedrockModel;
const failoverRegionsEnv = regionCfg.failoverRegionsEnv;
const codexEnabled = regionCfg.codexEnabled;
const residencyWarnings = regionCfg.residencyWarnings;
// Hard allowlist of regions Bedrock inference may run in (STRATOCLAVE_INFERENCE_REGIONS),
// or undefined when unset (no boundary). Drives both the ECS task role's IAM
// (lib/ecs-stack.ts, EcsStackProps.inferenceRegions) and the container env
// forwarded below, so AWS itself — not just this synth — refuses anything
// outside it. See docs/DEPLOYMENT.md, "Keeping inference inside a set of regions".
const inferenceRegions = regionCfg.inferenceRegions;

// STRATOCLAVE_ENTRY: 'cloudfront' (default) keeps today's stack set,
// byte-for-byte; 'private' replaces it with an internal ALB reached only
// through PrivateLink (see lib/entry-config.ts and docs/DEPLOYMENT.md,
// "Private entry (PrivateLink), headless"); 'both' is refused at synth.
// Resolved once, here, same convention as regionCfg above: every stack below
// that cares branches on this one value rather than re-reading the env var.
const entryConfig = resolveEntryConfig(process.env, regionCfg.bodyRegion);
cdk.Annotations.of(app).addInfo(`[entry] STRATOCLAVE_ENTRY=${entryConfig.mode}`);

// STRATOCLAVE_CLOUDFRONT_ORIGIN: whether, and how far along, the
// CloudFront-facing ALB has moved off a public address onto a CloudFront VPC
// origin (see lib/entry-config.ts's CloudfrontOriginMode doc). Resolved
// once, here, same convention as entryConfig above — every stack below that
// cares branches on this one value. Always 'vpc' in practice under
// STRATOCLAVE_ENTRY=both (resolveCloudfrontOriginConfig refuses any other
// value for that mode) and always 'public' under STRATOCLAVE_ENTRY=private
// (same function refuses any other value there too).
const cloudfrontOriginMode = resolveCloudfrontOriginConfig(process.env, entryConfig.mode);
const ecsEgressMode = resolveEcsEgressMode(process.env);
cdk.Annotations.of(app).addInfo(
  `[cloudfront-origin] STRATOCLAVE_CLOUDFRONT_ORIGIN=${cloudfrontOriginMode}`,
);

// `STRATOCLAVE_ORIGIN_VERIFY_SECRET` — required only under
// `cloudfrontOrigin: 'apigw'` (lib/api-gateway-ingress-stack.ts /
// lib/frontend-stack.ts). Resolved once, here, same convention as every
// other operator-supplied value this file validates before constructing any
// stack that needs it, so ApiGatewayIngressStack and FrontendStack cannot
// disagree about what the shared secret is.
const originVerifySecret: string | undefined =
  cloudfrontOriginMode === 'apigw' ? process.env.STRATOCLAVE_ORIGIN_VERIFY_SECRET : undefined;
if (cloudfrontOriginMode === 'apigw' && (!originVerifySecret || originVerifySecret.length < 32)) {
  throw new Error(
    'STRATOCLAVE_ORIGIN_VERIFY_SECRET must be set to a random string of at least 32 characters ' +
      'when STRATOCLAVE_CLOUDFRONT_ORIGIN=apigw (e.g. `openssl rand -hex 32`). CloudFront sends ' +
      "it as a header on every origin request; the REST API's WAF Web ACL blocks anything that " +
      "doesn't carry it, which is what keeps a direct hit on the execute-api URL from reaching " +
      'the backend.',
  );
}

// Deprecated bare env-var names (e.g. CODEX_ENABLED -> STRATOCLAVE_CODEX_ENABLED)
// used as a fallback this synth. Surfaced immediately as CDK Annotations on the
// app so they show up in `cdk synth`/`cdk diff` regardless of which stacks end
// up being created.
for (const w of regionCfg.deprecationWarnings) {
  cdk.Annotations.of(app).addWarning(w);
}
// Inference-region boundary: an informational annotation naming the effective
// boundary is ALWAYS added (not gated on a boundary being set), so a redeploy
// from a shell that forgot to export STRATOCLAVE_INFERENCE_REGIONS shows up as
// a visible change rather than silently widening back to "none". Warnings
// (failover-ignored / deploy-region-outside-boundary) are only ever non-empty
// when a boundary is actually set.
cdk.Annotations.of(app).addInfo(regionCfg.inferenceBoundaryInfo);
for (const w of regionCfg.inferenceBoundaryWarnings) {
  cdk.Annotations.of(app).addWarning(w);
}
if (process.env.STRATOCLAVE_VLLM_ENDPOINTS === undefined && process.env.VLLM_ENDPOINTS !== undefined) {
  cdk.Annotations.of(app).addWarning(
    'VLLM_ENDPOINTS is deprecated; set STRATOCLAVE_VLLM_ENDPOINTS instead. ' +
      'The bare name is still passed through to the task for this synth but ' +
      'support for it will be removed in a future release.',
  );
}

const env = {
  account: process.env.CDK_DEFAULT_ACCOUNT,
  region: bodyRegion,
};

// WAF lives in us-east-1 regardless of the body region. NEVER derive this from
// bodyRegion — pinning WAF to R fails loudly at deploy (WAFv2 CLOUDFRONT scope
// must be us-east-1), but keeping it a distinct literal makes the intent
// unmistakable and immune to a copy-paste that reuses `env`.
const wafEnv = { account: process.env.CDK_DEFAULT_ACCOUNT, region: regionCfg.wafRegion };

const cognitoEnv = env; // same region as the body: Cognito is region-agnostic

// FUTURE GUARD: if a custom CloudFront domain + ACM certificate is ever added,
// that certificate stack MUST also be pinned to us-east-1 (like wafEnv) — do
// NOT attach it to a body-region stack, or CloudFront will reject it at deploy.

const cognitoDomainPrefix = process.env.COGNITO_DOMAIN_PREFIX; // optional (auto-generated if not specified)

// Admin creation gate (Critical C-D): unset after bootstrap in production
const allowAdminCreation = process.env.ALLOW_ADMIN_CREATION || 'false';
// P1-A: in production, `ALLOW_ADMIN_CREATION_UNTIL=<epoch>` is also required.
// Accepting the value here and passing it to the ECS environment lets
// operators control it via the CDK deploy path without touching SSM directly.
const allowAdminCreationUntil = process.env.ALLOW_ADMIN_CREATION_UNTIL || '';
// First admin. `backend/bootstrap/seed.py::seed_bootstrap_admin` reads this at
// container STARTUP and mints the initial admin while no admin-role user
// exists, which is how a deployment gets its first administrator without an
// un-authenticated endpoint. Passed unconditionally, like the two above: the
// container's env key set must not depend on which shell ran `cdk deploy`, and
// an empty value is already what the backend treats as "not set".
const bootstrapAdminEmail = (process.env.STRATOCLAVE_BOOTSTRAP_ADMIN_EMAIL || '').trim();

// Environment flag drives production-only knobs (deletion protection,
// retain-on-delete tables, stricter cdk-nag rules).
const envName = process.env.ENVIRONMENT || 'development';
const isProd = envName === 'production';

// P1-C (2026-04 review): `enableExecuteCommand` defaults OFF in
// production so a compromised AWS credential cannot simply
// `aws ecs execute-command` into a live backend task. Non-production
// keeps it on for developer convenience. `ENABLE_ECS_EXEC=true`
// explicitly re-opens shell access for an operator-run deploy cycle.
const ecsExecExplicit = process.env.ENABLE_ECS_EXEC;
const enableEcsExec = ecsExecExplicit !== undefined
  ? ecsExecExplicit.toLowerCase() === 'true'
  : !isProd;

// P1-2 WAF: set ENABLE_WAF=false only for throwaway stacks. Default is on —
// without WAF, /api/* is exposed with no rate limit or managed-rule coverage.
const enableWaf = (process.env.ENABLE_WAF || 'true').toLowerCase() !== 'false';
// The per-IP ceiling for AUTHENTICATED traffic. Derived from the concurrency
// target rather than fixed: at 300 req / 5 min a single host driving the target
// was blocked with 403 on 1018 of 1024 requests while the service itself served
// 60 req/s comfortably, because an aggregator in front of the gateway is one IP
// carrying many users' traffic. Cost for that traffic is bounded per identity by
// the token quota; this rule's remaining job is to bound a flood.
const wafConcurrencyTarget = positiveIntFromEnv('BACKEND_CONCURRENCY_TARGET', 1024);
const wafRateFloor = impliedRatePer5Min(wafConcurrencyTarget);
const wafRateLimit = Number(process.env.WAF_RATE_LIMIT_PER_5MIN || wafRateFloor);
// AWS WAF rate-based rule minimum is 100 req / 5 min; a typo like "3oo" yields
// NaN and fails at CFN deploy with an unhelpful message. Fail at synth instead.
// (Fable review L-3)
if (!Number.isInteger(wafRateLimit) || wafRateLimit < 100) {
  throw new Error(
    `WAF_RATE_LIMIT_PER_5MIN must be an integer >= 100 (got "${process.env.WAF_RATE_LIMIT_PER_5MIN}").`
  );
}
if (wafRateLimit < wafRateFloor) {
  cdk.Annotations.of(app).addWarning(
    `WAF_RATE_LIMIT_PER_5MIN (${wafRateLimit}) is below the ${wafRateFloor} a single ` +
      `client at BACKEND_CONCURRENCY_TARGET (${wafConcurrencyTarget}) can produce: ` +
      'traffic the gateway is sized to serve will be blocked with 403 before it ' +
      'reaches the service.',
  );
}
// Unattributable requests keep the original tight ceiling: with no user to charge,
// the address is the only key available.
const wafUnauthenticatedRateLimit = positiveIntFromEnv(
  'WAF_UNAUTH_RATE_LIMIT_PER_5MIN',
  300,
);
const wafIpAllowlistEnabled =
  (process.env.WAF_IP_ALLOWLIST_ENABLED || 'false').toLowerCase() === 'true';

// Sign-in binding and rate-limit settings, from CDK CONTEXT rather than
// `process.env` -- deliberately unlike most knobs in this file. A shell
// that runs `cdk deploy` without having exported a value must not blank out
// a value a PREVIOUS deploy configured: reading these as `process.env.X ||
// ''` would do exactly that on every redeploy from a shell that forgot
// to re-export it, silently locking out users of a secondary host or
// turning STRATOCLAVE_STS_AUDIENCE_REQUIRED back off. This is read with
// `app.node.tryGetContext`, the same mechanism this file already uses for
// `certTenantIds`/`projectorShadow` below -- BUT the durability this exists
// for only holds if the value is set by editing `iac/cdk.json`'s own
// "context" object directly (committed, shared, read on every synth with
// no flag to remember), not by passing `-c name=value` on each `cdk
// deploy` invocation, which is exactly as forgettable as the environment
// variable this replaces. See docs/DEPLOYMENT.md, "Binding AWS sign-in to
// this gateway" and "Rate limits on sign-in routes".
const stsAudiences = (app.node.tryGetContext('stsAudiences') as string | undefined) || '';
const stsAudienceRequiredRaw = app.node.tryGetContext('stsAudienceRequired');
const stsAudienceRequired = stsAudienceRequiredRaw === undefined ? '' : String(stsAudienceRequiredRaw);
// The backend's own `core.deployment.strict_flag` accepts exactly these
// spellings (case-insensitive) and fails ITS OWN startup on anything else;
// mirrored here so a typo fails synth instead of reaching a deployed task.
const recognisedBooleanSpellings = ['1', 'true', 'yes', 'on', '', '0', 'false', 'no', 'off'];
if (!recognisedBooleanSpellings.includes(stsAudienceRequired.toLowerCase())) {
  throw new Error(
    `stsAudienceRequired context value must be a recognised boolean (got "${stsAudienceRequired}"); ` +
      `set it with -c stsAudienceRequired=true (or persist it in cdk.json's "context").`,
  );
}
// Same reasoning and same strict spellings as `stsAudienceRequired`: whether
// temporary AWS credentials must send the scope probe and pass it
// (`mvp.sso_scope_probe.scope_probe_required`). On by default, written to the
// task as an explicit `true`; `"stsScopeProbeRequired": false` in cdk.json's
// "context" turns it off (a `-c` flag lasts one deploy) for a deployment whose
// sign-in roles do not yet allow `sts:GetScopedCredentials`
// (AWS managed policies such as ReadOnlyAccess do not include it). See
// docs/DEPLOYMENT.md, "Refusing credentials scoped down for a tool".
const stsScopeProbeRequiredRaw = app.node.tryGetContext('stsScopeProbeRequired');
const stsScopeProbeRequired =
  stsScopeProbeRequiredRaw === undefined || String(stsScopeProbeRequiredRaw) === ''
    ? 'true'
    : String(stsScopeProbeRequiredRaw);
if (!recognisedBooleanSpellings.includes(stsScopeProbeRequired.toLowerCase())) {
  throw new Error(
    `stsScopeProbeRequired context value must be a recognised boolean (got "${stsScopeProbeRequired}"); ` +
      `set it with -c stsScopeProbeRequired=true (or persist it in cdk.json's "context").`,
  );
}
const authLoginRateLimit =
  (app.node.tryGetContext('authLoginRateLimit') as string | undefined) || '10/minute';
const authRespondRateLimit =
  (app.node.tryGetContext('authRespondRateLimit') as string | undefined) || '10/minute';
const ssoExchangeRateLimit =
  (app.node.tryGetContext('ssoExchangeRateLimit') as string | undefined) || '20/minute';

// --- 1. Network (Public Subnet 2 AZ, no NAT) ---
const networkStack = new NetworkStack(app, stackName(prefix, 'network'), {
  env,
  prefix,
  entryMode: entryConfig.mode,
  cloudfrontOrigin: cloudfrontOriginMode,
  ecsEgressMode,
  description: `[${prefix}] VPC + Public Subnets + SGs`,
});

// --- 2. DynamoDB ---
const dynamoDBStack = new DynamoDBStack(app, stackName(prefix, 'dynamodb'), {
  env,
  prefix,
  environment: envName,
  description: `[${prefix}] DynamoDB tables (serverless, incl. Tenants/Permissions)`,
});

// --- 3. ECR ---
const ecrStack = new EcrStack(app, stackName(prefix, 'ecr'), {
  env,
  prefix,
  description: `[${prefix}] ECR repository for backend image`,
});

// --- 4. ALB ---
// 'cloudfront': internet-facing, HTTP only (TLS terminates at CloudFront) —
// exactly today's AlbStack call, unchanged.
// 'private': internal, HTTPS :443 only with the operator's certificate, no
// port 80 at all, and XFF stripped at the ALB (see lib/alb-stack.ts's prop
// docs for why).
const albStack = new AlbStack(app, stackName(prefix, 'alb'), {
  env,
  prefix,
  vpc: networkStack.vpc,
  securityGroup: networkStack.albSecurityGroup,
  // Undefined exactly when `networkStack.internalAlbSecurityGroup` is
  // (`cloudfrontOriginMode === 'public'`): AlbStack's own guard refuses to
  // build an internal ALB with no internal security group rather than
  // silently falling back to the public one (the sharing round-1
  // implementation review flagged).
  internalSecurityGroup: networkStack.internalAlbSecurityGroup,
  internal: entryConfig.mode === 'private',
  healthCheckPath: '/health',
  targetPort: 8000,
  // Prod: protect against accidental `cdk destroy` tearing the ALB down.
  deletionProtection: isProd,
  entryMode: entryConfig.mode,
  cloudfrontOrigin: cloudfrontOriginMode,
  ...(entryConfig.mode === 'private'
    ? {
        certificateArn: entryConfig.privateEntry.certificateArn,
        domainName: entryConfig.privateEntry.domainName,
        httpRedirectListener: false,
        xffHeaderProcessingMode: 'remove' as const,
        // See lib/alb-stack.ts's prop doc: this is the only per-request
        // record the private path has at all (no CloudFront, no WAF, and
        // XFF is stripped so even the backend's own logs carry no client
        // address) — enabled here, never for `cloudfront` (unaffected,
        // zero diff).
        enableAccessLogs: true,
      }
    : entryConfig.mode === 'both'
    ? {
        // `certificateArn` is attached to the shared INTERNAL ALB's HTTPS
        // :443 listener in this mode (see lib/alb-stack.ts's `entryMode`
        // prop doc) — there is no primary/public ALB build for it to
        // attach to instead.
        certificateArn: entryConfig.privateEntry.certificateArn,
        domainName: entryConfig.privateEntry.domainName,
        // `xffHeaderProcessingMode` is deliberately LEFT UNSET here (AWS
        // default: `append`): this ALB's :80 leg is CloudFront's VPC
        // origin, and the unauthenticated-rate-limit path
        // (backend/core/rate_limit.py) needs the viewer's XFF entry on
        // that leg. `httpRedirectListener` is also not passed: the
        // internal ALB's :80 listener is always a plain HTTP forward in
        // this mode (see lib/alb-stack.ts), never a redirect, regardless
        // of what this prop would otherwise say.
        //
        // Real access logs, same reasoning as `private` above: the
        // PrivateLink leg (:443) never touches CloudFront, so there is no
        // edge log covering it. bin/iac.ts's NagSuppressions block below
        // strips the ELB2 blanket suppression for this stack in this mode
        // for the same reason.
        enableAccessLogs: true,
      }
    : {}),
  description:
    entryConfig.mode === 'private'
      ? `[${prefix}] Internal ALB (PrivateLink only, HTTPS :443 only)`
      : entryConfig.mode === 'both'
      ? `[${prefix}] Shared internal ALB (CloudFront VPC origin :80 + PrivateLink :443)`
      : cloudfrontOriginMode === 'public'
      ? `[${prefix}] Internet-facing ALB`
      : `[${prefix}] ALB (cloudfrontOrigin=${cloudfrontOriginMode})`,
});
albStack.addDependency(networkStack);

// --- 4a. API Gateway ingress (`cloudfrontOrigin: 'apigw'` only — see
// lib/entry-config.ts and lib/api-gateway-ingress-stack.ts). Replaces the
// CloudFront VPC origin / public ALB as the CloudFront-to-ALB hop with a
// Regional REST API (response streaming) + VPC Link + a dedicated internal
// NLB, none of which VPC Block Public Access blocks.
let apiGatewayIngressStack: ApiGatewayIngressStack | undefined;
if (cloudfrontOriginMode === 'apigw') {
  if (!networkStack.apiGatewayNlbSecurityGroup) {
    // Unreachable: `cloudfrontOriginMode === 'apigw'` always sets
    // NetworkStack's own `apiGatewayIngress` (same source value), which is
    // exactly what gates this field's construction there. Asserted anyway,
    // same posture as the `nlbSecurityGroup`/`internalAlbSecurityGroup`
    // checks elsewhere in this file.
    throw new Error(
      'networkStack.apiGatewayNlbSecurityGroup is undefined under ' +
        'STRATOCLAVE_CLOUDFRONT_ORIGIN=apigw; NetworkStack should have built it.',
    );
  }
  if (!albStack.httpListener) {
    throw new Error(
      'albStack.httpListener is undefined under STRATOCLAVE_CLOUDFRONT_ORIGIN=apigw; ' +
        "AlbStack's internal ALB always carries a plain :80 listener in this mode.",
    );
  }
  apiGatewayIngressStack = new ApiGatewayIngressStack(app, stackName(prefix, 'apigw-ingress'), {
    env,
    prefix,
    vpc: networkStack.vpc,
    nlbSecurityGroup: networkStack.apiGatewayNlbSecurityGroup,
    albHttpListener: albStack.httpListener,
    // Validated non-empty/length above before this branch is even reached.
    originVerifySecret: originVerifySecret!,
    deletionProtection: isProd,
    description: `[${prefix}] API Gateway ingress (REST API + VPC Link, replaces CloudFront VPC origin under VPC BPA)`,
  });
  apiGatewayIngressStack.addDependency(albStack);
}

// --- 5a. WAF (CLOUDFRONT scope, pinned to us-east-1 via `wafEnv`). Never
// created in 'private' mode: there is no CloudFront distribution for a
// CLOUDFRONT-scope WebACL to attach to, and the private path's own posture
// relies on network boundary + acceptance + the app's own auth and limits,
// not WAF.
// The WebACL ARN is consumed by FrontendStack (below). When the body region
// R != us-east-1 this becomes a cross-region reference, so both producer and
// consumer set `crossRegionReferences: true`. When R == us-east-1 the flag is
// a no-op — CDK emits an ordinary Export/Fn::ImportValue — so existing
// single-region deployments see zero template diff. Passing the ARN as a plain
// string instead was rejected: a WebACL replacement would leave a stale ARN and
// silently disable WAF (the token-based reference makes that structurally
// impossible and also enforces deploy ordering).
let wafStack: WafStack | undefined;
if (hasCloudFrontLeg(entryConfig.mode) && enableWaf) {
  wafStack = new WafStack(
    app,
    // Qualified by the body region: see `pinnedStackName`. Two deployments that
    // share a prefix and differ only in body region would otherwise both name
    // this stack `<prefix>-waf` in us-east-1, and the second deploy would update
    // the first one's WebACL.
    pinnedStackName(prefix, 'waf', regionCfg.wafRegion, regionCfg.bodyRegion),
    {
    env: wafEnv,
    crossRegionReferences: true,
    prefix,
    rateLimitPer5Min: wafRateLimit,
    unauthenticatedRateLimitPer5Min: wafUnauthenticatedRateLimit,
    ipAllowlistEnabled: wafIpAllowlistEnabled,
    description: `[${prefix}] WAFv2 WebACL for CloudFront (rate-limit + managed rules)`,
  });
}

// --- 5. Frontend (S3 + CloudFront + SPA fallback Function). Never created
// in 'private' mode: no CloudFront distribution, no S3 console bucket at
// all — that is the whole point of "headless".
let frontendStack: FrontendStack | undefined;
if (hasCloudFrontLeg(entryConfig.mode)) {
  frontendStack = new FrontendStack(app, stackName(prefix, 'frontend'), {
    env,
    // Consumes the us-east-1 WebACL ARN. crossRegionReferences must match the
    // producer (wafStack); only relevant when the body region != us-east-1
    // (no-op otherwise). Enabled only when WAF is on, so there is no reference to
    // resolve when ENABLE_WAF=false.
    crossRegionReferences: enableWaf ? true : undefined,
    prefix,
    // `albStack.publicAlb`/`albStack.internalAlb` (lib/alb-stack.ts), not
    // the generic `albStack.alb`/`albStack.targetGroup` "primary" fields:
    // this stack needs to know exactly which ALB(s) exist for
    // `cloudfrontOriginMode`, not which one bin/iac.ts's ECS/scaling wiring
    // elsewhere treats as primary.
    //
    // Deliberately NOT `albStack.publicAlb?.loadBalancerDnsName` on its
    // own: `publicAlb` is STILL DEFINED under `vpc-contract` (AlbStack
    // keeps declaring the public ALB there — see `lib/entry-config.ts`'s
    // `CloudfrontOriginMode` doc) even though this stack must stop
    // IMPORTING its DNS name in that exact step, so a truthiness check on
    // `publicAlb` alone would reintroduce the cross-stack export the
    // consumer-first contraction step exists to remove. Gated on the same
    // three values `lib/frontend-stack.ts`'s own `needsPublicOrigin`
    // checks, so the two files cannot drift on which modes still pass
    // `albDnsName` at all.
    albDnsName:
      cloudfrontOriginMode === 'public' ||
      cloudfrontOriginMode === 'vpc-expand' ||
      cloudfrontOriginMode === 'vpc-switch'
        ? albStack.publicAlb?.loadBalancerDnsName
        : undefined,
    internalAlb: albStack.internalAlb,
    apiGatewayOriginDomainName: apiGatewayIngressStack?.originDomainName,
    apiGatewayOriginPath: apiGatewayIngressStack?.originPath,
    originVerifySecret,
    cloudfrontOrigin: cloudfrontOriginMode,
    webAclArn: wafStack?.webAclArn,
    description: `[${prefix}] Frontend S3 + CloudFront`,
  });
  frontendStack.addDependency(albStack);
  if (apiGatewayIngressStack) {
    frontendStack.addDependency(apiGatewayIngressStack);
  }
  if (wafStack) {
    frontendStack.addDependency(wafStack);
  }
}

// The gateway's two possible entry URLs, each composed exactly once
// regardless of mode. `cloudFrontUrl` exists whenever `frontendStack` does
// (`cloudfront`/`both`); `privateUrl` exists whenever a PrivateLink leg does
// (`private`/`both`). `entryMode === 'both'` is the only case both are
// defined at once.
let cloudFrontUrl: string | undefined;
if (frontendStack) {
  cloudFrontUrl = `https://${frontendStack.cfnDistribution.attrDomainName}`;
}
let privateUrl: string | undefined;
if (entryConfig.mode === 'private' || entryConfig.mode === 'both') {
  privateUrl = `https://${entryConfig.privateEntry.domainName}`;
}

// The PRIMARY entry URL — used for `CORS_ORIGINS` (always the CloudFront
// domain when one exists: the web console is the only origin that ever
// needs a CORS grant, and PrivateLink's path is headless and same-origin
// with the API itself regardless of mode) and, in every mode except
// `both`, also for `STRATOCLAVE_API_ENDPOINT` (which `/.well-known/
// stratoclave-config` returns verbatim — see backend/mvp/well_known.py).
// `both` sets `STRATOCLAVE_API_ENDPOINT` to this SAME value too (the
// CloudFront URL) plus a second, PrivateLink-only
// `STRATOCLAVE_API_ENDPOINT_PRIVATE` below — the backend selects between
// the two per-request by which ALB listener accepted the connection
// (`X-Forwarded-Port`), never by trusting an arbitrary request header's
// VALUE (see backend/mvp/well_known.py's `_derive_api_endpoint` and
// docs/DEPLOYMENT.md's "both" section).
//
// `frontendStack` is guaranteed defined whenever `entryConfig.mode` is
// `cloudfront` or `both` (unconditionally constructed above in both
// branches); the explicit throw is a synth-time assertion of that
// invariant, not a real expected failure.
let entryUrl: string;
if (entryConfig.mode === 'private') {
  entryUrl = privateUrl!;
} else {
  if (!cloudFrontUrl) {
    throw new Error(
      'frontendStack is undefined in cloudfront/both mode; it is always constructed ' +
        'above when entryConfig.mode is "cloudfront" or "both", so this should never happen.',
    );
  }
  entryUrl = cloudFrontUrl;
}

// `stsAudiences` (CDK context, resolved near the top of this file) merged
// with the PrivateLink host `STRATOCLAVE_ENTRY=both` adds — NOT with
// `cloudFrontUrl`: the backend's own `mvp.sso_sts.expected_audiences()`
// already includes `core.deployment.api_endpoint()` (== `STRATOCLAVE_API_ENDPOINT`,
// the CloudFront URL in cloudfront/both mode) unconditionally, so repeating
// it here would be a second, redundant entry in the same comma-separated
// list, not a second distinct host. Computed here (after `privateUrl` is
// known) and read once below, rather than as a second
// `STRATOCLAVE_STS_AUDIENCES` key spread into the same object literal — a
// duplicate key the object literal would otherwise silently keep only the
// LAST of, dropping the context-sourced value entirely.
const stsAudiencesEffective =
  entryConfig.mode === 'both' && privateUrl
    ? [stsAudiences, privateUrl].filter((s) => s.length > 0).join(',')
    : stsAudiences;

// Under `both` with a VPC origin, CloudFront's requests carry nothing a
// PrivateLink caller could not also send or leave out, so the private limit
// could not tell them apart and would count the console's users too.
if (entryConfig.mode === 'both' && entryConfig.privateEntry.rateLimitPer5Min !== undefined &&
    cloudfrontOriginMode !== 'apigw') {
  throw new Error(
    'STRATOCLAVE_PRIVATE_RATE_LIMIT under STRATOCLAVE_ENTRY=both needs STRATOCLAVE_CLOUDFRONT_ORIGIN=apigw.',
  );
}

// --- 5b. Private-entry publication (STRATOCLAVE_ENTRY=private or both): an
// internal NLB + VPC endpoint service fronting the internal ALB above. See
// lib/private-link-stack.ts for why this shape is the one PrivateLink
// accepts at all. Placed after the Frontend block so `entryUrl` above is
// already resolved; in this branch it never depended on `frontendStack`, so
// the ordering costs nothing.
let privateLinkStack: PrivateLinkStack | undefined;
if (entryConfig.mode === 'private' || entryConfig.mode === 'both') {
  // `albStack.httpsListener` is only ever undefined when AlbStack was not
  // given a certificate; AlbStack above always receives one in both
  // branches this condition covers (attached to the primary ALB under
  // `private`, to the shared internal ALB under `both` — see
  // lib/alb-stack.ts's `entryMode` prop doc), so the listener exists
  // either way. A thrown assertion is preferred to a silent `!`: if this
  // ever stops being true, synth should fail loudly here rather than
  // produce a broken target group.
  if (!albStack.httpsListener) {
    throw new Error(
      `AlbStack.httpsListener is undefined under STRATOCLAVE_ENTRY=${entryConfig.mode}; ` +
        'AlbStack should always create it when given a certificateArn.',
    );
  }
  // `networkStack.nlbSecurityGroup` is only ever undefined when NetworkStack
  // was constructed with a different entryMode; it is given the SAME
  // `entryConfig.mode` as this branch's condition, so it exists here too.
  if (!networkStack.nlbSecurityGroup) {
    throw new Error(
      `networkStack.nlbSecurityGroup is undefined under STRATOCLAVE_ENTRY=${entryConfig.mode}; ` +
        'NetworkStack should always create it when entryMode is "private" or "both".',
    );
  }
  privateLinkStack = new PrivateLinkStack(app, stackName(prefix, 'private-link'), {
    env,
    prefix,
    vpc: networkStack.vpc,
    nlbSecurityGroup: networkStack.nlbSecurityGroup,
    albHttpsListener: albStack.httpsListener,
    privateUrl: privateUrl!,
    allowedPrincipals: entryConfig.privateEntry.allowedPrincipals,
    supportedRegions: entryConfig.privateEntry.supportedRegions,
    ...(entryConfig.privateEntry.rateLimitPer5Min !== undefined
      ? {
          rateLimit: {
            alb: albStack.alb,
            per5Min: entryConfig.privateEntry.rateLimitPer5Min,
            cloudFrontSecret: originVerifySecret,
          },
        }
      : {}),
    // Parity with AlbStack's own deletionProtection prop, both driven by isProd.
    deletionProtection: isProd,
    description: `[${prefix}] Internal NLB + VPC endpoint service (PrivateLink publication)`,
  });
  privateLinkStack.addDependency(albStack);
}

// --- 6. Cognito (cross-stack reference to the Frontend CloudFront domain) ---
// Same region as Frontend (both in R): a plain same-region cross-stack export,
// no crossRegionReferences needed. Cognito is region-agnostic.
const cognitoStack = new CognitoStack(app, stackName(prefix, 'cognito'), {
  env: cognitoEnv,
  prefix,
  // #345 item 3: the PreAuthentication Lambda trigger (added inside
  // CognitoStack) reads the Users table by `sub` to decide whether a
  // sign-in's client id matches the account's own `auth_method` --
  // read-only, exactly one GetItem permission, no GSI access.
  usersTableName: dynamoDBStack.usersTable.tableName,
  usersTableArn: dynamoDBStack.usersTable.tableArn,
  // A-09-cognito / A-20-cognito: cap refresh-token TTL at 7 days and
  // RETAIN the User Pool on stack delete when this is the production
  // environment. Without `environment` the stack falls back to the
  // legacy 30-day refresh + DESTROY behaviour, which is appropriate
  // for disposable dev stacks only.
  environment: envName,
  domainPrefix: cognitoDomainPrefix,
  // `cloudFrontDomainName` is already an OPTIONAL prop (CognitoStackProps),
  // and the Hosted-UI callback-URL logic in lib/cognito-stack.ts already
  // guards every use of it behind `if (props.cloudFrontDomainName)` — so
  // passing `undefined` in 'private' mode (no frontendStack to read a
  // domain from) needs no change there at all. Cognito itself still exists
  // on the private path: `POST /api/mvp/auth/login` (backend/mvp/cognito_auth.py)
  // is a server-side proxy to Cognito's AdminInitiateAuth, so `stratoclave
  // auth login` works entirely through the gateway and needs no direct
  // client-to-Cognito network path at all — only the browser Hosted-UI OAuth
  // redirect (used by the web console, absent on this path) needs the
  // client to reach Cognito's own domain directly. `/.well-known/stratoclave-config`
  // requires COGNITO_DOMAIN regardless of entry mode. Only the one callback
  // URL that depended on a CloudFront distribution is gone; the CLI's own
  // OAuth callback is always a loopback address (127.0.0.1:18080 /
  // localhost:3003, both listed unconditionally above) and never touches
  // either distribution.
  cloudFrontDomainName: frontendStack?.cfnDistribution.attrDomainName,
  description: `[${prefix}] Cognito User Pool (Hosted UI, User/Pass auth for CLI)`,
});
if (frontendStack) {
  cognitoStack.addDependency(frontendStack);
}

// --- 7. ECS (placed directly in the Public Subnet, region R) ---
// Per-task ceilings are read here so they can be cross-checked before synth: a
// set that admits more requests than it can carry connections for does not fail,
// it just queues in a place nobody is looking at.
// Per process. 32 is near the knee of the measured latency curve; 128 admitted the
// traffic at 7.7 s p50, which is not serving it.
const backendSyncRouteThreads = positiveIntFromEnv('GATEWAY_SYNC_ROUTE_THREADS', 32);
const backendOffloadThreads = positiveIntFromEnv('GATEWAY_OFFLOAD_THREADS', 32);
const backendOpenAiConnections = positiveIntFromEnv('OPENAI_TRANSPORT_MAX_CONNECTIONS', 256);
// One worker per vCPU by default. 1024 CPU units is one vCPU, so a 1 vCPU task
// stays single-process (which is what it was) and a larger task gets the workers
// its cores can actually run.
const backendTaskCpu = positiveIntFromEnv('BACKEND_TASK_CPU', 1024);
const backendUvicornWorkers = positiveIntFromEnv(
  'GATEWAY_UVICORN_WORKERS',
  workersForCpuUnits(backendTaskCpu),
);
// #380 review follow-up: AWS's own ALB guidance is that a target's keep-alive
// timeout be GREATER than the load balancer's idle timeout
// (https://docs.aws.amazon.com/elasticloadbalancing/latest/application/application-load-balancers.html#connection-idle-timeout)
// -- otherwise uvicorn can close a pooled connection around the same moment
// the ALB decides to reuse it, which reads as an intermittent 502 on an
// otherwise healthy backend. uvicorn's own default keep-alive is 5s; this
// task never set `--timeout-keep-alive` at all, so it was already running
// below that guidance against the OLD 60s `ALB_IDLE_TIMEOUT_SECONDS` before
// this change raised the ALB side to 150s and widened the same gap. Derived
// from `ALB_IDLE_TIMEOUT_SECONDS` (`iac/lib/_common.ts`) with a flat 5s
// margin, the same shape `GATEWAY_UVICORN_WORKERS` above already uses to let
// an operator override a computed default.
const backendUvicornKeepaliveTimeoutSeconds = positiveIntFromEnv(
  'GATEWAY_UVICORN_KEEPALIVE_TIMEOUT_SECONDS',
  ALB_IDLE_TIMEOUT_SECONDS + 5,
);
if (backendOpenAiConnections < backendSyncRouteThreads) {
  cdk.Annotations.of(app).addWarning(
    `OPENAI_TRANSPORT_MAX_CONNECTIONS (${backendOpenAiConnections}) is below ` +
      `GATEWAY_SYNC_ROUTE_THREADS (${backendSyncRouteThreads}): a task can admit more ` +
      'OpenAI-compatible requests than it holds connections for, so the surplus waits on the ' +
      'connection pool rather than on the model.',
  );
}
// What this configuration can hold, against what it was asked to hold. Stated at
// synth because the target is a product decision and the knobs are three numbers
// that multiply: a fleet nominally sized for 1024 that has no policy to grow it,
// or a floor that absorbs a quarter of it, is a configuration mistake worth
// seeing before the deploy rather than during an incident.
const backendMinTasks = positiveIntFromEnv('BACKEND_MIN_TASKS', 2);
const backendMaxTasks = positiveIntFromEnv('BACKEND_MAX_TASKS', 8);
const backendRequestsPerTarget = optionalPositiveIntFromEnv('BACKEND_REQUESTS_PER_TARGET');
const backendCapacity = capacityPlan({
  target: positiveIntFromEnv('BACKEND_CONCURRENCY_TARGET', 1024),
  minTasks: backendMinTasks,
  maxTasks: backendMaxTasks,
  perProcessRequests: backendSyncRouteThreads,
  workersPerTask: backendUvicornWorkers,
  requestsPerTarget: backendRequestsPerTarget,
});
for (const note of backendCapacity.notes) {
  cdk.Annotations.of(app).addInfo(note);
}
for (const warning of backendCapacity.warnings) {
  cdk.Annotations.of(app).addWarning(warning);
}
const ecsStack = new EcsStack(app, stackName(prefix, 'ecs'), {
  env,
  prefix,
  vpc: networkStack.vpc,
  securityGroup: networkStack.ecsSecurityGroup,
  vpcSubnets: networkStack.ecsVpcSubnets,
  assignPublicIp: networkStack.ecsAssignPublicIp,
  repository: ecrStack.repository,
  targetGroup: albStack.targetGroup,
  // Only ever defined during a `vpc-expand`/`vpc-switch` migration step,
  // when both the public and the internal ALB exist at once — see
  // lib/alb-stack.ts's `additionalTargetGroup` doc and lib/ecs-stack.ts's
  // prop of the same name.
  additionalTargetGroup: albStack.additionalTargetGroup,
  requestCountTargetGroup: albStack.requestCountTargetGroup,
  userPoolArn: cognitoStack.userPool.userPoolArn,
  dynamoDbTableArns: dynamoDBStack.allTableArns,
  // Hard allowlist of regions Bedrock inference may run in
  // (STRATOCLAVE_INFERENCE_REGIONS). Undefined => no boundary, today's IAM
  // (plus the always-added jp.anthropic.* grant). Set => the task role's
  // Bedrock IAM is generated from exactly this list (see "Keeping inference
  // inside a set of regions" IAM-generation block in lib/ecs-stack.ts), the
  // SAME list forwarded into the container env above.
  inferenceRegions,
  // Per-tenant VSR config bucket (opaque blobs, versioned). Provisioned only
  // when the external VSR feature is switched on: without it the admin surface
  // 404s and no bucket/grant/env is created (feature ships dark). The bucket
  // name is injected as VSR_CONFIG_BUCKET into the container by EcsStack.
  enableVsrConfigBucket: (process.env.EXTERNAL_VSR_ENABLED || 'false') === 'true',
  // Live pricing subsystem (docs/design/price-feeds.md). Unset/empty =>
  // `undefined`, same treatment as the numeric knobs below, so `priceSource` is
  // absent rather than `''` and EcsStack's `if (props.priceSource)` gate — which
  // decides both the env var and the price-discovery IAM statement together —
  // stays off exactly as it is today. An unknown name is not rejected here: the
  // registry of valid names lives in the backend (`price_sources.register_price_source`,
  // Python), not in this CDK app, and the existing guard pattern for a
  // synth-time enum rejection (`assertRegion` in region-config.ts) is for values
  // this app can validate against a fixed, language-independent rule (an AWS
  // region id). There is no such rule for a plugin name registered at Python
  // import time, so inventing one here would either hardcode the backend's
  // registry into the CDK app or duplicate a validation the backend already
  // does loudly: `active_source()` raises `PriceSourceConfigError` at process
  // start on an unknown name, which is the point in the system that actually
  // knows the registered set.
  priceSource: process.env.STRATOCLAVE_PRICE_SOURCE || undefined,
  priceFeed: {
    intervalSeconds: optionalPositiveIntFromEnv('STRATOCLAVE_PRICE_FEED_INTERVAL_SECONDS'),
    budgetSeconds: optionalPositiveIntFromEnv('STRATOCLAVE_PRICE_FEED_BUDGET_SECONDS'),
    staleAfterSeconds: optionalPositiveIntFromEnv('STRATOCLAVE_PRICE_FEED_STALE_AFTER_SECONDS'),
  },
  // Task size and the per-task concurrency ceilings are one decision: threads
  // that have no CPU behind them queue instead of serving. Both are overridable
  // so a deployment can be sized for its own concurrency target without a code
  // change.
  cpu: backendTaskCpu,
  memory: positiveIntFromEnv('BACKEND_TASK_MEMORY', 2048),
  // Two tasks so the ECS service spreads across both AZs (the VPC has
  // maxAzs=2): no single task or AZ is a SPOF, and rolling deploys keep
  // a task serving. Safe now that per-IP rate limits live in DynamoDB
  // (no in-memory state that a second task would diverge on); budget
  // reserve/settle was already atomic in DynamoDB, and the InfraRouter
  // cooldown map / config cache are per-task advisory by design.
  // The floor, not just the multi-AZ baseline: autoscaling is reactive, so a
  // burst is served by the tasks already running while the scaler catches up. A
  // deployment that must absorb its full concurrency target instantly raises this
  // to the ceiling and pays for the idle capacity; two tasks absorb 256 in flight
  // and grow from there.
  desiredCount: backendMinTasks,
  // Fleet concurrency is the per-task ceiling times the running task count, so
  // the ceiling below and this maximum are what the concurrency target is made
  // of: 8 tasks admitting 128 requests each hold 1024 in flight.
  autoScaling: {
    maxCapacity: backendMaxTasks,
    // No default on purpose. The only honest source for this number is a sweep
    // against the deployed task size and request path, and the measurement that
    // exists (~135 requests/min/task) predates both the 4x larger task and
    // connection pooling — carrying it over would size the fleet from a number
    // this very change invalidated. Until `BACKEND_REQUESTS_PER_TARGET` is set
    // from a fresh sweep, the request policy is not registered and CPU tracking
    // is the only signal.
    requestsPerTarget: backendRequestsPerTarget,
  },
  containerPort: 8000,
  // A-01-ecr follow-through: with the repo IMMUTABLE, every deploy
  // must point at a content-addressed tag. Operators export
  // IMAGE_TAG=<sha-or-release-tag> alongside the deploy command.
  imageTag: process.env.IMAGE_TAG || 'latest',
  environment: {
    // Deliberately NOT `envName`. `envName`/`isProd` above answer "which
    // resource tier should this stack use" (deletion protection, PITR,
    // retain-on-delete, ECS exec default) -- an operator choice that is
    // allowed to be `development` for a disposable sandbox stack. The
    // container's own `ENVIRONMENT` answers a different question the
    // backend asks of it: "has this process been deployed at all, as
    // opposed to running on a developer's own machine" (`core.deployment
    // .is_local_environment`, and every one-off `environment == "production"`
    // check in `main.py`/`mvp/authz.py` that predates that module). Every
    // ECS Fargate task IS a deployment by construction, whatever resource
    // tier it was synthesized with, so this is always `'production'` --
    // see docs/DEPLOYMENT.md's `ENVIRONMENT` row (under "Backend environment
    // variables") for the behaviours this controls and why conflating the
    // two meant a `cdk deploy` with no `ENVIRONMENT` exported (the default)
    // shipped a production-reachable gateway running every local-machine
    // relaxation: the required-env check skipped, CORS's `http://` refusal
    // skipped, and the admin-creation bootstrap window's expiry requirement
    // skipped.
    ENVIRONMENT: 'production',
    STRATOCLAVE_PREFIX: prefix,
    AWS_REGION: env.region,

    // Backend runtime mode
    DATABASE_TYPE: 'dynamodb',
    AUTH_MODE: 'cognito',

    // How many requests one task may hold at once. The framework defaults
    // (anyio's 40 worker threads, and a loop executor sized from the HOST's core
    // count) capped a task far below what its CPU could serve, so both are set
    // explicitly here next to the task size and the scaling ceiling they have to
    // agree with. The OpenAI-transport connection ceiling matches: a pooled client left at
    // httpx's default of 100 would queue while threads and CPU were still free.
    GATEWAY_OFFLOAD_THREADS: String(backendOffloadThreads),
    GATEWAY_SYNC_ROUTE_THREADS: String(backendSyncRouteThreads),
    OPENAI_TRANSPORT_MAX_CONNECTIONS: String(backendOpenAiConnections),
    // The Converse transport's equivalent. botocore defaults this to 10, which
    // would put a TLS handshake back on every request past the tenth however many
    // threads the task has.
    BEDROCK_MAX_POOL_CONNECTIONS: String(
      positiveIntFromEnv('BEDROCK_MAX_POOL_CONNECTIONS', 128),
    ),
    // Per-phase request timing. On by default because the alternative is having no
    // answer when a request is slow while every dependency is fast; switchable
    // because one log line per request is a real cost at this concurrency.
    GATEWAY_REQUEST_TIMING: process.env.GATEWAY_REQUEST_TIMING || 'true',
    // uvicorn processes per task. Sized WITH the task's CPU, never instead of it:
    // workers beyond the task's vCPU count share one core and gain nothing, since
    // what they exist to escape is one GIL per process rather than a shortage of
    // threads. Defaults to one CPU unit worth of vCPU per worker.
    GATEWAY_UVICORN_WORKERS: String(backendUvicornWorkers),
    // #380: see backendUvicornKeepaliveTimeoutSeconds's own comment above --
    // keeps uvicorn's keep-alive timeout above the ALB's idle timeout.
    GATEWAY_UVICORN_KEEPALIVE_TIMEOUT_SECONDS: String(backendUvicornKeepaliveTimeoutSeconds),

    // #415: SSE keepalive interval (backend default 15 s) and the longest a
    // stream may run before the gateway ends it with an error frame (0 = only the
    // credit hold's own bound). A shorter limit defaults on only behind API Gateway, which cuts every
    // response at 15 minutes.
    ...(process.env.STREAM_PING_INTERVAL_SECONDS
      ? { STREAM_PING_INTERVAL_SECONDS: process.env.STREAM_PING_INTERVAL_SECONDS }
      : {}),
    // Limits on keys, billing writes and upstream patience, from CDK context.
    ...limitEnvFromContext(
      (key) => app.node.tryGetContext(key),
      (message) => console.warn(`[stratoclave] ${message}`),
    ),
    STREAM_MAX_SECONDS:
      process.env.STREAM_MAX_SECONDS ||
      (cloudfrontOriginMode === 'apigw' ? String(APIGW_STREAM_MAX_SECONDS) : '0'),

    // Cognito
    COGNITO_USER_POOL_ID: cognitoStack.userPoolId,
    COGNITO_CLIENT_ID: cognitoStack.clientId,
    COGNITO_DOMAIN: cognitoStack.cognitoDomainUrl,
    COGNITO_REGION: cognitoEnv.region,
    OIDC_ISSUER_URL: cognitoStack.oidcIssuerUrl,
    OIDC_AUDIENCE: cognitoStack.clientId,
    // #345 item 3: `backend/mvp/sso_exchange.py`'s machine/SSO login
    // path authenticates against the confidential machine client, never
    // the human one above -- the matching secret is injected below via
    // `secrets:`, not as a plain env var.
    COGNITO_MACHINE_CLIENT_ID: cognitoStack.machineClientId,
    OIDC_ORG_CLAIM: 'custom:org_id',

    // DynamoDB table names
    DYNAMODB_USERS_TABLE: dynamoDBStack.usersTable.tableName,
    DYNAMODB_USER_TENANTS_TABLE: dynamoDBStack.userTenantsTable.tableName,
    DYNAMODB_USAGE_LOGS_TABLE: dynamoDBStack.usageLogsTable.tableName,
    DYNAMODB_SESSIONS_TABLE: dynamoDBStack.sessionsTable.tableName,
    DYNAMODB_MESSAGES_TABLE: dynamoDBStack.messagesTable.tableName,
    DYNAMODB_APP_SETTINGS_TABLE: dynamoDBStack.appSettingsTable.tableName,
    DYNAMODB_TAGS_TABLE: dynamoDBStack.tagsTable.tableName,
    DYNAMODB_SSE_TOKENS_TABLE: dynamoDBStack.sseTokensTable.tableName,
    // Phase 2 new tables
    DYNAMODB_TENANTS_TABLE: dynamoDBStack.tenantsTable.tableName,
    DYNAMODB_PERMISSIONS_TABLE: dynamoDBStack.permissionsTable.tableName,
    // Phase S: tables for AWS SSO / STS login
    DYNAMODB_TRUSTED_ACCOUNTS_TABLE: dynamoDBStack.trustedAccountsTable.tableName,
    DYNAMODB_SSO_PRE_REGISTRATIONS_TABLE:
      dynamoDBStack.ssoPreRegistrationsTable.tableName,
    // Phase C: long-lived API keys (for gateway clients such as cowork)
    DYNAMODB_API_KEYS_TABLE: dynamoDBStack.apiKeysTable.tableName,
    // Phase S: SSO replay-defence nonces (sso_sts.py falls back safely
    // if the table is unreachable, but set it so the fast path is used).
    DYNAMODB_SSO_NONCES_TABLE: dynamoDBStack.ssoNoncesTable.tableName,
    // P0-8 follow-up: single-use CLI → SPA handoff tickets. Required
    // for `stratoclave ui open` since ?token= handoff was retired.
    DYNAMODB_UI_TICKETS_TABLE: dynamoDBStack.uiTicketsTable.tableName,
    // A-1/A-2: tenant dollar pool budgets + admin-editable model pricing.
    DYNAMODB_TENANT_BUDGETS_TABLE: dynamoDBStack.tenantBudgetsTable.tableName,
    // Limit raises: the request, the grant, and the daily slot. Set on the SERVICE
    // task because the raise endpoints live in the API, not only on the sweeper.
    DYNAMODB_QUOTA_EVENTS_TABLE: dynamoDBStack.quotaEventsTable.tableName,
    DYNAMODB_PRICING_CONFIG_TABLE: dynamoDBStack.pricingConfigTable.tableName,
    // Per-IP rate-limit counters, shared across ECS tasks (multi-task/AZ safe).
    DYNAMODB_RATE_LIMITS_TABLE: dynamoDBStack.rateLimitsTable.tableName,
    // P0-11: per-model quota counters (charged atomically with the budget pool).
    DYNAMODB_MODEL_QUOTAS_TABLE: dynamoDBStack.modelQuotasTable.tableName,
    // P0-13/14: dual-track observability (span records + workflow_run rollups).
    DYNAMODB_OBSERVABILITY_TABLE: dynamoDBStack.observabilityTable.tableName,
    // P0-16: routing-signals write-only seam (writer live; consumer stubbed).
    DYNAMODB_ROUTING_SIGNALS_TABLE: dynamoDBStack.routingSignalsTable.tableName,
    // SAAR: session-aware routing memory (read/written only when SAAR_ENABLED).
    DYNAMODB_SAAR_MEMORY_TABLE: dynamoDBStack.saarMemoryTable.tableName,
    // Ledger P0-1: event-sourced credit ledger (money source of truth).
    DYNAMODB_CREDIT_LEDGER_TABLE: dynamoDBStack.creditLedgerTable.tableName,
    // Promotion candidates -- a discovered record becomes a servable
    // candidate. Read/written by mvp.discovery.promotion.
    DYNAMODB_PROMOTION_CANDIDATES_TABLE: dynamoDBStack.promotionCandidatesTable.tableName,

    // CORS. 'cloudfront': the SPA's own origin (the CloudFront distribution
    // it is served from) — unchanged. 'private': there is no CloudFront
    // distribution to read a domain from and no web console at all, so this
    // is a non-empty, non-wildcard placeholder (main.py's startup
    // validation already refuses '*' regardless of entry mode); the private
    // URL happens to be same-origin with the API itself, which needs no
    // CORS grant, so effectively no cross-origin access is enabled here.
    CORS_ORIGINS: entryUrl,

    // Public API endpoint. This is the value returned as api_endpoint in
    // /.well-known/stratoclave-config (see backend/mvp/well_known.py's own
    // resolution order comment — this env var always wins there via
    // `core.deployment.api_endpoint()`).
    // 'cloudfront': the CloudFront HTTPS URL — unchanged. Always return the
    // CloudFront URL; returning the ALB URL directly would cause the CLI to
    // call it over HTTP.
    // 'private': the operator's own domain name for the PrivateLink
    // publication — the single private URL returned in the config.
    // 'both': the CloudFront URL (same value `entryUrl` resolves to for
    // plain `cloudfront`) — returned only when the request is POSITIVELY
    // identified as the CloudFront leg; the PrivateLink URL for this mode
    // (`STRATOCLAVE_API_ENDPOINT_PRIVATE` below) is the safe default
    // otherwise. The backend never trusts a client-suppliable header's
    // VALUE to pick between the two (it selects by listener-port
    // classification, not by reading a URL out of a header) — see that
    // var's own comment and docs/DEPLOYMENT.md's "both" section.
    STRATOCLAVE_API_ENDPOINT: entryUrl,
    // Set ONLY under STRATOCLAVE_ENTRY=both (`privateUrl` is otherwise
    // undefined). backend/mvp/well_known.py's `_derive_api_endpoint` reads
    // this alongside `STRATOCLAVE_API_ENDPOINT` above and returns THIS
    // value as the SAFE DEFAULT — only returning `STRATOCLAVE_API_ENDPOINT`
    // when `core.forwarded_port.is_cloudfront_leg` positively identifies
    // the CloudFront leg (round-1 implementation review: this file makes no
    // claim about ALB `X-Forwarded-Port` overwrite semantics; see
    // `STRATOCLAVE_BOTH_CLOUDFRONT_PORT` below and
    // `backend/core/forwarded_port.py`'s own doc).
    ...(entryConfig.mode === 'both' && privateUrl
      ? { STRATOCLAVE_API_ENDPOINT_PRIVATE: privateUrl }
      : {}),
    // Round-1 implementation review (should-fix 3, both reviews' matching
    // blocker on version/image skew): under STRATOCLAVE_ENTRY=both, the
    // CloudFront leg of the shared internal ALB (lib/alb-stack.ts) and the
    // PrivateLink leg share one ALB, one security group, one target group,
    // and consequently could share one XFF-trust decision if nothing told
    // them apart. `backend/core/forwarded_port.py` reads
    // STRATOCLAVE_BOTH_CLOUDFRONT_PORT — the SAME listener-port value
    // lib/alb-stack.ts's internal ALB build uses for its :80 listener,
    // sourced from the one constant `BOTH_MODE_CLOUDFRONT_LISTENER_PORT` in
    // lib/_common.ts, never a second hardcoded literal — to positively
    // identify the CloudFront leg, and STRATOCLAVE_BOTH_CLOUDFRONT_TRUSTED_HOPS
    // (lib/_common.ts's BOTH_MODE_CLOUDFRONT_TRUSTED_HOPS) for how many XFF
    // hops to trust once identified. RATE_LIMIT_TRUSTED_HOPS below is
    // forced to "0" on the SAME container, in the SAME mode: an older
    // backend image, built before `forwarded_port.py` existed, reads only
    // that variable and therefore trusts NO XFF at all on this shared ALB
    // by default — the fail-closed behaviour across a version-skewed
    // rolling deploy. Only a backend new enough to read the two variables
    // above ever trusts XFF on the CloudFront leg specifically.
    // #487: the port of the listener PrivateLink reaches, so that a key limited
    // to the private entry can be told apart from one arriving from CloudFront.
    ...(entryConfig.mode !== 'cloudfront' ? { STRATOCLAVE_PRIVATE_LISTENER_PORT: '443' } : {}),
    ...(entryConfig.mode === 'both'
      ? {
          STRATOCLAVE_BOTH_CLOUDFRONT_PORT: String(BOTH_MODE_CLOUDFRONT_LISTENER_PORT),
          STRATOCLAVE_BOTH_CLOUDFRONT_TRUSTED_HOPS: String(BOTH_MODE_CLOUDFRONT_TRUSTED_HOPS),
          RATE_LIMIT_TRUSTED_HOPS: '0',
        }
      : {}),

    // Comma-separated extra hosts a signed AWS sign-in may also name
    // (`mvp.sso_sts.expected_audiences`), for a deployment reached under
    // more than one name. No default: an empty string is what the backend
    // already treats as "none configured" (`core.deployment`'s `.strip()`
    // empty-check). Passed unconditionally, like `STRATOCLAVE_API_ENDPOINT`
    // and `STRATOCLAVE_BOOTSTRAP_ADMIN_EMAIL` above/below -- the container's
    // key set must not depend on which shell ran `cdk deploy`. Sourced from
    // CDK CONTEXT (`stsAudiences` above), not `process.env`, so a deploy
    // from a shell that forgot to export it does not blank out a value a
    // PREVIOUS deploy configured (docs/DEPLOYMENT.md, "Binding AWS sign-in
    // to this gateway").
    STRATOCLAVE_STS_AUDIENCES: stsAudiencesEffective,
    // Requires every signed AWS sign-in to name one of the hosts above
    // (`mvp.sso_sts.audience_required`, read with `core.deployment
    // .strict_flag`: an unrecognised spelling fails the backend's own
    // startup rather than silently reading as off -- `stsAudienceRequired`
    // above fails SYNTH on the same unrecognised spellings, so a typo is
    // caught before a task is ever built). Off by default so CLIs older
    // than 0.2.1 keep working; see the same runbook.
    STRATOCLAVE_STS_AUDIENCE_REQUIRED: stsAudienceRequired,
    // Requires temporary AWS credentials to pass the scope probe, which a
    // credential scoped down for a tool fails
    // (`stsScopeProbeRequired` above; docs/DEPLOYMENT.md, "Refusing credentials
    // scoped down for a tool").
    STRATOCLAVE_STS_SCOPE_PROBE_REQUIRED: stsScopeProbeRequired,
    // Sign-in rate limits (`core/rate_limit.py`'s `LOGIN_RATE_LIMIT` /
    // `RESPOND_RATE_LIMIT` / `SSO_EXCHANGE_RATE_LIMIT`), also from CDK
    // context for the same persistence reason -- see docs/DEPLOYMENT.md,
    // "Rate limits on sign-in routes".
    AUTH_LOGIN_RATE_LIMIT: authLoginRateLimit,
    AUTH_RESPOND_RATE_LIMIT: authRespondRateLimit,
    SSO_EXCHANGE_RATE_LIMIT: ssoExchangeRateLimit,

    // Feature flags (MVP)
    VERIFIED_PERMISSIONS_ENABLED: 'false',
    TENANT_ISOLATION_ENABLED: 'false',
    // SAAR (session-aware routing) master switch. Ships DARK: when 'false' the
    // backend never reads or writes the SAAR memory table and routing is
    // byte-identical to pre-SAAR. Flip to 'true' to enable session-aware sticky
    // routing + switch-cost budget gating. Per-tenant opt-in still applies on top.
    SAAR_ENABLED: process.env.SAAR_ENABLED || 'false',
    // Hybrid serving (self-hosted vLLM) master switch. Ships DARK: when 'false'
    // every vLLM registry entry is unservable and the invoke path is
    // byte-behaviour-identical to Bedrock-only. Flip to 'true' (and populate
    // STRATOCLAVE_VLLM_ENDPOINTS) to route vLLM-served models to an internal
    // endpoint.
    HYBRID_SERVING_ENABLED: process.env.HYBRID_SERVING_ENABLED || 'false',
    // Operator allowlist of internal vLLM endpoints as a JSON object
    // {"<endpoint_key>": "<internal-url>"}. The URL set is closed here (SSRF
    // guard): the registry and clients only ever reference the opaque key.
    // Passed through ONLY when set, so unset => no vLLM endpoints => all vLLM
    // entries unservable. VLLM_ENDPOINTS (bare) is the deprecated predecessor
    // name; the backend (mvp/serving/vllm.py) reads it as a fallback when
    // STRATOCLAVE_VLLM_ENDPOINTS is unset, so passing through whichever the
    // operator set keeps an un-migrated deployment working.
    ...(process.env.STRATOCLAVE_VLLM_ENDPOINTS
      ? { STRATOCLAVE_VLLM_ENDPOINTS: process.env.STRATOCLAVE_VLLM_ENDPOINTS }
      : process.env.VLLM_ENDPOINTS
      ? { VLLM_ENDPOINTS: process.env.VLLM_ENDPOINTS }
      : {}),
    // External VSR (Value/Session Router) master switch. Ships DARK: when
    // 'false' no version handshake runs and no consult is attempted, so routing
    // is exactly today's. The VSR is version-pinned (VSR_EXPECTED_CONTRACT +
    // VSR_EXPECTED_BUILDS): a build outside the pinned set is REFUSED and never
    // followed. Its suggestion passes the SAME allowlist enforcement as a client
    // x-sc-model-pin.
    EXTERNAL_VSR_ENABLED: process.env.EXTERNAL_VSR_ENABLED || 'false',
    // #416: inference request body cap (backend default: 10 MiB).
    ...(process.env.REQUEST_MAX_INFERENCE_BODY_BYTES
      ? { REQUEST_MAX_INFERENCE_BODY_BYTES: process.env.REQUEST_MAX_INFERENCE_BODY_BYTES }
      : {}),
    ...(process.env.VSR_BASE_URL ? { VSR_BASE_URL: process.env.VSR_BASE_URL } : {}),
    ...(process.env.VSR_EXPECTED_CONTRACT
      ? { VSR_EXPECTED_CONTRACT: process.env.VSR_EXPECTED_CONTRACT }
      : {}),
    ...(process.env.VSR_EXPECTED_BUILDS
      ? { VSR_EXPECTED_BUILDS: process.env.VSR_EXPECTED_BUILDS }
      : {}),
    RATE_LIMIT_ENABLED: 'true',
    ADMIN_API_RATE_LIMIT: '60/minute',
    TEAM_API_RATE_LIMIT: '30/minute',
    USAGE_API_RATE_LIMIT: '10/minute',

    // Phase 2 (v2.1): Admin creation gate (Critical C-D).
    // P1-A: in production, ALLOW_ADMIN_CREATION_UNTIL=<epoch> is also required.
    // An empty string is treated as unset and the backend will reject the request.
    ALLOW_ADMIN_CREATION: allowAdminCreation,
    ALLOW_ADMIN_CREATION_UNTIL: allowAdminCreationUntil,
    STRATOCLAVE_BOOTSTRAP_ADMIN_EMAIL: bootstrapAdminEmail,

    // Tenant. The per-user token quota is a loose fairness backstop, not the
    // binding ceiling — that is the seat-scaled dollar pool a tenant now gets at
    // creation (docs/design/limits.md, C14). A hardcoded '100000' here would have
    // pinned every deployment to the old ceiling no matter what the application
    // default says, so the figure is forwarded from the deploy environment with
    // the SAME default the application uses.
    DEFAULT_ORG_ID: 'default-org',
    DEFAULT_TENANT_CREDIT: String(optionalPositiveIntFromEnv('DEFAULT_TENANT_CREDIT') ?? 10_000_000),
    STRATOCLAVE_SEAT_MONTHLY_USD: String(
      optionalPositiveIntFromEnv('STRATOCLAVE_SEAT_MONTHLY_USD') ?? 200),

    // Bedrock (Anthropic / Claude). BEDROCK_REGION is ALWAYS set explicitly to
    // the model primary region (which is independent of the deploy region) — it
    // is NEVER omitted and NEVER derived from env.region. If it were unset, the
    // backend's default_region() would fall back to AWS_REGION (= the deploy
    // region R), silently calling Bedrock in R even when R does not host the
    // model. See bin/iac.ts::bedrockPrimaryRegion.
    BEDROCK_REGION: bedrockPrimaryRegion,
    DEFAULT_BEDROCK_MODEL: defaultBedrockModel,
    // Cross-region streaming failover set (mvp/routing/chains.py). Passed
    // through ONLY when the operator set it, so unset preserves the backend
    // default (us-west-2 + eu-west-1). Set to "disabled"/empty for single-
    // region residency.
    ...(failoverRegionsEnv !== undefined
      ? { STRATOCLAVE_FAILOVER_REGIONS: failoverRegionsEnv }
      : {}),

    // Inference-region boundary (STRATOCLAVE_INFERENCE_REGIONS). Passed through
    // ONLY when the operator set it, normalised to the SAME comma-joined,
    // trimmed, deduplicated list `resolveRegionConfig` validated and that
    // `lib/ecs-stack.ts` used to generate the task role's Bedrock IAM — so the
    // container's own model-listing boundary is provably the same set AWS IAM
    // already enforces, not a second, independently-typed copy of it. Unset
    // preserves today's behaviour (no boundary).
    ...(inferenceRegions !== undefined
      ? { STRATOCLAVE_INFERENCE_REGIONS: inferenceRegions.join(',') }
      : {}),

    // Fault injection for live failover verification (mvp/routing/fault.py).
    // Passed through ONLY when explicitly set to "1", so it is ABSENT by default
    // and MUST never be set on a production task. When present it lets an
    // operator-issued request carry an `x-sc-fault` header to trigger synthetic
    // Bedrock errors (throttle/unavailable/timeout) and exercise the real
    // cross-region failover path on a staging deploy.
    ...(process.env.SC_FAULT_INJECTION === '1'
      ? { SC_FAULT_INJECTION: '1' }
      : {}),

    // OpenAI (codex / GPT-5.x) on Amazon Bedrock — the OpenAI-compatible surface on
    // bedrock-runtime.
    // GPT-5.4 / GPT-5.5 are GA only in us-east-2 / us-west-2; the route handler
    // in mvp/openai_responses.py picks the per-model region out of the model
    // REGISTRY (mvp/models.py), NOT from OPENAI_BEDROCK_REGIONS — that var is a
    // DISPLAY-ONLY hint surfaced to the CLI via /.well-known/stratoclave-config
    // (read only in well_known.py). RESIDENCY NOTE: the codex path is therefore
    // hardwired to us-east-2/us-west-2 and cannot be relocated by an env var —
    // the only residency lever for codex is STRATOCLAVE_CODEX_ENABLED=false
    // (see the residency analysis above).
    // Pass the SAME normalized boolean the residency analysis used (`codexEnabled`),
    // not the raw operator string. This makes the task-def value provably equal to
    // what STRATOCLAVE_RESIDENCY=strict assumed — otherwise strict could pass with
    // codex "off" at synth while the container runs it "on" (NEW-8). The backend
    // parses it as `.lower() == "true"`, so 'true'/'false' are exact. (NEW-8/NEW-11)
    // Injected under the new namespaced name only: the container reads
    // STRATOCLAVE_CODEX_ENABLED first and CODEX_ENABLED only as a fallback
    // when the new name is entirely unset, so writing the normalized boolean
    // under the new name here is what a fresh deploy should do; an operator
    // upgrading an existing task definition in place (outside this CDK app)
    // is the only path that would still be relying on the bare name.
    STRATOCLAVE_CODEX_ENABLED: String(codexEnabled),
    DEFAULT_CODEX_MODEL: process.env.DEFAULT_CODEX_MODEL || 'openai.gpt-5.6-sol',
    OPENAI_BEDROCK_REGIONS:
      process.env.OPENAI_BEDROCK_REGIONS || 'us-east-2,us-west-2',
    OPENAI_BASE_PATH: process.env.OPENAI_BASE_PATH || '/openai/v1',
  },
  secrets: {
    // #345 item 3: ECS-native secret injection -- the running task reads
    // this straight from the environment, so `sso_exchange.py` never
    // calls Secrets Manager itself at request time.
    COGNITO_MACHINE_CLIENT_SECRET: ecs.Secret.fromSecretsManager(
      cognitoStack.machineClientSecret
    ),
  },
  // P1-C: shell-into-task is opt-in (false in production by default).
  enableExecuteCommand: enableEcsExec,
  description: `[${prefix}] ECS Fargate (Public Subnet, desiredCount=2, multi-AZ)`,
});
ecsStack.addDependency(networkStack);
ecsStack.addDependency(ecrStack);
ecsStack.addDependency(albStack);
ecsStack.addDependency(dynamoDBStack);
ecsStack.addDependency(cognitoStack);
if (frontendStack) {
  ecsStack.addDependency(frontendStack);
}

// Surface residency warnings as CDK Annotations (not just console.warn) so they
// appear in `cdk synth`/`cdk diff` and can be escalated via aspects. Attached to
// ecsStack because that is where the Bedrock-call env vars live. (Fable M-3/C-1)
for (const w of residencyWarnings) {
  cdk.Annotations.of(ecsStack).addWarning(w);
}

// --- 7b. Ledger Streams projector + reconciler (two-item migration step 1) ---
// Opt-in: needs the Lambda image (backend/Dockerfile.lambda) built + pushed to
// the backend ECR repo under LAMBDA_IMAGE_TAG. Gated on the `ledgerProjector`
// context flag so a normal deploy is unaffected until the image exists. Writes
// SHADOW# events by default (step 1); the async cut-over sets `-c projectorShadow=false`.
let ledgerProjectorStack: LedgerProjectorStack | undefined;
if (app.node.tryGetContext('ledgerProjector') === true ||
    app.node.tryGetContext('ledgerProjector') === 'true') {
  ledgerProjectorStack = new LedgerProjectorStack(app, stackName(prefix, 'ledger-projector'), {
    env,
    prefix,
    lambdaRepository: ecrStack.repository,
    lambdaImageTag: process.env.LAMBDA_IMAGE_TAG || process.env.IMAGE_TAG || 'latest',
    tenantBudgetsTable: dynamoDBStack.tenantBudgetsTable,
    creditLedgerTable: dynamoDBStack.creditLedgerTable,
    shadow: app.node.tryGetContext('projectorShadow') !== 'false',
    // Set PROJECTOR_EPOCH_MS to the projector's deploy time so the reconciler
    // excludes the pre-existing RESERVE backlog (no shadow by construction — the
    // stream starts at LATEST) from the divergence gate.
    projectorEpochMs: process.env.PROJECTOR_EPOCH_MS
      ? parseInt(process.env.PROJECTOR_EPOCH_MS, 10)
      : undefined,
    // ENRICHMENT_EPOCH_MS = the time the HOLD-enrichment deploy FINISHED rolling
    // out (step 3). The reconciler flags any post-epoch HOLD with no `source` —
    // the epoch-set-too-early detector that gates the capture/void HOLD-only
    // cut-over and the eventual RESERVE-event fallback deletion.
    enrichmentEpochMs: process.env.ENRICHMENT_EPOCH_MS
      ? parseInt(process.env.ENRICHMENT_EPOCH_MS, 10)
      : undefined,
    description: `[${prefix}] Ledger Streams RESERVE-event projector + reconciler (shadow)`,
  });
  ledgerProjectorStack.addDependency(ecrStack);
  ledgerProjectorStack.addDependency(dynamoDBStack);
}

// Daily Savings Certificate auto-issuer (litellm wedge slice-4). Same posture as
// the projector: a scheduled Lambda gated behind the `certificateScheduler`
// context flag, inert to a normal deploy until the image exists and the flag is
// set. Read-mostly + write-once (no request/money path). `certTenantIds` declares
// the coverage set explicitly (Fable slice-4 (a)); unset = enumerate tenants.
let certificateSchedulerStack: CertificateSchedulerStack | undefined;
if (app.node.tryGetContext('certificateScheduler') === true ||
    app.node.tryGetContext('certificateScheduler') === 'true') {
  const certTenantIds = app.node.tryGetContext('certTenantIds') as string | undefined;
  certificateSchedulerStack = new CertificateSchedulerStack(
    app, stackName(prefix, 'certificate-scheduler'), {
      env,
      prefix,
      lambdaRepository: ecrStack.repository,
      lambdaImageTag: process.env.LAMBDA_IMAGE_TAG || process.env.IMAGE_TAG || 'latest',
      routingSignalsTable: dynamoDBStack.routingSignalsTable,
      tenantBudgetsTable: dynamoDBStack.tenantBudgetsTable,
      tenantsTable: dynamoDBStack.tenantsTable,
      usageLogsTable: dynamoDBStack.usageLogsTable,
      certTenantIds,
      settleWindowDays: process.env.CERT_SETTLE_WINDOW_DAYS
        ? parseInt(process.env.CERT_SETTLE_WINDOW_DAYS, 10)
        : undefined,
      description: `[${prefix}] Daily Savings Certificate auto-issuer (slice-4)`,
    });
  certificateSchedulerStack.addDependency(ecrStack);
  certificateSchedulerStack.addDependency(dynamoDBStack);
}

// The three Lambda functions below (reconciler, period-rollover, grant sweeper)
// run backend/Dockerfile.lambda — a DIFFERENT image from the uvicorn one ECS
// runs (it bakes in the AWS Lambda Runtime Interface Client). The older
// scheduled-Lambda stacks above (ledgerProjectorStack, certificateSchedulerStack)
// resolve their tag as `LAMBDA_IMAGE_TAG || IMAGE_TAG || 'latest'`, which lets an
// operator who has never built backend/Dockerfile.lambda deploy anyway, silently
// pointing the Lambda at the ECS backend's own image — it starts, but the RIC
// entrypoint the backend image lacks means every invocation fails, not synth.
// Worse, the reverse mistake (pushing a Lambda image under the tag the backend
// is running) would retarget ECS's running image, and the ECR repository's
// IMMUTABLE tag policy does not stop that: it only blocks re-pushing a tag that
// already exists, not two different images sharing a fresh one.
//
// `resolveLambdaImageTag` closes both directions at synth time rather than
// leaving either to be discovered at runtime or by an accidental push: it
// requires an explicit, distinct tag instead of falling back to the backend's.
function resolveLambdaImageTag(stackKind: string): string {
  const tag = process.env.LAMBDA_IMAGE_TAG;
  if (!tag) {
    throw new Error(
      `LAMBDA_IMAGE_TAG must be set to deploy ${stackKind}. Its Lambda functions run ` +
        'backend/Dockerfile.lambda (the AWS Lambda Runtime Interface Client image), a ' +
        'different artifact from the ECS backend image that iac/scripts/build-and-push.sh ' +
        'now also builds and pushes. Run it, then export the LAMBDA_IMAGE_TAG it prints. ' +
        'See docs/DEPLOYMENT.md, "Post-deploy: quota gated stacks".',
    );
  }
  const backendTag = process.env.IMAGE_TAG || 'latest';
  if (tag === backendTag) {
    throw new Error(
      `LAMBDA_IMAGE_TAG ("${tag}") must not equal the ECS backend's IMAGE_TAG ` +
        `("${backendTag}"). They name different images sharing one ECR repository; a ` +
        'shared tag means a push meant for one can silently retarget the other. Use a ' +
        'distinct tag (build-and-push.sh prefixes its Lambda tag with "lambda-").',
    );
  }
  return tag;
}

// Daily tenant pool-ceiling reconciler. Its OWN stack, on the same convention as
// the projector and the certificate scheduler above: every scheduled job in this
// repository is its own stack, and putting this one on the service stack would
// have made it the exception. Same posture too — gated behind the
// `quotaReconciler` context flag, inert until the Lambda image exists.
let quotaReconcilerStack: QuotaReconcilerStack | undefined;
if (app.node.tryGetContext('quotaReconciler') === true ||
    app.node.tryGetContext('quotaReconciler') === 'true') {
  quotaReconcilerStack = new QuotaReconcilerStack(
    app, stackName(prefix, 'quota-reconciler'), {
      env,
      prefix,
      lambdaRepository: ecrStack.repository,
      lambdaImageTag: resolveLambdaImageTag('quota-reconciler'),
      tenantBudgetsTable: dynamoDBStack.tenantBudgetsTable,
      // The seat counts the pool rows are compared AGAINST. The reconciler exists
      // because an equation over the pool row alone cannot see a membership delta
      // applied twice, so the membership table is not optional here.
      userTenantsTable: dynamoDBStack.userTenantsTable,
      // grant_target_row_exists (mvp/grants.py) reads this on every pass; see the
      // prop doc on QuotaReconcilerStackProps for the AccessDeniedException a real
      // deploy hit without it.
      quotaEventsTable: dynamoDBStack.quotaEventsTable,
      description: `[${prefix}] Daily tenant pool-ceiling reconciliation against sources`,
    });
  quotaReconcilerStack.addDependency(ecrStack);
  quotaReconcilerStack.addDependency(dynamoDBStack);
}

// The sweep that ends granted capacity when its window closes. Its own stack, on
// the same convention as the reconciler above, and gated behind the same kind of
// context flag so a normal deploy is unaffected until the Lambda image exists.
//
// An APPEND rather than an edit anywhere above: this block adds a stack and touches
// nothing that was already here, which is what keeps a shared file like this one
// merging mechanically.
let quotaGrantsStack: QuotaGrantsStack | undefined;
if (app.node.tryGetContext('quotaGrants') === true ||
    app.node.tryGetContext('quotaGrants') === 'true') {
  quotaGrantsStack = new QuotaGrantsStack(
    app, stackName(prefix, 'quota-grants'), {
      env,
      prefix,
      lambdaRepository: ecrStack.repository,
      lambdaImageTag: resolveLambdaImageTag('quota-grants'),
      quotaEventsTable: dynamoDBStack.quotaEventsTable,
      // The rows a revocation moves. Not optional: a sweep that could read grants
      // and not write pools would take grants terminal while leaving their capacity
      // on the ceiling forever.
      tenantBudgetsTable: dynamoDBStack.tenantBudgetsTable,
      description: `[${prefix}] Revokes expired limit-raise grants and returns their capacity`,
    });
  quotaGrantsStack.addDependency(ecrStack);
  quotaGrantsStack.addDependency(dynamoDBStack);
}

// --- 8. Backend Config (static Parameter Store values) ---
class BackendConfigStack extends Stack {
  constructor(scope: Construct, id: string, stackProps: cdk.StackProps) {
    super(scope, id, stackProps);

    putStringParameter(this, 'DefaultOrgIdParam', {
      prefix,
      relativePath: 'backend/default-org-id',
      value: 'default-org',
      description: 'Default tenant/org ID',
    });
    putStringParameter(this, 'DefaultTenantCreditParam', {
      prefix,
      relativePath: 'backend/default-tenant-credit',
      value: '100000',
      description: 'Default tenant credit (string, parsed as int by backend)',
    });
    putStringParameter(this, 'DatabaseTypeParam', {
      prefix,
      relativePath: 'backend/database-type',
      value: 'dynamodb',
      description: 'Backend persistence type',
    });
    putStringParameter(this, 'AuthModeParam', {
      prefix,
      relativePath: 'backend/auth-mode',
      value: 'cognito',
      description: 'Backend authentication mode',
    });
    putStringParameter(this, 'BedrockRegionParam', {
      prefix,
      relativePath: 'bedrock/region',
      // Model primary region, independent of the deploy region (matches the
      // BEDROCK_REGION task env). NOT env.region.
      value: bedrockPrimaryRegion,
      description: 'Bedrock model primary region',
    });
    putStringParameter(this, 'DefaultBedrockModelParam', {
      prefix,
      relativePath: 'bedrock/default-model',
      value: defaultBedrockModel,
      description: 'Bedrock fallback model inference profile ID',
    });
    // No SSM parameter for the inference-region boundary: nothing reads one.
    // The effective boundary is already visible via the `cdk synth`/`cdk diff`
    // info annotation (regionCfg.inferenceBoundaryInfo, added near the top of
    // this file) and the container env (STRATOCLAVE_INFERENCE_REGIONS, set
    // above) -- an SSM parameter here would be a third copy with no reader.

    cdk.Tags.of(this).add('Project', 'Stratoclave');
    cdk.Tags.of(this).add('Prefix', prefix);
    cdk.Tags.of(this).add('Stack', 'Config');
    cdk.Tags.of(this).add('ManagedBy', 'CDK');
  }
}

new BackendConfigStack(app, stackName(prefix, 'config'), {
  env,
  description: `[${prefix}] Static Parameter Store values`,
});

// --- Global tags ---
cdk.Tags.of(app).add('Project', 'Stratoclave');
cdk.Tags.of(app).add('Prefix', prefix);
cdk.Tags.of(app).add('ManagedBy', 'CDK');

const iamGuardrails = resolveIamGuardrails(process.env);
applyIamGuardrails(app, iamGuardrails);

// --- cdk-nag (AWS Solutions) — run on every synth.
// Opt-out only with CDK_NAG=off for the odd debugging session; default is on
// so that regressions in security posture surface at CI time.
if ((process.env.CDK_NAG || 'on').toLowerCase() !== 'off') {
  cdk.Aspects.of(app).add(new AwsSolutionsChecks({ verbose: true }));

  // Blanket suppressions for tradeoffs that are deliberate in the Stratoclave
  // design. Each entry documents *why* we are knowingly out of the rule's
  // default posture; narrow, construct-level suppressions stay alongside the
  // construct they apply to (see waf-stack.ts / cognito-stack.ts).
  const appLevelSuppressions = [
    {
      id: 'AwsSolutions-IAM4',
      reason:
        'AWS managed policies are used for ECS task execution (pull ECR, ship logs) and for the service-linked roles CDK creates for ALB/VPCFlowLogs. All scoped by account+service, no wildcard actions at the tenant data layer.',
    },
    {
      id: 'AwsSolutions-IAM5',
      reason:
        'Wildcard resource patterns are limited to the prefix-scoped DynamoDB tables and ECR repository we provision ourselves. Tenant isolation is enforced at the application layer (OIDC claims + Permissions table), not via IAM.',
    },
    {
      id: 'AwsSolutions-VPC7',
      reason:
        'VPC Flow Logs are enabled (CloudWatch, 30-day retention) in network-stack.ts. cdk-nag misreports when the destination is CloudWatch instead of S3.',
    },
    {
      id: 'AwsSolutions-EC23',
      reason:
        'ALB inbound is never 0.0.0.0/0, in any entry mode: `cloudfront` restricts it to the CloudFront origin-facing managed prefix list, `private` restricts it to the internal NLB\'s own security group only, and `both` admits exactly those two sources together on their respective ports (network-stack.ts, all three cases). cdk-nag cannot distinguish a prefix-list or security-group source from "any" so it flags it regardless of mode.',
    },
    {
      id: 'AwsSolutions-ELB2',
      reason:
        'ALB access logs are not enabled; VPC Flow Logs (connection-level) + CloudFront logs at the edge (request-level) already give us forensics without doubling S3 cost. Only applies to `cloudfront` mode — the `private`-mode ALB enables real access logs instead (lib/alb-stack.ts\'s `enableAccessLogs`) and this suppression is deliberately not applied to it; see the `albSuppressions` filtering below.',
    },
    {
      id: 'AwsSolutions-L1',
      reason:
        'The flagged Lambda is the framework-provided AwsCustomResource handler (CloudFront prefix-list lookup, S3 autoDeleteObjects). Its runtime is controlled by CDK itself and updates automatically on the next cdk upgrade.',
    },
    {
      id: 'AwsSolutions-DDB3',
      reason:
        'Point-in-time recovery is enabled on all audit/billing tables (usage-logs, api-keys) and on everything in production. Dev-only tables for ephemeral state (sessions, messages, sse-tokens) are intentionally excluded to keep cost predictable on throwaway stacks.',
    },
    {
      id: 'AwsSolutions-S1',
      reason:
        'S3 server access logs are disabled by design. CloudFront sits in front with its own edge request logs, and the bucket is private + OAC-restricted so only SigV4 GetObject from that distribution is accepted. Duplicating access logs in S3 adds cost with no forensic gain.',
    },
    {
      id: 'AwsSolutions-CFR1',
      reason:
        'CloudFront geo restriction is intentionally not enabled: Stratoclave is a tenant-scoped auth-gated API where access control is enforced at Cognito + WAF managed rules + application-level RBAC. Geo blocking would only hurt remote team members.',
    },
    {
      id: 'AwsSolutions-CFR2',
      reason:
        'WAF integration is wired up in bin/iac.ts when ENABLE_WAF is on (the default). cdk-nag runs before the cross-stack webAclArn resolves, so this rule fires spuriously on the first synth pass.',
    },
    {
      id: 'AwsSolutions-CFR3',
      reason:
        'CloudFront standard logs are disabled because the deprecated CloudFront log delivery model requires a named S3 bucket + ACL — we rely on WAF sampled requests + CloudWatch metrics for traffic forensics instead.',
    },
    {
      id: 'AwsSolutions-CFR4',
      reason:
        'The viewer certificate is the default cloudfront.net cert, whose minimum TLS policy cannot be raised below TLSv1. We explicitly set minimumProtocolVersion=TLSv1.2_2021 so that any custom-domain rollout will pick up modern TLS automatically. No custom domain is attached today.',
    },
    {
      id: 'AwsSolutions-CFR5',
      reason:
        'Origin protocol policy is http-only because the backend ALB is HTTP-only by design (HTTPS is terminated at CloudFront, and the ALB SG only accepts the CloudFront origin-facing prefix list — see network-stack.ts).',
    },
    {
      id: 'AwsSolutions-COG2',
      reason:
        'MFA is not enabled. Turning it on requires an email/SMS channel rollout with its own provisioning surface, so it is a deployment decision rather than a stack default.',
    },
    {
      id: 'AwsSolutions-COG3',
      reason:
        'Cognito AdvancedSecurityMode is not enabled, for the same reason as MFA above: it is priced and configured per deployment rather than fixed by this stack.',
    },
    {
      id: 'AwsSolutions-COG8',
      reason:
        'Cognito User Pool tier upgrade (Essentials -> Plus) is deferred alongside MFA and AdvancedSecurityMode. The Plus tier unlocks advanced security features that we have already chosen to defer in COG2 / COG3.',
    },
    {
      id: 'AwsSolutions-ECS2',
      reason:
        'The ECS task environment variables injected here are all non-secret: table names, region, prefix, feature flags. Secrets (Cognito user pool id is public; there are no long-lived keys) do not pass through env at all.',
    },
    {
      id: 'AwsSolutions-SMG4',
      reason:
        'BootstrapAdminTempPasswordSecret is single-use: the operator reads it exactly once and rotates the admin password through Cognito (`admin-set-user-password`) immediately. Secrets Manager rotation does not apply to a placeholder that is overwritten by the seed code on first boot, and there is no managed service that knows how to rotate a temporary Cognito password on our behalf.',
    },
    {
      id: 'AwsSolutions-SQS3',
      reason:
        'The ledger-projector queue IS the terminal dead-letter queue for the Streams event-source mapping (OnFailure). A DLQ does not need its own DLQ; a record that lands here is already the end of the retry chain and is surfaced by the DLQ-depth alarm.',
    },
  ];
  NagSuppressions.addStackSuppressions(networkStack, appLevelSuppressions);
  // The private-mode ALB has real access logs (lib/alb-stack.ts's
  // `enableAccessLogs`), so the `cloudfront`-only AwsSolutions-ELB2
  // rationale above (which cites CloudFront's edge logs) does not apply to
  // it and is deliberately not suppressed there — an honest absence, not a
  // blanket reuse. `test/nag-synth.test.ts`'s private-mode case pins that
  // this finding genuinely does not fire once the logs are real. `both`
  // mode gets the identical treatment and for the identical reason: its
  // shared internal ALB also has real access logs (its PrivateLink leg
  // never touches CloudFront, same as pure `private`), so the ELB2
  // rationale is equally inapplicable there.
  const albSuppressions =
    hasPrivateLinkLeg(entryConfig.mode)
      ? appLevelSuppressions.filter((s) => s.id !== 'AwsSolutions-ELB2')
      : appLevelSuppressions;
  NagSuppressions.addStackSuppressions(albStack, albSuppressions);
  NagSuppressions.addStackSuppressions(ecsStack, appLevelSuppressions);
  NagSuppressions.addStackSuppressions(dynamoDBStack, appLevelSuppressions);
  if (frontendStack) {
    NagSuppressions.addStackSuppressions(frontendStack, appLevelSuppressions);
  }
  NagSuppressions.addStackSuppressions(cognitoStack, appLevelSuppressions);
  if (wafStack) {
    NagSuppressions.addStackSuppressions(wafStack, appLevelSuppressions);
  }
  // privateLinkStack: no blanket NagSuppressions.addStackSuppressions call.
  // Verified against a real `cdk synth` with cdk-nag ON
  // (STRATOCLAVE_ENTRY=private) that exactly ONE finding fires on this
  // stack's resources — AwsSolutions-ELB2 on the NLB — suppressed below, at
  // the resource, with its own rationale (the same one the ALB's own ELB2
  // suppression in `appLevelSuppressions` already gives, minus the
  // CloudFront-logs half that does not apply here). Every other
  // `appLevelSuppressions` entry is a `cloudfront`-mode tradeoff
  // (CloudFront/WAF/Cognito-advanced-security/ECS/Secrets-rotation/etc.)
  // that does not even apply to this stack's resource types, so
  // blanket-copying the whole list would be suppressing findings that were
  // never going to fire while still not being the source of truth for the
  // one that does. `test/nag-synth.test.ts`'s private-mode case pins this —
  // a future change to lib/private-link-stack.ts that trips a DIFFERENT
  // finding fails that test, and the new suppression belongs here with its
  // own rationale.
  if (privateLinkStack) {
    NagSuppressions.addResourceSuppressions(privateLinkStack.nlb, [
      {
        id: 'AwsSolutions-ELB2',
        reason:
          'NLB access logs are not enabled. This load balancer is internal (no internet-facing traffic to log separately); VPC Flow Logs (network-stack.ts, same VPC) give connection-level forensics for it (source/destination/port/bytes, not per-request detail), and the ALB immediately behind it carries the real per-request access log in this entry mode (lib/alb-stack.ts\'s `enableAccessLogs`).',
      },
    ]);
  }
  // apiGatewayIngressStack: no blanket NagSuppressions.addStackSuppressions
  // call, for the same reason as privateLinkStack above. Verified against a
  // real `cdk synth` with cdk-nag ON (STRATOCLAVE_CLOUDFRONT_ORIGIN=apigw,
  // on the EC2 test runner, never on a Mac) that exactly these findings
  // fire and no others: AwsSolutions-ELB2 on the NLB (same rationale as
  // privateLinkStack's own NLB, below); AwsSolutions-APIG1/APIG2/APIG6 on
  // the REST API/stage; and AwsSolutions-APIG4/COG4 on each of its two
  // `ANY` methods (root and `{proxy+}`). `test/nag-synth.test.ts` pins
  // this — a future change here that trips a DIFFERENT finding fails that
  // test, and the new suppression belongs here with its own rationale.
  if (apiGatewayIngressStack) {
    NagSuppressions.addResourceSuppressions(apiGatewayIngressStack.nlb, [
      {
        id: 'AwsSolutions-ELB2',
        reason:
          'NLB access logs are not enabled. This load balancer is internal (no internet-facing traffic to log separately); VPC Flow Logs (network-stack.ts, same VPC) give connection-level forensics for it, and the REST API in front of it carries its own access patterns in CloudWatch metrics plus the origin-verify WAF Web ACL\'s sampled requests.',
      },
    ]);
    NagSuppressions.addResourceSuppressions(
      apiGatewayIngressStack.restApi,
      [
        {
          id: 'AwsSolutions-APIG2',
          reason:
            'This REST API is a pure BPA-safe transport hop (CloudFront -> REST API -> VPC Link -> internal NLB -> the same internal ALB `STRATOCLAVE_CLOUDFRONT_ORIGIN=vpc` already forwards to). It validates nothing today because neither the CloudFront VPC origin nor the ALB target group it replaces validated anything either — every request body is validated exactly once, in the FastAPI backend\'s own pydantic models, same as always.',
        },
        {
          id: 'AwsSolutions-APIG1',
          reason:
            'API Gateway access logging is account-level: enabling it requires a `cloudWatchRole` on the account\'s API Gateway settings, shared by every REST/HTTP API in the account/region, not scoped to this stack. This stack deliberately leaves `cloudWatchRole: false` rather than mutate that account-wide setting as a side effect of a single ingress stack. Forensics for this hop come from the origin-verify WAF Web ACL\'s sampled requests + CloudWatch metrics (both enabled above) and VPC Flow Logs for the NLB/ALB legs behind it.',
        },
        {
          id: 'AwsSolutions-APIG6',
          reason:
            'Same reasoning and the same account-level `cloudWatchRole` constraint as AwsSolutions-APIG1 above — CloudWatch execution/access logging at the stage level needs that same account-wide role.',
        },
      ],
      true,
    );
    for (const methodPath of ['Default/ANY', 'Default/{proxy+}/ANY']) {
      NagSuppressions.addResourceSuppressionsByPath(
        apiGatewayIngressStack,
        `${apiGatewayIngressStack.stackName}/RestApi/${methodPath}/Resource`,
        [
          {
            id: 'AwsSolutions-APIG4',
            reason:
              'Authorization happens exactly where it already does for every other entry mode in this repo (`cloudfront`\'s CloudFront VPC origin -> ALB, `private`\'s PrivateLink -> ALB): in the FastAPI backend itself, via Cognito JWTs or `sk-stratoclave-...` API keys, unchanged by this stack. No entry mode in this repo puts an authorizer in front of the ALB/NLB hop; adding an IAM or Lambda authorizer here would double-authenticate every request without removing the backend\'s own check.',
          },
          {
            id: 'AwsSolutions-COG4',
            reason:
              'The Cognito User Pool remains this deployment\'s identity provider; its JWTs are validated in the FastAPI app layer, not by an API-Gateway-level Cognito authorizer, matching every other entry mode in this repo (none of which attach a Cognito authorizer at this hop either — see the matching AwsSolutions-APIG4 suppression on this same method).',
          },
        ],
      );
    }
  }
  if (ledgerProjectorStack) {
    NagSuppressions.addStackSuppressions(ledgerProjectorStack, appLevelSuppressions);
  }
  if (certificateSchedulerStack) {
    NagSuppressions.addStackSuppressions(certificateSchedulerStack, appLevelSuppressions);
  }
  // The same app-level suppressions every other scheduled-Lambda stack here takes:
  // the managed basic-execution policy, and the `/index/*` wildcard a table grant
  // necessarily produces for a job that reads through a GSI.
  //
  // `quotaReconcilerStack` carries the identical findings (AwsSolutions-IAM4 x2,
  // AwsSolutions-IAM5 x1) and is suppressed here on the same list. A previous
  // version of this comment predicted exactly this stack would fail a real
  // deploy because it was missing from this block and `cdk synth` was not part
  // of the jest suite, so the gap was invisible until somebody deployed it — it
  // did, and it failed with those three errors. `nag-synth.test.ts` now runs a
  // real `cdk synth --all` with every context-gated stack enabled, specifically
  // so a stack missing from this list fails CI instead of a real deploy.
  if (quotaReconcilerStack) {
    NagSuppressions.addStackSuppressions(quotaReconcilerStack, appLevelSuppressions);
  }
  if (quotaGrantsStack) {
    NagSuppressions.addStackSuppressions(quotaGrantsStack, appLevelSuppressions);
  }
}

console.error(`[stratoclave-iac] prefix=${prefix} bodyRegion=${env.region} wafRegion=${regionCfg.wafRegion} bedrockPrimary=${bedrockPrimaryRegion} bedrockModel=${defaultBedrockModel}`);
console.error(`[stratoclave-iac] Parameter Store base: ${paramPath(prefix, '')}`);
console.error(`[stratoclave-iac] ALLOW_ADMIN_CREATION=${allowAdminCreation}`);
console.error(`[stratoclave-iac] STRATOCLAVE_CLOUDFRONT_ORIGIN=${cloudfrontOriginMode}`);
console.error(`[stratoclave-iac] enableWaf=${enableWaf} cdkNag=${process.env.CDK_NAG || 'on'}`);

// Last: nothing may be added to the app after this.
synthWithIamGuardrails(app, iamGuardrails);
