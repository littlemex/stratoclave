import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import * as iam from 'aws-cdk-lib/aws-iam';
import { applyIamGuardrails, resolveIamGuardrails } from '../lib/iam-guardrails';

const BOUNDARY = 'arn:aws:iam::123456789012:policy/team-boundary';

function synth(env: Record<string, string>) {
  const app = new cdk.App();
  const stack = new cdk.Stack(app, 'S');
  new iam.Role(stack, 'L2', { assumedBy: new iam.ServicePrincipal('lambda.amazonaws.com') });
  // Custom resource providers emit a raw resource, not a `CfnRole`.
  new cdk.CfnResource(stack, 'Raw', {
    type: 'AWS::IAM::Role',
    properties: { AssumeRolePolicyDocument: {} },
  });
  applyIamGuardrails(app, resolveIamGuardrails(env));
  const roles = Object.values(Template.fromStack(stack).findResources('AWS::IAM::Role'));
  expect(roles).toHaveLength(2);
  return roles.map((r: any) => r.Properties);
}

describe('IAM guardrails', () => {
  test('unset: roles are left as they are', () => {
    for (const props of synth({})) {
      expect(props.PermissionsBoundary).toBeUndefined();
      expect(props.Path).toBeUndefined();
    }
  });

  test('boundary and path reach every role, however it was declared', () => {
    const env = {
      STRATOCLAVE_IAM_PERMISSIONS_BOUNDARY_ARN: BOUNDARY,
      STRATOCLAVE_IAM_ROLE_PATH: '/team/created/',
    };
    for (const props of synth(env)) {
      expect(props.PermissionsBoundary).toBe(BOUNDARY);
      expect(props.Path).toBe('/team/created/');
    }
  });

  test.each([
    ['STRATOCLAVE_IAM_PERMISSIONS_BOUNDARY_ARN', 'team-boundary'],
    ['STRATOCLAVE_IAM_ROLE_PATH', 'team'],
    ['STRATOCLAVE_IAM_ROLE_PATH', '/team'],
  ])('a malformed %s=%s fails the synth', (name, value) => {
    expect(() => resolveIamGuardrails({ [name]: value })).toThrow(name);
  });
});
