#!/usr/bin/env bash
#
# check-no-cognito-client-replace.sh -- fails if any script calls
# `aws cognito-idp update-user-pool-client` out of band.
#
# #383: deploy-with-update.sh and update-cognito-urls.sh both called this
# API to push the real CloudFront domain into the Cognito app client's
# callback/logout URLs. `update-user-pool-client` REPLACES the client's
# entire configuration -- any attribute a caller omits (authFlows,
# accessTokenValidity, idTokenValidity, refreshTokenValidity,
# preventUserExistenceErrors, ...) resets to its AWS default, not to
# whatever iac/lib/cognito-stack.ts configured. Before #381, the stack-name
# lookup both scripts depended on always failed first, so this call never
# actually reached a real deployment; #381 made the lookup succeed, and
# the call became reachable for real -- which is how #383 was found.
#
# The fix was to delete both scripts rather than teach them the full
# attribute set: iac/bin/iac.ts already passes the CloudFront domain to
# CognitoStack via a cross-stack reference
# (frontendStack.cfnDistribution.attrDomainName), so CDK alone owns this
# client's configuration end to end, and there is nothing left to keep in
# sync with cognito-stack.ts out of band. This guard is the regression
# test for that: it fails if this call reappears in any script, the same
# way check-stack-names.sh fails if #379's stack-name bug reappears.
#
# No allowlist: unlike check-stack-names.sh's ALLOWLIST (which exists for
# archived stacks a historical script still names on purpose), there is
# no legitimate reason for a script in this repository to call
# update-user-pool-client at all -- the CDK app owns this resource
# completely, so a reviewer finding one should fix the caller, not add an
# exception here.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

SCRIPT_DIRS=(iac/scripts cli/scripts)
for d in "${SCRIPT_DIRS[@]}"; do
  [ -d "$d" ] || { echo "[ERROR] $d does not exist -- cannot scan it" >&2; exit 1; }
done

# This script's own module docstring above mentions the banned call by
# name, and test-*.sh fixtures necessarily write it out too -- the same
# exclusion check-stack-names.sh applies to itself and its own tests.
is_excluded_file() {
  case "$(basename "$1")" in
    check-no-cognito-client-replace.sh | test-*.sh) return 0 ;;
    *) return 1 ;;
  esac
}

# Pure comment lines document history or examples, not a call that will
# actually run.
is_comment_line() {
  local line="$1" trimmed
  trimmed="${line#"${line%%[![:space:]]*}"}"
  case "$trimmed" in
    '#'*) return 0 ;;
    *) return 1 ;;
  esac
}

# The subcommand name alone, not "cognito-idp update-user-pool-client" as
# one phrase: the two can be split across lines with a backslash
# continuation (`aws cognito-idp \` then `update-user-pool-client \` on
# the next line), a shape a same-line match would miss entirely. The
# subcommand name is kebab-case and distinctive enough on its own --
# IAM's action name for the same API is PascalCase with no hyphens
# ("UpdateUserPoolClient"), so this never collides with an IAM policy
# statement.
PATTERN='update-user-pool-client'
FAILED=0
scanned=0

while IFS= read -r -d '' file; do
  is_excluded_file "$file" && continue
  scanned=$((scanned + 1))
  lineno=0
  while IFS= read -r line || [ -n "$line" ]; do
    lineno=$((lineno + 1))
    is_comment_line "$line" && continue
    if printf '%s\n' "$line" | grep -qE "$PATTERN"; then
      echo "[FAIL] $file:$lineno calls 'aws cognito-idp update-user-pool-client' -- this REPLACES the app client's entire configuration and resets every attribute it omits to its AWS default (#383). CDK (iac/lib/cognito-stack.ts, via iac/bin/iac.ts's cross-stack reference) owns this client's configuration completely; redeploy the Cognito stack instead of patching it out of band."
      FAILED=1
    fi
  done < "$file"
done < <(find "${SCRIPT_DIRS[@]}" -name '*.sh' -print0)

if [ "$scanned" -eq 0 ]; then
  echo "[ERROR] scanned 0 files under ${SCRIPT_DIRS[*]} -- a directory went missing or find failed silently" >&2
  exit 1
fi

if [ "$FAILED" -ne 0 ]; then
  echo ""
  echo "[ERROR] one or more scripts call update-user-pool-client out of band. See this script's header and #383."
  exit 1
fi

echo "[OK] no script calls 'aws cognito-idp update-user-pool-client' out of band ($scanned files scanned)"
