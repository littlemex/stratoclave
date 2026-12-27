import * as cdk from 'aws-cdk-lib';
import * as ssm from 'aws-cdk-lib/aws-ssm';
import { Construct } from 'constructs';

/**
 * Shared helpers used by all Stratoclave CDK stacks.
 *
 * Keeps stack names, SSM Parameter Store paths, and tagging consistent so
 * that ops tooling (scripts) can compose paths deterministically from the
 * prefix alone.
 */

/** Returns the Stratoclave resource name prefix (default `stratoclave`). */
export function getPrefix(): string {
  return process.env.STRATOCLAVE_PREFIX || 'stratoclave';
}

/**
 * Generates a CloudFormation stack name from the prefix and a short id.
 *
 * Example: stackName('stratoclave', 'network') -> 'stratoclave-network'
 *
 * The format is `<prefix>-<id>` (kebab-case). This must match exactly the
 * names of the CloudFormation stacks already deployed in an account so that
 * `cdk diff` / `cdk deploy` addresses the same resources.
 */
/**
 * Stack name for a stack that is PINNED to a region other than the body region.
 *
 * The WAF stack is the case that exists today: a CLOUDFRONT-scope WebACL must
 * live in us-east-1, so every deployment puts one stack there no matter which
 * region its body is in. With an unqualified name, two deployments that share a
 * prefix and differ only in body region both produce `<prefix>-waf` in us-east-1
 * — so the second `cdk deploy` UPDATES the first deployment's WebACL and repoints
 * it at the second deployment's CloudFront distribution. The eight body stacks do
 * not collide, because their region differs; this one does, because its region is
 * fixed.
 *
 * A guard on "the prefix is still the default" was considered and rejected: it
 * detects a default value while claiming to prevent a collision, so it misses the
 * real case (an operator reusing `blue` in a second region) and it is bypassed by
 * the very workaround its error message asks for — copy the env file and set the
 * prefix, to the same value. The naming scheme is what has to make the collision
 * impossible, not a check that has to anticipate it.
 *
 * The body region is appended only when it differs from the pinned region, so the
 * historical single-region deployment keeps the exact stack name it already has.
 * Renaming it would orphan the live WebACL and, until the new stack deployed,
 * leave the edge unprotected — the one outcome worse than the collision.
 */
export function pinnedStackName(
  prefix: string,
  id: string,
  pinnedRegion: string,
  bodyRegion: string
): string {
  return bodyRegion === pinnedRegion
    ? stackName(prefix, id)
    : stackName(prefix, `${id}-${bodyRegion}`);
}

export function stackName(prefix: string, id: string): string {
  return `${prefix}-${id}`;
}

/**
 * Composes an SSM Parameter Store path under `/<prefix>/`.
 *
 * Example: paramPath('stratoclave', 'network/vpc-id') -> '/stratoclave/network/vpc-id'
 *          paramPath('stratoclave', '')               -> '/stratoclave/'
 */
export function paramPath(prefix: string, relativePath: string): string {
  const cleaned = relativePath.replace(/^\/+/, '');
  return cleaned ? `/${prefix}/${cleaned}` : `/${prefix}/`;
}

export interface PutStringParameterProps {
  /** Resource name prefix (used to namespace the parameter path). */
  prefix: string;
  /** Path under `/<prefix>/`, e.g. `network/vpc-id`. */
  relativePath: string;
  /** Parameter value. */
  value: string;
  /** Optional human-readable description. */
  description?: string;
}

/**
 * Creates an SSM Parameter Store entry with a conventional path and tags.
 *
 * Wraps `ssm.StringParameter` so every stack uses the same naming convention
 * without repeating boilerplate.
 */
export function putStringParameter(
  scope: Construct,
  id: string,
  props: PutStringParameterProps
): ssm.StringParameter {
  return new ssm.StringParameter(scope, id, {
    parameterName: paramPath(props.prefix, props.relativePath),
    stringValue: props.value,
    description: props.description,
    tier: ssm.ParameterTier.STANDARD,
  });
}

/**
 * Applies the common tag set (Project, Prefix, Stack) to every resource in
 * the given scope.
 */
export function applyCommonTags(
  scope: Construct,
  prefix: string,
  stackTag: string
): void {
  cdk.Tags.of(scope).add('Project', 'Stratoclave');
  cdk.Tags.of(scope).add('Prefix', prefix);
  cdk.Tags.of(scope).add('Stack', stackTag);
}

/**
 * A positive integer from the environment, or `fallback`.
 *
 * Deploy-time sizing knobs (task CPU, task ceiling, per-target request budget)
 * read through here so a typo cannot quietly shrink a service: a value that is
 * not a positive integer is rejected loudly at synth time rather than silently
 * replaced, because a fleet sized from `NaN` fails in production, not in CI.
 */
export function positiveIntFromEnv(name: string, fallback: number): number {
  const raw = process.env[name];
  if (raw === undefined || raw === '') {
    return fallback;
  }
  return parsePositiveInt(name, raw);
}

/**
 * Like `positiveIntFromEnv`, but `undefined` when the variable is unset.
 *
 * For knobs whose only defensible value comes from a measurement: shipping a
 * plausible-looking default would put a number nobody measured into production,
 * and the consumer can tell "not configured" from "configured to n".
 */
export function optionalPositiveIntFromEnv(name: string): number | undefined {
  const raw = process.env[name];
  if (raw === undefined || raw === '') {
    return undefined;
  }
  return parsePositiveInt(name, raw);
}

/**
 * Decimal digits only, deliberately.
 *
 * `Number()` would accept `1e3`, `0x80`, `1.0` and `" 128 "`, none of which the
 * Python side's `int()` reads the same way. A sizing knob that means one thing at
 * synth and another in the container is worse than one that is rejected, so this
 * takes the narrower of the two input languages.
 */
function parsePositiveInt(name: string, raw: string): number {
  if (!/^[1-9][0-9]*$/.test(raw)) {
    throw new Error(
      `${name} must be a positive decimal integer when set (got ${JSON.stringify(raw)})`,
    );
  }
  return Number(raw);
}

/**
 * What a fleet configuration can actually hold, against what it was asked to hold.
 *
 * The concurrency target is a product statement ("hold 1024 requests"); the knobs
 * are per-task threads, a floor and a ceiling. Two different numbers come out of
 * them and conflating them is how a fleet ends up nominally sized for a target it
 * never reaches:
 *
 *   - `immediate` is floor x per-task. It is what serves a burst, because
 *     autoscaling observes a metric, waits for an alarm and then pays a cold start.
 *   - `sustained` is ceiling x per-task, reachable only if some policy actually
 *     grows the fleet.
 */
export interface CapacityPlanInput {
  target: number;
  minTasks: number;
  maxTasks: number;
  /** In-flight requests one server PROCESS admits. */
  perProcessRequests: number;
  /** Server processes per task (uvicorn workers). */
  workersPerTask: number;
  /** Requests/min/task budget for the ALB policy, or undefined when unset. */
  requestsPerTarget?: number;
}

export interface CapacityPlan {
  immediate: number;
  sustained: number;
  /** Configuration facts worth stating at synth time. */
  notes: string[];
  /** Ways this configuration will not meet its target. */
  warnings: string[];
}

export function capacityPlan(input: CapacityPlanInput): CapacityPlan {
  // Processes are the unit that matters, not tasks: latency tracks requests in
  // flight per process, so a task with four workers admits four times what one
  // with a single worker does at the same per-process ceiling.
  const perTask = input.workersPerTask * input.perProcessRequests;
  const immediate = input.minTasks * perTask;
  const sustained = input.maxTasks * perTask;
  const notes: string[] = [
    `concurrency target ${input.target}: ${immediate} in flight immediately ` +
      `(${input.minTasks} tasks x ${input.workersPerTask} workers x ` +
      `${input.perProcessRequests}), ${sustained} after scale-out ` +
      `(${input.maxTasks} tasks)`,
  ];
  const warnings: string[] = [];

  if (sustained < input.target) {
    warnings.push(
      `the fleet cannot reach its concurrency target: ${input.maxTasks} tasks x ` +
        `${input.workersPerTask} workers x ${input.perProcessRequests} requests = ` +
        `${sustained}, target ${input.target}. Raise BACKEND_MAX_TASKS, or the task ` +
        'CPU so it can run more workers. Raising GATEWAY_SYNC_ROUTE_THREADS instead ' +
        'buys admission at the cost of latency, which is what it was measured to do.',
    );
  }
  if (input.maxTasks > input.minTasks && input.requestsPerTarget === undefined) {
    warnings.push(
      'the fleet may grow but nothing will grow it except CPU tracking, and this ' +
        'workload leaves CPU low while it saturates (measured 25-29% average at ' +
        'the throughput ceiling). Set BACKEND_REQUESTS_PER_TARGET from a sweep.',
    );
  }
  if (immediate < input.target) {
    notes.push(
      `a burst beyond ${immediate} in flight waits for a scale-out; raise ` +
        'BACKEND_MIN_TASKS to absorb the full target immediately, at the cost of ' +
        'idle tasks.',
    );
  }
  return { immediate, sustained, notes, warnings };
}

/**
 * The per-IP, per-5-minute rate a client at the concurrency target can legitimately
 * produce.
 *
 * A rate rule and a concurrency target are the same kind of knob-pair trap as the
 * thread ceilings: state them separately and one silently defeats the other. One
 * client holding `target` requests in flight, each taking at least
 * `fastestRequestSeconds`, issues at most this many requests per window. The
 * default 0.5 s is below the fastest p50 measured on 2026-08-24 (306 ms direct,
 * 597 ms through the gateway), so the result is a ceiling legitimate traffic does
 * not reach rather than an average it might.
 */
export function impliedRatePer5Min(
  target: number,
  fastestRequestSeconds = 0.5,
): number {
  const windowSeconds = 300;
  return Math.ceil((target * windowSeconds) / fastestRequestSeconds);
}

/**
 * The gateway's own first-event budget (#354, PR #375):
 * `backend/mvp/_bedrock_clients.py::READ_TIMEOUT_SECONDS` (120s, the Bedrock
 * client's documented boundary for "the longest plausible silent stretch
 * before a first token"), which `backend/mvp/routing/infrarouter.py`
 * derives `_FIRST_EVENT_TIMEOUT_S` from 1:1.
 *
 * CDK (TypeScript) cannot import a Python constant directly, so this is a
 * second, pinned literal rather than a shared import — the same situation
 * `region-config.ts`'s `DEFAULT_FAILOVER_REGIONS` is in relative to
 * `mvp/routing/chains.py::_DEFAULT_FAILOVER_REGIONS`. Both sides pin the
 * same number and each carries a test that fails the moment it drifts:
 * `backend/tests/test_infrarouter_faults.py::TestFrontDoorTimeoutsCoverTheGatewayBudget`
 * pins the Python literal; `test/apigw-entry.test.ts`'s "every hop in front
 * of the gateway stays at or above its first-event budget" describe block
 * pins, against a real `cdk synth --all` of the production
 * (`cloudfrontOrigin: 'apigw'`) topology, that CloudFront, the internal
 * ALB, and the API Gateway integration all stay at or above it.
 *
 * Issue #380: PR #375 raised the gateway's OWN guard from 10s to this
 * budget, but nothing in front of the gateway moved with it — a legitimate
 * call that goes this long without a byte can still be cut by an
 * intermediary before the gateway's own guard ever gets to decide anything.
 */
export const GATEWAY_FIRST_EVENT_BUDGET_SECONDS = 120;

/**
 * Timeouts shared between the CloudFront-to-ALB hop and the ALB itself,
 * whichever ALB CloudFront is currently talking to (the public one, or the
 * internal one over a VPC origin — see `lib/alb-stack.ts`'s `buildAlb` and
 * `lib/frontend-stack.ts`'s VPC-origin wiring). One constant each, imported
 * by both files, is what makes "the two paths cannot drift" true by
 * construction rather than by a comment: there is only one place either
 * value could change.
 *
 * `ORIGIN_READ_TIMEOUT_SECONDS` (CloudFront's origin read timeout — the
 * gap-between-bytes timeout, not a whole-response cap — streaming responses
 * rely on the backend's own keepalive behaviour between bytes, not on this
 * number, for how long they may run in total): set to
 * `GATEWAY_FIRST_EVENT_BUDGET_SECONDS` itself, the account's current ceiling
 * — confirmed read-only against this account's real CloudFront quota
 * (`aws service-quotas get-service-quota --service-code cloudfront
 * --quota-code L-AECE9FA7`, "Response timeout per origin", 2026-12-23: both
 * the AWS default and this account's current value are `1-120 seconds`,
 * Adjustable=true). 120 is the largest value this stack can set WITHOUT
 * first requesting a quota increase, so it closes the overwhelming majority
 * of the #380 gap (previously 60s, half the gateway's own budget) but
 * leaves NO margin, and the two clocks are not symmetric: CloudFront's
 * clock on this hop starts BEFORE the gateway's own
 * `asyncio.wait_for(timeout=120)` does (CloudFront forwards the request
 * through API Gateway and the NLB/ALB, and the request is then parsed,
 * authenticated and routed, before the gateway's own timer starts) — so
 * for ANY legitimate call whose first byte takes close to the full 120s
 * (which, per #354, is exactly the case this budget exists to cover), this
 * CDK change narrows the #380 gap from "every such call fails at 60s" down
 * to "CloudFront's own, earlier-started 120s clock will typically still
 * expire a little before the gateway's own guard would otherwise have
 * decided anything" — not a rare, hairline race, and not fully closed.
 * Closing it needs an ACTUAL CloudFront service-quota increase above 120s
 * (`L-AECE9FA7`, Adjustable=true) — not requested by this change (an
 * account-level support request, out of scope for a CDK change, and not
 * something a read-only check can verify in advance); tracked as a
 * followup, not silently assumed away.
 *
 * SEPARATELY, and also NOT closed by this change: `_FIRST_EVENT_TIMEOUT_S`
 * bounds ONE Bedrock attempt. `infrarouter.py`'s own PR #375 documents that
 * a chain which fails over from one hung target to another can cost the
 * client up to TWO full `_FIRST_EVENT_TIMEOUT_S` windows of silence before
 * anything is sent back — a case this fix does not size either timeout
 * against, because #380's own repro and #354's real-world evidence are
 * both a SINGLE slow-but-legitimate attempt, not a multi-target failover
 * chain; sizing CloudFront or the ALB to cover that larger, already-
 * accepted (per #375) worst case is a separate, larger followup, not this
 * PR's claim.
 *
 * `ORIGIN_KEEPALIVE_TIMEOUT_SECONDS` is a different thing entirely — how
 * long CloudFront keeps an idle, already-finished connection open for
 * reuse BETWEEN requests, not a gap inside one in-flight response — so it
 * is not part of the #380 fix and stays at 60s (well under its own 300s
 * quota ceiling, `L-7429AF8A`).
 *
 * `ALB_IDLE_TIMEOUT_SECONDS`: an ALB's idle timeout carries no AWS quota at
 * all (1-4000 seconds, set directly); set to
 * `GATEWAY_FIRST_EVENT_BUDGET_SECONDS` plus a flat 30s margin, so this hop
 * — unlike CloudFront's — does not race the gateway's own guard for a
 * SINGLE attempt (the multi-target failover case above still applies here
 * too). AWS's own guidance is that a target's keep-alive timeout stay
 * GREATER than this value; `iac/bin/iac.ts`'s
 * `backendUvicornKeepaliveTimeoutSeconds` derives uvicorn's
 * `--timeout-keep-alive` from this same constant so the two cannot drift
 * apart (`backend/entrypoint.sh`) — uvicorn previously ran at its own 5s
 * default, already below the OLD 60s value here, and this change would
 * have widened that pre-existing gap further without it.
 */
export const ORIGIN_READ_TIMEOUT_SECONDS = GATEWAY_FIRST_EVENT_BUDGET_SECONDS;
export const ORIGIN_KEEPALIVE_TIMEOUT_SECONDS = 60;
export const ALB_IDLE_TIMEOUT_SECONDS = GATEWAY_FIRST_EVENT_BUDGET_SECONDS + 30;

/**
 * #415: how long a streamed response may run, and what that asks of the task
 * serving it. The timeouts above are all gap-between-bytes clocks, which the
 * backend's keepalive frames (`backend/mvp/_sse_keepalive.py`) reset. These are
 * not.
 *
 * `API_GATEWAY_MAX_STREAM_SECONDS`: the REST API's integration timeout with
 * response streaming, 15 minutes, a hard AWS limit. `APIGW_STREAM_MAX_SECONDS`
 * is what the backend is given as `STREAM_MAX_SECONDS` behind it, 30 s
 * earlier, so the client receives an error frame and not a dropped connection.
 *
 * `BACKEND_DEREGISTRATION_DELAY_SECONDS`: how long the ALB lets requests in
 * flight finish on a task being replaced or scaled in. At 30 s every deploy and
 * scale-in cut the long streams on that task. ECS sends SIGTERM only after
 * this drain, and draining ends early once nothing is in flight.
 *
 * `BACKEND_STOP_TIMEOUT_SECONDS`: SIGTERM to SIGKILL; 120 is Fargate's maximum.
 */
export const API_GATEWAY_MAX_STREAM_SECONDS = 900;
export const APIGW_STREAM_MAX_SECONDS = API_GATEWAY_MAX_STREAM_SECONDS - 30;
export const BACKEND_DEREGISTRATION_DELAY_SECONDS = API_GATEWAY_MAX_STREAM_SECONDS;
export const BACKEND_STOP_TIMEOUT_SECONDS = 120;

/**
 * The listener port on the `STRATOCLAVE_ENTRY=both` shared internal ALB that
 * CloudFront's VPC origin always lands on. `lib/alb-stack.ts`'s internal ALB
 * build always forwards :80 on plain HTTP and never redirects it (see that
 * file's `entryMode` prop doc for why); the PrivateLink NLB target is the
 * SAME ALB's other listener, :443, fixed by the HTTPS protocol an
 * `elbv2.ApplicationListener` with a certificate always uses — not a
 * separate knob this constant needs to carry.
 *
 * `bin/iac.ts` passes this value to the backend container as
 * `STRATOCLAVE_BOTH_CLOUDFRONT_PORT`, read by `backend/core/forwarded_port.py`.
 * Round-1 implementation review, should-fix 3: before this constant existed,
 * the CloudFront listener port was a literal `"80"` hardcoded independently
 * in both `iac/lib/alb-stack.ts` (as the port number on the listener itself)
 * and `backend/core/forwarded_port.py` (as the value `X-Forwarded-Port` is
 * compared against) — two copies that a future change to either file could
 * silently drift apart. This constant removes the Python side's copy
 * entirely: the backend no longer hardcodes "80" at all, only the env var
 * this constant populates.
 */
export const BOTH_MODE_CLOUDFRONT_LISTENER_PORT = 80;

/**
 * Trusted `X-Forwarded-For` hops on the CloudFront leg of the
 * `STRATOCLAVE_ENTRY=both` shared ALB — the SAME figure
 * `backend/core/rate_limit.py`'s own `RATE_LIMIT_TRUSTED_HOPS` default (1)
 * encodes for a plain CloudFront → ALB → ECS topology, carried here as its
 * own constant rather than read from that variable, because `both` mode
 * forces `RATE_LIMIT_TRUSTED_HOPS=0` on the container precisely so an older
 * backend image — built before `backend/core/forwarded_port.py` existed,
 * with no leg classifier of its own — trusts no XFF at all on this shared
 * ALB by default, rather than inheriting whatever single-leg value an
 * operator had set for a plain `cloudfront`-entry deployment. Only a
 * backend new enough to read `STRATOCLAVE_BOTH_CLOUDFRONT_TRUSTED_HOPS`
 * (this constant's value) ever trusts XFF on the CloudFront leg in `both`
 * mode at all.
 *
 * Not operator-configurable in `both` mode the way `RATE_LIMIT_TRUSTED_HOPS`
 * is for a plain `cloudfront` deployment: `both`'s shared ALB has exactly
 * one possible topology by construction (CloudFront's VPC origin talks
 * directly to this ALB, with no custom WAF or extra proxy hop the
 * `cloudfront → ALB → ECS` figure of 1 would ever need adjusting for), so
 * there is nothing for a knob to vary.
 */
export const BOTH_MODE_CLOUDFRONT_TRUSTED_HOPS = 1;

/** Fargate CPU units in one vCPU. */
export const CPU_UNITS_PER_VCPU = 1024;

/**
 * How many server processes a task of this size can actually run.
 *
 * Each process has its own GIL, which is what makes more than one worthwhile:
 * measured on 2026-08-25, latency tracked requests in flight per PROCESS (390 ms
 * at 4, 1331 ms at 32, 7706 ms at 128) while task CPU stayed under 70%. But a
 * worker with no core to run on gains nothing — N processes on one vCPU still
 * execute one bytecode stream at a time — so the count follows the task's vCPU
 * rather than the concurrency target.
 */
export function workersForCpuUnits(cpuUnits: number): number {
  return Math.max(1, Math.floor(cpuUnits / CPU_UNITS_PER_VCPU));
}
