import * as cdk from 'aws-cdk-lib';
import { IConstruct } from 'constructs';

/**
 * Opt-in constraints for accounts that only let a deployer create IAM roles
 * carrying a permissions boundary and living under a given path.
 *
 * Both are unset by default, which leaves the templates unchanged. Setting the
 * path on an existing deployment replaces its roles.
 */
export interface IamGuardrails {
  permissionsBoundaryArn?: string;
  rolePath?: string;
}

export function resolveIamGuardrails(
  env: Record<string, string | undefined>,
): IamGuardrails {
  const permissionsBoundaryArn = env.STRATOCLAVE_IAM_PERMISSIONS_BOUNDARY_ARN?.trim() || undefined;
  const rolePath = env.STRATOCLAVE_IAM_ROLE_PATH?.trim() || undefined;
  if (permissionsBoundaryArn && !/^arn:[\w-]+:iam::(\d{12}|aws):policy\/\S+$/.test(permissionsBoundaryArn)) {
    throw new Error(
      `STRATOCLAVE_IAM_PERMISSIONS_BOUNDARY_ARN must be an IAM policy ARN (got '${permissionsBoundaryArn}')`,
    );
  }
  if (rolePath && !/^\/([\w+=,.@-]+\/)*$/.test(rolePath)) {
    throw new Error(`STRATOCLAVE_IAM_ROLE_PATH must begin and end with '/' (got '${rolePath}')`);
  }
  return { permissionsBoundaryArn, rolePath };
}

/**
 * Applies the guardrails to every IAM role under `scope`, and the path to every
 * managed policy (CDK creates one when a role's inline policies overflow).
 */
export function applyIamGuardrails(scope: IConstruct, guardrails: IamGuardrails): void {
  const { permissionsBoundaryArn, rolePath } = guardrails;
  if (!permissionsBoundaryArn && !rolePath) return;
  cdk.Aspects.of(scope).add({
    visit(node: IConstruct): void {
      // By resource type, not class: custom resource providers declare their
      // roles as raw `CfnResource`s.
      if (!cdk.CfnResource.isCfnResource(node)) return;
      if (node.cfnResourceType === 'AWS::IAM::Role') {
        if (permissionsBoundaryArn) node.addPropertyOverride('PermissionsBoundary', permissionsBoundaryArn);
        if (rolePath) node.addPropertyOverride('Path', rolePath);
      } else if (node.cfnResourceType === 'AWS::IAM::ManagedPolicy' && rolePath) {
        node.addPropertyOverride('Path', rolePath);
      }
    },
  });
}

/**
 * Synthesizes the app. CDK adds the roles that carry cross-region exports after
 * Aspects have run, so with guardrails set a second pass visits them.
 */
export function synthWithIamGuardrails(app: cdk.App, guardrails: IamGuardrails) {
  const assembly = app.synth();
  if (!guardrails.permissionsBoundaryArn && !guardrails.rolePath) return assembly;
  return app.synth({ force: true });
}
