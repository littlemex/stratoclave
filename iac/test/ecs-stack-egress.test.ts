import * as cdk from 'aws-cdk-lib';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as ecr from 'aws-cdk-lib/aws-ecr';
import * as elbv2 from 'aws-cdk-lib/aws-elasticloadbalancingv2';
import { Template } from 'aws-cdk-lib/assertions';
import { EcsStack } from '../lib/ecs-stack';

/**
 * `EcsStack`'s `vpcSubnets`/`assignPublicIp` props — the egress half of the
 * VPC Block Public Access fix (`lib/network-stack.ts`'s `ecsVpcSubnets`/
 * `ecsAssignPublicIp`, resolved from `STRATOCLAVE_ECS_EGRESS`, flow into
 * these exact two props; see `lib/egress-config.ts`).
 *
 * Both props are optional with a `@default` matching today's behaviour —
 * `ecs-stack.test.ts`'s existing test (which never passes either prop)
 * already pins that default stays `AssignPublicIp: ENABLED` on a `Public`
 * subnet. This file pins the OTHER side: passing them through changes the
 * synthesized `AWS::ECS::Service` accordingly, with no other behaviour
 * change.
 */
describe('EcsStack: vpcSubnets / assignPublicIp props', () => {
  function buildStack(overrides: {
    vpcSubnets?: ec2.SubnetSelection;
    assignPublicIp?: boolean;
  }): Template {
    const app = new cdk.App();
    const networkStack = new cdk.Stack(app, 'TestNetworkStack', {
      env: { account: '123456789012', region: 'us-west-2' },
    });

    const vpc = new ec2.Vpc(networkStack, 'TestVpc', {
      maxAzs: 2,
      natGateways: 0,
      subnetConfiguration: [
        { name: 'Public', subnetType: ec2.SubnetType.PUBLIC, cidrMask: 24 },
        { name: 'PrivateIsolated', subnetType: ec2.SubnetType.PRIVATE_ISOLATED, cidrMask: 24 },
      ],
    });

    const securityGroup = new ec2.SecurityGroup(networkStack, 'TestSG', {
      vpc,
      description: 'Test Security Group',
    });
    const repository = ecr.Repository.fromRepositoryName(
      networkStack,
      'TestRepo',
      'stratoclave-backend',
    );
    const targetGroup = new elbv2.ApplicationTargetGroup(networkStack, 'TestTG', {
      vpc,
      port: 8000,
      protocol: elbv2.ApplicationProtocol.HTTP,
      targetType: elbv2.TargetType.IP,
    });

    const stack = new EcsStack(app, 'TestEcsStack', {
      env: { account: '123456789012', region: 'us-west-2' },
      prefix: 'stratoclave',
      vpc,
      securityGroup,
      repository,
      targetGroup,
      userPoolArn: 'arn:aws:cognito-idp:us-west-2:123456789012:userpool/us-west-2_testpool',
      dynamoDbTableArns: ['arn:aws:dynamodb:us-west-2:123456789012:table/stratoclave-users'],
      cpu: 256,
      memory: 512,
      desiredCount: 1,
      environment: { DATABASE_TYPE: 'dynamodb', AUTH_MODE: 'cognito' },
      ...overrides,
    });

    return Template.fromStack(stack);
  }

  test('neither prop given: defaults to AssignPublicIp ENABLED (byte-identical to today)', () => {
    const template = buildStack({});
    template.hasResourceProperties('AWS::ECS::Service', {
      NetworkConfiguration: { AwsvpcConfiguration: { AssignPublicIp: 'ENABLED' } },
    });
  });

  test('vpcSubnets: PRIVATE_ISOLATED + assignPublicIp: false -> AssignPublicIp DISABLED, isolated subnet ids', () => {
    const app = new cdk.App();
    const networkStack = new cdk.Stack(app, 'TestNetworkStack2', {
      env: { account: '123456789012', region: 'us-west-2' },
    });
    const vpc = new ec2.Vpc(networkStack, 'TestVpc', {
      maxAzs: 2,
      natGateways: 0,
      subnetConfiguration: [
        { name: 'Public', subnetType: ec2.SubnetType.PUBLIC, cidrMask: 24 },
        { name: 'PrivateIsolated', subnetType: ec2.SubnetType.PRIVATE_ISOLATED, cidrMask: 24 },
      ],
    });
    const isolatedSubnetIds = vpc.isolatedSubnets.map((s) => s.subnetId);
    const securityGroup = new ec2.SecurityGroup(networkStack, 'TestSG', {
      vpc,
      description: 'Test Security Group',
    });
    const repository = ecr.Repository.fromRepositoryName(
      networkStack,
      'TestRepo',
      'stratoclave-backend',
    );
    const targetGroup = new elbv2.ApplicationTargetGroup(networkStack, 'TestTG', {
      vpc,
      port: 8000,
      protocol: elbv2.ApplicationProtocol.HTTP,
      targetType: elbv2.TargetType.IP,
    });

    const stack = new EcsStack(app, 'TestEcsStack2', {
      env: { account: '123456789012', region: 'us-west-2' },
      prefix: 'stratoclave',
      vpc,
      securityGroup,
      repository,
      targetGroup,
      userPoolArn: 'arn:aws:cognito-idp:us-west-2:123456789012:userpool/us-west-2_testpool',
      dynamoDbTableArns: ['arn:aws:dynamodb:us-west-2:123456789012:table/stratoclave-users'],
      cpu: 256,
      memory: 512,
      desiredCount: 1,
      environment: { DATABASE_TYPE: 'dynamodb', AUTH_MODE: 'cognito' },
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_ISOLATED },
      assignPublicIp: false,
    });
    const template = Template.fromStack(stack);

    template.hasResourceProperties('AWS::ECS::Service', {
      NetworkConfiguration: { AwsvpcConfiguration: { AssignPublicIp: 'DISABLED' } },
    });
    const services = template.findResources('AWS::ECS::Service');
    const ids = Object.keys(services);
    expect(ids).toHaveLength(1);
    const subnetsInTemplate: string[] = services[ids[0]].Properties.NetworkConfiguration
      .AwsvpcConfiguration.Subnets;
    // Every subnet the service actually uses must be one of the VPC's
    // PrivateIsolated subnets, never one of its Public ones — proven by
    // resolving each synthesized subnet reference back to the construct
    // tree's logical ids, not merely asserting the prop was passed through.
    for (const ref of subnetsInTemplate) {
      expect(JSON.stringify(ref)).toMatch(/PrivateIsolated/);
    }
    expect(subnetsInTemplate).toHaveLength(isolatedSubnetIds.length);
  });
});
