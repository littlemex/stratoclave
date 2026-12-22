import * as cdk from 'aws-cdk-lib';
import { Template, Match } from 'aws-cdk-lib/assertions';
import { NetworkStack } from '../lib/network-stack';

/**
 * Two independent knobs this file pins, both introduced by the VPC Block
 * Public Access fix (see `lib/entry-config.ts`'s `apigw` doc and
 * `lib/egress-config.ts`):
 *
 *   1. `cloudfrontOrigin: 'apigw'` builds a SEPARATE internal-NLB security
 *      group (`apiGatewayNlbSecurityGroup`), and the internal ALB's
 *      security group admits ONLY that NLB on :80 — never the CloudFront
 *      origin-facing prefix list (that rule describes a network path that
 *      does not exist on this mode; see `network-stack-vpc-origin.test.ts`
 *      for the prefix-list rule's own test under the modes that DO use it).
 *   2. `ecsEgressMode: 'isolated'` moves `ecsVpcSubnets`/`ecsAssignPublicIp`
 *      to `PrivateIsolated`/`false`, narrows `ecsSecurityGroup`'s egress
 *      from "anywhere" to "this VPC's CIDR only", and adds interface +
 *      gateway VPC endpoints with their own security group admitting only
 *      `ecsSecurityGroup`.
 */
describe('NetworkStack: apigw NLB security group and ecsEgressMode', () => {
  function synth(props: {
    cloudfrontOrigin?: 'public' | 'apigw';
    ecsEgressMode?: 'public' | 'isolated';
  }): { template: Template; stack: NetworkStack } {
    const app = new cdk.App();
    const stack = new NetworkStack(app, 'TestNetworkStack', {
      env: { account: '123456789012', region: 'us-east-1' },
      prefix: 'stratoclave',
      ...props,
    });
    return { template: Template.fromStack(stack), stack };
  }

  describe('cloudfrontOrigin: "apigw"', () => {
    test('apiGatewayNlbSecurityGroup is undefined under "public" (today, unchanged)', () => {
      const { stack } = synth({ cloudfrontOrigin: 'public' });
      expect(stack.apiGatewayNlbSecurityGroup).toBeUndefined();
    });

    test('apiGatewayNlbSecurityGroup exists under "apigw"', () => {
      const { stack } = synth({ cloudfrontOrigin: 'apigw' });
      expect(stack.apiGatewayNlbSecurityGroup).toBeDefined();
    });

    test('the apigw NLB security group egresses to the internal ALB on :80 only, not allowAllOutbound', () => {
      const { template } = synth({ cloudfrontOrigin: 'apigw' });
      const sgs = template.findResources('AWS::EC2::SecurityGroup', {
        Properties: Match.objectLike({
          GroupDescription: Match.stringLikeRegexp('internal NLB \\(API Gateway'),
        }),
      });
      const ids = Object.keys(sgs);
      expect(ids).toHaveLength(1);
      // The egress rule's peer is another SecurityGroup object (the ALB's),
      // not a CIDR — CDK never inlines a by-reference rule into the
      // SecurityGroup resource's own properties (`canInlineRule` is false
      // for an `ISecurityGroup` peer; see aws-cdk-lib's
      // SecurityGroupBase/SecurityGroup.addEgressRule), so it always lands
      // as its own `AWS::EC2::SecurityGroupEgress` resource instead. The
      // SG's own `allowAllOutbound: false` is what this test is really
      // pinning: it must NOT fall back to the wide-open default.
      expect(sgs[ids[0]].Properties.SecurityGroupEgress).toBeUndefined();
      const egress = template.findResources('AWS::EC2::SecurityGroupEgress', {
        Properties: Match.objectLike({ FromPort: 80, ToPort: 80 }),
      });
      const egressIds = Object.keys(egress);
      expect(egressIds).toHaveLength(1);
      const props = egress[egressIds[0]].Properties;
      expect(props.IpProtocol).toBe('tcp');
      expect(props.DestinationSecurityGroupId).toBeDefined();
      expect(JSON.stringify(props.GroupId)).toMatch(/ApiGatewayNlbSecurityGroup/);
    });

    test('the internal ALB admits only the apigw NLB security group on :80 — no prefix-list rule', () => {
      const { template } = synth({ cloudfrontOrigin: 'apigw' });
      const ingress = template.findResources('AWS::EC2::SecurityGroupIngress', {
        Properties: Match.objectLike({ FromPort: 80, ToPort: 80 }),
      });
      const ids = Object.keys(ingress);
      expect(ids).toHaveLength(1);
      const props = ingress[ids[0]].Properties;
      expect(props.SourcePrefixListId).toBeUndefined();
      expect(props.SourceSecurityGroupId).toBeDefined();
      expect(JSON.stringify(props.GroupId)).toMatch(/InternalAlbSecurityGroup/);
    });
  });

  describe('ecsEgressMode', () => {
    test('unset defaults to the "public" shape: Public subnet selection, assignPublicIp true, no VPC endpoints', () => {
      const { stack, template } = synth({});
      expect(stack.ecsAssignPublicIp).toBe(true);
      expect(stack.ecsVpcSubnets).toEqual({ subnetType: expect.anything() });
      template.resourceCountIs('AWS::EC2::VPCEndpoint', 0);
    });

    test('"isolated": ecsAssignPublicIp is false, ecsSecurityGroup egress narrows to the VPC CIDR (not 0.0.0.0/0)', () => {
      const { stack, template } = synth({ ecsEgressMode: 'isolated' });
      expect(stack.ecsAssignPublicIp).toBe(false);

      const sgs = template.findResources('AWS::EC2::SecurityGroup', {
        Properties: Match.objectLike({
          GroupDescription: Match.stringLikeRegexp('ECS Fargate'),
        }),
      });
      const ids = Object.keys(sgs);
      expect(ids).toHaveLength(1);
      const egress = sgs[ids[0]].Properties.SecurityGroupEgress ?? [];
      const allowsAllIpv4 = egress.some(
        (rule: any) => rule.CidrIp === '0.0.0.0/0' && rule.IpProtocol !== undefined,
      );
      expect(allowsAllIpv4).toBe(false);
    });

    test('"isolated": interface endpoints for every runtime AWS service, plus DynamoDB + S3 gateway endpoints', () => {
      const { template } = synth({ ecsEgressMode: 'isolated' });
      // 12 interface endpoints (BedrockRuntime, Bedrock, Sts, CognitoIdp,
      // EcrApi, EcrDkr, Logs, Ssm, SsmMessages, Ec2Messages, SecretsManager,
      // PricingApi) + 2 gateway endpoints (DynamoDB, S3) = 14 total.
      template.resourceCountIs('AWS::EC2::VPCEndpoint', 14);
      const interfaceEndpoints = template.findResources('AWS::EC2::VPCEndpoint', {
        Properties: Match.objectLike({ VpcEndpointType: 'Interface' }),
      });
      expect(Object.keys(interfaceEndpoints)).toHaveLength(12);
      const gatewayEndpoints = template.findResources('AWS::EC2::VPCEndpoint', {
        Properties: Match.objectLike({ VpcEndpointType: 'Gateway' }),
      });
      expect(Object.keys(gatewayEndpoints)).toHaveLength(2);
    });

    test('"isolated": ecsSecurityGroup also egresses to the S3 and DynamoDB gateway endpoints\' prefix lists on :443 (real-hardware regression: without this, ECR image-layer pulls — served from S3 — time out, and the ECS task never starts)', () => {
      const { template } = synth({ ecsEgressMode: 'isolated' });
      // Both rules' peer is `ec2.Peer.prefixList(...)`, which — like an
      // `ISecurityGroup` peer — is never inlined (`canInlineRule` is false
      // for `PrefixList` too; see aws-cdk-lib's `aws-ec2/lib/peer.js`), so
      // each lands as its own `AWS::EC2::SecurityGroupEgress` resource.
      const egress = template.findResources('AWS::EC2::SecurityGroupEgress', {
        Properties: Match.objectLike({ FromPort: 443, ToPort: 443 }),
      });
      const onEcsSg = Object.values(egress).filter((r: any) =>
        JSON.stringify(r.Properties.GroupId).includes('EcsSecurityGroup'),
      );
      // The pre-existing "to in-VPC interface endpoints only" rule (CIDR,
      // inlined into the SG itself) does not show up here at all — this
      // count is only the two by-reference, non-inlined prefix-list rules.
      expect(onEcsSg).toHaveLength(2);
      for (const rule of onEcsSg as any[]) {
        expect(rule.Properties.IpProtocol).toBe('tcp');
        expect(rule.Properties.DestinationPrefixListId).toBeDefined();
        expect(rule.Properties.CidrIp).toBeUndefined();
      }
      const toS3 = onEcsSg.filter((r: any) =>
        JSON.stringify(r.Properties.DestinationPrefixListId).includes(
          'S3PrefixListLookup',
        ),
      );
      const toDynamoDb = onEcsSg.filter((r: any) =>
        JSON.stringify(r.Properties.DestinationPrefixListId).includes(
          'DynamoDbPrefixListLookup',
        ),
      );
      expect(toS3).toHaveLength(1);
      expect(toDynamoDb).toHaveLength(1);
    });

    test('"isolated": the VPC endpoint security group admits only the ECS security group, on :443', () => {
      const { template } = synth({ ecsEgressMode: 'isolated' });
      const sgs = template.findResources('AWS::EC2::SecurityGroup', {
        Properties: Match.objectLike({
          GroupDescription: Match.stringLikeRegexp('interface VPC endpoints'),
        }),
      });
      const ids = Object.keys(sgs);
      expect(ids).toHaveLength(1);
      expect(sgs[ids[0]].Properties.SecurityGroupIngress).toBeUndefined();
      const ingress = template.findResources('AWS::EC2::SecurityGroupIngress', {
        Properties: Match.objectLike({ FromPort: 443, ToPort: 443 }),
      });
      const matchingSgIngress = Object.values(ingress).filter((r: any) =>
        JSON.stringify(r.Properties.GroupId).includes('VpcEndpointSecurityGroup'),
      );
      expect(matchingSgIngress).toHaveLength(1);
    });
  });

  test('"apigw" + ecsEgressMode "isolated" together: both independent knobs apply at once, no combo refusal', () => {
    const { stack, template } = synth({ cloudfrontOrigin: 'apigw', ecsEgressMode: 'isolated' });
    expect(stack.apiGatewayNlbSecurityGroup).toBeDefined();
    expect(stack.ecsAssignPublicIp).toBe(false);
    template.resourceCountIs('AWS::EC2::VPCEndpoint', 14);
  });
});
