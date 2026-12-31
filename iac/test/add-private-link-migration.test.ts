/**
 * Adding the PrivateLink leg to a running `cloudfront` deployment with the API
 * Gateway origin (`STRATOCLAVE_ENTRY_MIGRATION=add-private-link`) is only
 * supported while it stays additive: no resource of the running deployment is
 * removed or replaced, and no table, key pool or distribution changes. This
 * synthesizes both shapes and holds them to that.
 */
import { execFileSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { hermeticSynthEnv } from './_hermetic-synth';
import { ALB_IDLE_TIMEOUT_SECONDS } from '../lib/_common';

const REGION = 'us-east-1';
type Resource = { Type: string; Properties?: Record<string, unknown> };
type Stacks = Record<string, Record<string, Resource>>;

const HEALTH = { FieldToMatch: { UriPath: {} }, PositionalConstraint: 'EXACTLY', SearchString: '/health' };

function synth(entry: 'cloudfront' | 'both', extra: Record<string, string> = {}): Stacks {
  const outDir = fs.mkdtempSync(path.join(os.tmpdir(), 'stratoclave-add-private-'));
  try {
    execFileSync('npx', ['cdk', 'synth', '--all', '-q', '-o', outDir], {
      cwd: path.join(__dirname, '..'),
      stdio: 'pipe',
      env: hermeticSynthEnv({
        CDK_DEFAULT_ACCOUNT: '123456789012',
        CDK_DEFAULT_REGION: REGION,
        STRATOCLAVE_REGION: REGION,
        STRATOCLAVE_ENTRY: entry,
        STRATOCLAVE_CLOUDFRONT_ORIGIN: 'apigw',
        STRATOCLAVE_ORIGIN_VERIFY_SECRET: 'x'.repeat(40),
        STRATOCLAVE_PRIVATE_CERTIFICATE_ARN: `arn:aws:acm:${REGION}:123456789012:certificate/0000`,
        STRATOCLAVE_PRIVATE_DOMAIN: 'gw.internal.example.com',
        STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS: 'arn:aws:iam::210987654321:root',
        ...extra,
      }),
    });
    const stacks: Stacks = {};
    for (const file of fs.readdirSync(outDir)) {
      if (file.endsWith('.template.json')) {
        const template = JSON.parse(fs.readFileSync(path.join(outDir, file), 'utf8'));
        stacks[file.replace('.template.json', '')] = template.Resources ?? {};
      }
    }
    return stacks;
  } finally {
    fs.rmSync(outDir, { recursive: true, force: true });
  }
}

/** The properties that differ, per resource type, among resources both shapes have. */
function changes(before: Stacks, after: Stacks): { removed: string[]; changed: string[] } {
  const removed: string[] = [];
  const changed: string[] = [];
  for (const [stack, resources] of Object.entries(before)) {
    for (const [id, was] of Object.entries(resources)) {
      const now = after[stack]?.[id];
      if (!now || now.Type !== was.Type) {
        removed.push(`${stack}/${id}`);
        continue;
      }
      if (was.Type === 'AWS::CDK::Metadata') continue;
      const names = new Set([...Object.keys(was.Properties ?? {}), ...Object.keys(now.Properties ?? {})]);
      for (const name of names) {
        if (JSON.stringify(was.Properties?.[name]) !== JSON.stringify(now.Properties?.[name])) {
          changed.push(`${was.Type}.${name}`);
        }
      }
    }
  }
  return { removed, changed: changed.sort() };
}

describe('adding the PrivateLink leg to a cloudfront + apigw deployment', () => {
  jest.setTimeout(600_000);
  let before: Stacks;
  let after: Stacks;
  beforeAll(() => {
    before = synth('cloudfront');
    after = synth('both', {
      STRATOCLAVE_PRIVATE_RATE_LIMIT: '3000',
      STRATOCLAVE_PRIVATE_SUPPORTED_REGIONS: 'us-west-2',
    });
  });

  test('removes nothing and changes only the two things it must', () => {
    const { removed, changed } = changes(before, after);
    expect(removed).toEqual([]);
    expect(changed).toEqual([
      'AWS::ECS::TaskDefinition.ContainerDefinitions',
      // access logs for the leg CloudFront never sees
      'AWS::ElasticLoadBalancingV2::LoadBalancer.LoadBalancerAttributes',
    ]);
  });

  test('the only new stack is the PrivateLink one, with acceptance required', () => {
    expect(Object.keys(after).filter((s) => !(s in before))).toEqual(['stratoclave-private-link']);
    const service = Object.values(after['stratoclave-private-link']).find(
      (r) => r.Type === 'AWS::EC2::VPCEndpointService',
    );
    expect(service?.Properties?.AcceptanceRequired).toBe(true);
    expect(service?.Properties?.SupportedRegions).toEqual(['us-west-2']);
  });

  test('the ALB, not the NLB in front of it, is what ends a silent connection', () => {
    const listener = Object.values(after['stratoclave-private-link']).find(
      (r) => r.Type === 'AWS::ElasticLoadBalancingV2::Listener',
    );
    // unset is AWS's 350 s, and the ALB's own timeout has to stay under it
    expect(listener?.Properties?.ListenerAttributes).toBeUndefined();
    expect(ALB_IDLE_TIMEOUT_SECONDS).toBeLessThan(350);
  });

  test('with no CloudFront leg, nothing a caller sends takes it out of the count', () => {
    const only = synth('cloudfront', {
      STRATOCLAVE_ENTRY: 'private',
      STRATOCLAVE_CLOUDFRONT_ORIGIN: 'public',
      STRATOCLAVE_PRIVATE_RATE_LIMIT: '100',
    });
    const acl = Object.values(only['stratoclave-private-link']).find((r) => r.Type === 'AWS::WAFv2::WebACL');
    const rule = (acl?.Properties?.Rules as any[])[0].Statement.RateBasedStatement;
    expect(rule.ScopeDownStatement.NotStatement.Statement.ByteMatchStatement).toMatchObject(HEALTH);
  });

  test('the rate limit counts everything that did not come through CloudFront, in one bucket', () => {
    const acl = Object.values(after['stratoclave-private-link']).find((r) => r.Type === 'AWS::WAFv2::WebACL');
    const rule = (acl?.Properties?.Rules as any[])[0].Statement.RateBasedStatement;
    expect(rule.AggregateKeyType).toBe('CONSTANT');
    expect(rule.Limit).toBe(3000);
    const [health, cloudFront] = rule.ScopeDownStatement.AndStatement.Statements.map(
      (s: any) => s.NotStatement.Statement.ByteMatchStatement,
    );
    // the balancers' own checks pass this ACL: counted, they would be blocked
    expect(health).toMatchObject(HEALTH);
    expect(cloudFront.FieldToMatch.SingleHeader.Name).toBe('x-stratoclave-origin-verify');
  });
});
