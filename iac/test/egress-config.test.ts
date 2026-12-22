import { resolveEcsEgressMode, type Env } from '../lib/egress-config';

/**
 * In-process tests for `STRATOCLAVE_ECS_EGRESS` resolution (lib/egress-config.ts),
 * the egress half of the VPC Block Public Access fix. Same convention as
 * entry-config.test.ts / region-decoupling.test.ts: no `cdk synth`
 * subprocess, so these are fast and deterministic.
 */
describe('resolveEcsEgressMode', () => {
  test('unset STRATOCLAVE_ECS_EGRESS defaults to "isolated" (fix for #352)', () => {
    expect(resolveEcsEgressMode({})).toBe('isolated');
  });

  test('explicit empty string also defaults to "isolated"', () => {
    // Same convention as entry-config.ts / region-config.ts: `??` alone
    // would not catch an explicit empty string, and an operator's deploy
    // tooling stripping a variable to empty rather than removing it is a
    // real shape that must behave the same as unset.
    const env: Env = { STRATOCLAVE_ECS_EGRESS: '' };
    expect(resolveEcsEgressMode(env)).toBe('isolated');
  });

  test('is case-insensitive and tolerates surrounding whitespace', () => {
    expect(resolveEcsEgressMode({ STRATOCLAVE_ECS_EGRESS: '  Isolated ' })).toBe('isolated');
  });

  test('explicit "public" is honoured', () => {
    expect(resolveEcsEgressMode({ STRATOCLAVE_ECS_EGRESS: 'public' })).toBe('public');
  });

  test('explicit "isolated" is honoured', () => {
    expect(resolveEcsEgressMode({ STRATOCLAVE_ECS_EGRESS: 'isolated' })).toBe('isolated');
  });

  // `isolated-expand`: the egress half's own 2-phase migration state (see
  // lib/egress-config.ts's doc) — an existing `public`-egress deployment
  // runs this as its own deploy before `isolated`, as a recommended
  // staged-verification step. NOT to avoid a cross-stack-export deadlock:
  // `test/ecs-egress-migration.test.ts` proves the OPPOSITE, that a direct
  // `public` -> `isolated` jump is export-safe too (the forced `Public`
  // subnet `exportValue` and the unconditional-in-every-mode broad egress
  // rule in `lib/network-stack.ts` both make that jump safe on their own
  // axes). See that file's header comment for the real reason the guard
  // still steers through this state first.
  test('explicit "isolated-expand" is honoured', () => {
    expect(resolveEcsEgressMode({ STRATOCLAVE_ECS_EGRESS: 'isolated-expand' })).toBe('isolated-expand');
  });

  test('"isolated-expand" is case-insensitive and tolerates surrounding whitespace', () => {
    expect(resolveEcsEgressMode({ STRATOCLAVE_ECS_EGRESS: '  Isolated-Expand ' })).toBe('isolated-expand');
  });

  test('an unrecognised value is refused, listing the closed set', () => {
    expect(() => resolveEcsEgressMode({ STRATOCLAVE_ECS_EGRESS: 'nat' })).toThrow(
      /STRATOCLAVE_ECS_EGRESS must be one of public, isolated-expand, isolated \(got "nat"\)/,
    );
  });
});
