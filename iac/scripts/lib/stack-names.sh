#!/bin/bash
#
# Shared stack-name derivation for Stratoclave's bash tooling.
#
# Every CDK stack is named "<prefix>-<id>" by iac/lib/_common.ts's
# stackName(prefix, id) -- never CDK's own unprefixed PascalCase default
# (a literal starting with "Stratoclave" immediately followed by another
# uppercase letter, e.g. a "...CognitoStack"-shaped name). #365/#373 fixed
# one script that hardcoded that PascalCase default instead of the real
# name; #379 covers several more that had the same bug.
#
# This file is the one place bash tooling computes that formula, so a
# script can no longer drift from it by re-deriving its own copy or
# hardcoding a literal. Any script that needs a real stack name should
# source this file and call stratoclave_stack_name, instead of
# concatenating "${PREFIX}-xxx" itself or, worse, hardcoding a name.
#
# iac/scripts/check-stack-names.sh enforces that no script bypasses this
# by hardcoding the PascalCase shape this file exists to prevent.

# stratoclave_prefix -> the resource name prefix every stack is namespaced
# under (default: stratoclave). Mirrors iac/lib/_common.ts's getPrefix().
stratoclave_prefix() {
  echo "${STRATOCLAVE_PREFIX:-stratoclave}"
}

# stratoclave_stack_name <id> -> "<prefix>-<id>"
# Mirrors iac/lib/_common.ts's stackName(prefix, id). Example:
# stratoclave_stack_name cognito -> "stratoclave-cognito".
stratoclave_stack_name() {
  local id="$1"
  echo "$(stratoclave_prefix)-${id}"
}
