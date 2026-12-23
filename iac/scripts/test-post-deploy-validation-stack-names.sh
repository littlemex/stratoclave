#!/bin/bash
# Pins #365: post-deploy-validation.sh must resolve the Cognito/Frontend
# stack names via STRATOCLAVE_PREFIX (default `stratoclave`) and the same
# `<prefix>-<id>` kebab-case convention `bin/iac.ts`'s `stackName()` and
# `deploy-all.sh` already use -- not CDK's unprefixed PascalCase default
# (`StratoclaveCognitoStack` / `StratoclaveFrontendStack`), which no real
# deployment produces and which the old hardcoded names silently failed
# to find (the `2>/dev/null` on the `describe-stacks` call swallowed the
# "stack not found" error, so the script fell through to a generic
# "USER_POOL_ID not found" with no hint the stack name itself was wrong).
#
# Copies the real post-deploy-validation.sh into an isolated tmp dir
# (alongside a stub of its one sibling script, and stub `aws` on PATH)
# so this test exercises the actual script end-to-end, not a hand-copied
# duplicate that could drift. The stub sibling script just echoes the
# values it was handed, so assertions below can confirm the *correct*
# stack outputs made it all the way through -- not merely that the
# script exited 0.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="$SCRIPT_DIR/post-deploy-validation.sh"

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

LAST_RC=0
LAST_OUT=""

# run_case PREFIX_ENV_VALUE LIVE_STACK_NAME...
# PREFIX_ENV_VALUE: value to export STRATOCLAVE_PREFIX as ("" = leave unset,
# i.e. exercise the script's own default).
run_case() {
  local prefix_env="$1"; shift
  local live=("$@")

  local W
  W="$(mktemp -d)"
  cp "$TARGET" "$W/post-deploy-validation.sh"
  chmod +x "$W/post-deploy-validation.sh"
  # post-deploy-validation.sh sources lib/stack-names.sh for its stack-name
  # derivation; copy it alongside so this isolated run resolves the same way.
  mkdir -p "$W/lib"
  cp "$SCRIPT_DIR/lib/stack-names.sh" "$W/lib/stack-names.sh"

  # Stub sibling script: the real validate-cognito-config.sh talks to
  # Cognito, which is out of scope for #365 (only stack-name resolution
  # in post-deploy-validation.sh itself is). Echo the stack-derived
  # values it was handed so the assertions below can confirm they are
  # the *live* stack's real outputs, not empty/wrong ones.
  cat > "$W/validate-cognito-config.sh" <<'EOF'
#!/bin/bash
echo "STUB_USER_POOL_ID=$USER_POOL_ID"
echo "STUB_CLIENT_ID=$CLIENT_ID"
echo "STUB_CLOUDFRONT_DOMAIN=$CLOUDFRONT_DOMAIN"
exit 0
EOF
  chmod +x "$W/validate-cognito-config.sh"

  # Stub `aws`: reports fixed Outputs for exactly the stack names in
  # $live; fails like the real CLI (ValidationError, exit 254, on
  # stderr) for any other name -- same shape test-entry-mode-stack-guard.sh
  # already uses for this repo's other deploy-time stack lookups.
  cat > "$W/aws" <<EOF
#!/bin/bash
if [ "\$1" = "cloudformation" ] && [ "\$2" = "describe-stacks" ]; then
  name=""
  query=""
  prev=""
  for arg in "\$@"; do
    if [ "\$prev" = "--stack-name" ]; then name="\$arg"; fi
    if [ "\$prev" = "--query" ]; then query="\$arg"; fi
    prev="\$arg"
  done
  live_list="$(printf '%s\n' ${live[@]+"${live[@]}"})"
  if ! printf '%s\n' "\$live_list" | grep -qx -- "\$name"; then
    echo "An error occurred (ValidationError) when calling the DescribeStacks operation: Stack with id \$name does not exist" >&2
    exit 254
  fi
  case "\$query" in
    *UserPoolId*) echo "us-east-1_stubpool" ;;
    *UserPoolClientId*) echo "stubclientid" ;;
    *CloudFrontDomainName*) echo "dstub0000000.cloudfront.net" ;;
    *FrontendBucketName*) echo "stub-frontend-bucket" ;;
    *) echo "" ;;
  esac
  exit 0
fi
echo "unexpected aws invocation: \$*" >&2
exit 1
EOF
  chmod +x "$W/aws"

  LAST_OUT="$(cd "$W" && PATH="$W:$PATH" STRATOCLAVE_PREFIX="$prefix_env" AWS_REGION=us-east-1 bash ./post-deploy-validation.sh 2>&1)"
  LAST_RC=$?
  rm -rf "$W"
}

echo "=== default prefix: live stacks are the real kebab-case, prefix-qualified names (stratoclave-cognito / stratoclave-frontend) -- what every real deployment produces ==="
run_case "" "stratoclave-cognito" "stratoclave-frontend"
assert_eq "default prefix, real kebab-case stacks live: script succeeds" "0" "$LAST_RC"
assert_contains "resolved the real USER_POOL_ID through to validate-cognito-config.sh" "$LAST_OUT" "STUB_USER_POOL_ID=us-east-1_stubpool"
assert_contains "resolved the real CLOUDFRONT_DOMAIN through to validate-cognito-config.sh" "$LAST_OUT" "STUB_CLOUDFRONT_DOMAIN=dstub0000000.cloudfront.net"

echo "=== custom STRATOCLAVE_PREFIX is honored, not just the literal string 'stratoclave' ==="
run_case "myenv" "myenv-cognito" "myenv-frontend"
assert_eq "custom prefix, matching kebab-case stacks live: script succeeds" "0" "$LAST_RC"
assert_contains "custom-prefix stack outputs reached validate-cognito-config.sh" "$LAST_OUT" "STUB_USER_POOL_ID=us-east-1_stubpool"

echo "=== neither stack actually exists: script must still fail clearly (name resolution isn't a license to skip real 'not deployed' detection) ==="
run_case ""
assert_eq "no live stacks: script fails" "1" "$LAST_RC"
assert_contains "failure message names the stack it could not find" "$LAST_OUT" "stratoclave-cognito"

echo ""
echo "$PASS passed, $FAIL failed"
if [ "$FAIL" -gt 0 ]; then
  exit 1
fi
