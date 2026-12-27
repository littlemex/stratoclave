import { execFileSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { Template, Match } from 'aws-cdk-lib/assertions';
import { hermeticSynthEnv } from './_hermetic-synth';
import {
  GATEWAY_FIRST_EVENT_BUDGET_SECONDS,
  ORIGIN_READ_TIMEOUT_SECONDS,
  ALB_IDLE_TIMEOUT_SECONDS,
  API_GATEWAY_MAX_STREAM_SECONDS,
  BACKEND_DEREGISTRATION_DELAY_SECONDS,
} from '../lib/_common';

/**
 * `STRATOCLAVE_CLOUDFRONT_ORIGIN=apigw` (2026-12, VPC BPA incident): a real
 * `cdk synth --all` through the actual `bin/iac.ts` entrypoint, same style
 * as `test/private-entry.test.ts` — exercising the real cross-stack wiring
 * (NetworkStack's `apiGatewayNlbSecurityGroup` -> ApiGatewayIngressStack's
 * NLB, ApiGatewayIngressStack's REST API domain -> FrontendStack's
 * CloudFront custom origin) rather than constructing stacks in isolation.
 *
 * Validation cases for `STRATOCLAVE_CLOUDFRONT_ORIGIN` itself (case folding,
 * the closed set, the "apigw" + "private"/"both" refusals) are already
 * covered in-process by `entry-config.test.ts` against the exact same
 * `resolveCloudfrontOriginConfig` this synth calls; this file does not
 * repeat them. What it DOES cover, which a pure-function unit test cannot
 * see, is `STRATOCLAVE_ORIGIN_VERIFY_SECRET`'s own validation — that check
 * lives inline in `bin/iac.ts` (not a separate pure function like
 * `entry-config.ts`'s), so a real synth subprocess is the only place it is
 * exercised at all — plus the actual shape of the produced templates.
 */
describe('STRATOCLAVE_CLOUDFRONT_ORIGIN=apigw — synthesized templates', () => {
  const iacDir = path.resolve(__dirname, '..');
  const PREFIX = 'apigwtest';
  const REGION = 'us-east-1';
  const SECRET = 'a'.repeat(32);

  function baseEnv(extra: Record<string, string> = {}): NodeJS.ProcessEnv {
    return hermeticSynthEnv({
      CDK_DEFAULT_ACCOUNT: '123456789012',
      CDK_DEFAULT_REGION: REGION,
      STRATOCLAVE_REGION: REGION,
      STRATOCLAVE_PREFIX: PREFIX,
      CDK_NAG: 'off',
      STRATOCLAVE_CLOUDFRONT_ORIGIN: 'apigw',
      STRATOCLAVE_ORIGIN_VERIFY_SECRET: SECRET,
      ...extra,
    });
  }

  function synth(env: NodeJS.ProcessEnv): { outDir: string; failed: boolean; output: string } {
    const outDir = fs.mkdtempSync(path.join(os.tmpdir(), 'stratoclave-apigw-entry-'));
    try {
      const stdout = execFileSync(
        'npx',
        ['cdk', 'synth', '--all', '-o', outDir, '--quiet'],
        { cwd: iacDir, env, encoding: 'utf-8', stdio: 'pipe' },
      );
      return { outDir, failed: false, output: stdout };
    } catch (e: unknown) {
      const err = e as { stdout?: string; stderr?: string };
      return { outDir, failed: true, output: `${err.stdout ?? ''}\n${err.stderr ?? ''}` };
    }
  }

  function rawTemplate(outDir: string, stackId: string): Record<string, any> {
    return JSON.parse(
      fs.readFileSync(path.join(outDir, `${PREFIX}-${stackId}.template.json`), 'utf-8'),
    );
  }

  function templateFor(outDir: string, stackId: string): Template {
    return Template.fromJSON(rawTemplate(outDir, stackId));
  }

  describe('a valid configuration', () => {
    let outDir: string;

    beforeAll(() => {
      const result = synth(baseEnv());
      if (result.failed) {
        throw new Error(`cdk synth failed:\n${result.output}`);
      }
      outDir = result.outDir;
    }, 120_000);

    afterAll(() => {
      if (outDir) fs.rmSync(outDir, { recursive: true, force: true });
    });

    test('the apigw-ingress stack is produced, alongside the usual cloudfront-mode stacks', () => {
      const produced = fs
        .readdirSync(outDir)
        .filter((f) => f.endsWith('.template.json'))
        .map((f) => f.replace(/\.template\.json$/, ''));
      expect(produced).toEqual(
        expect.arrayContaining([
          `${PREFIX}-network`,
          `${PREFIX}-alb`,
          `${PREFIX}-apigw-ingress`,
          `${PREFIX}-frontend`,
          `${PREFIX}-ecs`,
        ]),
      );
    });

    describe('the apigw-ingress stack', () => {
      let tpl: Template;
      beforeAll(() => {
        tpl = templateFor(outDir, 'apigw-ingress');
      });

      test('exactly one internal NLB', () => {
        tpl.resourceCountIs('AWS::ElasticLoadBalancingV2::LoadBalancer', 1);
        tpl.hasResourceProperties('AWS::ElasticLoadBalancingV2::LoadBalancer', {
          Type: 'network',
          Scheme: 'internal',
        });
      });

      // Real-hardware regression (scbpav1, 2026-12-22): left at CDK's
      // default (enforced "on"), every request through apigw failed with
      // a 504 "Network error communicating with endpoint" — a classic (v1)
      // REST API VpcLink's traffic arrives as PrivateLink traffic whose
      // client IP this stack cannot discover or allowlist, exactly the
      // case AWS's own "Set up a Network Load Balancer for API Gateway
      // private integrations (legacy)" doc says to turn this off for.
      test('PrivateLink traffic (the API Gateway VPC Link) bypasses this NLB\u2019s own security-group enforcement', () => {
        tpl.hasResourceProperties('AWS::ElasticLoadBalancingV2::LoadBalancer', {
          EnforceSecurityGroupInboundRulesOnPrivateLinkTraffic: 'off',
        });
      });

      test('a Regional REST API with response streaming (STREAM transfer mode) on both the root and {proxy+} methods', () => {
        tpl.hasResourceProperties('AWS::ApiGateway::RestApi', {
          EndpointConfiguration: { Types: ['REGIONAL'] },
        });
        const methods = tpl.findResources('AWS::ApiGateway::Method');
        const methodIds = Object.keys(methods);
        expect(methodIds.length).toBeGreaterThanOrEqual(2);
        for (const id of methodIds) {
          const integration = methods[id].Properties.Integration;
          expect(integration.ConnectionType).toBe('VPC_LINK');
          expect(integration.Type).toBe('HTTP_PROXY');
        }
      });

      test('a VpcLink targeting the NLB', () => {
        tpl.resourceCountIs('AWS::ApiGateway::VpcLink', 1);
      });

      test('a REGIONAL WAF Web ACL, default action BLOCK, with the origin-verify header byte-match rule, associated to the deployment stage', () => {
        tpl.hasResourceProperties('AWS::WAFv2::WebACL', {
          Scope: 'REGIONAL',
          DefaultAction: { Block: {} },
          Rules: Match.arrayWith([
            Match.objectLike({
              Name: 'AllowWithOriginVerifyHeader',
              Action: { Allow: {} },
              Statement: Match.objectLike({
                ByteMatchStatement: Match.objectLike({
                  SearchString: SECRET,
                }),
              }),
            }),
          ]),
        });
        tpl.resourceCountIs('AWS::WAFv2::WebACLAssociation', 1);
      });
    });

    describe('the network stack: the apigw NLB security group', () => {
      let tpl: Template;
      beforeAll(() => {
        tpl = templateFor(outDir, 'network');
      });

      test('exists, egressing to the internal ALB on :80 only', () => {
        const sgs = tpl.findResources('AWS::EC2::SecurityGroup', {
          Properties: Match.objectLike({ GroupDescription: Match.stringLikeRegexp('NLB') }),
        });
        const ids = Object.keys(sgs);
        expect(ids).toHaveLength(1);
        const egress = sgs[ids[0]].Properties.SecurityGroupEgress ?? [];
        const allowsAll = egress.some(
          (rule: any) => rule.CidrIp === '0.0.0.0/0' && rule.IpProtocol === '-1',
        );
        expect(allowsAll).toBe(false);
      });

      test('the internal ALB admits only the apigw NLB, on :80 — no CloudFront origin-facing prefix list rule', () => {
        const ingress = tpl.findResources('AWS::EC2::SecurityGroupIngress', {
          Properties: Match.objectLike({ FromPort: 80, ToPort: 80 }),
        });
        const ids = Object.keys(ingress);
        expect(ids).toHaveLength(1);
        const props = ingress[ids[0]].Properties;
        expect(props.SourcePrefixListId).toBeUndefined();
        expect(props.SourceSecurityGroupId).toBeDefined();
      });
    });

    test('the frontend stack: CloudFront carries a custom origin pointed at the REST API domain, with the shared-secret header — no AWS::CloudFront::VpcOrigin at all', () => {
      const tpl = templateFor(outDir, 'frontend');
      tpl.resourceCountIs('AWS::CloudFront::VpcOrigin', 0);
      tpl.hasResourceProperties('AWS::CloudFront::Distribution', {
        DistributionConfig: Match.objectLike({
          Origins: Match.arrayWith([
            Match.objectLike({
              Id: 'ALBApiGatewayOrigin',
              OriginCustomHeaders: Match.arrayWith([
                Match.objectLike({
                  HeaderName: 'X-Stratoclave-Origin-Verify',
                  HeaderValue: SECRET,
                }),
              ]),
              CustomOriginConfig: Match.objectLike({ OriginProtocolPolicy: 'https-only' }),
            }),
          ]),
        }),
      });
    });

    // #380: PR #375 raised the GATEWAY's own first-event guard from 10s to
    // `GATEWAY_FIRST_EVENT_BUDGET_SECONDS` (120s), but never checked
    // whether anything IN FRONT of the gateway in the real, deployed
    // topology (`cloudfrontOrigin: 'apigw'` — this describe block's own
    // synth) could still cut a legitimate, silent-for-a-while request
    // earlier than that. This describe block answers that directly against
    // the real synthesized templates, not just the shared TS constants:
    // sanity-checks the constants' own relationship first (cheap, catches
    // someone editing `_common.ts` without re-deriving the relationship),
    // then asserts the actual CloudFormation properties this synth produced
    // still carry it.
    describe('long streams are not cut by the infrastructure (#415)', () => {
      test('a task being replaced or scaled in drains for as long as a stream may run', () => {
        expect(BACKEND_DEREGISTRATION_DELAY_SECONDS).toBeGreaterThanOrEqual(
          API_GATEWAY_MAX_STREAM_SECONDS,
        );
        templateFor(outDir, 'alb').hasResourceProperties(
          'AWS::ElasticLoadBalancingV2::TargetGroup',
          {
            TargetGroupAttributes: Match.arrayWith([
              {
                Key: 'deregistration_delay.timeout_seconds',
                Value: String(BACKEND_DEREGISTRATION_DELAY_SECONDS),
              },
            ]),
          },
        );
      });

      test('the backend ends a stream before API Gateway cuts it, and gets 120 s to stop', () => {
        templateFor(outDir, 'ecs').hasResourceProperties('AWS::ECS::TaskDefinition', {
          ContainerDefinitions: Match.arrayWith([
            Match.objectLike({
              StopTimeout: 120,
              Environment: Match.arrayWith([{ Name: 'STREAM_MAX_SECONDS', Value: '870' }]),
            }),
          ]),
        });
      });
    });

    describe('every hop in front of the gateway stays at or above its first-event budget', () => {
      test('GATEWAY_FIRST_EVENT_BUDGET_SECONDS is still 120 -- the literal itself, not just a relationship', () => {
        // The OTHER three tests in this block only check ORIGIN_READ_TIMEOUT_SECONDS /
        // ALB_IDLE_TIMEOUT_SECONDS against GATEWAY_FIRST_EVENT_BUDGET_SECONDS
        // -- which stays true even if someone edits ALL THREE constants down
        // together (e.g. budget 120 -> 60 moves origin and ALB down with it,
        // and every relative check above still passes). Pinning the budget's
        // own absolute value is what actually catches that: it is the one
        // number this whole file assumes matches
        // `backend/mvp/_bedrock_clients.py::READ_TIMEOUT_SECONDS`, pinned on
        // the Python side by
        // `test_infrarouter_faults.py::TestFrontDoorTimeoutsCoverTheGatewayBudget`.
        expect(GATEWAY_FIRST_EVENT_BUDGET_SECONDS).toBe(120);
        // Equality, not just >=: ORIGIN_READ_TIMEOUT_SECONDS sits at this
        // account's CloudFront quota ceiling (`_common.ts`'s doc) with no
        // margin to spare, so this also pins that nobody quietly lowered it.
        expect(ORIGIN_READ_TIMEOUT_SECONDS).toBe(GATEWAY_FIRST_EVENT_BUDGET_SECONDS);
        // The ALB carries no quota ceiling at all, so this one must have
        // real margin, not just equality.
        expect(ALB_IDLE_TIMEOUT_SECONDS).toBeGreaterThan(GATEWAY_FIRST_EVENT_BUDGET_SECONDS);
      });

      test('CloudFront\u2019s custom origin (the API Gateway domain) carries an OriginReadTimeout at or above the budget', () => {
        const tpl = templateFor(outDir, 'frontend');
        tpl.hasResourceProperties('AWS::CloudFront::Distribution', {
          DistributionConfig: Match.objectLike({
            Origins: Match.arrayWith([
              Match.objectLike({
                Id: 'ALBApiGatewayOrigin',
                CustomOriginConfig: Match.objectLike({
                  OriginReadTimeout: ORIGIN_READ_TIMEOUT_SECONDS,
                }),
              }),
            ]),
          }),
        });
      });

      test('the internal ALB (behind the apigw NLB) carries an idle timeout strictly above the budget', () => {
        const tpl = templateFor(outDir, 'alb');
        const albs = tpl.findResources('AWS::ElasticLoadBalancingV2::LoadBalancer', {
          Properties: Match.objectLike({ Scheme: 'internal' }),
        });
        const ids = Object.keys(albs);
        expect(ids).toHaveLength(1);
        const attrs: Record<string, string> = {};
        for (const a of albs[ids[0]].Properties.LoadBalancerAttributes) attrs[a.Key] = a.Value;
        const idleTimeoutSeconds = Number(attrs['idle_timeout.timeout_seconds']);
        expect(idleTimeoutSeconds).toBe(ALB_IDLE_TIMEOUT_SECONDS);
        expect(idleTimeoutSeconds).toBeGreaterThan(GATEWAY_FIRST_EVENT_BUDGET_SECONDS);
      });

      // AWS documents TWO different numbers for a STREAM-mode REST API
      // integration (https://docs.aws.amazon.com/apigateway/latest/developerguide/response-transfer-mode.html,
      // "Considerations for response payload streaming"), and only one of
      // them is a CloudFormation property this stack sets:
      //   - the 15-MINUTE "stream for up to" cap IS `commonIntegrationOptions.timeout`
      //     (`api-gateway-ingress-stack.ts`), rendered as `Integration.TimeoutInMillis`.
      //   - the IDLE timeout between chunks is NOT a settable property at
      //     all -- AWS fixes it by endpoint type: 5 minutes for REGIONAL/
      //     private, 30 SECONDS for edge-optimized (below the budget). This
      //     stack only avoids the 30s trap because its `RestApi` is already
      //     `EndpointType.REGIONAL`; asserted explicitly below so a future
      //     change to that one line cannot silently reintroduce #380 on
      //     this hop with every other assertion here still green.
      test('the REST API is REGIONAL (the idle timeout is 5 minutes, not edge-optimized\u2019s 30s)', () => {
        const tpl = templateFor(outDir, 'apigw-ingress');
        tpl.hasResourceProperties('AWS::ApiGateway::RestApi', {
          EndpointConfiguration: { Types: ['REGIONAL'] },
        });
      });

      test('the API Gateway REST API integration timeout (STREAM mode) is far above the budget', () => {
        const tpl = templateFor(outDir, 'apigw-ingress');
        const methods = tpl.findResources('AWS::ApiGateway::Method');
        const methodIds = Object.keys(methods);
        expect(methodIds.length).toBeGreaterThanOrEqual(2);
        for (const id of methodIds) {
          const integration = methods[id].Properties.Integration;
          expect(integration.ResponseTransferMode).toBe('STREAM');
          expect(integration.TimeoutInMillis).toBeGreaterThanOrEqual(
            GATEWAY_FIRST_EVENT_BUDGET_SECONDS * 1000,
          );
        }
      });
    });
  });

  describe('negative: a missing or too-short STRATOCLAVE_ORIGIN_VERIFY_SECRET fails synth', () => {
    test('unset entirely', () => {
      const env = baseEnv();
      delete env.STRATOCLAVE_ORIGIN_VERIFY_SECRET;
      const result = synth(env);
      fs.rmSync(result.outDir, { recursive: true, force: true });
      expect(result.failed).toBe(true);
      expect(result.output).toMatch(/STRATOCLAVE_ORIGIN_VERIFY_SECRET must be set/);
    }, 60_000);

    test('too short (31 characters, one under the 32-character floor)', () => {
      const result = synth(baseEnv({ STRATOCLAVE_ORIGIN_VERIFY_SECRET: 'a'.repeat(31) }));
      fs.rmSync(result.outDir, { recursive: true, force: true });
      expect(result.failed).toBe(true);
      expect(result.output).toMatch(/STRATOCLAVE_ORIGIN_VERIFY_SECRET must be set/);
    }, 60_000);
  });

  describe('negative: STRATOCLAVE_ECS_EGRESS is validated too', () => {
    test('an unrecognised value is refused', () => {
      const result = synth(baseEnv({ STRATOCLAVE_ECS_EGRESS: 'nat' }));
      fs.rmSync(result.outDir, { recursive: true, force: true });
      expect(result.failed).toBe(true);
      expect(result.output).toMatch(/STRATOCLAVE_ECS_EGRESS must be one of public, isolated/);
    }, 60_000);
  });
});
