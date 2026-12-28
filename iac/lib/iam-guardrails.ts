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

/** Applies the guardrails to every IAM role under `scope`. */
export function applyIamGuardrails(scope: IConstruct, guardrails: IamGuardrails): void {
  const { permissionsBoundaryArn, rolePath } = guardrails;
  if (!permissionsBoundaryArn && !rolePath) return;
  cdk.Aspects.of(scope).add({
    visit(node: IConstruct): void {
      // By resource type, not class: custom resource providers declare their
      // roles as raw `CfnResource`s.
      if (!cdk.CfnResource.isCfnResource(node) || node.cfnResourceType !== 'AWS::IAM::Role') return;
      if (permissionsBoundaryArn) node.addPropertyOverride('PermissionsBoundary', permissionsBoundaryArn);
      if (rolePath) node.addPropertyOverride('Path', rolePath);
    },
  });
}
