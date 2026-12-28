import * as cdk from 'aws-cdk-lib';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as elbv2 from 'aws-cdk-lib/aws-elasticloadbalancingv2';
import * as elbv2_targets from 'aws-cdk-lib/aws-elasticloadbalancingv2-targets';
import * as apigateway from 'aws-cdk-lib/aws-apigateway';
import * as wafv2 from 'aws-cdk-lib/aws-wafv2';
import { Construct } from 'constructs';
import {
  applyCommonTags,
  putStringParameter,
  API_GATEWAY_MAX_STREAM_SECONDS,
} from './_common';

export interface ApiGatewayIngressStackProps extends cdk.StackProps {
  prefix: string;
  vpc: ec2.IVpc;
  /**
   * The internal NLB's security group, created by `lib/network-stack.ts`
   * (`apiGatewayNlbSecurityGroup`) — same split of responsibility as
   * `lib/private-link-stack.ts`'s `nlbSecurityGroup` prop: the rules
   * themselves live in NetworkStack (see that file's doc for why), this
   * stack only attaches the group to the NLB construct.
   */
  nlbSecurityGroup: ec2.ISecurityGroup;
  /**
   * The internal ALB's plain HTTP :80 listener (`AlbStack.httpListener`
   * under `cloudfrontOrigin: 'apigw'` — the SAME listener `cloudfrontOrigin:
   * 'vpc'`'s CloudFront VPC origin would otherwise have talked to; this
   * mode changes what reaches the internal ALB, not the ALB itself).
   */
  albHttpListener: elbv2.ApplicationListener;
  /**
   * The value CloudFront's custom origin config (`lib/frontend-stack.ts`)
   * sends as the `X-Stratoclave-Origin-Verify` origin-request header, and
   * this stack's WAF Web ACL checks for on every request before it is
   * allowed to reach the VPC Link. `STRATOCLAVE_ORIGIN_VERIFY_SECRET`,
   * validated non-empty and at least 32 characters before this type is
   * constructed (see `bin/iac.ts`).
   *
   * This is the same "shared-secret header checked before anything else
   * runs" pattern AWS documents for protecting a CloudFront custom origin
   * in general (https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/forward-custom-headers.html,
   * "Restricting access to files on custom origins") — it is not a
   * replacement for the gateway's own Cognito JWT / `sk-stratoclave-...`
   * API key checks, which run unchanged inside the backend behind it; it
   * only keeps a direct hit on the REST API's own `execute-api` URL
   * (bypassing CloudFront, and therefore its WAF web ACL and any future
   * edge-side rate limiting) from reaching the VPC Link at all.
   */
  originVerifySecret: string;
  /** @default false */
  deletionProtection?: boolean;
}

/**
 * The `cloudfrontOrigin: 'apigw'` ingress (see `lib/entry-config.ts`): a
 * Regional REST API, with response streaming turned on, reaching the
 * existing internal ALB through an API Gateway VPC Link and a dedicated
 * internal NLB — CloudFront's replacement for the VPC-origin ENI mechanism
 * that AWS VPC Block Public Access (in either `block-ingress` or
 * `block-bidirectional` mode) blocks unconditionally. See
 * https://docs.aws.amazon.com/vpc/latest/userguide/security-vpc-bpa-basics.html.
 *
 * Why a REST API (API Gateway v1), not an HTTP API (v2): HTTP APIs cap
 * their integration timeout at a flat, non-adjustable 30 seconds
 * (https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-quotas.html)
 * with no response-streaming escape hatch. REST APIs gained response
 * payload streaming — `responseTransferMode: STREAM` on a proxy integration
 * — which raises that ceiling to 15 minutes specifically BECAUSE the
 * response is streamed rather than buffered
 * (https://docs.aws.amazon.com/apigateway/latest/developerguide/response-transfer-mode.html).
 * That is the only ingress shape found (2026-12 survey, see GitHub Issue
 * for the full comparison) that is simultaneously outside VPC BPA's blocked
 * list (API Gateway's VPC Link ENIs are a PrivateLink-style attachment, not
 * an internet/egress-only-gateway path) and able to carry a multi-minute
 * SSE stream through to an UNMODIFIED backend.
 *
 * Why a dedicated NLB rather than reusing `lib/private-link-stack.ts`'s:
 * that NLB only exists under `entryMode: 'private'`/`'both'`, is fronted by
 * a VPC Endpoint Service with `allowedPrincipals` (a cross-account
 * PrivateLink consumption model this stack has no reason to pay for — a
 * REST API's `VpcLink` construct takes NLB ARNs directly, with no VPC
 * Endpoint Service of its own at all), and targets the ALB's HTTPS
 * listener rather than its plain HTTP one. Different entry mode, different
 * NLB, same pattern.
 */
export class ApiGatewayIngressStack extends cdk.Stack {
  public readonly nlb: elbv2.NetworkLoadBalancer;
  public readonly restApi: apigateway.RestApi;
  /** `<restApiId>.execute-api.<region>.amazonaws.com` — what FrontendStack's CloudFront custom origin domain name is set to. */
  public readonly originDomainName: string;
  /** Always `/<stageName>` (a regional REST API has no custom base path of its own) — FrontendStack's CloudFront origin path. */
  public readonly originPath: string;

  constructor(scope: Construct, id: string, props: ApiGatewayIngressStackProps) {
    super(scope, id, props);

    const { prefix } = props;

    if (props.originVerifySecret.length < 32) {
      // Primary guard belongs in bin/iac.ts (same posture as every other
      // operator-supplied secret/cert/domain this app validates before
      // constructing any stack); asserted again here, in case a future
      // caller constructs this stack directly, so a too-short secret fails
      // loudly instead of shipping a WAF rule that is trivially guessable.
      throw new Error(
        'ApiGatewayIngressStack: originVerifySecret must be at least 32 characters ' +
          '(STRATOCLAVE_ORIGIN_VERIFY_SECRET) — it is the only thing standing between the ' +
          "REST API's public execute-api URL and the backend it fronts.",
      );
    }

    // Internal, isolated-subnet NLB — PrivateLink's publishing side for API
    // Gateway's VPC Link, never reachable from the internet or from
    // anything else in this VPC (see NetworkStack's
    // `apiGatewayNlbSecurityGroup` doc for the SG rules this references).
    //
    // `enforceSecurityGroupInboundRulesOnPrivateLinkTraffic: false` is
    // required, not optional, for a classic (v1) REST API VpcLink target.
    // Confirmed on real hardware (scbpav1): with this left at its CDK
    // default (`true`), every request through `apigw` failed with a 504
    // "Network error communicating with endpoint" — AWS's own doc for
    // this exact setup ("Set up a Network Load Balancer for API Gateway
    // private integrations (legacy)") says to clear "Enforce inbound
    // rules on PrivateLink traffic" — and ELB's own doc on NLB security
    // groups explains why: with enforcement ON, the security group must
    // match "the private IP address of the client, not the endpoint
    // interface", and that client is API Gateway's own VPC Link
    // internals, not an address this stack can discover or allowlist.
    // With enforcement OFF, PrivateLink traffic bypasses this SG
    // entirely and the actual admission control stays exactly where
    // NetworkStack already puts it: the internal ALB's own security
    // group, admitting only `apiGatewayNlbSecurityGroup` — a rule this
    // change does not touch.
    this.nlb = new elbv2.NetworkLoadBalancer(this, 'Nlb', {
      vpc: props.vpc,
      internetFacing: false,
      loadBalancerName: `${prefix}-apigw-nlb`,
      securityGroups: [props.nlbSecurityGroup],
      enforceSecurityGroupInboundRulesOnPrivateLinkTraffic: false,
      deletionProtection: props.deletionProtection ?? false,
      vpcSubnets: props.vpc.selectSubnets({ subnetType: ec2.SubnetType.PRIVATE_ISOLATED }),
    });

    // Target the internal ALB's plain HTTP :80 listener — TLS already
    // terminated twice before this hop (at the viewer-to-CloudFront leg,
    // and again at CloudFront-to-REST-API, since API Gateway's regional
    // endpoint is HTTPS-only); the NLB-to-ALB hop stays inside the VPC on a
    // path nothing outside it can reach, the same posture `cloudfrontOrigin:
    // 'vpc'`'s CloudFront VPC origin already has on this exact listener.
    const albTargetGroup = new elbv2.NetworkTargetGroup(this, 'AlbTargetGroup', {
      vpc: props.vpc,
      port: 80,
      protocol: elbv2.Protocol.TCP,
      targetGroupName: `${prefix}-apigw-nlb-tg`,
      targets: [new elbv2_targets.AlbListenerTarget(props.albHttpListener)],
      healthCheck: {
        protocol: elbv2.Protocol.HTTP,
        path: '/health',
        port: '80',
      },
    });

    this.nlb.addListener('Listener', {
      port: 80,
      protocol: elbv2.Protocol.TCP,
      defaultTargetGroups: [albTargetGroup],
    });

    const vpcLink = new apigateway.VpcLink(this, 'VpcLink', {
      vpcLinkName: `${prefix}-apigw-vpclink`,
      targets: [this.nlb],
    });

    // Regional WAF Web ACL: the ONLY check between the REST API's public
    // `execute-api` URL and the VPC Link. Default action BLOCK; the single
    // rule allows through exactly the requests that carry the shared-secret
    // header CloudFront's custom origin config adds — see
    // `originVerifySecret`'s doc for why this, not an IP allow-list, is the
    // mechanism (API Gateway resource policies cannot inspect an arbitrary
    // header value; WAF's byte-match-on-header statement can).
    const webAcl = new wafv2.CfnWebACL(this, 'OriginVerifyWebAcl', {
      name: `${prefix}-apigw-origin-verify`,
      scope: 'REGIONAL',
      defaultAction: { block: {} },
      visibilityConfig: {
        sampledRequestsEnabled: true,
        cloudWatchMetricsEnabled: true,
        metricName: `${prefix}-apigw-origin-verify`,
      },
      rules: [
        {
          name: 'AllowWithOriginVerifyHeader',
          priority: 0,
          action: { allow: {} },
          statement: {
            byteMatchStatement: {
              // `Name` (capitalized), not the `name` the
              // `FieldToMatchProperty.singleHeader` TS type declares.
              // aws-cdk-lib@2.278.0's generated `CfnWebACL`
              // ToCloudFormation code (`wafv2.generated.js`) special-cases
              // `SingleHeader` (and a few siblings: `SingleQueryArgument`,
              // `AllQueryArguments`, `Method`, `QueryString`, `UriPath`) to
              // a raw `cdk.objectToCloudFormation()` passthrough instead of
              // a typed converter — every OTHER `FieldToMatch` member
              // (`Body`, `Cookies`, `Headers`, ...) does call its own typed
              // converter and gets its keys PascalCased correctly. This one
              // leaf never does. Verified on the EC2 test runner: `name`
              // (lowercase) synthesizes verbatim into the template, and cdk
              // synth's own CloudFormation schema validation then flags it
              // ("'name' was unexpected. Did you mean 'Name'?"); writing
              // `Name` here directly, bypassing the (wrong, for this one
              // leaf) declared type, is what the real schema wants.
              fieldToMatch: { singleHeader: { Name: 'x-stratoclave-origin-verify' } as unknown as wafv2.CfnWebACL.SingleHeaderProperty },
              positionalConstraint: 'EXACTLY',
              searchString: props.originVerifySecret,
              textTransformations: [{ priority: 0, type: 'NONE' }],
            },
          },
          visibilityConfig: {
            sampledRequestsEnabled: true,
            cloudWatchMetricsEnabled: true,
            metricName: `${prefix}-apigw-origin-verify-allow`,
          },
        },
      ],
    });

    this.restApi = new apigateway.RestApi(this, 'RestApi', {
      restApiName: `${prefix}-apigw`,
      endpointConfiguration: { types: [apigateway.EndpointType.REGIONAL] },
      // Every feature `responseTransferMode: STREAM` is incompatible with
      // (see lib/entry-config.ts's `apigw` doc) stays off by construction:
      // no cache cluster, no binary media type juggling, no request/response
      // VTL templates below (`HTTP_PROXY` passes the body through as-is).
      deployOptions: {
        stageName: 'prod',
        dataTraceEnabled: false,
        metricsEnabled: true,
        tracingEnabled: false,
      },
      cloudWatchRole: false,
      defaultCorsPreflightOptions: undefined,
    });

    new wafv2.CfnWebACLAssociation(this, 'WebAclAssociation', {
      resourceArn: this.restApi.deploymentStage.stageArn,
      webAclArn: webAcl.attrArn,
    });

    const commonIntegrationOptions = {
      connectionType: apigateway.ConnectionType.VPC_LINK,
      vpcLink,
      responseTransferMode: apigateway.ResponseTransferMode.STREAM,
      timeout: cdk.Duration.seconds(API_GATEWAY_MAX_STREAM_SECONDS),
    };
    const commonMethodOptions = {
      // Authorization happens exactly where it always has — the backend's
      // own Cognito JWT / `sk-stratoclave-...` API key checks, unmodified.
      // This method's own `authorizationType` stays NONE; the WAF Web ACL
      // above is what keeps traffic that skipped CloudFront out.
      authorizationType: apigateway.AuthorizationType.NONE,
    };

    // Root (`/`) gets its OWN integration with a plain URI — no `{proxy}`
    // substitution, because root has no `{proxy}` path parameter to
    // substitute it from. A single shared integration object was tried
    // first (root's method added automatically by `ProxyResource#addMethod`,
    // see below); CloudFormation deploy then fails validating root's
    // `method.request.path.proxy` request parameter, which does not exist
    // on a resource whose path is `/`. Caught on the EC2 test runner via
    // `aws cloudformation validate-template`-equivalent synth output, not
    // by `cdk synth` itself (that check is API Gateway's, not CDK's).
    const rootIntegration = new apigateway.Integration({
      type: apigateway.IntegrationType.HTTP_PROXY,
      integrationHttpMethod: 'ANY',
      uri: `http://${this.nlb.loadBalancerDnsName}/`,
      options: commonIntegrationOptions,
    });
    this.restApi.root.addMethod('ANY', rootIntegration, commonMethodOptions);

    // `{proxy+}` — the whole point of a greedy proxy resource is "every
    // path and method this backend exposes today or adds later reaches it
    // unchanged," with no route table to keep in sync here as the FastAPI
    // app grows new endpoints. `{proxy}` is substituted from this
    // resource's own `{proxy+}` path parameter.
    const proxyIntegration = new apigateway.Integration({
      type: apigateway.IntegrationType.HTTP_PROXY,
      integrationHttpMethod: 'ANY',
      uri: `http://${this.nlb.loadBalancerDnsName}/{proxy}`,
      options: {
        ...commonIntegrationOptions,
        requestParameters: {
          'integration.request.path.proxy': 'method.request.path.proxy',
        },
      },
    });
    // `ProxyResource#addMethod` (aws-cdk-lib's own implementation) also
    // tries to add the same method to its parent (`root`) the first time —
    // but root already has an 'ANY' method (added explicitly above, with
    // `rootIntegration`, not this proxy one), so that internal
    // `tryFindChild('ANY') instanceof Method` check short-circuits and
    // skips it. Root keeps its own, correct integration either way.
    const proxyResource = this.restApi.root.addProxy({ anyMethod: false });
    proxyResource.addMethod('ANY', proxyIntegration, {
      ...commonMethodOptions,
      requestParameters: { 'method.request.path.proxy': true },
    });

    this.originDomainName = `${this.restApi.restApiId}.execute-api.${cdk.Stack.of(this).region}.amazonaws.com`;
    this.originPath = `/${this.restApi.deploymentStage.stageName}`;

    putStringParameter(this, 'OriginDomainNameParam', {
      prefix,
      relativePath: 'apigw-ingress/origin-domain-name',
      value: this.originDomainName,
      description: 'API Gateway regional domain name (CloudFront custom-origin domain)',
    });
    putStringParameter(this, 'OriginPathParam', {
      prefix,
      relativePath: 'apigw-ingress/origin-path',
      value: this.originPath,
      description: 'API Gateway stage path (CloudFront custom-origin path)',
    });

    new cdk.CfnOutput(this, 'OriginDomainName', { value: this.originDomainName });
    new cdk.CfnOutput(this, 'OriginPath', { value: this.originPath });
    new cdk.CfnOutput(this, 'NlbDnsName', { value: this.nlb.loadBalancerDnsName });

    applyCommonTags(this, prefix, 'ApiGatewayIngress');
  }
}
