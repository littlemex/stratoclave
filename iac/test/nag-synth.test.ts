import { execFileSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { hermeticSynthEnv } from './_hermetic-synth';

/**
 * Runs the REAL `bin/iac.ts` entrypoint through `cdk synth`, with every
 * context-gated stack turned on, and asserts cdk-nag reports zero unsuppressed
 * `AwsSolutions-*` findings.
 *
 * This closes a gap `bin/iac.ts` used to document about itself in a comment: a
 * stack missing from the `NagSuppressions.addStackSuppressions` block only
 * failed at the point somebody actually deployed it, because `cdk synth` was
 * not part of the jest suite. `quotaReconcilerStack` was exactly that stack —
 * three `AwsSolutions-IAM4`/`AwsSolutions-IAM5` findings surfaced only on a
 * real from-scratch deploy of a fresh account, well after this repo's own
 * unit tests (including `quota-reconciler-stack.test.ts`, which synthesizes
 * the stack in isolation and never runs the `AwsSolutionsChecks` Aspect) had
 * all passed. This file exercises the Aspect the way a real deploy does: via
 * the app entrypoint, with the flag combination a real deploy needs.
 *
 * Each test gets its OWN `-o` output directory via `fs.mkdtempSync`.
 * `region-decoupling.test.ts` records that an earlier subprocess-`cdk-synth`
 * approach was removed because it raced on a SHARED `cdk.out` under parallel
 * jest workers; a unique temp directory per invocation is what avoids
 * repeating that failure mode here.
 */
describe('cdk synth (real bin/iac.ts) — every context-gated stack, cdk-nag must report zero errors', () => {
  const iacDir = path.resolve(__dirname, '..');

  function synth(
    contextFlags: string[],
    extraEnv: Record<string, string> = {},
  ): { failed: boolean; output: string } {
    const outDir = fs.mkdtempSync(path.join(os.tmpdir(), 'stratoclave-nag-synth-'));
    const env = hermeticSynthEnv({
      CDK_DEFAULT_ACCOUNT: '123456789012',
      CDK_DEFAULT_REGION: 'us-east-1',
      STRATOCLAVE_REGION: 'us-east-1',
      STRATOCLAVE_PREFIX: 'nagtest',
      ...extraEnv,
    });
    const args = ['cdk', 'synth', '--all', '-o', outDir, '--quiet'];
    for (const flag of contextFlags) args.push('-c', flag);
    try {
      const stdout = execFileSync('npx', args, {
        cwd: iacDir,
        env,
        encoding: 'utf-8',
        stdio: 'pipe',
      });
      return { failed: false, output: stdout };
    } catch (e: unknown) {
      const err = e as { stdout?: string; stderr?: string };
      return { failed: true, output: `${err.stdout ?? ''}\n${err.stderr ?? ''}` };
    } finally {
      fs.rmSync(outDir, { recursive: true, force: true });
    }
  }

  test(
    'all four scheduled-Lambda stacks enabled: synth succeeds with zero AwsSolutions errors',
    () => {
      const result = synth(
        [
          'quotaReconciler=true',
          'quotaGrants=true',
          'ledgerProjector=true',
          'certificateScheduler=true',
        ],
        // This test is about the scheduled-Lambda stacks, not the
        // CloudFront origin -- pinned to the pre-#352 `vpc` origin so it
        // does not also need STRATOCLAVE_ORIGIN_VERIFY_SECRET for the new
        // silent `apigw` default. The three origin-specific cases below
        // already cover apigw/isolated on their own.
        { LAMBDA_IMAGE_TAG: 'lambda-nag-synth-test', STRATOCLAVE_CLOUDFRONT_ORIGIN: 'vpc' },
      );
      const errorLines = result.output
        .split('\n')
        .filter((line) => line.includes('[Error at') && line.includes('AwsSolutions-'));
      expect(errorLines).toEqual([]);
      expect(result.failed).toBe(false);
    },
    120_000,
  );

  test(
    'quota-reconciler / quota-grants refuse to synth without an explicit LAMBDA_IMAGE_TAG',
    () => {
      const result = synth(['quotaReconciler=true', 'quotaGrants=true'], {
        STRATOCLAVE_CLOUDFRONT_ORIGIN: 'vpc',
      });
      expect(result.failed).toBe(true);
      expect(result.output).toMatch(/LAMBDA_IMAGE_TAG must be set/);
    },
    60_000,
  );

  test(
    "quota-reconciler refuses to synth when LAMBDA_IMAGE_TAG collides with the backend's IMAGE_TAG",
    () => {
      const result = synth(['quotaReconciler=true'], {
        LAMBDA_IMAGE_TAG: 'latest',
        STRATOCLAVE_CLOUDFRONT_ORIGIN: 'vpc',
      });
      expect(result.failed).toBe(true);
      expect(result.output).toMatch(/must not equal the ECS backend's IMAGE_TAG/);
    },
    60_000,
  );

  test(
    'STRATOCLAVE_ENTRY=private: synth succeeds with zero AwsSolutions errors',
    () => {
      const result = synth([], {
        STRATOCLAVE_ENTRY: 'private',
        STRATOCLAVE_PRIVATE_CERTIFICATE_ARN:
          'arn:aws:acm:us-east-1:123456789012:certificate/11111111-2222-3333-4444-555555555555',
        STRATOCLAVE_PRIVATE_DOMAIN: 'stratoclave.internal.example.com',
        STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS: 'arn:aws:iam::123456789012:root',
      });
      const errorLines = result.output
        .split('\n')
        .filter((line) => line.includes('[Error at') && line.includes('AwsSolutions-'));
      expect(errorLines).toEqual([]);
      expect(result.failed).toBe(false);
    },
    120_000,
  );

  test(
    'STRATOCLAVE_ENTRY=both: synth succeeds with zero AwsSolutions errors (the ELB2 blanket suppression is stripped for its real access logs, same as private)',
    () => {
      const result = synth([], {
        STRATOCLAVE_ENTRY: 'both',
        STRATOCLAVE_PRIVATE_CERTIFICATE_ARN:
          'arn:aws:acm:us-east-1:123456789012:certificate/11111111-2222-3333-4444-555555555555',
        STRATOCLAVE_PRIVATE_DOMAIN: 'stratoclave.internal.example.com',
        STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS: 'arn:aws:iam::123456789012:root',
      });
      const errorLines = result.output
        .split('\n')
        .filter((line) => line.includes('[Error at') && line.includes('AwsSolutions-'));
      expect(errorLines).toEqual([]);
      expect(result.failed).toBe(false);
    },
    120_000,
  );

  test(
    'STRATOCLAVE_CLOUDFRONT_ORIGIN=vpc-expand: synth succeeds with zero AwsSolutions errors (two ALBs at once)',
    () => {
      const result = synth([], { STRATOCLAVE_CLOUDFRONT_ORIGIN: 'vpc-expand' });
      const errorLines = result.output
        .split('\n')
        .filter((line) => line.includes('[Error at') && line.includes('AwsSolutions-'));
      expect(errorLines).toEqual([]);
      expect(result.failed).toBe(false);
    },
    120_000,
  );

  test(
    'STRATOCLAVE_CLOUDFRONT_ORIGIN=apigw: synth succeeds with zero AwsSolutions errors (REST API + VPC Link + dedicated NLB)',
    () => {
      const result = synth([], {
        STRATOCLAVE_CLOUDFRONT_ORIGIN: 'apigw',
        STRATOCLAVE_ORIGIN_VERIFY_SECRET: 'a'.repeat(32),
      });
      const errorLines = result.output
        .split('\n')
        .filter((line) => line.includes('[Error at') && line.includes('AwsSolutions-'));
      expect(errorLines).toEqual([]);
      expect(result.failed).toBe(false);
    },
    120_000,
  );

  test(
    'STRATOCLAVE_ECS_EGRESS=isolated (combined with the apigw ingress): synth succeeds with zero AwsSolutions errors (interface + gateway VPC endpoints)',
    () => {
      const result = synth([], {
        STRATOCLAVE_CLOUDFRONT_ORIGIN: 'apigw',
        STRATOCLAVE_ORIGIN_VERIFY_SECRET: 'a'.repeat(32),
        STRATOCLAVE_ECS_EGRESS: 'isolated',
      });
      const errorLines = result.output
        .split('\n')
        .filter((line) => line.includes('[Error at') && line.includes('AwsSolutions-'));
      expect(errorLines).toEqual([]);
      expect(result.failed).toBe(false);
    },
    120_000,
  );
});
