import {
  resolveEntryConfig,
  resolveCloudfrontOriginConfig,
  usesApiGatewayIngress,
  type Env,
} from '../lib/entry-config';

/**
 * In-process tests for the entry-mode resolution (lib/entry-config.ts), the
 * pure logic bin/iac.ts calls once to decide which stacks to build. Same
 * convention as region-decoupling.test.ts: no `cdk synth` subprocess here,
 * so these are fast and deterministic.
 */
describe('resolveEntryConfig', () => {
  const REGION = 'us-east-1';

  test('unset STRATOCLAVE_ENTRY defaults to cloudfront', () => {
    expect(resolveEntryConfig({}, REGION)).toEqual({ mode: 'cloudfront' });
  });

  test('explicit empty string STRATOCLAVE_ENTRY also defaults to cloudfront', () => {
    // `??` alone would not catch this (nullish coalescing treats "" as set);
    // an operator's deploy tooling stripping a variable to empty rather than
    // removing it is a real shape, and must behave the same as unset.
    expect(resolveEntryConfig({ STRATOCLAVE_ENTRY: '' }, REGION)).toEqual({ mode: 'cloudfront' });
  });

  test('explicit "cloudfront" resolves the same as unset', () => {
    expect(resolveEntryConfig({ STRATOCLAVE_ENTRY: 'cloudfront' }, REGION)).toEqual({
      mode: 'cloudfront',
    });
  });

  test('is case-insensitive and tolerates surrounding whitespace', () => {
    expect(resolveEntryConfig({ STRATOCLAVE_ENTRY: ' CloudFront ' }, REGION)).toEqual({
      mode: 'cloudfront',
    });
  });

  function bothEnv(overrides: Env = {}): Env {
    return {
      STRATOCLAVE_ENTRY: 'both',
      STRATOCLAVE_PRIVATE_CERTIFICATE_ARN: `arn:aws:acm:${REGION}:123456789012:certificate/11111111-2222-3333-4444-555555555555`,
      STRATOCLAVE_PRIVATE_DOMAIN: 'stratoclave.internal.example.com',
      STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS: 'arn:aws:iam::123456789012:root',
      ...overrides,
    };
  }

  test('"both" resolves with the same PrivateLink config shape as "private"', () => {
    const cfg = resolveEntryConfig(bothEnv(), REGION);
    expect(cfg.mode).toBe('both');
    if (cfg.mode !== 'both') throw new Error('expected both mode');
    expect(cfg.privateEntry).toEqual({
      certificateArn: `arn:aws:acm:${REGION}:123456789012:certificate/11111111-2222-3333-4444-555555555555`,
      domainName: 'stratoclave.internal.example.com',
      allowedPrincipals: ['arn:aws:iam::123456789012:root'],
    });
  });

  test('"both" requires the same three PrivateLink variables as "private", named the same way', () => {
    expect(() => resolveEntryConfig({ STRATOCLAVE_ENTRY: 'both' }, REGION)).toThrow(
      /STRATOCLAVE_PRIVATE_CERTIFICATE_ARN.*STRATOCLAVE_PRIVATE_DOMAIN.*STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS/,
    );
  });

  test('"both"\'s allowed-principals validation is the same function "private" uses (a wildcard is refused)', () => {
    expect(() =>
      resolveEntryConfig(bothEnv({ STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS: '*' }), REGION),
    ).toThrow(/must not contain a wildcard/);
  });

  test('an unrecognised value is refused and lists all three supported modes', () => {
    expect(() => resolveEntryConfig({ STRATOCLAVE_ENTRY: 'nonsense' }, REGION)).toThrow(
      /must be "cloudfront", "private", or "both"/,
    );
  });

  describe('resolveCloudfrontOriginConfig', () => {
    test('unset defaults to "apigw" under cloudfront (fix for #352)', () => {
      expect(resolveCloudfrontOriginConfig({}, 'cloudfront')).toBe('apigw');
    });

    test('explicit empty string also defaults to "apigw" under cloudfront', () => {
      expect(
        resolveCloudfrontOriginConfig({ STRATOCLAVE_CLOUDFRONT_ORIGIN: '' }, 'cloudfront'),
      ).toBe('apigw');
    });

    test('is case-insensitive and tolerates surrounding whitespace', () => {
      expect(
        resolveCloudfrontOriginConfig({ STRATOCLAVE_CLOUDFRONT_ORIGIN: '  VPC-Expand ' }, 'cloudfront'),
      ).toBe('vpc-expand');
    });

    test('explicit "public" is honoured under cloudfront (the documented fallback)', () => {
      expect(
        resolveCloudfrontOriginConfig({ STRATOCLAVE_CLOUDFRONT_ORIGIN: 'public' }, 'cloudfront'),
      ).toBe('public');
    });

    test('an unrecognised value is refused, listing the closed set', () => {
      expect(() =>
        resolveCloudfrontOriginConfig({ STRATOCLAVE_CLOUDFRONT_ORIGIN: 'nonsense' }, 'cloudfront'),
      ).toThrow(/must be one of public, vpc-expand, vpc-switch, vpc/);
    });

    test('unset under "private" defaults to "public" (NOT "vpc" — the regression this guards)', () => {
      // A plain STRATOCLAVE_ENTRY=private deployment never set this variable
      // at all before this feature existed. Defaulting it to "vpc" instead
      // of "public" would have made every such deployment fail at synth the
      // moment this feature's default changed, with no action on the
      // operator's part at all.
      expect(resolveCloudfrontOriginConfig({}, 'private')).toBe('public');
    });

    test('explicit "vpc" under "private" is still refused (the default is silent-only, not a license)', () => {
      expect(() =>
        resolveCloudfrontOriginConfig({ STRATOCLAVE_CLOUDFRONT_ORIGIN: 'vpc' }, 'private'),
      ).toThrow(/has no effect under STRATOCLAVE_ENTRY=private/);
    });

    test('explicit "vpc-expand" under "private" is refused', () => {
      expect(() =>
        resolveCloudfrontOriginConfig({ STRATOCLAVE_CLOUDFRONT_ORIGIN: 'vpc-expand' }, 'private'),
      ).toThrow(/has no effect under STRATOCLAVE_ENTRY=private/);
    });

    test('unset under "both" resolves to "vpc" (forced, matches the only shape "both" builds)', () => {
      expect(resolveCloudfrontOriginConfig({}, 'both')).toBe('vpc');
    });

    test('explicit "public" under "both" is refused', () => {
      expect(() =>
        resolveCloudfrontOriginConfig({ STRATOCLAVE_CLOUDFRONT_ORIGIN: 'public' }, 'both'),
      ).toThrow(/is refused under STRATOCLAVE_ENTRY=both/);
    });

    test('explicit "vpc-expand" under "both" is refused', () => {
      expect(() =>
        resolveCloudfrontOriginConfig({ STRATOCLAVE_CLOUDFRONT_ORIGIN: 'vpc-expand' }, 'both'),
      ).toThrow(/is refused under STRATOCLAVE_ENTRY=both/);
    });

    test('explicit "vpc" under "both" is allowed', () => {
      expect(resolveCloudfrontOriginConfig({ STRATOCLAVE_CLOUDFRONT_ORIGIN: 'vpc' }, 'both')).toBe(
        'vpc',
      );
    });

    // `apigw` (2026-12, VPC BPA incident): CloudFront -> API Gateway (STREAM)
    // -> VPC Link -> dedicated NLB -> the same internal ALB `vpc` mode
    // already builds. Same combo rules as every other value here — refused
    // under `private` (no CloudFront distribution to attach any origin to)
    // and under `both` (which forces `vpc` and refuses every other literal,
    // `apigw` included, for the same "no public ALB, ever" reason as
    // `public`/`vpc-expand`/`vpc-switch`).
    test('explicit "apigw" is honoured under cloudfront', () => {
      expect(
        resolveCloudfrontOriginConfig({ STRATOCLAVE_CLOUDFRONT_ORIGIN: 'apigw' }, 'cloudfront'),
      ).toBe('apigw');
    });

    test('is case-insensitive and tolerates surrounding whitespace for "apigw" too', () => {
      expect(
        resolveCloudfrontOriginConfig({ STRATOCLAVE_CLOUDFRONT_ORIGIN: '  ApiGW ' }, 'cloudfront'),
      ).toBe('apigw');
    });

    test('the unrecognised-value error message lists "apigw" in the closed set', () => {
      expect(() =>
        resolveCloudfrontOriginConfig({ STRATOCLAVE_CLOUDFRONT_ORIGIN: 'nonsense' }, 'cloudfront'),
      ).toThrow(/public, vpc-expand, vpc-switch, vpc-contract, vpc, apigw/);
    });

    test('explicit "apigw" under "private" is refused (no CloudFront distribution to attach to)', () => {
      expect(() =>
        resolveCloudfrontOriginConfig({ STRATOCLAVE_CLOUDFRONT_ORIGIN: 'apigw' }, 'private'),
      ).toThrow(/has no effect under STRATOCLAVE_ENTRY=private/);
    });

    test('explicit "apigw" under "both" is taken; a public-ALB state is not', () => {
      expect(resolveCloudfrontOriginConfig({ STRATOCLAVE_CLOUDFRONT_ORIGIN: 'apigw' }, 'both')).toBe('apigw');
      expect(() =>
        resolveCloudfrontOriginConfig({ STRATOCLAVE_CLOUDFRONT_ORIGIN: 'vpc-switch' }, 'both'),
      ).toThrow(/is refused under STRATOCLAVE_ENTRY=both/);
    });
  });

  describe('STRATOCLAVE_PRIVATE_RATE_LIMIT', () => {
    const env = {
      STRATOCLAVE_ENTRY: 'private',
      STRATOCLAVE_PRIVATE_CERTIFICATE_ARN: 'arn:aws:acm:us-east-1:123456789012:certificate/00ab',
      STRATOCLAVE_PRIVATE_DOMAIN: 'gw.internal.example.com',
      STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS: 'arn:aws:iam::123456789012:root',
    };
    const limit = (value?: string) => {
      const got = resolveEntryConfig({ ...env, STRATOCLAVE_PRIVATE_RATE_LIMIT: value }, 'us-east-1');
      return got.mode === 'private' ? got.privateEntry.rateLimitPer5Min : null;
    };

    test('unset or empty is no limit; a number is taken', () => {
      expect([limit(), limit(''), limit('3000')]).toEqual([undefined, undefined, 3000]);
    });

    test.each(['0', '9', '-1', '1.5', 'ten', '3e3'])('%s is refused', (value) => {
      expect(() => limit(value)).toThrow(/STRATOCLAVE_PRIVATE_RATE_LIMIT/);
    });
  });

  describe('usesApiGatewayIngress', () => {
    test('true only for "apigw"', () => {
      expect(usesApiGatewayIngress('apigw')).toBe(true);
    });

    test('false for every other mode', () => {
      expect(usesApiGatewayIngress('public')).toBe(false);
      expect(usesApiGatewayIngress('vpc-expand')).toBe(false);
      expect(usesApiGatewayIngress('vpc-switch')).toBe(false);
      expect(usesApiGatewayIngress('vpc-contract')).toBe(false);
      expect(usesApiGatewayIngress('vpc')).toBe(false);
    });
  });

  function privateEnv(overrides: Env = {}): Env {
    return {
      STRATOCLAVE_ENTRY: 'private',
      STRATOCLAVE_PRIVATE_CERTIFICATE_ARN: `arn:aws:acm:${REGION}:123456789012:certificate/11111111-2222-3333-4444-555555555555`,
      STRATOCLAVE_PRIVATE_DOMAIN: 'stratoclave.internal.example.com',
      STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS: 'arn:aws:iam::123456789012:root',
      ...overrides,
    };
  }

  test('private mode resolves with all three required values parsed', () => {
    const cfg = resolveEntryConfig(privateEnv(), REGION);
    expect(cfg.mode).toBe('private');
    if (cfg.mode !== 'private') throw new Error('expected private mode');
    expect(cfg.privateEntry).toEqual({
      certificateArn: `arn:aws:acm:${REGION}:123456789012:certificate/11111111-2222-3333-4444-555555555555`,
      domainName: 'stratoclave.internal.example.com',
      allowedPrincipals: ['arn:aws:iam::123456789012:root'],
    });
  });

  test('allowed principals: comma-separated, trimmed, empty entries dropped', () => {
    const cfg = resolveEntryConfig(
      privateEnv({
        STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS:
          ' arn:aws:iam::123456789012:root , arn:aws:iam::123456789012:role/ops-team ,,',
      }),
      REGION,
    );
    if (cfg.mode !== 'private') throw new Error('expected private mode');
    expect(cfg.privateEntry.allowedPrincipals).toEqual([
      'arn:aws:iam::123456789012:root',
      'arn:aws:iam::123456789012:role/ops-team',
    ]);
  });

  test.each([
    ['STRATOCLAVE_PRIVATE_CERTIFICATE_ARN', ''],
    ['STRATOCLAVE_PRIVATE_DOMAIN', ''],
    ['STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS', ''],
  ])('missing %s is refused at synth, naming it', (name, blank) => {
    expect(() => resolveEntryConfig(privateEnv({ [name]: blank }), REGION)).toThrow(
      new RegExp(name),
    );
  });

  test('all three missing at once are named together in one error', () => {
    expect(() =>
      resolveEntryConfig({ STRATOCLAVE_ENTRY: 'private' }, REGION),
    ).toThrow(
      /STRATOCLAVE_PRIVATE_CERTIFICATE_ARN.*STRATOCLAVE_PRIVATE_DOMAIN.*STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS/,
    );
  });

  describe('allowed-principals validation', () => {
    test('a bare "*" is refused', () => {
      expect(() =>
        resolveEntryConfig(privateEnv({ STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS: '*' }), REGION),
      ).toThrow(/must not contain a wildcard/);
    });

    test('"*" mixed with a real principal is still refused (no partial credit for a wildcard)', () => {
      expect(() =>
        resolveEntryConfig(
          privateEnv({
            STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS: 'arn:aws:iam::123456789012:root,*',
          }),
          REGION,
        ),
      ).toThrow(/must not contain a wildcard/);
    });

    test('role/* is refused (a wildcard embedded in an otherwise ARN-shaped entry)', () => {
      expect(() =>
        resolveEntryConfig(
          privateEnv({
            STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS: 'arn:aws:iam::123456789012:role/*',
          }),
          REGION,
        ),
      ).toThrow(/must not contain a wildcard/);
    });

    test('root* is refused (a wildcard suffix disguised as the root principal)', () => {
      expect(() =>
        resolveEntryConfig(
          privateEnv({ STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS: 'arn:aws:iam::123456789012:root*' }),
          REGION,
        ),
      ).toThrow(/must not contain a wildcard/);
    });

    test('arn:aws-cn: is refused (wrong partition)', () => {
      expect(() =>
        resolveEntryConfig(
          privateEnv({ STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS: 'arn:aws-cn:iam::123456789012:root' }),
          REGION,
        ),
      ).toThrow(/must be aws-partition IAM principal ARNs/);
    });

    test('a principal that is not an IAM ARN at all is refused', () => {
      expect(() =>
        resolveEntryConfig(
          privateEnv({ STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS: '123456789012' }),
          REGION,
        ),
      ).toThrow(/must be aws-partition IAM principal ARNs/);
    });

    test('role and user principal ARNs are both accepted, alongside root', () => {
      const cfg = resolveEntryConfig(
        privateEnv({
          STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS:
            'arn:aws:iam::123456789012:role/ops,arn:aws:iam::210987654321:user/alice',
        }),
        REGION,
      );
      if (cfg.mode !== 'private') throw new Error('expected private mode');
      expect(cfg.privateEntry.allowedPrincipals).toEqual([
        'arn:aws:iam::123456789012:role/ops',
        'arn:aws:iam::210987654321:user/alice',
      ]);
    });

    test('a path-qualified role ARN is accepted', () => {
      const cfg = resolveEntryConfig(
        privateEnv({
          STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS: 'arn:aws:iam::123456789012:role/team/ops-role',
        }),
        REGION,
      );
      if (cfg.mode !== 'private') throw new Error('expected private mode');
      expect(cfg.privateEntry.allowedPrincipals).toEqual([
        'arn:aws:iam::123456789012:role/team/ops-role',
      ]);
    });
  });

  describe('certificate ARN validation', () => {
    test('a certificate in a different region than the deployment is refused, naming the expected region', () => {
      expect(() =>
        resolveEntryConfig(
          privateEnv({
            STRATOCLAVE_PRIVATE_CERTIFICATE_ARN:
              'arn:aws:acm:us-west-2:123456789012:certificate/11111111-2222-3333-4444-555555555555',
          }),
          REGION,
        ),
      ).toThrow(/deployment's own region \(us-east-1\)/);
    });

    test('a malformed certificate ARN is refused', () => {
      expect(() =>
        resolveEntryConfig(
          privateEnv({ STRATOCLAVE_PRIVATE_CERTIFICATE_ARN: 'not-an-arn-at-all' }),
          REGION,
        ),
      ).toThrow(/deployment's own region/);
    });

    test('a certificate ARN for a different resource type is refused', () => {
      expect(() =>
        resolveEntryConfig(
          privateEnv({
            STRATOCLAVE_PRIVATE_CERTIFICATE_ARN:
              'arn:aws:acm:us-east-1:123456789012:something-else/11111111-2222-3333-4444-555555555555',
          }),
          REGION,
        ),
      ).toThrow(/deployment's own region/);
    });
  });

  describe('domain validation', () => {
    test('a domain with a scheme is refused', () => {
      expect(() =>
        resolveEntryConfig(
          privateEnv({ STRATOCLAVE_PRIVATE_DOMAIN: 'https://stratoclave.internal.example.com' }),
          REGION,
        ),
      ).toThrow(/bare lowercase hostname/);
    });

    test('a domain with a trailing slash is refused', () => {
      expect(() =>
        resolveEntryConfig(
          privateEnv({ STRATOCLAVE_PRIVATE_DOMAIN: 'stratoclave.internal.example.com/' }),
          REGION,
        ),
      ).toThrow(/bare lowercase hostname/);
    });

    test('an uppercase domain is refused', () => {
      expect(() =>
        resolveEntryConfig(
          privateEnv({ STRATOCLAVE_PRIVATE_DOMAIN: 'Stratoclave.Internal.Example.com' }),
          REGION,
        ),
      ).toThrow(/bare lowercase hostname/);
    });

    test('a single-label domain is refused (not a valid hostname shape)', () => {
      expect(() =>
        resolveEntryConfig(privateEnv({ STRATOCLAVE_PRIVATE_DOMAIN: 'stratoclave' }), REGION),
      ).toThrow(/bare lowercase hostname/);
    });

    test('a domain with a port is refused (same message as scheme/slash/case)', () => {
      expect(() =>
        resolveEntryConfig(
          privateEnv({ STRATOCLAVE_PRIVATE_DOMAIN: 'stratoclave.internal.example.com:443' }),
          REGION,
        ),
      ).toThrow(/bare lowercase hostname/);
    });

    test('a well-formed multi-label domain is accepted', () => {
      const cfg = resolveEntryConfig(privateEnv(), REGION);
      if (cfg.mode !== 'private') throw new Error('expected private mode');
      expect(cfg.privateEntry.domainName).toBe('stratoclave.internal.example.com');
    });
  });
});
