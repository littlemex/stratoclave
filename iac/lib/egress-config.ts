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
 *   - `isolated-expand`: PREPARES the `isolated` move for an EXISTING
 *     `public`-egress deployment without moving ECS's own placement yet —
 *     the egress half's own equivalent of
 *     `STRATOCLAVE_CLOUDFRONT_ORIGIN=vpc-expand`. ECS keeps running in the
 *     `Public` subnet group with a public IP; `lib/network-stack.ts`
 *     additionally builds the isolated subnet group's VPC endpoints
 *     (interface and gateway) and the narrower VPC-CIDR-only
 *     security-group rule the `isolated` bullet below describes — both
 *     purely additive, alongside the still-live `public`-mode resources.
 *     This is NOT fully inert, though: the interface endpoints are created
 *     with `privateDnsEnabled: true`, which changes DNS resolution for
 *     those AWS service hostnames VPC-WIDE the moment they exist, not only
 *     for isolated-placed resources — so the still-running, Public-placed
 *     ECS tasks' own AWS SDK calls start resolving through the endpoints
 *     too. That is safe by design here (the endpoint's ingress rule and
 *     the new narrow security-group rule are both keyed to
 *     `ecsSecurityGroup`'s identity, not to subnet placement, and the
 *     broad internet-egress rule below stays in place regardless — see the
 *     `isolated` bullet), but it is a live change to a running fleet, not
 *     "nothing happens until the next bullet." A FRESH deployment has no
 *     existing `public` state to prepare a move away from and may set
 *     `isolated` directly — see that bullet.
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
 *     `ecsPlacementIsolated` branch, `lib/cognito-stack.ts`) that
 *     Cognito refuses every `cognito-idp` call over PrivateLink once the
 *     pool has a Hosted UI domain — which this backend always creates — so
 *     that one service gets a NAT Gateway dedicated to it instead. Only
 *     the two backend code paths that call it (bootstrap-admin, login) are
 *     therefore unaffected by `block-ingress` but NOT by
 *     `block-bidirectional` even in `isolated` mode; everything else this
 *     backend does (every `/v1/messages`, `/openai/v1/responses` call, and
 *     its own egress to Bedrock/STS/DynamoDB/ECR/Logs) is unaffected by
 *     BPA in either mode, same as the rest of this bullet.
 *
 *     An EXISTING deployment currently on `public` is still steered
 *     through `isolated-expand` first rather than straight to `isolated`
 *     — but, as of this fix, NOT because the direct jump is unsafe.
 *     `ecsSecurityGroup`'s broad internet-egress rule
 *     (`lib/network-stack.ts`) is unconditional in EVERY `ecsEgressMode`,
 *     including `isolated` — it is never removed by this migration in
 *     either direction — specifically because an earlier version of this
 *     fix tied its removal to `ecsEgressMode === 'isolated'` and stranded
 *     the ENTIRE currently-running fleet: `NetworkStack`'s own update
 *     always finishes in full before `EcsStack`'s separate, later rolling
 *     update even starts, so removing the rule in the SAME deploy that
 *     flips ECS's placement cut off 100% of the fleet, not just
 *     stragglers, identical in effect to the direct jump this staging was
 *     supposed to make safer. `lib/network-stack.ts` also forces a
 *     permanent `exportValue` on the `Public` subnets' IDs once `isolated`
 *     is reached, so the direct jump is export-safe on that axis too (see
 *     `test/ecs-egress-migration.test.ts`). `isolated-expand` is kept as a
 *     RECOMMENDED verification step — prove the isolated subnet group's
 *     endpoints and narrow security-group rule actually work, with ECS
 *     still safely in `Public` placement, before trusting that placement
 *     move — not because any infrastructure fact requires it; see
 *     `scripts/lib/ecs-egress.sh`'s `eeg_migration_decision` (the guard
 *     `scripts/deploy-all.sh` runs before every deploy) for where that
 *     guard additionally lets the direct jump through anyway once VPC
 *     Block Public Access is confirmed active (there, the staged state
 *     itself is unreachable — see `scripts/deploy-all.sh`'s
 *     `check_vpc_bpa_compatibility` — and a live `public` fleet is already
 *     failing its own egress, so there is nothing healthy left to
 *     protect by staging). A FRESH deployment has no existing
 *     `public`-mode `FargateService` running at all and may set
 *     `isolated` directly, same as `vpc`/`apigw` may be set directly on a
 *     fresh deployment in `lib/entry-config.ts`.
 *
 *     The REVERSE jump, rolling an EXISTING `isolated` deployment directly
 *     back to `public`, is refused for the mirror-image reason, and this
 *     one IS a real safety requirement, not merely recommended: that
 *     single deploy would tear down the isolated subnet group's VPC
 *     endpoints, its narrow security-group rule, AND the Cognito-dedicated
 *     NAT Gateway (all built only while `ecsEgressMode` is `isolated-expand`
 *     or `isolated`) at the same instant `EcsStack`'s rolling update is
 *     still replacing tasks running RIGHT NOW in the `PrivateIsolated`
 *     subnet group — stranding essentially all of their egress, not just
 *     Cognito's, for the rest of that rollout. `isolated -> isolated-expand`
 *     first avoids this: it only moves ECS's placement back to `Public`,
 *     leaving the isolated subnet group's endpoints and rule untouched, so
 *     there is no still-isolated-placed task left for a later, separate
 *     `isolated-expand -> public` deploy to strand. That first step still
 *     has one narrower gap of its own — the Cognito NAT Gateway specifically,
 *     torn down ahead of the same rolling placement move — left documented
 *     (`docs/DEPLOYMENT.md`'s "Migrating ECS egress from public to isolated")
 *     rather than guarded, since it is Cognito-only, not nearly-all-egress.
 */

export type EcsEgressMode = 'public' | 'isolated-expand' | 'isolated';

const ECS_EGRESS_MODES: readonly EcsEgressMode[] = ['public', 'isolated-expand', 'isolated'];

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
