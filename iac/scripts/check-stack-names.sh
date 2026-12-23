#!/usr/bin/env bash
#
# check-stack-names.sh -- fails if a script references a CloudFormation
# stack name the CDK app (iac/bin/iac.ts) does not produce.
#
# Every real stack is named "<prefix>-<id>" by iac/lib/_common.ts's
# stackName() (prefix default: stratoclave, see STRATOCLAVE_PREFIX) --
# never CDK's own unprefixed PascalCase default. #365/#373 found that
# default hardcoded in one script, #379 in several more. This runs two
# independent checks, because the bug has two ways to reappear:
#
#   1. a literal in the PascalCase shape itself (a capitalized prefix
#      concatenated straight into a class name, ending in "Stack" --
#      for example a name starting "Stratoclave" then another capital
#      letter) -- the real naming scheme can never produce that shape,
#      since it concatenates a lowercase prefix VARIABLE and a hyphen,
#      not PascalCase text.
#   2. a call to iac/scripts/lib/stack-names.sh's helper with an id
#      bin/iac.ts's stackName()/pinnedStackName() calls do not use -- a
#      typo, or a stack that was renamed or removed out from under a
#      script that still names the old id.
#
# Check 1 needs no CDK synth step and stays accurate as stacks are
# renamed. Check 2 reads the real id list straight out of bin/iac.ts, so
# it stays accurate as stacks are added or removed. Neither is a
# general-purpose CDK-vs-script diff -- together they cover the two
# concrete ways #379's bug can reappear, not every conceivable wrong
# stack name (a hardcoded *correct-looking* literal that ignores
# STRATOCLAVE_PREFIX, for one, is out of scope for either check).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

IAC_TS="iac/bin/iac.ts"
SCRIPT_DIRS=(iac/scripts cli/scripts)

# Files this scan does not apply to: this script's own comments talk
# ABOUT both patterns below without being a lookup that will run, and
# every test-*.sh regression test (for this checker or for a fixed
# script) necessarily writes fixture data containing the exact bad
# shapes these checks exist to catch -- the same reason
# check-no-hardcoded-secrets.sh excludes its own test fixture paths.
is_excluded_file() {
  case "$(basename "$1")" in
    check-stack-names.sh | test-*.sh) return 0 ;;
    *) return 1 ;;
  esac
}

# (file, exact name) pairs allowed to keep the PascalCase literal (check
# 1). Both are CDK stacks that have been ARCHIVED -- removed from
# iac/lib entirely, not renamed -- so there is no live id to derive
# these from, and the scripts that reference them are themselves
# documented in their own header as deprecated/broken on purpose. Do not
# add an entry here for a stack that still exists under a different
# name: fix the script to derive that name via
# iac/scripts/lib/stack-names.sh instead.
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

# Pure comment lines (first non-blank char is '#') document history or
# examples, not a lookup that will actually run. Both checks skip them.
is_comment_line() {
  local line="$1" trimmed
  trimmed="${line#"${line%%[![:space:]]*}"}"
  case "$trimmed" in
    '#'*) return 0 ;;
    *) return 1 ;;
  esac
}

PASCAL_PATTERN='Stratoclave[A-Z][A-Za-z0-9]*Stack'
CALL_PATTERN='stratoclave_stack_name [a-zA-Z0-9_-]+'
FAILED=0
scanned=0

VALID_IDS=""
if [ -f "$IAC_TS" ]; then
  VALID_IDS=" $(grep -oE "(stackName|pinnedStackName)\(prefix, '[a-z0-9-]+'" "$IAC_TS" | grep -oE "'[a-z0-9-]+'" | tr -d "'" | tr '\n' ' ') "
fi
[ -f "$IAC_TS" ] || { echo "[ERROR] $IAC_TS not found -- cannot derive the real stack id list" >&2; exit 1; }
[ "$VALID_IDS" = "  " ] && { echo "[ERROR] found no stackName()/pinnedStackName() calls in $IAC_TS -- extraction regex is stale" >&2; exit 1; }

while IFS= read -r -d '' file; do
  is_excluded_file "$file" && continue
  scanned=$((scanned + 1))
  lineno=0
  while IFS= read -r line || [ -n "$line" ]; do
    lineno=$((lineno + 1))
    is_comment_line "$line" && continue

    # Check 1: the PascalCase-default shape. Every match on the line,
    # not just the first: an allowlisted name earlier on a line must
    # not hide a bad one later on it.
    while IFS= read -r name; do
      [ -z "$name" ] && continue
      is_allowlisted "$file" "$name" && continue
      echo "[FAIL] $file:$lineno references '$name', which bin/iac.ts's stackName() never produces (real stacks are kebab-case and STRATOCLAVE_PREFIX-qualified, e.g. \"\${STRATOCLAVE_PREFIX:-stratoclave}-cognito\")"
      FAILED=1
    done < <(printf '%s\n' "$line" | grep -oE "$PASCAL_PATTERN" || true)

    # Check 2: every stratoclave_stack_name call on this line names a
    # real id.
    while IFS= read -r call; do
      [ -z "$call" ] && continue
      id="${call#stratoclave_stack_name }"
      case "$VALID_IDS" in
        *" $id "*) : ;;
        *)
          echo "[FAIL] $file:$lineno calls stratoclave_stack_name with id '$id', which no stackName()/pinnedStackName() call in $IAC_TS uses (valid ids:$VALID_IDS)"
          FAILED=1
          ;;
      esac
    done < <(printf '%s\n' "$line" | grep -oE "$CALL_PATTERN" || true)
  done < "$file"
done < <(find "${SCRIPT_DIRS[@]}" -name '*.sh' -print0)

if [ "$scanned" -eq 0 ]; then
  echo "[ERROR] scanned 0 files under ${SCRIPT_DIRS[*]} -- a directory went missing or find failed silently" >&2
  exit 1
fi

if [ "$FAILED" -ne 0 ]; then
  echo ""
  echo "[ERROR] one or more scripts reference a stack name, or a stack id, the CDK app does not produce."
  echo "        Derive it via iac/scripts/lib/stack-names.sh's stratoclave_stack_name() with a real id instead."
  exit 1
fi

echo "[OK] no script references a stack name outside bin/iac.ts's naming scheme ($scanned files scanned)"
