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
# This is the one place #379's affected scripts (plus
# post-deploy-validation.sh) compute that formula, so none of them can
# drift from it by re-deriving its own copy or hardcoding a literal. Any
# script that needs a real stack name should source this file and call
# stratoclave_stack_name, instead of concatenating "${PREFIX}-xxx" itself
# or, worse, hardcoding a name.
#
# deploy-all.sh still computes the identical formula inline rather than
# through this file -- it predates this file, was not itself defective,
# and was left as is rather than risk a cosmetic migration of a large,
# working script. Its own copy and this one can still drift from each
# other in principle; iac/scripts/check-stack-names.sh's second check
# (every stratoclave_stack_name call site names an id bin/iac.ts's
# stackName()/pinnedStackName() calls actually use) guards every CALLER
# of this file against drifting from bin/iac.ts, but not deploy-all.sh's
# independent copy against this file or against bin/iac.ts.
#
# iac/scripts/check-stack-names.sh enforces that no script hardcodes the
# PascalCase shape this file exists to prevent, and that no call to
# stratoclave_stack_name here names an id bin/iac.ts does not produce.

# stratoclave_prefix -> the resource name prefix every stack is namespaced
# under (default: stratoclave). Mirrors iac/lib/_common.ts's getPrefix().
stratoclave_prefix() {
  echo "${STRATOCLAVE_PREFIX:-stratoclave}"
}

# stratoclave_stack_name <id> -> "<prefix>-<id>"
# Mirrors iac/lib/_common.ts's stackName(prefix, id). Example:
# stratoclave_stack_name cognito -> "stratoclave-cognito".
stratoclave_stack_name() {
  local id="${1:?stratoclave_stack_name: id argument required}"
  echo "$(stratoclave_prefix)-${id}"
}
