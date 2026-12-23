# Stratoclave IAC Scripts

This directory contains scripts for managing Stratoclave's infrastructure and
validating deployments.

## Script index

### validate-cognito-config.sh

Validates the Cognito User Pool Client configuration.

**Checks**:
1. Whether the CallbackURLs include the CloudFront URL
2. Whether the LogoutURLs include the CloudFront URL
3. Whether the User Pool Domain is correct
4. Whether `cognito.domain` in config.json matches the User Pool Domain
5. Whether `cognito.client_id` in config.json is valid
6. Whether the OAuth flows are configured correctly
7. Whether the OAuth scopes are configured correctly

**Usage**:

```bash
export USER_POOL_ID=us-east-1_XXXXXXXXX
export CLIENT_ID=<YOUR_CLIENT_ID>
export CLOUDFRONT_DOMAIN=<YOUR_DISTRIBUTION>.cloudfront.net
export AWS_REGION=us-east-1
export CONFIG_S3_URL=https://<YOUR_DISTRIBUTION>.cloudfront.net/config.json

./validate-cognito-config.sh
```

### post-deploy-validation.sh

Runs automatically after a CDK deploy to validate the overall configuration.

**Usage**:

```bash
# Automatically resolves values from the CloudFormation stacks and validates
./post-deploy-validation.sh
```

**Deployment flow**:

```bash
# 1. CDK deploy
cd <PROJECT_ROOT>/iac
npx cdk deploy --all

# 2. Build and deploy the frontend
aws codebuild start-build --project-name stratoclave-frontend-build

# 3. Post-deploy validation (required)
./scripts/post-deploy-validation.sh
```

## Troubleshooting

### Error: CloudFront callback URL is NOT registered

**Cause**: `iac/bin/iac.ts` makes the Cognito stack depend on the Frontend
stack, so a `cdk deploy --all` (or `deploy-all.sh`) cannot deploy Cognito
before the CloudFront distribution exists. The likelier cause is that the
Frontend stack's distribution was replaced (a new distribution, a new
domain) without redeploying the Cognito stack afterward, so its template
still has the OLD domain baked in -- or the Cognito app client's live
configuration was changed directly through the Cognito API, outside of
CloudFormation entirely (see the warning below).

**Fix**: redeploy the Cognito stack. `iac/lib/cognito-stack.ts` reads the
CloudFront domain through a cross-stack reference
(`frontendStack.cfnDistribution.attrDomainName`, wired in `iac/bin/iac.ts`),
so CDK derives every callback/logout URL from the same source of truth every
time.

```bash
cd <PROJECT_ROOT>/iac
npx cdk deploy "${STRATOCLAVE_PREFIX:-stratoclave}-cognito"
```

If the Cognito stack's own template has not changed since its last deploy,
`cdk deploy` reports no changes and makes no API call at all -- CloudFormation
compares against the template it last applied, not against the client's live
configuration, so this does NOT repair a client that was changed directly
through the Cognito API rather than through CloudFormation. Confirm first
with `aws cognito-idp describe-user-pool-client` against the live client;
if it disagrees with `cognito-stack.ts` even though `cdk deploy` reports no
changes, the client has drifted out of band and needs
[CloudFormation drift detection](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/using-cfn-stack-drift.html)
and remediation, not a plain redeploy.

Do not patch this by hand with `aws cognito-idp update-user-pool-client`:
that call REPLACES the client's entire configuration, so any attribute you
do not pass (`--explicit-auth-flows`, `--access-token-validity`,
`--id-token-validity`, `--refresh-token-validity`,
`--prevent-user-existence-errors`, ...) is silently reset to its AWS
default, undoing what `cognito-stack.ts` configured (#383).

### Error: config.json cognito domain mismatch

**Cause**: config.json still holds an old Cognito domain.

**Fix**:

```bash
# Rebuild the frontend to regenerate config.json
aws codebuild start-build --project-name stratoclave-frontend-build

# Once the build completes, validate again
./scripts/post-deploy-validation.sh
```

### Error: invalid_request (Cognito Hosted UI)

**Cause**: One of the following:
1. The current origin is not registered in CallbackURLs
2. The client_id is wrong
3. The Cognito domain is wrong

**Diagnosis**:

```bash
# 1. Inspect the current configuration
./scripts/validate-cognito-config.sh

# 2. Inspect config.json
curl https://<CLOUDFRONT_DOMAIN>/config.json | jq .

# 3. Inspect the Cognito User Pool Client
aws cognito-idp describe-user-pool-client \
  --user-pool-id <USER_POOL_ID> \
  --client-id <CLIENT_ID>
```

## CI/CD integration

A GitHub Actions workflow is provided:

```yaml
# .github/workflows/validate-cognito.yml

# Validates automatically on pull requests
# Validates after merges to the main branch
# Can also be triggered manually
```

**Manual trigger**:

GitHub Actions → "Validate Cognito Configuration" → "Run workflow"

## Best practices

1. **Always run the validation script after a deploy**
   ```bash
   npx cdk deploy --all && ./scripts/post-deploy-validation.sh
   ```

2. **Always update Cognito when the CloudFront domain changes**
   ```bash
   # Set the new domain in iac/bin/iac.ts
   # Redeploy the Cognito stack
   npx cdk deploy StratoclaveCognitoStack
   ```

3. **Keep config.json current**
   ```bash
   # Always rebuild the frontend after CDK changes
   aws codebuild start-build --project-name stratoclave-frontend-build
   ```

4. **Run E2E tests regularly**
   ```bash
   cd <PROJECT_ROOT>/frontend
   npm test -- tests/cognito-oauth-flow.spec.ts
   ```

## Related documentation

- [Cognito OAuth 2.0 Flow](https://docs.aws.amazon.com/cognito/latest/developerguide/authorization-endpoint.html)
- [PKCE for Public Clients](https://tools.ietf.org/html/rfc7636)
- [AWS CDK Cognito Construct](https://docs.aws.amazon.com/cdk/api/v2/docs/aws-cdk-lib.aws_cognito-readme.html)
