import * as cdk from 'aws-cdk-lib';
import { Template, Match } from 'aws-cdk-lib/assertions';
import { CognitoStack } from '../lib/cognito-stack';

const TEST_USERS_TABLE_NAME = 'stratoclave-users';
const TEST_USERS_TABLE_ARN =
  'arn:aws:dynamodb:us-east-1:123456789012:table/stratoclave-users';

describe('CognitoStack', () => {
  let app: cdk.App;
  let stack: CognitoStack;
  let template: Template;

  beforeAll(() => {
    app = new cdk.App();
    stack = new CognitoStack(app, 'TestCognitoStack', {
      env: { account: '123456789012', region: 'us-east-1' },
      prefix: 'stratoclave',
      domainPrefix: 'test-stratoclave',
      usersTableName: TEST_USERS_TABLE_NAME,
      usersTableArn: TEST_USERS_TABLE_ARN,
    });
    template = Template.fromStack(stack);
  });

  // COG-01: User Pool is created (P0)
  test('User Pool is created', () => {
    template.hasResourceProperties('AWS::Cognito::UserPool', {
      UserPoolName: 'stratoclave-user-pool',
      AdminCreateUserConfig: {
        AllowAdminCreateUserOnly: true, // selfSignUpEnabled: false
      },
    });
  });

  // COG-02: selfSignUpEnabled is false (P0)
  test('selfSignUpEnabled is false', () => {
    template.hasResourceProperties('AWS::Cognito::UserPool', {
      AdminCreateUserConfig: {
        AllowAdminCreateUserOnly: true,
      },
    });
  });

  // COG-03: password policy (minLength=12 since 2026-06 hardening, full charset required) (P1)
  test('Password policy is configured correctly', () => {
    template.hasResourceProperties('AWS::Cognito::UserPool', {
      Policies: {
        PasswordPolicy: {
          MinimumLength: 12,
          RequireLowercase: true,
          RequireUppercase: true,
          RequireNumbers: true,
          RequireSymbols: true,
        },
      },
    });
  });

  // COG-04: OAuth flow (authorizationCodeGrant only) (P1)
  test('OAuth flow is Authorization Code Grant only', () => {
    template.hasResourceProperties('AWS::Cognito::UserPoolClient', {
      AllowedOAuthFlows: ['code'],
      AllowedOAuthScopes: ['openid', 'email', 'profile'],
    });
  });

  // COG-05: At least 4 CfnOutputs are exported (P2)
  test('At least 4 CfnOutputs are exported', () => {
    template.hasOutput('UserPoolId', {});
    template.hasOutput('UserPoolClientId', {});
    template.hasOutput('CognitoDomain', {});
    template.hasOutput('OidcIssuerUrl', {});
  });

  // COG-06: the human client keeps its existing shape (no secret, SRP +
  // password flows, Hosted-UI OAuth) -- a regression guard distinguishing
  // it from the new machine client introduced below (#345 item 3).
  test('Human app client has no secret and keeps its interactive auth flows', () => {
    // Membership, not `Match.arrayWith` (which requires the given
    // elements to appear in that SAME RELATIVE ORDER as a subsequence,
    // not merely all be present) -- CDK's own `ExplicitAuthFlows`
    // synthesis order does not follow the order these three are listed
    // in `authFlows` here, so an order-sensitive matcher is the wrong
    // tool for "does the client have these three flows".
    const clients = template.findResources('AWS::Cognito::UserPoolClient');
    const human = Object.values(clients).find(
      (r: any) => r.Properties?.ClientName === 'stratoclave-client',
    );
    expect(human).toBeDefined();
    expect(human!.Properties.GenerateSecret).toBe(false);
    const flows: string[] = human!.Properties.ExplicitAuthFlows;
    expect(flows).toEqual(
      expect.arrayContaining([
        'ALLOW_USER_SRP_AUTH',
        'ALLOW_USER_PASSWORD_AUTH',
        'ALLOW_ADMIN_USER_PASSWORD_AUTH',
      ]),
    );
  });

  // COG-07: a dedicated machine-only app client exists with a secret.
  test('Machine app client has GenerateSecret: true', () => {
    template.hasResourceProperties('AWS::Cognito::UserPoolClient', {
      ClientName: 'stratoclave-machine-client',
      GenerateSecret: true,
    });
  });

  // COG-08: the machine client supports ONLY the backend-IAM-gated
  // ADMIN_USER_PASSWORD_AUTH flow (plus the refresh-token grant Cognito
  // needs to issue a refresh token at all) -- never the two flows a
  // caller can invoke directly against Cognito's own public endpoint with
  // nothing but a leaked (username, password) pair and no AWS credentials
  // of their own (ALLOW_USER_SRP_AUTH, ALLOW_USER_PASSWORD_AUTH). This is
  // the control that makes a leaked service-account password alone
  // insufficient: completing ADMIN_USER_PASSWORD_AUTH additionally
  // requires AWS IAM credentials authorized for
  // cognito-idp:AdminInitiateAuth on this user pool, which only this
  // backend's own task role holds.
  test('Machine app client allows only ADMIN_USER_PASSWORD_AUTH (+ refresh), never a publicly-callable flow', () => {
    const clients = template.findResources('AWS::Cognito::UserPoolClient');
    const machine = Object.values(clients).find(
      (r: any) => r.Properties?.ClientName === 'stratoclave-machine-client',
    );
    expect(machine).toBeDefined();
    const flows: string[] = machine!.Properties.ExplicitAuthFlows;
    expect(flows).toEqual(
      expect.arrayContaining(['ALLOW_ADMIN_USER_PASSWORD_AUTH', 'ALLOW_REFRESH_TOKEN_AUTH']),
    );
    expect(flows).not.toContain('ALLOW_USER_SRP_AUTH');
    expect(flows).not.toContain('ALLOW_USER_PASSWORD_AUTH');
    expect(flows).not.toContain('ALLOW_CUSTOM_AUTH');
  });

  // COG-09: the machine client never participates in the Hosted-UI /
  // authorization-code OAuth dance -- it is backend-to-Cognito only.
  test('Machine app client has no OAuth flows configured', () => {
    const clients = template.findResources('AWS::Cognito::UserPoolClient');
    const machine = Object.values(clients).find(
      (r: any) => r.Properties?.ClientName === 'stratoclave-machine-client',
    );
    expect(machine).toBeDefined();
    expect(machine!.Properties.AllowedOAuthFlows).toBeUndefined();
    expect(machine!.Properties.AllowedOAuthFlowsUserPoolClient).toBeFalsy();
  });

  // COG-10: the generated client secret is persisted to Secrets Manager
  // under the same `<prefix>/...` naming convention the bootstrap-admin
  // temp password already uses (`iac/lib/ecs-stack.ts`), so the backend's
  // existing wildcard `secretsmanager:GetSecretValue` grant on
  // `<prefix>/*` (ecs-stack.ts) covers it with no new ECS IAM change.
  test('Machine client secret is stashed in Secrets Manager under <prefix>/...', () => {
    template.hasResourceProperties('AWS::SecretsManager::Secret', {
      Name: 'stratoclave/cognito-machine-client-secret',
    });
  });

  // COG-11: a PreAuthentication Lambda trigger is wired onto the user
  // pool -- the defense-in-depth backstop named in #345 item 3 ("reject a
  // sign-in attempt that does not match the expected shape for a service
  // account"), per the real event shape documented at
  // https://docs.aws.amazon.com/cognito/latest/developerguide/user-pool-lambda-pre-authentication.html
  test('PreAuthentication Lambda trigger is wired onto the user pool', () => {
    const fns = template.findResources('AWS::Lambda::Function');
    const preAuthFn = Object.entries(fns).find(([, r]: [string, any]) =>
      JSON.stringify(r.Properties?.Environment?.Variables ?? {}).includes('MACHINE_CLIENT_ID'),
    );
    expect(preAuthFn).toBeDefined();
    const [logicalId] = preAuthFn!;
    template.hasResourceProperties('AWS::Cognito::UserPool', {
      LambdaConfig: {
        PreAuthentication: {
          'Fn::GetAtt': Match.arrayWith([logicalId]),
        },
      },
    });
  });

  // COG-12: the PreAuthentication Lambda's own execution role holds
  // EXACTLY dynamodb:GetItem on the Users table -- never Scan, Query,
  // PutItem, UpdateItem or DeleteItem. It is read-only by construction,
  // the same minimal-permission posture `lib/quota-reconciler-stack.ts`
  // already documents for a different read-only trigger.
  test("PreAuthentication Lambda's DynamoDB grant is GetItem-only on the Users table", () => {
    const policies = template.findResources('AWS::IAM::Policy');
    const ddbStatements = Object.values(policies).flatMap((p: any) =>
      (p.Properties?.PolicyDocument?.Statement ?? []).filter((s: any) => {
        const actions = Array.isArray(s.Action) ? s.Action : [s.Action];
        return actions.some((a: string) => typeof a === 'string' && a.startsWith('dynamodb:'));
      }),
    );
    expect(ddbStatements.length).toBeGreaterThan(0);
    for (const stmt of ddbStatements) {
      const actions: string[] = Array.isArray(stmt.Action) ? stmt.Action : [stmt.Action];
      expect(actions).toEqual(['dynamodb:GetItem']);
      const resources: string[] = Array.isArray(stmt.Resource) ? stmt.Resource : [stmt.Resource];
      for (const resource of resources) {
        // Either the literal test ARN, or an Fn::Join/Fn::GetAtt token --
        // either way it must not carry an `/index/*` suffix (that would
        // mean it was also scoped to query a GSI, which this trigger never
        // needs: it looks the user up by `sub`, the Users table's own
        // partition key, not by a GSI).
        expect(JSON.stringify(resource)).not.toContain('/index/');
      }
    }
  });

});
