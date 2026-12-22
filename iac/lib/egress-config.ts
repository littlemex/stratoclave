/**
 * Pure resolution for `STRATOCLAVE_ECS_EGRESS` — same shape as
 * `lib/region-config.ts` / `lib/entry-config.ts`: a pure function over a
 * plain env object, unit-testable with no `cdk synth` subprocess.
 *
 * This is the egress half of the VPC Block Public Access fix (the ingress
 * half is `lib/entry-config.ts`'s `cloudfrontOrigin: 'apigw'`). The two are
 * independent knobs on purpose: `apigw` alone already restores service under
 * BPA's `block-ingress` mode (today's incident), but the backend's own
 * egress — Bedrock, STS, Cognito, DynamoDB, ECR, CloudWatch Logs, SSM, and
 * the AWS Price List API — still goes out through the account's internet
 * gateway with no NAT Gateway in front of it (`lib/network-stack.ts`'s
 * `natGateways: 0`, ECS tasks in `PUBLIC` subnets with `assignPublicIp:
 * true`). That egress breaks too under BPA's `block-bidirectional` mode
 * (which blocks NAT Gateway traffic as well — a plain public-IP ENI with no
 * NAT in front of it fails even earlier, under `block-ingress` already; see
 * GitHub Issue for the real-machine finding behind that sentence), and
 * coupling its fix to `cloudfrontOrigin` would force every `apigw` adopter
 * into an ECS network change whether or not they need it today.
 *
 *   - `public`: ECS tasks in `PUBLIC` subnets, `assignPublicIp: true`, no VPC
 *     endpoints — today's pre-#352 behaviour, kept only for an operator who
 *     explicitly opts back into it. Works under no BPA mode at all except
 *     by accident (a direct internet-facing ENI's traffic is not on BPA's
 *     narrow "NAT Gateway / egress-only gateway" exemption list under
 *     `block-ingress`, and is blocked outright under `block-bidirectional`)
 *     — `iac/scripts/lib/cloudfront-origin.sh`'s VPC BPA pre-flight refuses
 *     a deploy that chooses it explicitly in an account/region where BPA is
 *     active, in either mode.
 *   - `isolated` (default, unset/empty, as of the fix for #352): ECS tasks
 *     move into the VPC's existing `PRIVATE_ISOLATED`
 *     subnets (the same ones the internal ALB already uses — no new subnet
 *     type), lose their public IPs, and the VPC gains interface endpoints
 *     for every AWS service the backend calls at runtime (Bedrock, STS,
 *     ECR, CloudWatch Logs, SSM, Secrets Manager, Price List) plus gateway
 *     endpoints for DynamoDB and S3. That traffic depends on neither an
 *     internet gateway nor a NAT Gateway, so it is unaffected by BPA in
 *     either mode. Cognito's IDP API is the one deliberate exception:
 *     confirmed on real hardware (`lib/network-stack.ts`'s
 *     `ecsEgressMode === 'isolated'` branch, `lib/cognito-stack.ts`) that
 *     Cognito refuses every `cognito-idp` call over PrivateLink once the
 *     pool has a Hosted UI domain — which this backend always creates — so
 *     that one service gets a NAT Gateway dedicated to it instead. Only
 *     the two backend code paths that call it (bootstrap-admin, login) are
 *     therefore unaffected by `block-ingress` but NOT by
 *     `block-bidirectional` even in `isolated` mode; everything else this
 *     backend does (every `/v1/messages`, `/openai/v1/responses` call, and
 *     its own egress to Bedrock/STS/DynamoDB/ECR/Logs) is unaffected by
 *     BPA in either mode, same as the rest of this bullet.
 */

export type EcsEgressMode = 'public' | 'isolated';

const ECS_EGRESS_MODES: readonly EcsEgressMode[] = ['public', 'isolated'];

export type Env = Record<string, string | undefined>;

/**
 * Resolve `STRATOCLAVE_ECS_EGRESS`. Trim, lowercase, empty-or-unset defaults
 * to `'isolated'` (the fix for #352; `'public'` is kept for an operator who
 * explicitly opts back into pre-#352 behaviour) — same convention as every
 * other env-driven mode this app resolves.
 */
export function resolveEcsEgressMode(env: Env): EcsEgressMode {
  const raw = (env.STRATOCLAVE_ECS_EGRESS || 'isolated').trim().toLowerCase();
  if (!ECS_EGRESS_MODES.includes(raw as EcsEgressMode)) {
    throw new Error(
      `STRATOCLAVE_ECS_EGRESS must be one of ${ECS_EGRESS_MODES.join(', ')} (got "${env.STRATOCLAVE_ECS_EGRESS}").`,
    );
  }
  return raw as EcsEgressMode;
}
