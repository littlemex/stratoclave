import * as cdk from 'aws-cdk-lib';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as cr from 'aws-cdk-lib/custom-resources';
import { Construct } from 'constructs';
import { applyCommonTags, paramPath, putStringParameter } from './_common';
import { hasCloudFrontLeg, hasPrivateLinkLeg, usesApiGatewayIngress } from './entry-config';
import type { CloudfrontOriginMode } from './entry-config';
import type { EcsEgressMode } from './egress-config';

/** Regions that host the AWS Price List API's `pricing.api` endpoint. */
const PRICE_LIST_API_REGIONS = ['us-east-1', 'eu-central-1', 'ap-south-1'];

export interface NetworkStackProps extends cdk.StackProps {
  /** Prefix applied to all resource names */
  prefix: string;

  /**
   * VPC CIDR block
   * @default '10.0.0.0/16'
   */
  vpcCidr?: string;

  /**
   * Number of AZs
   * @default 2
   */
  maxAzs?: number;

  /**
   * `STRATOCLAVE_ENTRY` mode. @default 'cloudfront'
   *
   * `'cloudfront'` is exactly today's stack: the ALB security group admits
   * only the CloudFront origin-facing prefix list on :80. `'private'` skips
   * that lookup and that ingress rule entirely — there is no CloudFront on
   * that path — and instead creates the internal NLB's security group
   * (`nlbSecurityGroup`) here, in the same stack that owns `albSecurityGroup`,
   * so the ALB's admission rule (from the NLB only, on :443) and the NLB's
   * egress rule (to the ALB only, on :443) are both ordinary same-stack L2
   * calls. `lib/private-link-stack.ts` only consumes `nlbSecurityGroup`
   * (to attach it to the NLB construct itself); it does not create or
   * modify any security group.
   *
   * `'both'`: BOTH blocks below run — the CloudFront prefix-list ingress on
   * :80 AND the NLB security group + its :443 ingress to `albSecurityGroup`
   * — because one ALB (`lib/alb-stack.ts`'s internal ALB, the only one this
   * mode ever builds) serves both CloudFront (via a VPC origin) and
   * PrivateLink (via the NLB) at once.
   */
  entryMode?: 'cloudfront' | 'private' | 'both';

  /**
   * `STRATOCLAVE_CLOUDFRONT_ORIGIN` (see `lib/entry-config.ts`). @default 'public'
   *
   * `'public'`: exactly today — one subnet group (`Public`). Any other value
   * adds a second group, `PrivateIsolated` (`ec2.SubnetType.PRIVATE_ISOLATED`,
   * `/24`, 2 AZs), for the internal ALB that `lib/alb-stack.ts` builds when a
   * CloudFront VPC origin is in play. Appended AFTER `Public` in
   * `subnetConfiguration` — CDK allocates CIDRs within the VPC's `/16` in
   * array order, and `Public` already has an explicit `cidrMask` (not
   * CDK-computed from a subnet count), so appending a group cannot move or
   * resize the two subnets already carved out for it. Proven by synth diff,
   * not merely asserted: see `test/network-stack-vpc-origin.test.ts`'s pinned
   * CIDR/logical-id case, which fails the moment that assumption stops
   * holding (e.g. if `Public` ever loses its explicit `cidrMask`).
   *
   * Refused in combination with `entryMode === 'private'` one layer up, in
   * `lib/entry-config.ts::resolveCloudfrontOriginConfig` — this stack never
   * receives both at once, but see the constructor for a same-stack assertion
   * of that invariant anyway (defence in depth, not the primary guard).
   */
  cloudfrontOrigin?: CloudfrontOriginMode;

  /**
   * `STRATOCLAVE_ECS_EGRESS` (see `lib/egress-config.ts`). @default 'isolated'
   *
   * `'public'`: kept only for an operator who opts back into it explicitly —
   * ECS tasks in the `Public` subnet group,
   * `assignPublicIp: true`, `ecsSecurityGroup` egressing to `0.0.0.0/0` on
   * :443/:53 directly. `'isolated'` moves ECS into the `PrivateIsolated`
   * subnet group (built regardless of `cloudfrontOrigin` whenever either
   * knob needs it — see `needsIsolatedSubnets` below) and adds interface
   * endpoints for every AWS service the backend calls at runtime, plus
   * gateway endpoints for DynamoDB and S3. `ecsSecurityGroup`'s own egress
   * narrows from "anywhere on :443/:53" to "this VPC's CIDR only" in that
   * mode — the endpoints' own security group is what actually gates which
   * AWS APIs are reachable, so this is strictly tighter than today's rule,
   * not merely differently-shaped.
   */
  ecsEgressMode?: EcsEgressMode;
}

/**
 * MVP Network Stack
 *
 * - Public Subnets in 2 AZs only. No private subnets or NAT Gateway.
 * - ECS Fargate placed directly in the Public Subnet (`assignPublicIp=ENABLED`)
 * - With RDS/Redis removed, internal VPC traffic is a single ALB → ECS path
 */
export class NetworkStack extends cdk.Stack {
  public readonly vpc: ec2.Vpc;
  /**
   * The public-facing-by-DNS ALB's security group — `public`/`vpc-expand`/
   * `vpc-switch`/`vpc-contract`'s public ALB (CloudFront's `ALBOrigin`), or
   * `private`'s one ALB (there is no public/CloudFront concept on that path
   * at all; this is simply "the one ALB this stack built" there, same as
   * before `internalAlbSecurityGroup` existed). Never shared with the
   * internal ALB's own security group below — see that field's doc for why
   * (round-1 implementation review, Sol's blocker on a shared SG).
   */
  public readonly albSecurityGroup: ec2.SecurityGroup;
  public readonly ecsSecurityGroup: ec2.SecurityGroup;
  /**
   * The internal, VPC-origin-serving ALB's OWN security group — created
   * whenever that ALB exists at all (`cloudfrontOrigin !== 'public'`:
   * `vpc-expand`/`vpc-switch`/`vpc-contract`/`vpc`, which includes every
   * `entryMode: 'both'` deployment, since `both` always forces
   * `cloudfrontOrigin: 'vpc'`).
   *
   * Deliberately a SEPARATE security group from `albSecurityGroup`, not a
   * second ALB attached to the same one. Round-1 implementation review
   * (both Fable's and Sol's): sharing one SG between the public and
   * internal ALB during `vpc-expand`/`vpc-switch`/`vpc-contract` meant the
   * internal ALB carried whatever the public one needed and vice versa, and
   * — the sharper problem — there was no way to delete the public ALB's
   * admission rule when the public ALB itself goes away at the final `vpc`
   * step without ALSO touching the internal ALB's own rule, because they
   * were the same rule on the same group. Two groups means the public one's
   * SG (and its rule) is deleted alongside the public ALB with nothing left
   * over to reason about on the internal ALB's side.
   *
   * Admits the SAME CloudFront origin-facing prefix list on :80 that
   * `albSecurityGroup` admits for the public ALB — this is intentional, not
   * a leftover: AWS's "Restrict access with VPC origins" guide, Option 1,
   * documents the origin-facing managed prefix list as an explicitly
   * supported source for a VPC origin's own target (confirmed against that
   * page on 2026-11-15). The ALTERNATIVE AWS documents — the VPC-origin
   * SERVICE's own managed security group (commonly referred to by a name
   * like `CloudFront-VPCOrigins-Service-SG`) — was considered and rejected
   * for THIS codebase specifically: that SG is created by AWS only once the
   * `AWS::CloudFront::VpcOrigin` resource itself exists, which is a runtime,
   * not a synth-time, dependency this stack has no way to resolve before
   * `lib/frontend-stack.ts` creates the VPC origin in a later stack — and
   * the internal ALB has no public address of its own at all, so admitting
   * the origin-facing prefix list here is not the public-internet-shaped
   * risk it would be on an internet-facing ALB; it only ever matters for
   * traffic that already has to traverse AWS's own backbone to reach a
   * private IP with no route from the internet in the first place.
   *
   * Also admits the internal NLB's :443 rule under `entryMode: 'both'` —
   * see the `hasPrivateLinkLeg` block below. `private` mode never creates
   * this group at all (`cloudfrontOrigin` is refused as anything but
   * `'public'` on that path — see `lib/entry-config.ts`), so its one ALB's
   * NLB rule stays on `albSecurityGroup`, unchanged from before this field
   * existed.
   */
  public readonly internalAlbSecurityGroup?: ec2.SecurityGroup;
  /** Only created when `entryMode === 'private'` or `'both'`. */
  public readonly nlbSecurityGroup?: ec2.SecurityGroup;
  /**
   * The security group of the internal NLB that `lib/api-gateway-ingress-stack.ts`
   * puts behind an API Gateway VPC Link — only created when `cloudfrontOrigin
   * === 'apigw'` (`usesApiGatewayIngress`). Same shape as `nlbSecurityGroup`
   * above (egress to the internal ALB only, on :80 — this NLB forwards to
   * the internal ALB's plain HTTP listener, the same one `vpc` mode's
   * CloudFront VPC origin already talks to, not the HTTPS one `'both'`
   * mode's PrivateLink NLB uses), kept as its own field rather than reusing
   * `nlbSecurityGroup` because the two NLBs serve different entry modes
   * (`apigw` is a `cloudfrontOrigin` value under `entryMode: 'cloudfront'`;
   * `nlbSecurityGroup` only exists under `entryMode: 'private'`/`'both'`)
   * and are never both present in the same deployment today, but keeping
   * them separate means adding the `both`-equivalent combination later (API
   * Gateway ingress alongside a PrivateLink publication) does not require
   * re-deciding which NLB a security group belongs to.
   */
  public readonly apiGatewayNlbSecurityGroup?: ec2.SecurityGroup;
  /**
   * Where `lib/ecs-stack.ts`'s `FargateService` runs and whether it gets a
   * public IP — resolved here (not re-derived in `bin/iac.ts` or
   * `ecs-stack.ts`) so the ONE place that decides whether the isolated
   * subnets and the VPC endpoints below exist is also the place that hands
   * out the matching subnet selection, with no way for the two to disagree.
   * `{ subnetType: PUBLIC }` under `ecsEgressMode: 'public'` (today,
   * unchanged); `{ subnetType: PRIVATE_ISOLATED }` under `'isolated'`.
   */
  public readonly ecsVpcSubnets: ec2.SubnetSelection;
  /** `true` under `ecsEgressMode: 'isolated'` — `lib/ecs-stack.ts` reads this to decide `assignPublicIp`. */
  public readonly ecsAssignPublicIp: boolean;

  constructor(scope: Construct, id: string, props: NetworkStackProps) {
    super(scope, id, props);

    const entryMode = props.entryMode ?? 'cloudfront';
    const cloudfrontOrigin = props.cloudfrontOrigin ?? 'public';
    const ecsEgressMode = props.ecsEgressMode ?? 'public';
    if (cloudfrontOrigin !== 'public' && entryMode === 'private') {
      // Primary guard is `resolveCloudfrontOriginConfig` in lib/entry-config.ts,
      // which runs before any stack is constructed. This throw only fires if a
      // future caller constructs NetworkStack directly with both set, bypassing
      // that guard — the same "fail loudly here too" posture as the
      // `albStack.httpsListener`/`networkStack.nlbSecurityGroup` assertions in
      // bin/iac.ts.
      throw new Error(
        `NetworkStack: cloudfrontOrigin ("${cloudfrontOrigin}") has no effect when ` +
          'entryMode is "private" — there is no CloudFront distribution on that path ' +
          'for a VPC origin to belong to. This should have been refused already by ' +
          'lib/entry-config.ts::resolveCloudfrontOriginConfig.',
      );
    }
    // Any `cloudfrontOrigin` other than 'public' needs the internal ALB's
    // isolated subnets (lib/alb-stack.ts). All three non-public values need
    // them (vpc-expand/vpc-switch build the internal ALB alongside the public
    // one; vpc builds only the internal one) — see entry-config.ts's doc for
    // why there is no fourth, "no isolated subnets but still vpc" state.
    // `ecsEgressMode !== 'public'` (not `=== 'isolated'`): `isolated-expand`
    // (lib/egress-config.ts) pre-builds this same subnet group and its VPC
    // endpoints one deploy before ECS actually moves into it — see
    // `buildsIsolatedEgressInfra` below for why that split exists.
    const needsIsolatedSubnets = cloudfrontOrigin !== 'public' || ecsEgressMode !== 'public';
    // `apigw` (API Gateway VPC Link ingress, see lib/entry-config.ts) never
    // puts CloudFront in front of the internal ALB directly — CloudFront's
    // origin is the REST API's own regional domain, which reaches the ALB
    // through `lib/api-gateway-ingress-stack.ts`'s NLB instead. So, unlike
    // every other non-`public` value, `apigw` must NOT get the CloudFront
    // origin-facing-prefix-list rule on `internalAlbSecurityGroup` below
    // (that rule would describe a network path that does not exist on this
    // mode, which is exactly the kind of stale rule `needsPublicAlbSg` was
    // introduced to stop having — see its own doc a few lines down).
    const apiGatewayIngress = usesApiGatewayIngress(cloudfrontOrigin);
    // Whether `albSecurityGroup` has a live, public ALB actually attached
    // to it at all — hoisted here (not just computed inline where the
    // CloudFront-prefix-list rule is added below) because
    // `ecsSecurityGroup`'s own ingress rule, further down, needs the same
    // fact: ECS must admit from whichever security group the ALB that is
    // ACTUALLY live is a member of, not unconditionally from
    // `albSecurityGroup` regardless of mode (round-1 implementation
    // review's EC2 test run caught this: under the default `vpc` mode,
    // `albSecurityGroup` has no ALB attached to it at all, so admitting
    // ECS traffic FROM it is a stale, inert rule, and the one that matters
    // — from `internalAlbSecurityGroup`, the live ALB's actual group — was
    // missing from this file's own explicit wiring, left to depend
    // entirely on whatever CDK's `attachToApplicationTargetGroup` adds on
    // its own via the service's `connections` object instead of being
    // stated here alongside every other rule in this stack).
    const needsPublicAlbSg = cloudfrontOrigin !== 'vpc' && !apiGatewayIngress;

    this.vpc = new ec2.Vpc(this, 'Vpc', {
      vpcName: `${props.prefix}-vpc`,
      ipAddresses: ec2.IpAddresses.cidr(props.vpcCidr || '10.0.0.0/16'),
      maxAzs: props.maxAzs || 2,
      natGateways: 0,
      subnetConfiguration: [
        {
          name: 'Public',
          subnetType: ec2.SubnetType.PUBLIC,
          cidrMask: 24,
        },
        // Appended, not prepended: see this prop's doc on why that keeps the
        // two `Public` subnets' CIDRs and logical ids unchanged for every
        // deployment that was on `cloudfrontOrigin: 'public'` before this
        // existed. Only materialised when actually needed, so a `public`
        // deployment's VPC template is byte-identical to before this feature.
        ...(needsIsolatedSubnets
          ? [
              {
                name: 'PrivateIsolated',
                subnetType: ec2.SubnetType.PRIVATE_ISOLATED,
                cidrMask: 24,
              },
            ]
          : []),
      ],
      enableDnsHostnames: true,
      enableDnsSupport: true,
    });

    // VPC Flow Logs (P2): ALL traffic to CloudWatch, 30-day retention.
    // Needed for forensics / DDoS investigation and to satisfy cdk-nag.
    const flowLogsGroup = new logs.LogGroup(this, 'VpcFlowLogsGroup', {
      logGroupName: `/aws/vpc/${props.prefix}-flow-logs`,
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
    this.vpc.addFlowLog('VpcFlowLogs', {
      destination: ec2.FlowLogDestination.toCloudWatchLogs(flowLogsGroup),
      trafficType: ec2.FlowLogTrafficType.ALL,
    });

    this.albSecurityGroup = new ec2.SecurityGroup(this, 'AlbSecurityGroup', {
      vpc: this.vpc,
      securityGroupName: `${props.prefix}-alb-sg`,
      description: `Security group for ${props.prefix} ALB`,
      allowAllOutbound: true,
    });

    // The internal, VPC-origin-serving ALB's OWN security group — see that
    // field's doc for why it is separate from `albSecurityGroup` rather
    // than the same group shared across both ALBs. Created whenever that
    // ALB itself exists (`needsIsolatedSubnets`, computed above from the
    // same `cloudfrontOrigin !== 'public'` condition — the internal ALB
    // and its own isolated subnets always exist together).
    if (needsIsolatedSubnets) {
      this.internalAlbSecurityGroup = new ec2.SecurityGroup(this, 'InternalAlbSecurityGroup', {
        vpc: this.vpc,
        securityGroupName: `${props.prefix}-internal-alb-sg`,
        description: `Security group for ${props.prefix} internal (VPC-origin) ALB`,
        allowAllOutbound: true,
      });
    }

    // P1-2c: the ALB serving CloudFront (public or internal, see above)
    // only serves CloudFront. Restrict inbound 80 to the AWS managed prefix
    // list for CloudFront origin-facing IPs, so a direct ALB-DNS/VPC-origin
    // probe fails at the L4 boundary. CDK does not expose a first-class
    // lookup for managed prefix lists, so we resolve the ID at deploy time
    // with an AwsCustomResource (EC2 DescribeManagedPrefixLists), ONCE,
    // reused for whichever of the two ALB security groups above need the
    // rule in this deployment's mode.
    //
    // `entryMode === 'private'` (STRATOCLAVE_ENTRY=private) skips this whole
    // block: there is no CloudFront distribution on that path, so there is
    // nothing to admit from it, and the custom resource's own IAM policy
    // (ANY_RESOURCE describeManagedPrefixLists) would be dead weight on a
    // deployment that never uses it. The private-mode branch below is what
    // adds its one ingress rule for that mode instead (from the internal
    // NLB's security group, on :443, onto `albSecurityGroup` directly —
    // `private` never creates `internalAlbSecurityGroup` at all).
    // `entryMode` is resolved once, above, before the VPC is even
    // constructed — see this prop's doc for the `'both'` case, where BOTH
    // this block and the one below it run, both against
    // `internalAlbSecurityGroup`.
    if (hasCloudFrontLeg(entryMode)) {
      const cloudFrontPrefixListLookup = new cr.AwsCustomResource(
        this,
        'CloudFrontOriginFacingPrefixListLookup',
        {
          onUpdate: {
            service: 'EC2',
            action: 'describeManagedPrefixLists',
            parameters: {
              Filters: [
                {
                  Name: 'prefix-list-name',
                  Values: ['com.amazonaws.global.cloudfront.origin-facing'],
                },
              ],
            },
            physicalResourceId: cr.PhysicalResourceId.of(
              'cloudfront-origin-facing-prefix-list',
            ),
          },
          policy: cr.AwsCustomResourcePolicy.fromSdkCalls({
            resources: cr.AwsCustomResourcePolicy.ANY_RESOURCE,
          }),
        },
      );
      const cloudFrontPrefixListId = cloudFrontPrefixListLookup.getResponseField(
        'PrefixLists.0.PrefixListId',
      );

      // CloudFront origin-facing prefix list contains ~50+ IP ranges. Each
      // prefix-list ingress expands into one rule per CIDR at enforcement
      // time and counts against the "Inbound or outbound rules per security
      // group" quota (default 60). We only need port 80: the FrontendStack
      // distribution talks to the ALB origin (by DNS name, or through the
      // VPC origin) with HTTP only, so a :443 ingress would never be used.
      // Keeping it would double the rule count per group and blow past the
      // SG quota.
      //
      // `needsPublicAlbSg` (true for `public`/`vpc-expand`/`vpc-switch`/
      // `vpc-contract` — every state up to and including the one where
      // `lib/alb-stack.ts` still builds the public ALB) gates whether
      // `albSecurityGroup` gets the rule at all: by the final `vpc` step
      // there is no public ALB for it to admit traffic to, and the rule
      // would contradict this deployment's own documented "no public ALB
      // endpoint" boundary if it stayed. `cloudfrontOrigin === 'vpc'` is
      // the one state this excludes; `entryMode === 'both'` always forces
      // `cloudfrontOrigin: 'vpc'`, so `both` never reaches this branch
      // either — its CloudFront admission lives only on
      // `internalAlbSecurityGroup` below.
      if (needsPublicAlbSg) {
        this.albSecurityGroup.addIngressRule(
          ec2.Peer.prefixList(cloudFrontPrefixListId),
          ec2.Port.tcp(80),
          'Allow HTTP from CloudFront edge locations only',
        );
      }
      // The internal ALB's own rule, on its own group, whenever that ALB
      // exists in a CloudFront-entry deployment (every non-`public`
      // `cloudfrontOrigin`, including `both`, which is always `vpc`). This
      // is the SAME source as the public ALB's rule above — see
      // `internalAlbSecurityGroup`'s field doc for why the origin-facing
      // prefix list is accepted here even though this ALB has no public
      // address of its own.
      // `!apiGatewayIngress`: under `apigw`, CloudFront never reaches the
      // internal ALB directly at all (its origin is the REST API's regional
      // domain — see `usesApiGatewayIngress`'s doc and the NLB security
      // group block below) — admitting the origin-facing prefix list here
      // too would be a rule describing a network path that does not exist
      // on this mode.
      if (this.internalAlbSecurityGroup && !apiGatewayIngress) {
        this.internalAlbSecurityGroup.addIngressRule(
          ec2.Peer.prefixList(cloudFrontPrefixListId),
          ec2.Port.tcp(80),
          'Allow HTTP from CloudFront edge locations only (VPC origin)',
        );
      }
    }
    if (hasPrivateLinkLeg(entryMode)) {
      // The internal NLB's security group, created here (not in
      // lib/private-link-stack.ts) so that both of the rules it needs can
      // be ordinary same-stack L2 calls: `addIngressRule` and
      // `addEgressRule` always scope the new `CfnSecurityGroupIngress` /
      // `CfnSecurityGroupEgress` resource to the security group's OWN
      // stack, and both ALB security groups already live here. Creating
      // the NLB's security group in PrivateLinkStack instead and then
      // calling `<alb security group>.addIngressRule(nlbSg, ...)` from
      // there would have put the new ingress resource back in THIS stack
      // while it referenced an id that lives in PrivateLinkStack — and
      // PrivateLinkStack already depends on this stack (via AlbStack), so
      // that is a dependency cycle `cdk synth` refuses outright.
      //
      // No ingress rules of its own: PrivateLink traffic is evaluated
      // against the endpoint service's own acceptance + allowed-principals
      // gate instead (see `enforceSecurityGroupInboundRulesOnPrivateLinkTraffic:
      // false` on the NLB construct in private-link-stack.ts), and nothing
      // else in this VPC is meant to reach the NLB.
      this.nlbSecurityGroup = new ec2.SecurityGroup(this, 'NlbSecurityGroup', {
        vpc: this.vpc,
        securityGroupName: `${props.prefix}-nlb-sg`,
        description: `Security group for ${props.prefix} internal NLB (PrivateLink publication)`,
        allowAllOutbound: false,
      });
      // `entryMode === 'both'` always forces `cloudfrontOrigin: 'vpc'`
      // (`lib/entry-config.ts`), so `internalAlbSecurityGroup` always
      // exists by the time this runs in that mode — the shared ALB's own
      // group is what admits the NLB in `both`. `entryMode === 'private'`
      // never creates `internalAlbSecurityGroup` at all (that mode refuses
      // every `cloudfrontOrigin` but `'public'`); its one ALB's admission
      // rule stays on `albSecurityGroup`, exactly as before this field
      // existed — zero template diff for every `private` deployment.
      const nlbTargetSg = this.internalAlbSecurityGroup ?? this.albSecurityGroup;
      // The only traffic this NLB ever originates is forwarding to, and
      // health-checking, its one target — the internal ALB on :443 — so
      // egress is scoped to exactly that, not left open to the whole
      // internet from inside the gateway's own VPC.
      this.nlbSecurityGroup.addEgressRule(
        nlbTargetSg,
        ec2.Port.tcp(443),
        'Allow HTTPS to the internal ALB only (forwarding and health checks)',
      );
      // The ALB admits only this NLB — never the internet, and never
      // "anyone in the VPC".
      nlbTargetSg.addIngressRule(
        this.nlbSecurityGroup,
        ec2.Port.tcp(443),
        'Allow HTTPS from the internal NLB (PrivateLink publication) only',
      );
    }

    // `apigw` (see `usesApiGatewayIngress`'s doc above): the internal ALB's
    // ONLY admission rule is this NLB, on the plain HTTP :80 listener — the
    // same listener `vpc` mode's CloudFront VPC origin would otherwise have
    // talked to. API Gateway's VPC Link ENIs reach this NLB through
    // PrivateLink; nothing in this VPC (and nothing on the public internet)
    // has any other route to it.
    if (apiGatewayIngress) {
      if (!this.internalAlbSecurityGroup) {
        // Unreachable: `apiGatewayIngress` implies `cloudfrontOrigin ===
        // 'apigw'`, which implies `needsIsolatedSubnets` above, which is
        // exactly what gates `internalAlbSecurityGroup`'s construction.
        // Asserted anyway so a future refactor that decouples the two
        // conditions fails loudly here instead of constructing this block
        // against `undefined`.
        throw new Error(
          'NetworkStack: cloudfrontOrigin "apigw" requires internalAlbSecurityGroup to exist ' +
            '(it should have been built above, alongside the internal ALB\'s own isolated subnets).',
        );
      }
      this.apiGatewayNlbSecurityGroup = new ec2.SecurityGroup(this, 'ApiGatewayNlbSecurityGroup', {
        vpc: this.vpc,
        securityGroupName: `${props.prefix}-apigw-nlb-sg`,
        description: `Security group for ${props.prefix} internal NLB (API Gateway VPC Link ingress)`,
        allowAllOutbound: false,
      });
      // No ingress rule here on purpose. The first attempt at this fix
      // added one admitting this VPC's CIDR on :80 — plausible, but
      // confirmed on real hardware (scbpav1, 2026-12-22) to change
      // nothing: every request still failed with a 504 "Network error
      // communicating with endpoint". `lib/api-gateway-ingress-stack.ts`
      // passes this SG as the NLB's `securityGroups`, which by default
      // also enforces it on PrivateLink traffic — and a classic (v1) REST
      // API VpcLink's traffic arrives as PrivateLink traffic whose actual
      // client IP (per AWS's own ELB doc on NLB security groups) is not
      // discoverable or allowlistable by this stack. The real fix is
      // `enforceSecurityGroupInboundRulesOnPrivateLinkTraffic: false` on
      // that NLB (see its own comment), which makes this SG irrelevant to
      // PrivateLink traffic entirely — admission for this path is the
      // internal ALB's own security group, below.
      this.apiGatewayNlbSecurityGroup.addEgressRule(
        this.internalAlbSecurityGroup,
        ec2.Port.tcp(80),
        'Allow HTTP to the internal ALB only (forwarding and health checks)',
      );
      this.internalAlbSecurityGroup.addIngressRule(
        this.apiGatewayNlbSecurityGroup,
        ec2.Port.tcp(80),
        'Allow HTTP from the internal NLB (API Gateway VPC Link ingress) only',
      );
    }

    // P0-9 (2026-04 security review): the ECS task SG used to allow all
    // outbound traffic. Combined with `assignPublicIp: ENABLED` that
    // meant a backend RCE could establish arbitrary egress connections
    // — C2, data exfil, crypto-mining, or pivot into other tenants'
    // services on the public internet. We narrow outbound to only the
    // traffic the runtime actually needs:
    //
    //   * TCP/443  — every AWS SDK call (Bedrock / STS / Cognito /
    //                DynamoDB / ECR / CloudWatch Logs / SSM) is HTTPS.
    //   * UDP/53   — Route 53 Resolver for AWS endpoint DNS.
    //
    // Under `ecsEgressMode: 'public'` (default, unchanged) this is still as
    // far as it goes: `Peer.anyIpv4()`, because the task has a public IP and
    // no NAT Gateway in front of it (`natGateways: 0` above) — the ONLY way
    // its own egress reaches Bedrock etc. at all is a direct route to the
    // account's internet gateway, which is also exactly why this mode does
    // not survive VPC Block Public Access (see `lib/egress-config.ts`).
    this.ecsSecurityGroup = new ec2.SecurityGroup(this, 'EcsSecurityGroup', {
      vpc: this.vpc,
      securityGroupName: `${props.prefix}-ecs-sg`,
      description: `Security group for ${props.prefix} ECS Fargate tasks`,
      allowAllOutbound: false,
    });
    // `isolated-expand` -> `isolated` (`lib/egress-config.ts`) is the egress
    // half's own 2-phase migration, same reason `STRATOCLAVE_CLOUDFRONT_ORIGIN`
    // has `vpc-expand`/`vpc-switch`/`vpc-contract`: an EXISTING deployment is
    // STRONGLY discouraged from jumping from `public` straight to `isolated`
    // in one deploy. The mechanism differs from the ALB one because there is
    // nothing here for CloudFront to "retarget" — ECS has exactly one
    // `FargateService`, which can only be placed in one subnet group at a
    // time, not registered with two in parallel the way an ALB target group
    // can be. So the split is between PREPARING the isolated path (additive
    // only — new subnets, new VPC endpoints, a new, narrower security-group
    // rule, all alongside the unchanged `public`-mode resources) and
    // actually MOVING the running service into it:
    //
    //   * `buildsIsolatedEgressInfra` (`isolated-expand` AND `isolated`):
    //     build the isolated subnet group's VPC endpoints and the narrow
    //     VPC-CIDR-only security-group rule that lets something in those
    //     subnets reach them. Nothing already-running is TAKEN AWAY in
    //     either state, but it is not perfectly inert either: every
    //     interface endpoint below has `privateDnsEnabled: true`, which
    //     changes DNS resolution for the AWS service hostnames it covers
    //     VPC-WIDE — including for ECS tasks still running in the `Public`
    //     subnet group under `isolated-expand`. This is safe BY DESIGN, not
    //     by luck: the narrow egress rule and the endpoint's own ingress
    //     rule are both keyed off `this.ecsSecurityGroup` itself (not off
    //     subnet/placement), so a `Public`-placed task picks up the SAME
    //     permission to reach the endpoint that an `isolated`-placed one
    //     has, and transparently starts routing those calls through it —
    //     but it is a real, live traffic-path change for currently-running
    //     tasks, not a no-op, and docs/comments must not claim otherwise.
    //   * `ecsPlacementIsolated` (`isolated` only): actually move
    //     `ecsVpcSubnets`/`ecsAssignPublicIp` (below) off the `Public`
    //     subnet group and onto `PrivateIsolated`, and build the
    //     Cognito-only NAT Gateway path those tasks will need once they
    //     have no public IP left. This does NOT remove the broad
    //     `Peer.anyIpv4()` egress rule below (see `addEgressRule` calls
    //     right after this comment block) — an earlier version of this PR
    //     tied that removal to `ecsPlacementIsolated` too, on the theory
    //     that `isolated-expand` run first would bound the resulting
    //     availability gap to a single, already-isolated-placed rollout.
    //     That reasoning was WRONG: `NetworkStack`'s own stack update
    //     (which is where the rule lives) always completes, in full,
    //     BEFORE `EcsStack`'s rolling deployment (which is what actually
    //     moves tasks off the `Public` subnet group) even BEGINS — they
    //     are different stacks, and `cdk deploy --all` applies a producer
    //     stack's update to completion before its consumer's starts. So
    //     removing the rule in the SAME deploy that flips
    //     `ecsPlacementIsolated` would strand EVERY task still running in
    //     the `Public` subnet group at that instant (which, right after
    //     `NetworkStack` finishes and right before `EcsStack` even starts,
    //     is ALL of them, not just a few stragglers) — identical exposure
    //     whether or not `isolated-expand` ran first, since the rule's
    //     removal and the placement move were gated by the exact same
    //     flag either way. Fixed by never removing the rule through this
    //     migration machinery at all: it is harmless dead weight for an
    //     `isolated`-placed task (the `PrivateIsolated` subnet group has no
    //     route to an internet gateway or a general-purpose NAT Gateway
    //     for the rule to act on in the first place — only the VPC
    //     endpoints and Cognito's own dedicated NAT Gateway below actually
    //     carry traffic for those tasks), and it remains load-bearing for
    //     any task still running in the `Public` subnet group, including
    //     during a `isolated -> public`/`isolated-expand` ROLLBACK, not
    //     just the forward migration. An operator who wants it gone for
    //     defense-in-depth, once 100% of tasks are confirmed running with
    //     no public IP, removes it as a separate, deliberate follow-up —
    //     this migration's own guard (`scripts/lib/ecs-egress.sh`'s
    //     `eeg_migration_decision`) still recommends `isolated-expand`
    //     first before `isolated`, but now as a verification step (confirm
    //     the new endpoint path actually carries real traffic before also
    //     giving up the `Public`-subnet fallback by moving placement), not
    //     because the direct jump is itself unsafe — see that file's doc
    //     comment for the full, corrected reasoning and
    //     `test/ecs-egress-migration.test.ts` for the real `cdk synth`
    //     proof that every transition between these three states, in
    //     either direction, is safe from the CloudFormation
    //     cross-stack-export deadlock this PR's forced `this.exportValue`
    //     calls near the end of this constructor exist to rule out (a
    //     SEPARATE concern from the availability reasoning above — see
    //     those calls' own comment).
    const buildsIsolatedEgressInfra = ecsEgressMode !== 'public';
    const ecsPlacementIsolated = ecsEgressMode === 'isolated';
    if (buildsIsolatedEgressInfra) {
      // `isolated-expand`/`isolated` (`lib/egress-config.ts`): almost all of ECS's own
      // egress never reaches an internet gateway or a NAT Gateway at all —
      // every AWS API call this backend makes at runtime except Cognito's
      // goes to an interface VPC endpoint (or, for DynamoDB/S3, a gateway
      // endpoint) inside this same VPC, over ordinary intra-VPC routing.
      // Narrower than the `'public'` rule above (THIS VPC's CIDR, not the
      // whole internet) for that traffic — a strict tightening, not just a
      // different shape, which is why this branch does not also need its
      // own P0-9-style security writeup for those services: the
      // endpoints' own security group (`vpcEndpointSecurityGroup` below)
      // is the thing that actually decides which AWS APIs are reachable,
      // and it admits only this SG. Cognito is the one exception, further
      // down this branch, with its own NAT Gateway and its own rule.
      this.ecsSecurityGroup.addEgressRule(
        ec2.Peer.ipv4(this.vpc.vpcCidrBlock),
        ec2.Port.tcp(443),
        'HTTPS to in-VPC interface endpoints only (Bedrock, STS, ECR, CloudWatch, SSM, Secrets Manager, Price List). Cognito has its own rule below, it is not reachable this way',
      );
      this.ecsSecurityGroup.addEgressRule(
        ec2.Peer.ipv4(this.vpc.vpcCidrBlock),
        ec2.Port.udp(53),
        'DNS resolution (Route 53 Resolver, in-VPC only)',
      );

      const vpcEndpointSecurityGroup = new ec2.SecurityGroup(this, 'VpcEndpointSecurityGroup', {
        vpc: this.vpc,
        securityGroupName: `${props.prefix}-vpce-sg`,
        description: `Security group for ${props.prefix} interface VPC endpoints (ecsEgressMode: isolated)`,
        allowAllOutbound: false,
      });
      vpcEndpointSecurityGroup.addIngressRule(
        this.ecsSecurityGroup,
        ec2.Port.tcp(443),
        'Allow HTTPS from ECS tasks only',
      );

      // Interface endpoints for every AWS service the backend's boto3
      // clients call at runtime (read off the actual `boto3.client(...)`
      // call sites, not guessed from the service's name) — `ssmmessages`/
      // `ec2messages` are included alongside `ssm` for parity with
      // `enableExecuteCommand: true` (lib/ecs-stack.ts), which needs all
      // three to open an `ecs execute-command` session without the
      // internet gateway either; harmless (and unused) when that flag is
      // off. `pricing.api` exists in a few regions only, and creating it
      // elsewhere fails the whole stack, so it is added just below.
      // `cognito-idp` is deliberately NOT in this map. Confirmed on real
      // hardware (`scbpav1`, 2026-12-22): once a user pool has ANY Hosted
      // UI domain attached — which `lib/cognito-stack.ts` always creates,
      // every entry mode, because `/.well-known/stratoclave-config` needs
      // `COGNITO_DOMAIN` unconditionally — Cognito refuses EVERY
      // `cognito-idp` API call made through that pool's own interface VPC
      // endpoint, admin and non-admin alike, with `InvalidParameterException:
      // PrivateLink access is disabled for the user pool that has
      // ManagedLogin configured`. Neither the pool's `featurePlan` nor the
      // domain's `managedLoginVersion` changes this (both tried, both ruled
      // out — see `lib/cognito-stack.ts`'s comment on `addDomain`). An
      // interface endpoint for this service would therefore be a resource
      // that exists only to fail every call sent through it. Cognito's own
      // traffic gets a dedicated NAT Gateway path below instead.
      const interfaceServices: Record<string, ec2.InterfaceVpcEndpointAwsService> = {
        BedrockRuntime: ec2.InterfaceVpcEndpointAwsService.BEDROCK_RUNTIME,
        Bedrock: ec2.InterfaceVpcEndpointAwsService.BEDROCK,
        Sts: ec2.InterfaceVpcEndpointAwsService.STS,
        EcrApi: ec2.InterfaceVpcEndpointAwsService.ECR,
        EcrDkr: ec2.InterfaceVpcEndpointAwsService.ECR_DOCKER,
        Logs: ec2.InterfaceVpcEndpointAwsService.CLOUDWATCH_LOGS,
        Ssm: ec2.InterfaceVpcEndpointAwsService.SSM,
        SsmMessages: ec2.InterfaceVpcEndpointAwsService.SSM_MESSAGES,
        Ec2Messages: ec2.InterfaceVpcEndpointAwsService.EC2_MESSAGES,
        SecretsManager: ec2.InterfaceVpcEndpointAwsService.SECRETS_MANAGER,
      };
      const endpointRegion = cdk.Stack.of(this).region;
      if (cdk.Token.isUnresolved(endpointRegion) || PRICE_LIST_API_REGIONS.includes(endpointRegion)) {
        interfaceServices.PricingApi = new ec2.InterfaceVpcEndpointAwsService('pricing.api');
      }
      for (const [id, service] of Object.entries(interfaceServices)) {
        this.vpc.addInterfaceEndpoint(`${id}Endpoint`, {
          service,
          subnets: { subnetType: ec2.SubnetType.PRIVATE_ISOLATED },
          securityGroups: [vpcEndpointSecurityGroup],
          privateDnsEnabled: true,
          // `open` defaults to true, which makes `InterfaceVpcEndpoint`
          // itself add its own ingress rule admitting the WHOLE VPC CIDR on
          // the endpoint's port — silently widening the boundary past the
          // `vpcEndpointSecurityGroup.addIngressRule(this.ecsSecurityGroup,
          // ...)` rule above, to "anything else that ever lands in this VPC"
          // rather than "only the ECS task security group". `open: false`
          // is what actually makes the comment above this block true.
          open: false,
        });
      }
      // Gateway endpoints (no ENI, no security group of their own, never
      // affected by VPC Block Public Access by the same "does not pass
      // through an internet gateway" reasoning as the interface endpoints
      // above). S3 is needed alongside the ECR interface endpoints above:
      // ECR's `dkr`/`api` endpoints only resolve the image manifest — the
      // actual layer blobs are served from AWS-owned S3 objects, which is
      // documented AWS behaviour, not an extra feature this stack is
      // choosing to add.
      this.vpc.addGatewayEndpoint('DynamoDbEndpoint', {
        service: ec2.GatewayVpcEndpointAwsService.DYNAMODB,
        subnets: [{ subnetType: ec2.SubnetType.PRIVATE_ISOLATED }],
      });
      this.vpc.addGatewayEndpoint('S3Endpoint', {
        service: ec2.GatewayVpcEndpointAwsService.S3,
        subnets: [{ subnetType: ec2.SubnetType.PRIVATE_ISOLATED }],
      });

      // A gateway endpoint only ADDS A ROUTE for the destination prefix
      // list — it does not grant anything past `ecsSecurityGroup`'s own
      // egress rules, which still evaluate the packet's real destination
      // (an AWS-owned public IP in that prefix list, never a `10.0.0.0/16`
      // address). The broad "HTTPS to in-VPC interface endpoints only"
      // rule above is scoped to this VPC's own CIDR and therefore does NOT
      // cover S3/DynamoDB traffic — confirmed on real hardware: without the
      // two rules below, every ECS task in `isolated` mode fails to start
      // with `CannotPullContainerError: ... dial tcp <S3 IP>:443: i/o
      // timeout`, because the image layer pull (S3, via the gateway
      // endpoint's route) is dropped by this security group before the
      // route is ever consulted. Scoped to the AWS managed prefix lists for
      // S3 and DynamoDB in this region — not `0.0.0.0/0` — to keep the same
      // "only the specific AWS service, nothing else" boundary the
      // interface-endpoint rule already holds. CDK has no first-class
      // lookup for a managed prefix list by name, so the IDs are resolved
      // at deploy time with an AwsCustomResource (EC2
      // DescribeManagedPrefixLists), the same pattern already used above
      // for the CloudFront origin-facing prefix list.
      const region = cdk.Stack.of(this).region;
      const gatewayEndpointPrefixListLookup = (
        id: string,
        prefixListName: string,
      ): string => {
        const lookup = new cr.AwsCustomResource(this, id, {
          onUpdate: {
            service: 'EC2',
            action: 'describeManagedPrefixLists',
            parameters: {
              Filters: [{ Name: 'prefix-list-name', Values: [prefixListName] }],
            },
            physicalResourceId: cr.PhysicalResourceId.of(
              `${props.prefix}-${id}-prefix-list`,
            ),
          },
          policy: cr.AwsCustomResourcePolicy.fromSdkCalls({
            resources: cr.AwsCustomResourcePolicy.ANY_RESOURCE,
          }),
        });
        return lookup.getResponseField('PrefixLists.0.PrefixListId');
      };
      const s3PrefixListId = gatewayEndpointPrefixListLookup(
        'S3PrefixListLookup',
        `com.amazonaws.${region}.s3`,
      );
      const dynamoDbPrefixListId = gatewayEndpointPrefixListLookup(
        'DynamoDbPrefixListLookup',
        `com.amazonaws.${region}.dynamodb`,
      );
      this.ecsSecurityGroup.addEgressRule(
        ec2.Peer.prefixList(s3PrefixListId),
        ec2.Port.tcp(443),
        'HTTPS to the S3 gateway endpoint (ECR image layer pulls)',
      );
      this.ecsSecurityGroup.addEgressRule(
        ec2.Peer.prefixList(dynamoDbPrefixListId),
        ec2.Port.tcp(443),
        'HTTPS to the DynamoDB gateway endpoint',
      );
    }
    if (ecsPlacementIsolated) {
      // Cognito's IDP API cannot be served over PrivateLink for this pool
      // (see the comment on `interfaceServices` above and
      // `lib/cognito-stack.ts`) — the only escape left is the same path
      // `ecsEgressMode: 'public'` already relies on for everything: a
      // route to the internet, through a NAT Gateway rather than a public
      // IP on the task itself. Cognito does not publish a managed prefix
      // list the way S3/DynamoDB do, so this cannot be scoped tighter than
      // "the internet" the way the two egress rules above are — this is
      // the one deliberate, documented exception to "isolated mode's own
      // egress never reaches an internet gateway or a NAT Gateway", not an
      // oversight. It changes the BPA story for exactly this traffic:
      // `block-ingress` still allows it (NAT Gateway egress is on that
      // mode's exemption list, the same fact `lib/egress-config.ts`'s
      // 'public' branch already depends on), but `block-bidirectional`
      // would not — meaning bootstrap-admin and login (the only two
      // backend code paths that call Cognito's IDP API) do not survive
      // `block-bidirectional` under `isolated` mode, even though every
      // other service this stack calls still does. One NAT Gateway per AZ
      // that already hosts a `PrivateIsolated` subnet, each with its own
      // Elastic IP — this is new, byte-for-byte opt-in cost
      // (`ecsEgressMode: 'isolated'` only), not something every BPA-safe
      // deployment pays for. Built only once ECS has actually moved off a
      // public IP (`ecsPlacementIsolated`, not `buildsIsolatedEgressInfra`
      // — `isolated-expand`'s tasks still have their own public IP and
      // reach Cognito through the broad egress rule below, unconditional
      // in every state, so this NAT Gateway would be pure unused spend one
      // deploy early). No separate security-group rule is needed for this
      // NAT Gateway's own traffic: it is still `anyIpv4()`-reachable TCP
      // 443 from `this.ecsSecurityGroup`, the exact same broad rule below.
      const cognitoNatGatewayIds: string[] = this.vpc.publicSubnets.map(
        (publicSubnet, i) => {
          const eip = new ec2.CfnEIP(this, `CognitoNatEip${i}`, {
            domain: 'vpc',
            tags: [{ key: 'Name', value: `${props.prefix}-cognito-nat-eip-${i}` }],
          });
          const natGateway = new ec2.CfnNatGateway(this, `CognitoNatGateway${i}`, {
            subnetId: publicSubnet.subnetId,
            allocationId: eip.attrAllocationId,
            tags: [{ key: 'Name', value: `${props.prefix}-cognito-nat-${i}` }],
          });
          return natGateway.ref;
        },
      );
      this.vpc.isolatedSubnets.forEach((isolatedSubnet, i) => {
        new ec2.CfnRoute(this, `CognitoNatRoute${i}`, {
          routeTableId: isolatedSubnet.routeTable.routeTableId,
          destinationCidrBlock: '0.0.0.0/0',
          natGatewayId: cognitoNatGatewayIds[i % cognitoNatGatewayIds.length],
        });
      });
    }
    // The broad internet-egress rule: present in EVERY `ecsEgressMode`,
    // including `isolated` — see the long comment above
    // `buildsIsolatedEgressInfra` for why this migration never removes it
    // (an earlier version of this PR tied its removal to
    // `ecsPlacementIsolated` and that was a real availability bug, not a
    // defensive no-op). It is genuinely inert for an `isolated`-placed
    // task (the `PrivateIsolated` subnet group has no route for it to act
    // on), stays load-bearing for any task still placed in `Public`
    // (`public` mode, `isolated-expand`, or mid-rollback), and is what the
    // Cognito NAT Gateway's own traffic rides on in every state too — no
    // separate rule needed for that.
    this.ecsSecurityGroup.addEgressRule(
      ec2.Peer.anyIpv4(),
      ec2.Port.tcp(443),
      'HTTPS to AWS service endpoints (Bedrock, STS, Cognito, DynamoDB, ECR, CloudWatch)'
    );
    this.ecsSecurityGroup.addEgressRule(
      ec2.Peer.anyIpv4(),
      ec2.Port.udp(53),
      'DNS resolution (Route 53 Resolver for AWS endpoint hostnames)'
    );
    this.ecsVpcSubnets = ecsPlacementIsolated
      ? { subnetType: ec2.SubnetType.PRIVATE_ISOLATED }
      : { subnetType: ec2.SubnetType.PUBLIC };
    this.ecsAssignPublicIp = !ecsPlacementIsolated;
    // Forces `NetworkStack` to keep exporting each subnet's `subnetId` even
    // in a state where nothing in THIS app's synthesis would otherwise
    // reference it any more — same `exportValue` idiom `lib/alb-stack.ts`
    // uses for the public ALB's DNS name/target-group ARN across
    // `vpc-switch`/`vpc-contract`. Two independent forcings, each closing
    // off a DIFFERENT direction of the same cross-stack-export deadlock
    // (`cdk deploy --all` always applies `NetworkStack`'s own update before
    // `EcsStack`'s — `EcsStack` depends on `NetworkStack` — so a producer
    // trying to stop declaring an export the CONSUMER's still-live OLD
    // template imports, in that SAME `cdk deploy --all` run, is refused by
    // CloudFormation outright: "Export ... cannot be deleted as it is in
    // use by ..."):
    //
    //   * `Public` subnets, forced whenever `ecsPlacementIsolated` — keeps
    //     the FORWARD jump into `isolated` export-safe FOREVER once
    //     reached, from EITHER `public` or `isolated-expand`: a direct
    //     `public -> isolated` jump turns out to be export-safe too (this
    //     export is present, forced, in the exact same form on both
    //     sides), which is why `scripts/lib/ecs-egress.sh`'s
    //     `eeg_migration_decision` still refuses that direct jump on a
    //     DIFFERENT, non-export ground — see that file's comment.
    //   * `PrivateIsolated` subnets, forced whenever
    //     `buildsIsolatedEgressInfra` (both `isolated-expand` and
    //     `isolated`) — without this, `isolated -> isolated-expand`
    //     (ECS moving its placement back off `PrivateIsolated`) hits the
    //     mirror-image of the same deadlock: `EcsStack`'s OLD `isolated`
    //     template is still importing these subnets' IDs at the instant
    //     `NetworkStack`'s `isolated-expand` update would otherwise stop
    //     declaring them (nothing else in a `cloudfrontOrigin: 'public'`
    //     deployment needs them). Forcing them through BOTH states this
    //     subnet group exists in closes that off the same way.
    //
    // Neither forcing is ever dropped by a further "contract" state the
    // way the ALB migration's is: unlike that migration (a real resource,
    // the public ALB, to eventually delete), there is no third thing left
    // to clean up here — these are unused `AWS::CloudFormation::Output`s,
    // at zero ongoing cost, versus extra migration states whose only job
    // would be deleting them. Neither forcing makes `isolated-expand ->
    // public` (or `isolated -> public` directly) safe in one deploy —
    // that transition DESTROYS the `PrivateIsolated` subnet group itself
    // whenever `cloudfrontOrigin` is also `public` (nothing else needs it),
    // the same category of "destroy a live resource, not just drop an
    // export" risk `vpc-expand -> public` already needs a documented
    // multi-deploy `--exclusively` sequence for — see
    // docs/DEPLOYMENT.md's "Migrating ECS egress from public to isolated"
    // section, "Rolling all the way back" subsection, and
    // `test/ecs-egress-migration.test.ts` for all three directions.
    if (buildsIsolatedEgressInfra) {
      this.vpc.isolatedSubnets.forEach((isolatedSubnet) => {
        this.exportValue(isolatedSubnet.subnetId);
      });
    }
    if (ecsPlacementIsolated) {
      this.vpc.publicSubnets.forEach((publicSubnet) => {
        this.exportValue(publicSubnet.subnetId);
      });
    }
    // Only when a public ALB actually exists for this to admit traffic to
    // — round-1 implementation review's EC2 test run surfaced this: under
    // the default `vpc` mode (and under `both`), `albSecurityGroup` has NO
    // ALB attached to it at all (`needsPublicAlbSg` is false), so this
    // rule used to be a stale, inert one in those modes regardless. ECS
    // admitting the INTERNAL ALB (the one actually live in those modes)
    // is NOT a rule this file writes explicitly at all: CDK's own
    // `FargateService.attachToApplicationTargetGroup` (lib/ecs-stack.ts)
    // adds the matching ingress rule automatically, via the service's and
    // the target group's `connections` objects, pointed at whichever
    // security group the ATTACHED target group's ALB actually belongs
    // to — confirmed in the synthesized template (a
    // `EcsSecurityGroupFrom<InternalAlbSecurityGroup's construct path>:8000`
    // resource appears there already, with no code in this file creating
    // it) — so this file does not duplicate that wiring for the internal
    // ALB the way it does, explicitly, for the public one.
    if (needsPublicAlbSg) {
      this.ecsSecurityGroup.addIngressRule(
        this.albSecurityGroup,
        ec2.Port.tcp(8000),
        'Allow traffic from the public ALB on port 8000',
      );
    }

    // Round-2 implementation review (the cross-stack export-transition
    // checker's own `forward: vpc-contract -> vpc` failure): the SAME
    // automatic-export shape as `lib/alb-stack.ts`'s `vpc-contract` fix
    // above, on a different edge of the graph. `lib/alb-stack.ts` still
    // imports `this.albSecurityGroup.securityGroupId` at `vpc-contract`
    // (`needsPublicAlb` includes it), so CDK auto-exports it from here; at
    // `vpc`, AlbStack stops building the public ALB at all and that import
    // disappears, which would ALSO make this automatic export disappear in
    // the SAME deploy — this stack (the producer) is updated before
    // AlbStack (the consumer, still on its OLD `vpc-contract` template at
    // that instant) in `cdk deploy --all`'s order, so CloudFormation would
    // refuse the delete. Force the SAME auto-generated export name to keep
    // existing from `vpc` on.
    //
    // Unlike `lib/alb-stack.ts`'s pair (which only needs forcing through
    // ONE extra state, because the FOLLOWING `vpc` deploy deletes the
    // public ALB that made them meaningful), there is no later state in
    // this five-value migration that ever removes the public ALB's
    // security group itself — `this.albSecurityGroup` above is created
    // UNCONDITIONALLY, in every `cloudfrontOrigin` mode, and was already
    // the final home of this exact tradeoff before this fix existed: by
    // `vpc`, `needsPublicAlbSg` (above) has already dropped every ingress
    // rule on it, so it is a real, billed-at-zero, empty security group
    // that admits nothing, sitting unused forever rather than a stand-in
    // for a live public ALB. Keeping its GroupId exported alongside it
    // costs nothing further and avoids reopening this exact deadlock a
    // second time if some later caller ever starts importing it again.
    // Removing the group (and this export) entirely is a deploy OUTSIDE
    // this five-state sequence, left to an operator who wants to do it —
    // see docs/DEPLOYMENT.md's "VPC origin" > "Rollback" section.
    //
    // Never forced for `entryMode: 'both'`: that mode always resolves
    // `cloudfrontOrigin` to `'vpc'` too (`lib/entry-config.ts`) but NEVER
    // builds a public ALB in ANY state it can reach (`needsPublicAlb` is
    // unconditionally false whenever `entryMode === 'both', in
    // `lib/alb-stack.ts`) — there is no natural reference to this export
    // for `both` to lose, ever, so forcing one into existence here would
    // be a template diff with no prior state to carry it forward from,
    // for a mode this five-state migration does not apply to at all.
    if (cloudfrontOrigin === 'vpc' && entryMode !== 'both') {
      this.exportValue(this.albSecurityGroup.securityGroupId);
    }

    // Parameter Store exports
    putStringParameter(this, 'VpcIdParam', {
      prefix: props.prefix,
      relativePath: 'network/vpc-id',
      value: this.vpc.vpcId,
      description: 'VPC ID',
    });
    putStringParameter(this, 'PublicSubnetIdsParam', {
      prefix: props.prefix,
      relativePath: 'network/public-subnet-ids',
      value: this.vpc.publicSubnets.map((s) => s.subnetId).join(','),
      description: 'Public Subnet IDs (comma-separated)',
    });
    putStringParameter(this, 'AlbSgIdParam', {
      prefix: props.prefix,
      relativePath: 'network/alb-sg-id',
      value: this.albSecurityGroup.securityGroupId,
      description: 'ALB Security Group ID',
    });
    putStringParameter(this, 'EcsSgIdParam', {
      prefix: props.prefix,
      relativePath: 'network/ecs-sg-id',
      value: this.ecsSecurityGroup.securityGroupId,
      description: 'ECS Security Group ID',
    });

    new cdk.CfnOutput(this, 'VpcId', {
      value: this.vpc.vpcId,
      description: 'VPC ID',
    });
    // The LIVE `STRATOCLAVE_ECS_EGRESS` value this deploy just applied —
    // read back by `scripts/deploy-all.sh`'s `eeg_migration_decision` guard
    // (`scripts/lib/ecs-egress.sh`) via `aws cloudformation describe-stacks`
    // before the NEXT deploy, the same way `lib/alb-stack.ts`'s
    // `InternalAlbDnsName` output lets `cfo_migration_decision` know
    // whether a prior `vpc-expand` has already run. Plain text, not a
    // boolean: the guard needs to tell `isolated-expand` apart from
    // `isolated` apart from a never-deployed stack (no `Outputs` entry at
    // all), not just "is it isolated yet".
    new cdk.CfnOutput(this, 'EcsEgressMode', {
      value: ecsEgressMode,
      description: 'The STRATOCLAVE_ECS_EGRESS value this deploy applied (public, isolated-expand, or isolated)',
    });
    new cdk.CfnOutput(this, 'ParameterStoreBase', {
      value: paramPath(props.prefix, ''),
      description: 'SSM Parameter Store base path',
    });

    applyCommonTags(this, props.prefix, 'Network');
  }
}
