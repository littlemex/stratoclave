#!/bin/bash
set -e

# Generate config.toml from CDK outputs.json
#
# Usage:
#   ./generate-config.sh                        # uses default path ../iac/outputs.json
#   ./generate-config.sh /path/to/outputs.json  # uses specified path
#   OUTPUTS_FILE=/path/to/outputs.json ./generate-config.sh

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
OUTPUTS_FILE="${OUTPUTS_FILE:-${1:-${SCRIPT_DIR}/../../iac/outputs.json}}"
CONFIG_OUTPUT="${CONFIG_OUTPUT:-${SCRIPT_DIR}/../config.toml}"
# shellcheck source=../../iac/scripts/lib/stack-names.sh
source "${SCRIPT_DIR}/../../iac/scripts/lib/stack-names.sh"
COGNITO_STACK_NAME="$(stratoclave_stack_name cognito)"
ALB_STACK_NAME="$(stratoclave_stack_name alb)"

echo "[INFO] Reading CDK outputs from: $OUTPUTS_FILE"

if [ ! -f "$OUTPUTS_FILE" ]; then
  echo "[ERROR] outputs.json not found at $OUTPUTS_FILE"
  echo "[ERROR] Run 'cd iac && npx cdk deploy --outputs-file outputs.json' first."
  exit 1
fi

# Check jq is available
if ! command -v jq &>/dev/null; then
  echo "[ERROR] jq is required but not installed. Install with: brew install jq"
  exit 1
fi

# Extract values from outputs.json. outputs.json is keyed by the real
# CloudFormation stack name `cdk deploy --outputs-file` wrote it under --
# the kebab-case, STRATOCLAVE_PREFIX-qualified name bin/iac.ts's
# stackName() produces, not CDK's unprefixed PascalCase default (#379).
# Stack names are passed as jq --arg data, not interpolated into the
# filter string, so a prefix containing a character jq's filter syntax
# would otherwise treat specially cannot change what gets queried.
CLIENT_ID=$(jq -r --arg s "$COGNITO_STACK_NAME" '.[$s].UserPoolClientId // empty' "$OUTPUTS_FILE")
COGNITO_DOMAIN=$(jq -r --arg s "$COGNITO_STACK_NAME" '.[$s].CognitoDomain // empty' "$OUTPUTS_FILE")
ALB_DNS=$(jq -r --arg s "$ALB_STACK_NAME" '.[$s].AlbDnsName // empty' "$OUTPUTS_FILE")

# Validate extracted values
MISSING=()
[ -z "$CLIENT_ID" ] && MISSING+=("${COGNITO_STACK_NAME}.UserPoolClientId")
[ -z "$COGNITO_DOMAIN" ] && MISSING+=("${COGNITO_STACK_NAME}.CognitoDomain")
[ -z "$ALB_DNS" ] && MISSING+=("${ALB_STACK_NAME}.AlbDnsName")

if [ ${#MISSING[@]} -gt 0 ]; then
  echo "[ERROR] Missing required values in outputs.json:"
  for m in "${MISSING[@]}"; do
    echo "  - $m"
  done
  echo "[ERROR] Looked under stack names '$COGNITO_STACK_NAME' / '$ALB_STACK_NAME' (STRATOCLAVE_PREFIX=${STRATOCLAVE_PREFIX:-stratoclave})."
  echo "        If outputs.json was generated with a different STRATOCLAVE_PREFIX, set the same one"
  echo "        here, or inspect the top-level keys actually present with: jq 'keys' \"$OUTPUTS_FILE\""
  exit 1
fi

# Construct API endpoint from ALB DNS
API_ENDPOINT="http://${ALB_DNS}"

# Write config.toml
cat > "$CONFIG_OUTPUT" <<EOF
# Stratoclave CLI Configuration
# Auto-generated from CDK outputs.json
# Generated at: $(date -u +"%Y-%m-%dT%H:%M:%SZ")

[auth]
client_id = "$CLIENT_ID"
cognito_domain = "$COGNITO_DOMAIN"
redirect_uri = "http://localhost:18080/callback"

[api]
endpoint = "$API_ENDPOINT"
EOF

echo "[INFO] config.toml generated at: $CONFIG_OUTPUT"
echo ""
echo "  [auth]"
echo "  client_id = \"$CLIENT_ID\""
echo "  cognito_domain = \"$COGNITO_DOMAIN\""
echo "  redirect_uri = \"http://localhost:18080/callback\""
echo ""
echo "  [api]"
echo "  endpoint = \"$API_ENDPOINT\""
echo ""
echo "[INFO] Done. Review and adjust redirect_uri if needed."
