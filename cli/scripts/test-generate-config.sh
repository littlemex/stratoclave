#!/bin/bash
# #379: generate-config.sh must read outputs.json under the real
# kebab-case, STRATOCLAVE_PREFIX-qualified stack names bin/iac.ts's
# stackName() produces (e.g. "stratoclave-cognito") -- not CDK's
# unprefixed PascalCase default ("StratoclaveCognitoStack"), which no
# real `cdk deploy --outputs-file` ever writes.
#
# Needs no AWS access and no CDK: outputs.json is a plain file this test
# writes itself. Copies the real generate-config.sh (and the shared
# iac/scripts/lib/stack-names.sh it sources) into an isolated tmp dir so
# this exercises the actual script, not a hand-copied duplicate.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
TARGET="$SCRIPT_DIR/generate-config.sh"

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
      ;;
  esac
}

LAST_RC=0
LAST_OUT=""
CONFIG_TOML=""

# run_case PREFIX_ENV_VALUE OUTPUTS_JSON_STACK_KEY
# PREFIX_ENV_VALUE: value to export STRATOCLAVE_PREFIX as ("" = unset,
# i.e. exercise the script's own default).
run_case() {
  local prefix_env="$1" stack_key="$2"

  local W
  W="$(mktemp -d)"
  # generate-config.sh sources ../../iac/scripts/lib/stack-names.sh
  # relative to its own directory. That's two levels up from where it
  # actually lives (cli/scripts -> cli -> repo root), so the isolated
  # copy must sit at the same depth below $W -- not directly under
  # $W/scripts, which is only one level and sends the real script's
  # "../../" one directory too high (out of $W entirely).
  mkdir -p "$W/cli/scripts" "$W/iac/scripts/lib"
  cp "$TARGET" "$W/cli/scripts/generate-config.sh"
  chmod +x "$W/cli/scripts/generate-config.sh"
  cp "$REPO_ROOT/iac/scripts/lib/stack-names.sh" "$W/iac/scripts/lib/stack-names.sh"

  cat > "$W/outputs.json" <<EOF
{
  "${stack_key}-cognito": {
    "UserPoolClientId": "stub-client-id",
    "CognitoDomain": "https://stub-domain.auth.us-east-1.amazoncognito.com"
  },
  "${stack_key}-alb": {
    "AlbDnsName": "stub-alb-123.us-east-1.elb.amazonaws.com"
  }
}
EOF

  CONFIG_TOML="$W/cli/scripts/config.toml"
  LAST_OUT="$(cd "$W" && STRATOCLAVE_PREFIX="$prefix_env" OUTPUTS_FILE="$W/outputs.json" CONFIG_OUTPUT="$CONFIG_TOML" bash "$W/cli/scripts/generate-config.sh" 2>&1)"
  LAST_RC=$?
  if [ -f "$CONFIG_TOML" ]; then
    CONFIG_TOML_CONTENTS="$(cat "$CONFIG_TOML")"
  else
    CONFIG_TOML_CONTENTS=""
  fi
  rm -rf "$W"
}

echo "=== default prefix: outputs.json keyed by the real kebab-case stack names (stratoclave-cognito / stratoclave-alb) -- what cdk deploy --outputs-file actually writes ==="
run_case "" "stratoclave"
assert_eq "default prefix, real outputs.json keys: script succeeds" "0" "$LAST_RC"
assert_contains "config.toml carries the real client_id through" "$CONFIG_TOML_CONTENTS" 'client_id = "stub-client-id"'
assert_contains "config.toml carries the real ALB-derived API endpoint through" "$CONFIG_TOML_CONTENTS" 'endpoint = "http://stub-alb-123.us-east-1.elb.amazonaws.com"'

echo "=== custom STRATOCLAVE_PREFIX is honored, not just the literal string 'stratoclave' ==="
run_case "myenv" "myenv"
assert_eq "custom prefix, matching outputs.json keys: script succeeds" "0" "$LAST_RC"
assert_contains "custom-prefix client_id reached config.toml" "$CONFIG_TOML_CONTENTS" 'client_id = "stub-client-id"'

echo "=== outputs.json keyed by the OLD PascalCase names: must still fail clearly, not silently write an empty config.toml ==="
W2="$(mktemp -d)"
mkdir -p "$W2/cli/scripts" "$W2/iac/scripts/lib"
cp "$TARGET" "$W2/cli/scripts/generate-config.sh"
chmod +x "$W2/cli/scripts/generate-config.sh"
cp "$REPO_ROOT/iac/scripts/lib/stack-names.sh" "$W2/iac/scripts/lib/stack-names.sh"
cat > "$W2/outputs.json" <<'EOF'
{
  "StratoclaveCognitoStack": { "UserPoolClientId": "stub-client-id", "CognitoDomain": "https://stub.auth.us-east-1.amazoncognito.com" },
  "StratoclaveAlbStack": { "AlbDnsName": "stub-alb.us-east-1.elb.amazonaws.com" }
}
EOF
LAST_OUT="$(cd "$W2" && OUTPUTS_FILE="$W2/outputs.json" CONFIG_OUTPUT="$W2/cli/scripts/config.toml" bash "$W2/cli/scripts/generate-config.sh" 2>&1)"
LAST_RC=$?
assert_eq "PascalCase-keyed outputs.json: script fails" "1" "$LAST_RC"
assert_contains "failure message names the stack key it looked under" "$LAST_OUT" "stratoclave-cognito"
rm -rf "$W2"

echo ""
echo "$PASS passed, $FAIL failed"
if [ "$FAIL" -gt 0 ]; then
  exit 1
fi
