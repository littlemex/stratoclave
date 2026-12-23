#!/usr/bin/env bash
#
# check-stack-names.sh -- fails if a script references a CloudFormation
# stack name the CDK app (iac/bin/iac.ts) does not produce.
#
# Every real stack is named "<prefix>-<id>" by iac/lib/_common.ts's
# stackName() (prefix default: stratoclave, see STRATOCLAVE_PREFIX) --
# never CDK's own unprefixed PascalCase default, which looks like the
# literal word "Stratoclave" immediately followed by another uppercase
# letter and ending in "Stack" (a shape #365/#373 found hardcoded in
# one script, #379 in several more: that literal never matches any real
# deployment, because the real naming scheme concatenates a lowercase
# prefix VARIABLE and a hyphen, not PascalCase text).
#
# This check makes that class of bug impossible to reintroduce: any
# script under iac/scripts/ or cli/scripts/ that contains that literal
# shape, outside the small allowlist below, fails CI.
#
# Not a general-purpose CDK-vs-script diff: it encodes the one
# structural fact that distinguishes a real stack name from the bug
# this issue is about, so it needs no synth step and stays accurate as
# stacks are added or renamed.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

# This script's own ALLOWLIST carries the two archived names as data, not
# as a lookup that will run -- exclude it from the scan it defines.
SELF="iac/scripts/check-stack-names.sh"

# (file, exact name) pairs allowed to keep the PascalCase literal. Both
# are CDK stacks that have been ARCHIVED -- removed from iac/lib
# entirely, not renamed -- so there is no live id to derive these from,
# and the scripts that reference them are themselves documented in
# their own header as deprecated/broken on purpose. Do not add an entry
# here for a stack that still exists under a different name: fix the
# script to derive that name via iac/scripts/lib/stack-names.sh instead.
ALLOWLIST=(
  "iac/scripts/deploy-frontend.sh|StratoclaveFrontendCodeBuildStack"
  "iac/scripts/cloud-build.sh|StratoclaveCodeBuildStack"
)

is_allowlisted() {
  local file="$1" name="$2" entry
  for entry in "${ALLOWLIST[@]}"; do
    if [ "$entry" = "${file}|${name}" ]; then
      return 0
    fi
  done
  return 1
}

PATTERN='Stratoclave[A-Z][A-Za-z0-9]*Stack'
FAILED=0

while IFS= read -r -d '' file; do
  [ "$file" = "$SELF" ] && continue
  while IFS=: read -r lineno rest; do
    [ -z "${lineno}" ] && continue
    # Pure comment lines (first non-blank char is '#') document history
    # or examples, not a lookup that will actually run -- skip them.
    trimmed="${rest#"${rest%%[![:space:]]*}"}"
    case "$trimmed" in
      '#'*) continue ;;
    esac
    name=$(printf '%s\n' "$rest" | grep -oE "$PATTERN" | head -1)
    [ -z "$name" ] && continue
    if is_allowlisted "$file" "$name"; then
      continue
    fi
    echo "[FAIL] $file:$lineno references '$name', which bin/iac.ts's stackName() never produces (real stacks are kebab-case and STRATOCLAVE_PREFIX-qualified, e.g. \"\${STRATOCLAVE_PREFIX:-stratoclave}-cognito\")"
    FAILED=1
  done < <(grep -nE "$PATTERN" "$file" || true)
done < <(find iac/scripts cli/scripts -name '*.sh' -print0)

if [ "$FAILED" -ne 0 ]; then
  echo ""
  echo "[ERROR] one or more scripts reference a stack name the CDK app does not produce."
  echo "        Derive it via iac/scripts/lib/stack-names.sh's stratoclave_stack_name() instead of a literal."
  exit 1
fi

echo "[OK] no script references a stack name outside bin/iac.ts's naming scheme"
