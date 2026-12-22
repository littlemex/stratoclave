#!/bin/bash
# Unit tests for scripts/lib/ecs-egress.sh — the pure decision functions
# scripts/deploy-all.sh uses for STRATOCLAVE_ECS_EGRESS parsing and its
# public-to-isolated migration guard. Companion to
# test-cloudfront-origin-guard.sh (same shape, same reason: no `aws` CLI, no
# credentials, no network — every function under test takes its inputs as
# plain arguments). Run:
#   iac/scripts/test-ecs-egress-guard.sh
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/ecs-egress.sh
source "$SCRIPT_DIR/lib/ecs-egress.sh"

PASS=0
FAIL=0

assert_eq() {
  local desc="$1" expected="$2" actual="$3"
  if [ "$expected" = "$actual" ]; then
    PASS=$((PASS + 1))
  else
    FAIL=$((FAIL + 1))
    echo "[FAIL] $desc"
    echo "        expected: $expected"
    echo "        actual:   $actual"
  fi
}

assert_true() {
  local desc="$1"; shift
  if "$@" >/dev/null 2>&1; then
    PASS=$((PASS + 1))
  else
    FAIL=$((FAIL + 1))
    echo "[FAIL] $desc (expected success, got exit $?)"
  fi
}

assert_false() {
  local desc="$1"; shift
  if "$@" >/dev/null 2>&1; then
    FAIL=$((FAIL + 1))
    echo "[FAIL] $desc (expected failure, got exit 0)"
  else
    PASS=$((PASS + 1))
  fi
}

echo "=== eeg_normalize ==="
assert_eq "trims and lowercases" "isolated" "$(eeg_normalize '  Isolated  ')"
assert_eq "empty stays empty"    ""         "$(eeg_normalize '')"
assert_eq "internal whitespace survives trim (parity with TS .trim())" \
  "isolated -expand" "$(eeg_normalize '  Isolated -Expand  ')"

echo "=== eeg_validate ==="
assert_true  "public is valid"          eeg_validate "public"
assert_true  "isolated-expand is valid" eeg_validate "isolated-expand"
assert_true  "isolated is valid"        eeg_validate "isolated"
assert_false "typo is invalid"          eeg_validate "isloated"
assert_false "empty is invalid"         eeg_validate ""
assert_false "internally-spaced value is still invalid" \
  eeg_validate "$(eeg_normalize '  Isolated -Expand  ')"

echo "=== eeg_migration_decision ==="
assert_true "public is allowed on a FRESH deployment (no live state at all)" \
  eeg_migration_decision "public" ""
assert_true "public is allowed as a rollback from isolated-expand (ECS was never isolated-placed, nothing to strand)" \
  eeg_migration_decision "public" "isolated-expand"
assert_true "isolated-expand is always allowed: additive only, nothing to conflict with" \
  eeg_migration_decision "isolated-expand" ""
assert_true "isolated-expand is always allowed even when live is already isolated-expand" \
  eeg_migration_decision "isolated-expand" "isolated-expand"

# B4: the mirror image of the forward-path bug — a direct `isolated ->
# public` jump tears down the isolated subnet group's endpoints, narrow
# rule, AND the Cognito NAT Gateway in the same NetworkStack deploy that
# flips ECS's placement back, stranding every still-isolated-placed task
# mid-rollout. `isolated -> isolated-expand` first avoids this (it only
# moves placement, touching none of that infrastructure) — see
# lib/egress-config.ts's doc and scripts/lib/ecs-egress.sh's own comment.
assert_false "public is REFUSED as a direct rollback from isolated (must go through isolated-expand first)" \
  eeg_migration_decision "public" "isolated"
msg="$(eeg_migration_decision "public" "isolated")"
case "$msg" in
  *isolated-expand*) PASS=$((PASS + 1)) ;;
  *) FAIL=$((FAIL + 1)); echo "[FAIL] rollback refusal message does not point at isolated-expand as the fix: $msg" ;;
esac

assert_true "isolated is allowed on a FRESH deployment (no live state at all)" \
  eeg_migration_decision "isolated" ""
assert_true "isolated is allowed once live state is already isolated-expand" \
  eeg_migration_decision "isolated" "isolated-expand"
assert_true "isolated is allowed when live state is already isolated (steady state, re-run)" \
  eeg_migration_decision "isolated" "isolated"

# The one case this guard exists to catch: a live `public`-egress
# deployment must not jump straight to `isolated` without passing through
# `isolated-expand` first — a recommended staged-verification step (prove
# connectivity before ECS's own placement moves), not a cross-stack-export
# deadlock: lib/network-stack.ts's broad egress rule is unconditional in
# every `ecsEgressMode`, so there is no export deadlock on this axis for
# `test/ecs-egress-migration.test.ts` (or anything else) to find either
# way. See that file's header comment and lib/network-stack.ts's comment
# on `ecsPlacementIsolated` for the full reasoning.
assert_false "isolated is REFUSED when live state is public" \
  eeg_migration_decision "isolated" "public"

msg="$(eeg_migration_decision "isolated" "public")"
case "$msg" in
  *isolated-expand*) PASS=$((PASS + 1)) ;;
  *) FAIL=$((FAIL + 1)); echo "[FAIL] refusal message does not point at isolated-expand as the fix: $msg" ;;
esac

assert_false "an unknown requested value is refused" \
  eeg_migration_decision "nat" ""

echo ""
echo "=== check_ecs_egress_migration_guard: behavioral test, the REAL function body ==="
# Loads the actual function out of deploy-all.sh (not a reimplementation),
# with stand-ins for the AWS/log helpers it normally gets from the rest of
# that script, so this fails if the guard's own logic regresses — not only
# if its name is deleted (that weaker check stays below, for the other
# guards this file does not exercise behaviorally).
GUARD_SRC="$(sed -n '/^check_ecs_egress_migration_guard() {/,/^}/p' "$SCRIPT_DIR/deploy-all.sh")"
if [ -z "$GUARD_SRC" ]; then
  FAIL=$((FAIL + 1)); echo "[FAIL] could not extract check_ecs_egress_migration_guard's body out of deploy-all.sh"
else
  eval "$GUARD_SRC"
fi
log_warn()  { :; }
log_error() { :; }
REGION="us-east-1"
NETWORK_STACK="test-network"
DRY_RUN=false

# B1: a stack that EXISTS but reports no EcsEgressMode output at all —
# every real deployment made before STRATOCLAVE_ECS_EGRESS existed. This
# must be treated as a live `public` deployment, NOT as "fresh, nothing to
# migrate from" (which is what an empty `get_stack_output` used to collapse
# into, letting a live public fleet jump straight to isolated ungated).
stack_exists()     { return 0; }
get_stack_output() { echo ""; }
get_vpc_bpa_mode()  { echo ""; }
ECS_EGRESS="isolated"
if ( check_ecs_egress_migration_guard ) >/dev/null 2>&1; then
  FAIL=$((FAIL + 1)); echo "[FAIL] B1: a stack with no EcsEgressMode output + ECS_EGRESS=isolated must be refused like a known-live public deployment — got exit 0"
else
  PASS=$((PASS + 1))
fi
ECS_EGRESS="isolated-expand"
if ( check_ecs_egress_migration_guard ) >/dev/null 2>&1; then
  PASS=$((PASS + 1))
else
  FAIL=$((FAIL + 1)); echo "[FAIL] B1: a stack with no EcsEgressMode output + ECS_EGRESS=isolated-expand should still be allowed (the safe forward step from public)"
fi

# B5: under active VPC BPA, check_vpc_bpa_compatibility refuses
# isolated-expand outright (ECS is still Public-placed under it, which BPA
# breaks the same as plain public), so this guard's own staged-verification
# requirement would deadlock against that refusal for a live public fleet.
# Nothing healthy is protected by staging a fleet that is already down, so
# the direct jump must be let through once BPA is confirmed active.
ECS_EGRESS="isolated"
get_vpc_bpa_mode() { echo "block-bidirectional"; }
if ( check_ecs_egress_migration_guard ) >/dev/null 2>&1; then
  PASS=$((PASS + 1))
else
  FAIL=$((FAIL + 1)); echo "[FAIL] B5: under active BPA, a live public (or legacy no-output) deployment -> isolated must be let through, not refused"
fi
# ...but with BPA OFF, the same live=public -> isolated=isolated request
# must go back to being refused (confirms the B5 bypass is conditioned on
# BPA actually being active, not unconditional).
get_vpc_bpa_mode() { echo ""; }
if ( check_ecs_egress_migration_guard ) >/dev/null 2>&1; then
  FAIL=$((FAIL + 1)); echo "[FAIL] B5 bypass fired with BPA off — it must only apply when BPA is confirmed active"
else
  PASS=$((PASS + 1))
fi

echo ""
echo "=== deploy-all.sh itself: syntax + required functions present ==="
if bash -n "$SCRIPT_DIR/deploy-all.sh"; then
  PASS=$((PASS + 1))
else
  FAIL=$((FAIL + 1)); echo "[FAIL] deploy-all.sh has a syntax error"
fi
for fn in check_ecs_egress_migration_guard; do
  if grep -q "^${fn}()" "$SCRIPT_DIR/deploy-all.sh"; then
    PASS=$((PASS + 1))
  else
    FAIL=$((FAIL + 1)); echo "[FAIL] deploy-all.sh no longer defines $fn — the egress guard was removed"
  fi
done

echo ""
echo "$PASS passed, $FAIL failed"
if [ "$FAIL" -gt 0 ]; then
  exit 1
fi
