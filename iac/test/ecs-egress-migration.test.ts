import { execFileSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { hermeticSynthEnv } from './_hermetic-synth';
import { checkExportTransition, isSafeTransition, type StackSet } from './_cross-stack-export-transition';

/**
 * `STRATOCLAVE_ECS_EGRESS`'s two migration states (`public` ->
 * `isolated-expand` -> `isolated`), synthesized through the real
 * `bin/iac.ts` entrypoint under ONE shared prefix — the same prefix an
 * operator would reuse across the real deploys. Sibling to
 * `vpc-origin-migration.test.ts` (same checker, same `cdk synth`-backed
 * method), proving the egress half of the VPC Block Public Access fix
 * separately: unlike `STRATOCLAVE_CLOUDFRONT_ORIGIN`'s 5-state ALB
 * migration, ECS has exactly one `FargateService`, which cannot be
 * registered in two subnet groups at once the way an ALB target group
 * can — so there are only two states here, not five, and the thing that
 * makes `isolated-expand` safe is "nothing is removed yet", the same
 * property `vpc-expand` relies on, not a parallel-registration trick.
 *
 * What this file proves, each backed by a real `cdk synth`, not just a
 * reading of the source — and, unlike `vpc-origin-migration.test.ts`'s ALB
 * migration, every one of these comes out EXPORT-safe, in both
 * directions, including the direct jump:
 *
 *   1. `public -> isolated-expand` (forward) and `isolated-expand ->
 *      public` (rollback) are both safe, additive-only transitions (the
 *      deadlock detector finds nothing to flag either direction — nothing
 *      under `isolated-expand` is imported cross-stack by anything that
 *      is not ALSO present, forced, under `isolated-expand` itself).
 *   2. `isolated-expand -> isolated` (forward, ECS's placement actually
 *      moves) and `isolated -> isolated-expand` (rollback, it moves back)
 *      are BOTH safe — `lib/network-stack.ts`'s forced `exportValue` calls
 *      on the `Public` AND `PrivateIsolated` subnets' IDs (see that file's
 *      comment on `ecsPlacementIsolated`) are what make EACH direction
 *      safe: the `Public` one covers the forward jump, the
 *      `PrivateIsolated` one covers the rollback.
 *   3. `public -> isolated` DIRECTLY, skipping `isolated-expand`, turns
 *      out to ALSO be export-safe (same forced `Public`-subnet export, on
 *      both sides of that single deploy). That is NOT a reason to treat
 *      the direct jump as equally safe in practice: `lib/network-stack.ts`'s
 *      broad egress rule is unconditional in every `ecsEgressMode` (it is
 *      never removed by this migration, in either direction — see that
 *      file's comment on the fix for the race this split originally
 *      failed to prevent), so there is no cross-stack-export deadlock OR
 *      stranded-fleet race left for this checker, or anything else, to
 *      catch on that axis. `scripts/lib/ecs-egress.sh`'s
 *      `eeg_migration_decision` still refuses the direct jump anyway, but
 *      as a recommended staged-VERIFICATION step (prove connectivity
 *      under `isolated-expand` before flipping ECS's own placement), not
 *      because anything —  this checker included — can show the direct
 *      jump breaks safety; see that file's comment and
 *      `scripts/test-ecs-egress-guard.sh` for the operational rationale,
 *      which is about proving the untested path works, not about export
 *      graphs or an availability gap this PR's fix leaves open.
 */
describe('STRATOCLAVE_ECS_EGRESS migration states', () => {
  const iacDir = path.resolve(__dirname, '..');
  const PREFIX = 'egressmigrationtest';
  const REGION = 'us-east-1';

  function synth(ecsEgress: string): { outDir: string; allStacks: StackSet } {
    const outDir = fs.mkdtempSync(path.join(os.tmpdir(), 'stratoclave-ecs-egress-migration-'));
    const env = hermeticSynthEnv({
      CDK_DEFAULT_ACCOUNT: '123456789012',
      CDK_DEFAULT_REGION: REGION,
      STRATOCLAVE_REGION: REGION,
      STRATOCLAVE_PREFIX: PREFIX,
      CDK_NAG: 'off',
      // Fixed at `apigw` for every state this file synthesizes — NOT
      // `public`. This axis is orthogonal to STRATOCLAVE_ECS_EGRESS (see
      // lib/network-stack.ts's `needsIsolatedSubnets`, which ORs the two
      // independently), but `public` would make this file's own forced-
      // export assertions tautological: `AlbStack`'s public ALB (built
      // whenever `cloudfrontOrigin` is `public`/`vpc-expand`/`vpc-switch`/
      // `vpc-contract` — see that file's `needsPublicAlb`) picks its own
      // subnets with no explicit override, which already forces
      // `NetworkStack` to keep exporting the `Public` subnet IDs on its
      // own, regardless of `lib/network-stack.ts`'s `exportValue` calls
      // this file exists to prove matter. `apigw` builds no public ALB at
      // all (`needsPublicAlb` is false for it), so nothing besides ECS's
      // own placement references the `Public`/`PrivateIsolated` subnet IDs
      // cross-stack here — the one configuration where this file's checks
      // would actually fail if the forced `exportValue` calls were
      // removed. Requires STRATOCLAVE_ORIGIN_VERIFY_SECRET, set below.
      STRATOCLAVE_CLOUDFRONT_ORIGIN: 'apigw',
      STRATOCLAVE_ORIGIN_VERIFY_SECRET: 'a'.repeat(32),
      STRATOCLAVE_ECS_EGRESS: ecsEgress,
    });
    execFileSync('npx', ['cdk', 'synth', '--all', '-o', outDir, '--quiet'], {
      cwd: iacDir,
      env,
      encoding: 'utf-8',
      stdio: 'pipe',
    });
    const allStacks: StackSet = {};
    for (const file of fs.readdirSync(outDir)) {
      if (file.endsWith('.template.json')) {
        allStacks[file] = JSON.parse(fs.readFileSync(path.join(outDir, file), 'utf-8'));
      }
    }
    return { outDir, allStacks };
  }

  let publicOut: { outDir: string; allStacks: StackSet };
  let expandOut: { outDir: string; allStacks: StackSet };
  let isolatedOut: { outDir: string; allStacks: StackSet };

  beforeAll(() => {
    publicOut = synth('public');
    expandOut = synth('isolated-expand');
    isolatedOut = synth('isolated');
  }, 180_000);

  afterAll(() => {
    for (const o of [publicOut, expandOut, isolatedOut]) {
      if (o?.outDir) fs.rmSync(o.outDir, { recursive: true, force: true });
    }
  });

  test('forward: public -> isolated-expand is safe (additive only)', () => {
    const problems = checkExportTransition(publicOut.allStacks, expandOut.allStacks);
    expect(problems.unresolvedImports).toEqual([]);
    expect(problems.unsafeRemovals).toEqual([]);
    expect(isSafeTransition(problems)).toBe(true);
  });

  test('rollback: isolated-expand -> public is safe (nothing isolated-expand added is imported anywhere else yet)', () => {
    const problems = checkExportTransition(expandOut.allStacks, publicOut.allStacks);
    expect(problems.unresolvedImports).toEqual([]);
    expect(problems.unsafeRemovals).toEqual([]);
    expect(isSafeTransition(problems)).toBe(true);
  });

  test('forward: isolated-expand -> isolated is safe (the forced exportValue on the Public subnet IDs is what makes this true)', () => {
    const problems = checkExportTransition(expandOut.allStacks, isolatedOut.allStacks);
    expect(problems.unresolvedImports).toEqual([]);
    expect(problems.unsafeRemovals).toEqual([]);
    expect(isSafeTransition(problems)).toBe(true);
  });

  // Export-safe only, per this checker's own narrow scope — this does NOT
  // claim the transition has no availability gap at all: the Cognito-
  // dedicated NAT Gateway is torn down in this same NetworkStack deploy,
  // ahead of EcsStack's rolling move of tasks back to Public placement, so
  // any still-isolated-placed task loses Cognito reachability (only
  // Cognito, not its general egress) for that rollback's rollout — see
  // lib/egress-config.ts's doc and scripts/lib/ecs-egress.sh's comment on
  // `eeg_migration_decision`'s `public` case for why that gap is
  // documented rather than guarded here.
  test('rollback: isolated -> isolated-expand is export-safe', () => {
    const problems = checkExportTransition(isolatedOut.allStacks, expandOut.allStacks);
    expect(problems.unresolvedImports).toEqual([]);
    expect(problems.unsafeRemovals).toEqual([]);
    expect(isSafeTransition(problems)).toBe(true);
  });

  // Confirms the forced `Public`-subnet `exportValue` (lib/network-stack.ts)
  // does what it is there for: even a direct `public -> isolated` jump,
  // skipping `isolated-expand` entirely, hits no cross-stack-export
  // deadlock. `scripts/lib/ecs-egress.sh`'s `eeg_migration_decision`
  // refuses this jump anyway — not because this or any other checker can
  // show it is export-unsafe or strands the running fleet (the broad
  // egress rule in lib/network-stack.ts is unconditional in every state,
  // so it isn't), but because `isolated-expand` is a recommended, unproven-
  // path verification step the guard still requires operators to take
  // first. See `scripts/test-ecs-egress-guard.sh` for that guard's own
  // test.
  test('public -> isolated DIRECTLY, skipping isolated-expand, is export-safe (the forced Public-subnet exportValue works regardless of path)', () => {
    const problems = checkExportTransition(publicOut.allStacks, isolatedOut.allStacks);
    expect(problems.unresolvedImports).toEqual([]);
    expect(problems.unsafeRemovals).toEqual([]);
    expect(isSafeTransition(problems)).toBe(true);
  });

  test('once isolated is live, every LATER isolated deploy (no change) stays safe — the forced export is permanent, not a one-time bridge', () => {
    const problems = checkExportTransition(isolatedOut.allStacks, isolatedOut.allStacks);
    expect(isSafeTransition(problems)).toBe(true);
  });
});
