import { resolveEcsEgressMode, type Env } from '../lib/egress-config';

/**
 * In-process tests for `STRATOCLAVE_ECS_EGRESS` resolution (lib/egress-config.ts),
 * the egress half of the VPC Block Public Access fix. Same convention as
 * entry-config.test.ts / region-decoupling.test.ts: no `cdk synth`
 * subprocess, so these are fast and deterministic.
 */
describe('resolveEcsEgressMode', () => {
  test('unset STRATOCLAVE_ECS_EGRESS defaults to "public" (byte-identical to today)', () => {
    expect(resolveEcsEgressMode({})).toBe('public');
  });

  test('explicit empty string also defaults to "public"', () => {
    // Same convention as entry-config.ts / region-config.ts: `??` alone
    // would not catch an explicit empty string, and an operator's deploy
    // tooling stripping a variable to empty rather than removing it is a
    // real shape that must behave the same as unset.
    const env: Env = { STRATOCLAVE_ECS_EGRESS: '' };
    expect(resolveEcsEgressMode(env)).toBe('public');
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

  test('an unrecognised value is refused, listing the closed set', () => {
    expect(() => resolveEcsEgressMode({ STRATOCLAVE_ECS_EGRESS: 'nat' })).toThrow(
      /STRATOCLAVE_ECS_EGRESS must be one of public, isolated \(got "nat"\)/,
    );
  });
});
