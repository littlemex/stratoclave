#!/bin/bash
set -e

#
# Post-Deployment Validation Script
#
# Runs automatically after CDK deployment to verify consistency between Cognito settings and config.json.
# This script should be executed at the end of a CI/CD pipeline or a manual deployment.
#

echo "[INFO] Post-Deployment Validation"
echo "=================================="

# AWS region
export AWS_REGION=${AWS_REGION:-us-east-1}

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/stack-names.sh
source "$SCRIPT_DIR/lib/stack-names.sh"

# Fetch Outputs from CloudFormation stacks
echo "[INFO] Fetching CloudFormation stack outputs..."

# Cognito stack. Derived via stratoclave_stack_name (STRATOCLAVE_PREFIX,
# default: stratoclave) -- the same `<prefix>-<id>` kebab-case convention
# bin/iac.ts's stackName() and deploy-all.sh already use, not CDK's
# unprefixed PascalCase default, or this silently probes a stack name no
# real deployment produces (#365).
COGNITO_STACK_NAME="$(stratoclave_stack_name cognito)"
USER_POOL_ID=$(aws cloudformation describe-stacks \
  --stack-name "$COGNITO_STACK_NAME" \
  --query "Stacks[0].Outputs[?OutputKey=='UserPoolId'].OutputValue" \
  --output text 2>/dev/null || echo "")

CLIENT_ID=$(aws cloudformation describe-stacks \
  --stack-name "$COGNITO_STACK_NAME" \
  --query "Stacks[0].Outputs[?OutputKey=='UserPoolClientId'].OutputValue" \
  --output text 2>/dev/null || echo "")

# Frontend stack
FRONTEND_STACK_NAME="$(stratoclave_stack_name frontend)"
CLOUDFRONT_DOMAIN=$(aws cloudformation describe-stacks \
  --stack-name "$FRONTEND_STACK_NAME" \
  --query "Stacks[0].Outputs[?OutputKey=='CloudFrontDomainName'].OutputValue" \
  --output text 2>/dev/null || echo "")

FRONTEND_BUCKET=$(aws cloudformation describe-stacks \
  --stack-name "$FRONTEND_STACK_NAME" \
  --query "Stacks[0].Outputs[?OutputKey=='FrontendBucketName'].OutputValue" \
  --output text 2>/dev/null || echo "")

# Validate required parameters. Name the stack each value was supposed to
# come from, so an operator can go check that specific stack by hand (#365
# -- the previous generic message named neither stack). This does NOT by
# itself distinguish "probed the wrong stack name" from "the right stack
# is deployed but missing that one output": `describe-stacks`'s own
# `2>/dev/null || echo ""` above swallows the difference between "no such
# stack" and "stack exists, output key absent" into the same empty string.
# That's a separate, pre-existing gap this change doesn't touch -- #365 is
# specifically about the stack NAME now matching what real deployments
# produce, not about telling those two failure modes apart.
if [ -z "$USER_POOL_ID" ]; then
  echo "[ERROR] USER_POOL_ID not found in CloudFormation outputs for stack '$COGNITO_STACK_NAME'"
  exit 1
fi

if [ -z "$CLIENT_ID" ]; then
  echo "[ERROR] CLIENT_ID not found in CloudFormation outputs for stack '$COGNITO_STACK_NAME'"
  exit 1
fi

if [ -z "$CLOUDFRONT_DOMAIN" ]; then
  echo "[ERROR] CLOUDFRONT_DOMAIN not found in CloudFormation outputs for stack '$FRONTEND_STACK_NAME'"
  exit 1
fi

if [ -z "$FRONTEND_BUCKET" ]; then
  echo "[ERROR] FRONTEND_BUCKET not found in CloudFormation outputs for stack '$FRONTEND_STACK_NAME'"
  exit 1
fi

echo "[INFO] USER_POOL_ID: $USER_POOL_ID"
echo "[INFO] CLIENT_ID: $CLIENT_ID"
echo "[INFO] CLOUDFRONT_DOMAIN: $CLOUDFRONT_DOMAIN"
echo "[INFO] FRONTEND_BUCKET: $FRONTEND_BUCKET"
echo ""

# URL for config.json
export CONFIG_S3_URL="https://${CLOUDFRONT_DOMAIN}/config.json"

# Validate Cognito configuration
export USER_POOL_ID
export CLIENT_ID
export CLOUDFRONT_DOMAIN
export CONFIG_S3_URL

# Run validate-cognito-config.sh
"$SCRIPT_DIR/validate-cognito-config.sh"

if [ $? -ne 0 ]; then
  echo ""
  echo "[ERROR] Cognito configuration validation failed"
  echo "[ERROR] Please check the following:"
  echo "  1. User Pool Client CallbackURLs include: https://${CLOUDFRONT_DOMAIN}/callback"
  echo "  2. User Pool Client LogoutURLs include: https://${CLOUDFRONT_DOMAIN}"
  echo "  3. config.json matches Cognito settings"
  echo ""
  echo "[FIX] To fix this, update CognitoStack with cloudFrontDomainName:"
  echo "  const cognitoStack = new CognitoStack(app, stackName(prefix, 'cognito'), {"
  echo "    cloudFrontDomainName: '${CLOUDFRONT_DOMAIN}',"
  echo "  })"
  echo "  Then run: npx cdk deploy ${COGNITO_STACK_NAME}"
  exit 1
fi

echo ""
echo "[SUCCESS] Post-deployment validation passed"
echo "=================================="
