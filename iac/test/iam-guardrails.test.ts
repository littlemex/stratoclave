import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import * as iam from 'aws-cdk-lib/aws-iam';
import {
  applyIamGuardrails,
  resolveIamGuardrails,
  synthWithIamGuardrails,
} from '../lib/iam-guardrails';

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

describe('IAM guardrails on resources CDK adds during synth', () => {
  const guardrails = { permissionsBoundaryArn: BOUNDARY, rolePath: '/team/created/' };

  test('cross-region export roles carry them too', () => {
    const app = new cdk.App();
    const stack = (id: string, region: string) =>
      new cdk.Stack(app, id, {
        env: { account: '123456789012', region },
        crossRegionReferences: true,
      });
    const producer = stack('Producer', 'us-east-1');
    const consumer = stack('Consumer', 'us-west-2');
    const role = new iam.Role(producer, 'R', { assumedBy: new iam.ServicePrincipal('lambda.amazonaws.com') });
    new cdk.CfnOutput(consumer, 'Arn', { value: role.roleArn });
    applyIamGuardrails(app, guardrails);

    const assembly = synthWithIamGuardrails(app, guardrails);

    // Read the assembly itself: `Template.fromStack` would synthesize again.
    const roles = assembly.stacks
      .flatMap((s) => Object.values<any>(s.template.Resources ?? {}))
      .filter((r) => r.Type === 'AWS::IAM::Role');
    expect(roles.length).toBeGreaterThan(1);
    for (const r of roles) {
      expect(r.Properties.PermissionsBoundary).toBe(BOUNDARY);
      expect(r.Properties.Path).toBe('/team/created/');
    }
  });

  test('managed policies take the path', () => {
    const app = new cdk.App();
    const stack = new cdk.Stack(app, 'S');
    new iam.ManagedPolicy(stack, 'P', {
      statements: [new iam.PolicyStatement({ actions: ['s3:GetObject'], resources: ['*'] })],
    });
    applyIamGuardrails(app, guardrails);
    Template.fromStack(stack).hasResourceProperties('AWS::IAM::ManagedPolicy', { Path: '/team/created/' });
  });
});
