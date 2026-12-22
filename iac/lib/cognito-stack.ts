import * as path from 'path';
import * as cdk from 'aws-cdk-lib';
import * as cognito from 'aws-cdk-lib/aws-cognito';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import { Construct } from 'constructs';
import { applyCommonTags, paramPath, putStringParameter } from './_common';

export interface CognitoStackProps extends cdk.StackProps {
  prefix: string;
  /**
   * Cognito Hosted UI domain prefix (globally unique).
   * If not specified, auto-generated as `${prefix}-auth` + a random suffix.
   */
  domainPrefix?: string;
  /** Production CloudFront domain (used to register callback URLs) */
  cloudFrontDomainName?: string;
  additionalCallbackUrls?: string[];
  additionalLogoutUrls?: string[];
  /**
   * Environment name (development, staging, production).
   *
   * Drives the User Pool removal policy (A-20-cognito) and the refresh-
   * token TTL (A-09-cognito). When omitted, defaults to `development`
   * so a fresh stack stays disposable. Production deployments MUST
   * pass `production` so the pool retains on stack delete and refresh
   * tokens cap at 7 days.
   */
  environment?: string;
  /**
   * The Users table's name and ARN (`lib/dynamodb-stack.ts`).
   *
   * Required (#345 item 3): the PreAuthentication Lambda trigger below
   * looks a signing-in user's `auth_method` ("cognito" | "sso") up by
   * `sub` in this exact table before deciding which app client that
   * user is allowed to sign in through. A stack with no Users table to
   * check against would have to either skip the check (reopening the
   * gap this PR closes) or fail every sign-in, so this is not made
   * optional the way `domainPrefix` or `cloudFrontDomainName` are.
   */
  usersTableName: string;
  usersTableArn: string;
}

/**
 * MVP Cognito Stack
 *
 * - User/Password auth enabled (`USER_PASSWORD_AUTH` + `ADMIN_USER_PASSWORD_AUTH`)
 * - Admin creates users via `AdminCreateUser` (temp password auto-generated, email delivery SUPPRESSED)
 * - On first login the CLI handles `NEW_PASSWORD_REQUIRED` interactively
 * - OAuth 2.0 + PKCE retained for Frontend (Cognito Hosted UI)
 * - #345 item 3: a SEPARATE, confidential, machine-only app client for
 *   `mvp/sso_exchange.py`'s automated sign-ins, backed by a
 *   PreAuthentication Lambda trigger that rejects any sign-in whose
 *   client and account kind do not match.
 */
export class CognitoStack extends cdk.Stack {
  public readonly userPool: cognito.UserPool;
  public readonly userPoolClient: cognito.UserPoolClient;
  public readonly userPoolDomain: cognito.UserPoolDomain;
  /** #345 item 3: the confidential, machine-only app client. */
  public readonly machineUserPoolClient: cognito.UserPoolClient;
  /** Where `machineUserPoolClient`'s Cognito-generated secret is stashed. */
  public readonly machineClientSecret: secretsmanager.Secret;

  public readonly userPoolId: string;
  public readonly clientId: string;
  public readonly machineClientId: string;
  public readonly cognitoDomainUrl: string;
  public readonly oidcIssuerUrl: string;
  public readonly domainPrefix: string;

  constructor(scope: Construct, id: string, props: CognitoStackProps) {
    super(scope, id, props);

    const { prefix } = props;
    const env = props.environment || 'development';
    const isProd = env === 'production';
    this.domainPrefix = props.domainPrefix || `${prefix}-auth-${cdk.Aws.ACCOUNT_ID}`;

    this.userPool = new cognito.UserPool(this, 'UserPool', {
      userPoolName: `${prefix}-user-pool`,
      selfSignUpEnabled: false,
      signInAliases: { email: true },
      autoVerify: { email: true },
      standardAttributes: {
        email: { required: true, mutable: true },
      },
      customAttributes: {
        org_id: new cognito.StringAttribute({
          mutable: true,
          minLen: 1,
          maxLen: 256,
        }),
      },
      passwordPolicy: {
        minLength: 12,
        requireLowercase: true,
        requireUppercase: true,
        requireDigits: true,
        requireSymbols: true,
        tempPasswordValidity: cdk.Duration.days(7),
      },
      accountRecovery: cognito.AccountRecovery.EMAIL_ONLY,
      // A-20-cognito: production must RETAIN the User Pool on stack
      // delete; losing it orphans every issued credential and forces a
      // full re-onboarding. Dev still uses DESTROY so disposable
      // stacks tear down cleanly.
      removalPolicy: isProd ? cdk.RemovalPolicy.RETAIN : cdk.RemovalPolicy.DESTROY,
    });

    // Confirmed on real hardware (a `scbpav1` disposable deploy,
    // 2026-12-22, `ecsEgressMode: 'isolated'`): once ANY Hosted UI domain
    // is attached to a user pool, Cognito refuses EVERY `cognito-idp` API
    // call made through that pool's own interface VPC endpoint — not just
    // Admin-prefixed ones, the plain (non-admin) `InitiateAuth` fails
    // identically — with `InvalidParameterException: PrivateLink access is
    // disabled for the user pool that has ManagedLogin configured`. Two
    // theories were tried and ruled out by this same real hardware: pinning
    // `managedLoginVersion` to `CLASSIC_HOSTED_UI` here, and pinning the
    // pool's `featurePlan` to `LITE` above (neither property exists on this
    // stack's current code — both were reverted after a controlled,
    // two-sided proof: a throwaway domain-LESS pool, same tier, same
    // branding setting, succeeded over the identical VPC endpoint; the real
    // `scbpav1` pool, with a domain, failed regardless of either setting).
    // The trigger is simply "this pool has a domain", not its tier or its
    // branding. Since the Hosted UI domain itself is required unconditionally
    // (`/.well-known/stratoclave-config` needs `COGNITO_DOMAIN` regardless of
    // entry mode — see docs/DEPLOYMENT.md), there is no CDK/Cognito setting
    // on this resource that fixes `isolated` egress for Cognito calls. The
    // actual fix lives in `lib/network-stack.ts`: a NAT Gateway dedicated to
    // Cognito traffic only, since PrivateLink cannot serve it. See that
    // file's `ecsEgressMode === 'isolated'` branch and docs/DEPLOYMENT.md's
    // "Isolated ECS egress" section for the full boundary this draws
    // (bootstrap-admin and login do not survive `block-bidirectional`, even
    // though every other call in isolated mode does).
    this.userPoolDomain = this.userPool.addDomain('Domain', {
      cognitoDomain: { domainPrefix: this.domainPrefix },
    });

    const callbackUrls: string[] = [
      'http://127.0.0.1:18080/callback',
      'http://localhost:3003/callback',
    ];
    if (props.cloudFrontDomainName) {
      callbackUrls.push(`https://${props.cloudFrontDomainName}/callback`);
    }
    if (props.additionalCallbackUrls) {
      callbackUrls.push(...props.additionalCallbackUrls);
    }

    const logoutUrls: string[] = [
      'http://127.0.0.1:18080',
      'http://localhost:3003',
    ];
    if (props.cloudFrontDomainName) {
      logoutUrls.push(`https://${props.cloudFrontDomainName}`);
    }
    if (props.additionalLogoutUrls) {
      logoutUrls.push(...props.additionalLogoutUrls);
    }

    this.userPoolClient = this.userPool.addClient('Client', {
      userPoolClientName: `${prefix}-client`,
      generateSecret: false,
      authFlows: {
        userSrp: true,
        userPassword: true, // required for direct User/Pass auth from the CLI
        adminUserPassword: true, // required for the backend to call AdminInitiateAuth
      },
      oAuth: {
        flows: { authorizationCodeGrant: true },
        scopes: [
          cognito.OAuthScope.OPENID,
          cognito.OAuthScope.EMAIL,
          cognito.OAuthScope.PROFILE,
        ],
        callbackUrls,
        logoutUrls,
      },
      supportedIdentityProviders: [
        cognito.UserPoolClientIdentityProvider.COGNITO,
      ],
      accessTokenValidity: cdk.Duration.hours(1),
      idTokenValidity: cdk.Duration.hours(1),
      // A-09-cognito: cap refresh-token TTL at 7 days in production so
      // a stolen refresh token is invalidated within a week even if
      // the global sign-out path fails. Dev keeps the legacy 30-day
      // window for ergonomic development workflows.
      refreshTokenValidity: isProd ? cdk.Duration.days(7) : cdk.Duration.days(30),
      preventUserExistenceErrors: true,
    });

    this.userPoolId = this.userPool.userPoolId;
    this.clientId = this.userPoolClient.userPoolClientId;
    this.cognitoDomainUrl = `https://${this.domainPrefix}.auth.${this.region}.amazoncognito.com`;
    this.oidcIssuerUrl = `https://cognito-idp.${this.region}.amazonaws.com/${this.userPool.userPoolId}`;

    // #345 item 3 (Cognito hardening): a dedicated, confidential app
    // client for machine/service-account sign-ins
    // (`mvp/sso_exchange.py`'s "Vouch-by-STS" flow), separate from the
    // human client above.
    //
    // Why a SEPARATE client rather than adding a secret to the one
    // above: `generateSecret: true` alone would not remove the human
    // client's publicly-callable flows (`ALLOW_USER_SRP_AUTH` /
    // `ALLOW_USER_PASSWORD_AUTH`), which the browser Hosted-UI and the
    // CLI's own interactive login both still need. One client cannot be
    // both "publicly callable with no secret" for humans and
    // "secret-gated, admin-only" for machines at the same time.
    //
    // What `generateSecret: true` + ADMIN_USER_PASSWORD_AUTH-only DOES
    // close on its own: completing `ADMIN_USER_PASSWORD_AUTH` against
    // THIS client additionally requires AWS IAM credentials authorized
    // for `cognito-idp:AdminInitiateAuth` on this user pool -- credentials
    // only this backend's own ECS task role holds. A leaked
    // service-account password alone, without that IAM credential,
    // cannot complete a sign-in against this client at all.
    //
    // What it does NOT close on its own (correction, Opus 5.6 review,
    // 2026-12-22): a Cognito password belongs to the USER, not to
    // whichever app client happened to set it, and the caller chooses
    // `ClientId` at `InitiateAuth` time. The same leaked service-account
    // password can still be replayed against the HUMAN client's
    // `ALLOW_USER_PASSWORD_AUTH` (no secret, no AWS credential required,
    // directly callable against Cognito's public endpoint) as long as
    // that account's user and password exist in this same pool -- which
    // they do. Closing THAT path is the `PreAuthenticationFn` trigger
    // below's job, not this client split's; see that function's module
    // docstring (`backend/lambdas/cognito_pre_auth/handler.py`) for the
    // corrected framing.
    //
    // Why no AWS WAF Web ACL here too (#345 names this as a fourth,
    // possible control, "to be confirmed during implementation, not
    // assumed up front"): a WAF Web ACL protects a user pool's
    // PUBLICLY-REACHABLE HTTPS surface -- hosted UI, InitiateAuth,
    // SignUp, and the like -- see "Associate an AWS WAF web ACL with a
    // user pool" at
    // https://docs.aws.amazon.com/cognito/latest/developerguide/user-pool-waf.html.
    // `ADMIN_USER_PASSWORD_AUTH` has no such surface for a WAF-on-this-
    // user-pool rule to ever see (correction, Opus 5.6 review,
    // 2026-12-22: the call IS still a SigV4-authenticated HTTPS request
    // to the regional `cognito-idp` service endpoint -- "never reachable
    // over public HTTPS" was imprecise. What a user-pool-associated Web
    // ACL inspects is the pool's OWN hosted UI / unauthenticated public
    // API surface, which this IAM-authenticated AWS SDK call never
    // touches at all). The human client's OWN public surface is
    // unchanged by this PR and was already outside this issue's stated
    // scope -- its "no WAF" complaint is about the single shared client
    // this PR splits, not about Hosted-UI/browser sign-in generally.
    // Adding WAF there is a legitimate, separate hardening step, tracked
    // as a follow-up rather than folded into this change's blast radius.
    this.machineUserPoolClient = this.userPool.addClient('MachineClient', {
      userPoolClientName: `${prefix}-machine-client`,
      generateSecret: true,
      authFlows: {
        adminUserPassword: true,
        userSrp: false,
        userPassword: false,
        custom: false,
      },
      // `disableOAuth: true`, not merely an omitted `oAuth` block: CDK's
      // `UserPoolClient` fills in a DEFAULT `oAuth` (implicit +
      // authorization-code grant, every scope, `callbackUrls:
      // ['https://example.com']`) whenever `oAuth` is left unset and
      // `disableOAuth` is not given -- confirmed on real hardware,
      // 2026-12-22, by synthesizing this stack without `disableOAuth`
      // and finding `AllowedOAuthFlows: ["implicit", "code"]` on this
      // client in the generated template. `disableOAuth: true` is the
      // one setting that actually turns OAuth off for this client, and
      // throws synth-time if `oAuth` is also given -- so this client
      // can never participate in the Hosted-UI / authorization-code
      // dance by construction, not merely because every scope happens
      // to be left unchecked.
      disableOAuth: true,
      accessTokenValidity: cdk.Duration.hours(1),
      idTokenValidity: cdk.Duration.hours(1),
      // Parity with the human client's own A-09-cognito TTL (kept
      // identical rather than independently tightened, to keep this
      // change scoped to what #345 item 3 actually asks for).
      refreshTokenValidity: isProd ? cdk.Duration.days(7) : cdk.Duration.days(30),
      preventUserExistenceErrors: true,
    });
    this.machineClientId = this.machineUserPoolClient.userPoolClientId;

    // The secret Cognito generated for the machine client, stashed in
    // Secrets Manager under the same `<prefix>/...` convention the
    // bootstrap-admin temp password already uses
    // (`lib/ecs-stack.ts`'s `BootstrapAdminTempPasswordSecret`).
    // Correction (Opus 5.6 review, 2026-12-22): ECS's own `secrets:`
    // container-definition injection is performed by the task's
    // EXECUTION role, not the task role -- `lib/ecs-stack.ts` has no
    // explicit execution role, so the CDK-managed default one is used,
    // and `aws-cdk-lib`'s `ecs.Secret.fromSecretsManager(...)` wiring in
    // `bin/iac.ts` grants THAT role read access to this specific secret
    // automatically (CDK calls `secret.grantRead(executionRole)`
    // internally whenever a `secrets:` entry is wired in). The task
    // role's existing wildcard `secretsmanager:GetSecretValue` grant on
    // `<prefix>/*` is unrelated to making injection work at all; it is
    // simply pre-existing, broader application-code access that also
    // happens to cover this secret's name -- a residual,
    // not-introduced-by-this-PR over-privilege worth narrowing
    // separately, not something this PR relies on. `bin/iac.ts` wires
    // the secret into the ECS container as a
    // `secrets:` entry -- ECS decrypts it into a plain env var at task
    // start, so the backend never makes its own Secrets Manager call at
    // request time (`mvp/sso_exchange.py` just reads
    // `COGNITO_MACHINE_CLIENT_SECRET` like any other env var).
    this.machineClientSecret = new secretsmanager.Secret(this, 'MachineClientSecret', {
      secretName: `${prefix}/cognito-machine-client-secret`,
      description:
        'Stratoclave Cognito machine app client secret (Cognito-generated, mirrored here for ECS to inject).',
      secretStringValue: this.machineUserPoolClient.userPoolClientSecret,
      removalPolicy: isProd ? cdk.RemovalPolicy.RETAIN : cdk.RemovalPolicy.DESTROY,
    });

    // #345 item 3: PreAuthentication Lambda trigger -- the
    // defense-in-depth BACKSTOP for a misconfiguration of the client
    // split above (a human account somehow pointed at the machine
    // client, or vice versa), not the primary control (that is the
    // secret + restricted `authFlows` above). See
    // `backend/lambdas/cognito_pre_auth/handler.py` for the full
    // reasoning and
    // https://docs.aws.amazon.com/cognito/latest/developerguide/user-pool-lambda-pre-authentication.html
    // for the real event shape this is written against (confirmed
    // 2026-12-22, including the exact `callerContext.clientId` /
    // `request.userAttributes` field names this function reads).
    //
    // Deliberately NOT attached to the VPC: PreAuthentication is
    // synchronous and blocks every sign-in on its own response, so this
    // keeps the Cognito sign-in critical path free of an ENI cold start
    // for a lookup DynamoDB's own public API endpoint already serves
    // just as well -- this Lambda is not an ECS task, so
    // `STRATOCLAVE_ECS_EGRESS=isolated` (#352/#353) has no bearing on it
    // either way.
    // SSM Parameter NAMES, not Refs: `${prefix}/cognito/...` is a plain
    // string, fully known at synth time without reading either
    // UserPoolClient resource. Handing the Lambda below a direct Ref to
    // `machineClientId`/`clientId` instead would make this stack fail to
    // synth -- confirmed on real hardware, 2026-12-22, via
    // `aws-cdk-lib/assertions`' `checkTemplateForCyclicDependencies`:
    // `addTrigger` below makes the `AWS::Cognito::UserPool` resource
    // depend on this Lambda's ARN (`LambdaConfig.PreAuthentication`); a
    // Lambda env var that is a Ref to either `UserPoolClient` would make
    // the Lambda depend on a Client, which itself depends on the User
    // Pool -- closing UserPool -> Lambda -> Client -> UserPool. Going
    // through the parameter's NAME instead (see
    // `backend/lambdas/cognito_pre_auth/handler.py`'s `_get_ssm_parameter`)
    // carries no such dependency; the matching `ssm:GetParameter` IAM
    // grant below is scoped by the same name-derived ARN, never a Ref to
    // the `StringParameter` construct either.
    const machineClientIdParamName = paramPath(prefix, 'cognito/machine-client-id');
    const humanClientIdParamName = paramPath(prefix, 'cognito/client-id');

    const preAuthFn = new lambda.Function(this, 'PreAuthenticationFn', {
      functionName: `${prefix}-cognito-pre-auth`,
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: 'handler.lambda_handler',
      code: lambda.Code.fromAsset(
        path.join(__dirname, '..', '..', 'backend', 'lambdas', 'cognito_pre_auth'),
      ),
      timeout: cdk.Duration.seconds(5),
      // Cognito's own PreAuthentication timeout is a hard 5s; the
      // default 128 MB gives this function very little CPU (Lambda
      // scales CPU with memory), and a cold start plus two network
      // calls (DynamoDB, then SSM) had little margin against that limit
      // -- flagged in review, 2026-12-22. 512 MB is not tuned against a
      // load test; it is a conservative, cheap step up from the default
      // while this trigger is still new.
      memorySize: 512,
      environment: {
        MACHINE_CLIENT_ID_PARAM: machineClientIdParamName,
        HUMAN_CLIENT_ID_PARAM: humanClientIdParamName,
        USERS_TABLE_NAME: props.usersTableName,
      },
    });
    // Read-only by construction: exactly `dynamodb:GetItem` on the Users
    // table, nothing broader (no Scan, Query, PutItem, UpdateItem,
    // DeleteItem) -- the same minimal-permission posture
    // `lib/quota-reconciler-stack.ts` already documents for a different
    // read-only trigger ("a reconciler that could fix what it finds
    // would destroy the evidence of how the row got that way"; the same
    // reasoning applies here: a trigger that could WRITE to the Users
    // table could tamper with the very row it is supposed to check).
    preAuthFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ['dynamodb:GetItem'],
        resources: [props.usersTableArn],
      }),
    );
    // `ssm:GetParameter` on exactly the two client-id parameters above --
    // never `ssm:GetParameter*` or a wildcard path, and never
    // `secretsmanager:*` (this Lambda has no business reading
    // `machineClientSecret`; only the ECS task role does).
    preAuthFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ['ssm:GetParameter'],
        resources: [
          `arn:${cdk.Aws.PARTITION}:ssm:${this.region}:${cdk.Aws.ACCOUNT_ID}:parameter${machineClientIdParamName}`,
          `arn:${cdk.Aws.PARTITION}:ssm:${this.region}:${cdk.Aws.ACCOUNT_ID}:parameter${humanClientIdParamName}`,
        ],
      }),
    );
    this.userPool.addTrigger(cognito.UserPoolOperation.PRE_AUTHENTICATION, preAuthFn);

    putStringParameter(this, 'CognitoUserPoolIdParam', {
      prefix,
      relativePath: 'cognito/user-pool-id',
      value: this.userPoolId,
      description: 'Cognito User Pool ID',
    });
    putStringParameter(this, 'CognitoClientIdParam', {
      prefix,
      relativePath: 'cognito/client-id',
      value: this.clientId,
      description: 'Cognito App Client ID',
    });
    putStringParameter(this, 'CognitoMachineClientIdParam', {
      prefix,
      relativePath: 'cognito/machine-client-id',
      value: this.machineClientId,
      // Deliberately no equivalent param for the secret itself -- that
      // lives only in Secrets Manager (`machineClientSecret` above),
      // never in a plain (non-secure) SSM String parameter.
      description: '#345 item 3: Cognito machine-only App Client ID',
    });
    putStringParameter(this, 'CognitoDomainParam', {
      prefix,
      relativePath: 'cognito/domain',
      value: this.cognitoDomainUrl,
      description: 'Cognito Hosted UI domain',
    });
    putStringParameter(this, 'CognitoIssuerParam', {
      prefix,
      relativePath: 'cognito/oidc-issuer',
      value: this.oidcIssuerUrl,
      description: 'OIDC issuer URL',
    });
    putStringParameter(this, 'CognitoRegionParam', {
      prefix,
      relativePath: 'cognito/region',
      value: this.region,
      description: 'Cognito region',
    });

    new cdk.CfnOutput(this, 'UserPoolId', { value: this.userPoolId });
    new cdk.CfnOutput(this, 'UserPoolClientId', { value: this.clientId });
    new cdk.CfnOutput(this, 'MachineUserPoolClientId', { value: this.machineClientId });
    new cdk.CfnOutput(this, 'CognitoDomain', { value: this.cognitoDomainUrl });
    new cdk.CfnOutput(this, 'OidcIssuerUrl', { value: this.oidcIssuerUrl });
    new cdk.CfnOutput(this, 'CallbackUrls', { value: callbackUrls.join(', ') });

    applyCommonTags(this, prefix, 'Cognito');
  }
}
