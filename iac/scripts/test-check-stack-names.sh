#!/bin/bash
# Regression guard for check-stack-names.sh itself: exercises it against
# fixture scripts in an isolated fake repo root (a copy of
# check-stack-names.sh at <tmp>/iac/scripts/, a minimal iac/bin/iac.ts,
# and hand-written fixture .sh files), not the real repo tree -- so each
# case below is independent of whatever the real scripts currently say.
#
# Covers the cases the checker has to get right: a bad PascalCase
# literal, an allowlisted one, a bad literal buried after a comment on
# the same physical line, two bad literals on one line (both must be
# reported, not just the first), a bad literal inside a pure comment
# line (must NOT be reported), and a stratoclave_stack_name call with an
# id bin/iac.ts does not produce (the second, id-consistency check).
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="$HERE/check-stack-names.sh"

PASS=0
FAIL=0
assert_rc() {
  local desc="$1" expected="$2" actual="$3"
  if [ "$expected" = "$actual" ]; then
    PASS=$((PASS + 1))
  else
    FAIL=$((FAIL + 1))
    echo "[FAIL] $desc (expected rc $expected, got $actual)"
  fi
}
assert_contains() {
  local desc="$1" haystack="$2" needle="$3"
  case "$haystack" in
    *"$needle"*) PASS=$((PASS + 1)) ;;
    *)
      FAIL=$((FAIL + 1))
      echo "[FAIL] $desc"
      echo "        expected to contain: $needle"
      echo "        actual output:"
      echo "${haystack//$'\n'/$'\n'          }" | sed -e '1s/^/          /'
      ;;
  esac
}
assert_not_contains() {
  local desc="$1" haystack="$2" needle="$3"
  case "$haystack" in
    *"$needle"*)
      FAIL=$((FAIL + 1))
      echo "[FAIL] $desc (unexpectedly found: $needle)"
      ;;
    *) PASS=$((PASS + 1)) ;;
  esac
}

W="$(mktemp -d)"
trap 'rm -rf "$W"' EXIT
mkdir -p "$W/iac/bin" "$W/iac/scripts" "$W/cli/scripts"
cp "$TARGET" "$W/iac/scripts/check-stack-names.sh"

# A minimal stand-in for bin/iac.ts: just enough stackName()/
# pinnedStackName() calls for the id-consistency check to have a real
# id list to check against.
cat > "$W/iac/bin/iac.ts" <<'EOF'
const cognitoStack = new CognitoStack(app, stackName(prefix, 'cognito'), {});
const albStack = new AlbStack(app, stackName(prefix, 'alb'), {});
let wafStack = new WafStack(
  app,
  pinnedStackName(prefix, 'waf', regionCfg.wafRegion, regionCfg.bodyRegion),
  {},
);
EOF

# iac/scripts/deploy-frontend.sh: the one real allowlist entry
# (archived-stack dead code) plus a comment-only mention that must be
# ignored, plus one bad literal on an executable line, plus two bad
# literals on a single line (the head-of-matches regression case).
cat > "$W/iac/scripts/deploy-frontend.sh" <<'EOF'
#!/bin/bash
# a comment mentioning StratoclaveCognitoStack must not be flagged
ALLOWLISTED=$(get_stack_output "StratoclaveFrontendCodeBuildStack" "X")
BAD=$(aws cloudformation describe-stacks --stack-name StratoclaveCognitoStack)
TWO="StratoclaveCognitoStack and StratoclaveAlbStack on one line"
EOF

# cli/scripts/generate-config.sh: a bad stratoclave_stack_name id (the
# second, id-consistency check -- "cogntio" is not a real id).
cat > "$W/cli/scripts/generate-config.sh" <<'EOF'
#!/bin/bash
source lib/stack-names.sh
COGNITO_STACK_NAME="$(stratoclave_stack_name cogntio)"
EOF

OUT="$(cd "$W" && bash iac/scripts/check-stack-names.sh 2>&1)"
RC=$?

assert_rc "fixture tree with real violations: checker fails" "1" "$RC"
assert_contains "flags the bad literal on its own line" "$OUT" "deploy-frontend.sh:4 references 'StratoclaveCognitoStack'"
assert_contains "flags the FIRST of two bad literals on one shared line" "$OUT" "deploy-frontend.sh:5 references 'StratoclaveCognitoStack'"
assert_contains "flags the SECOND of two bad literals on the same shared line too (the head-of-matches regression)" "$OUT" "deploy-frontend.sh:5 references 'StratoclaveAlbStack'"
assert_not_contains "does not flag the allowlisted archived-stack name" "$OUT" "StratoclaveFrontendCodeBuildStack', which"
assert_not_contains "does not flag a pure-comment mention" "$OUT" ":2 references"
assert_contains "flags the stratoclave_stack_name call with an id bin/iac.ts does not produce" "$OUT" "generate-config.sh:3 calls stratoclave_stack_name with id 'cogntio'"

# Fix every fixture and confirm the checker goes green -- proves the
# failures above are about content, not a checker that always fails.
cat > "$W/iac/scripts/deploy-frontend.sh" <<'EOF'
#!/bin/bash
ALLOWLISTED=$(get_stack_output "StratoclaveFrontendCodeBuildStack" "X")
GOOD=$(aws cloudformation describe-stacks --stack-name "$COGNITO_STACK_NAME")
EOF
cat > "$W/cli/scripts/generate-config.sh" <<'EOF'
#!/bin/bash
source lib/stack-names.sh
COGNITO_STACK_NAME="$(stratoclave_stack_name cognito)"
EOF
OUT2="$(cd "$W" && bash iac/scripts/check-stack-names.sh 2>&1)"
RC2=$?
assert_rc "fixture tree with fixtures corrected: checker passes" "0" "$RC2"

echo ""
echo "$PASS passed, $FAIL failed"
if [ "$FAIL" -gt 0 ]; then
  exit 1
fi
