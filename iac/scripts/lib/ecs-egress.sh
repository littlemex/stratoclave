#!/bin/bash
# Pure decision functions for STRATOCLAVE_ECS_EGRESS parsing and its own
# public-to-isolated migration guard — the egress-half sibling of
# scripts/lib/cloudfront-origin.sh (that file's header doc explains why the
# two are factored out this way: testable with plain string/exit-code
# assertions, no stubbed `aws` CLI, no env reads or `aws` calls inside this
# file itself).
#
# See lib/egress-config.ts's own doc for the full design: unlike
# STRATOCLAVE_CLOUDFRONT_ORIGIN's ALB migration (which has a second ALB to
# register in parallel before retargeting), ECS has exactly one
# FargateService, which can only be placed in one subnet group at a time —
# so this migration has two states, not five: `isolated-expand` prepares
# the isolated path additively (new VPC endpoints, a new narrower
# security-group rule, placement unchanged), and `isolated` actually moves
# the running service, in the one deploy that needs the guard below.
#
# No function here calls `exit`: each returns 0 (allow/valid) or 1
# (refuse/invalid), printing an explanatory message to stdout when it
# returns 1, same convention as cloudfront-origin.sh.

# Trim leading/trailing whitespace and lowercase — the same bash
# re-implementation `cfo_normalize` (cloudfront-origin.sh) uses of
# `resolveEcsEgressMode`'s `.trim().toLowerCase()` in lib/egress-config.ts.
# "Re-implementation", not "reuse": this shell script and that TypeScript
# function are two separate pieces of code that must each be kept doing the
# same thing, not one shared implementation — the tests pin that parity
# (e.g. the "internal whitespace survives trim" case both this file's and
# that file's own tests assert identically), but nothing here calls into
# the CDK app or vice versa.
eeg_normalize() {
  printf '%s' "$1" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' | tr '[:upper:]' '[:lower:]'
}

# 0 if `$1` (already normalized) is a valid STRATOCLAVE_ECS_EGRESS value.
eeg_validate() {
  case "$1" in
    public|isolated-expand|isolated) return 0 ;;
    *) return 1 ;;
  esac
}

# The egress migration guard's decision, given already-resolved facts:
#   $1 requested   the normalized STRATOCLAVE_ECS_EGRESS for THIS run
#   $2 live_egress NetworkStack's current live `EcsEgressMode` CfnOutput
#                  value ("public", "isolated-expand", or "isolated"), or
#                  "" if the stack has never been deployed (a fresh
#                  deployment, or `describe-stacks` failed/found nothing).
#
# Returns 0 (allow) or 1 (refuse, with a message on stdout).
#
# Unlike `cfo_migration_decision`'s ALB migration, this is NOT guarding
# against a cross-stack-export deadlock on the forward path: lib/network-
# stack.ts forces a permanent `exportValue` on the `Public` subnets' IDs
# once `ecsPlacementIsolated`, which makes a DIRECT `public -> isolated`
# jump export-safe too (the export is present, forced, on both sides of
# that single deploy).
#
# It is also NOT guarding against the availability race an earlier version
# of this fix actually had: that version tied removal of
# `ecsSecurityGroup`'s broad `Peer.anyIpv4()` egress rule to
# `ecsPlacementIsolated`, so a direct `public -> isolated` jump removed that
# rule in the SAME `NetworkStack` deploy that also flips ECS's placement —
# and because `cdk deploy --all` always finishes `NetworkStack`'s update in
# full before `EcsStack`'s own, later, rolling update even starts, that
# stranded the ENTIRE currently-running fleet (100%, not just stragglers)
# for the whole rollout, not only whichever tasks had not yet been replaced.
# The fix: the broad rule is now unconditional in EVERY `ecsEgressMode`,
# including `isolated` (see lib/network-stack.ts's comment above
# `buildsIsolatedEgressInfra`) — it is never removed by this migration, in
# either direction, so there is no fleet-stranding race left on this axis
# for the direct jump, or anything else, to hit.
#
# What this still refuses on the FORWARD path is a RECOMMENDED
# staged-verification requirement, not a safety one: prove the isolated
# subnet group's new VPC endpoints and narrower security-group rule
# actually carry real traffic, with ECS still safely placed in the `Public`
# subnet group the whole time, before also trusting the placement move
# itself. `scripts/deploy-all.sh`'s `check_ecs_egress_migration_guard`
# additionally lets the direct jump through anyway once VPC Block Public
# Access is confirmed active in this account/region:
# `check_vpc_bpa_compatibility` (same file) refuses `isolated-expand`
# outright under active BPA (ECS is still Public-placed under it, which BPA
# breaks the same way it breaks plain `public`), so the staged state is
# unreachable there, and a live `public` fleet is already failing its own
# egress under BPA — nothing healthy is left to protect by staging in that
# case.
#
# The REVERSE path (rolling back) has a real, not merely recommended, gap
# this function also refuses: a direct `isolated -> public` jump is the
# mirror image of the exact bug the forward-path fix above describes —
# `ecsPlacementIsolated` going false in one deploy tears down the isolated
# subnet group's VPC endpoints, narrower security-group rule, AND the
# Cognito-dedicated NAT Gateway (`lib/network-stack.ts`'s
# `ecsPlacementIsolated` block) in the SAME `NetworkStack` update that
# flips ECS's placement back — and because that update always finishes
# before `EcsStack`'s own, later, rolling update even starts, every task
# still isolated-placed and mid-rollout at that instant loses essentially
# ALL of its egress (Bedrock/STS/DynamoDB/ECR/Logs, not just Cognito) for
# the rest of that rollout, before its own Public-placed replacement (using
# the broad rule, which was never removed) takes over. `isolated ->
# isolated-expand` first avoids that: it moves ECS's placement back to
# `Public` WITHOUT touching the isolated subnet group's endpoints or
# security-group rule at all (those stay through `isolated-expand`, see
# lib/egress-config.ts's doc), so there is no still-isolated-placed task
# left to strand by the time anything is torn down. See
# lib/egress-config.ts's own doc for the narrower, Cognito-only gap that
# step itself still has (the Cognito NAT Gateway specifically, not the
# general egress rule), which is left documented rather than guarded here.
# See lib/network-stack.ts's `ecsPlacementIsolated` comment for the full
# reasoning.
eeg_migration_decision() {
  local requested="$1" live="$2"

  case "$requested" in
    isolated-expand)
      return 0
      ;;
    public)
      if [ "$live" = "isolated" ]; then
        echo "STRATOCLAVE_ECS_EGRESS=public cannot be deployed directly from a LIVE 'isolated' egress deployment -- this same deploy would tear down the isolated subnet group's VPC endpoints, narrower security-group rule, AND the Cognito-dedicated NAT Gateway at the exact moment EcsStack's rolling update is still replacing tasks that are running RIGHT NOW in the PrivateIsolated subnet group, cutting off essentially all of their egress (not just Cognito) for the rest of that rollout before their own Public-placed replacement takes over. Run STRATOCLAVE_ECS_EGRESS=isolated-expand first, as its own deploy and confirm ECS is healthy (this moves ECS's placement back to the Public subnet group without touching the isolated subnet group's endpoints or security-group rule at all), then retry public. See docs/DEPLOYMENT.md, 'Migrating ECS egress from public to isolated', 'Rolling all the way back'."
        return 1
      fi
      return 0
      ;;
    isolated)
      if [ -z "$live" ] || [ "$live" = "isolated-expand" ] || [ "$live" = "isolated" ]; then
        return 0
      fi
      echo "STRATOCLAVE_ECS_EGRESS=isolated is not recommended directly from a LIVE 'public' egress deployment (NetworkStack's EcsEgressMode output currently reads '$live') -- not because the direct jump is unsafe (NetworkStack's broad internet-egress rule is unconditional in every ecsEgressMode and is never removed by this migration, and the forced Public-subnet exportValue keeps this export-safe too), but because isolated-expand is the step that proves the isolated subnet group's new VPC endpoints and narrower security-group rule actually carry real traffic, with ECS still safely placed in the Public subnet group the whole time, before also trusting the placement move itself. Run STRATOCLAVE_ECS_EGRESS=isolated-expand first, as its own deploy, confirm ECS is healthy, then retry isolated. If VPC Block Public Access is active in this account/region, deploy-all.sh's own BPA guard refuses isolated-expand outright (ECS is still Public-placed under it) and lets this direct jump through instead -- see that guard's own message if this one still blocks you unexpectedly. See docs/DEPLOYMENT.md, 'Migrating ECS egress from public to isolated'."
      return 1
      ;;
    *)
      echo "eeg_migration_decision: unknown STRATOCLAVE_ECS_EGRESS value '$requested'"
      return 1
      ;;
  esac
}
