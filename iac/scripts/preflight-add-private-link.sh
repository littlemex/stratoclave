#!/bin/bash
# Read-only checks before adding the PrivateLink leg to a running cloudfront
# deployment (docs/DEPLOYMENT.md, "Adding PrivateLink to an existing
# deployment"). Run it with the variables of the deploy you are about to make
# exported. It describes and lists; it changes nothing and prints no secret.
# Exit 0: nothing found that would stop or surprise the run. Exit 1: see FAIL.
set -uo pipefail

PREFIX="${STRATOCLAVE_PREFIX:-stratoclave}"
REGION="${STRATOCLAVE_REGION:-${CDK_DEFAULT_REGION:-us-east-1}}"
FAILS=0
ok()   { echo "  ok    $1"; }
warn() { echo "  WARN  $1"; }
fail() { echo "  FAIL  $1"; FAILS=$((FAILS + 1)); }
q()    { aws "$@" --region "$REGION" --output text 2>/dev/null; }

# The stack's status; nothing when there is no such stack; UNREADABLE when the question failed any other way.
stack_status() { # name region
  local out
  if out="$(aws cloudformation describe-stacks --stack-name "$1" --region "$2" --query 'Stacks[0].StackStatus' --output text 2>&1)"; then
    echo "$out"
  else
    case "$out" in *"does not exist"*) : ;; *) echo UNREADABLE ;; esac
  fi
}
status_of() { stack_status "$PREFIX-$1" "$REGION"; }

echo "Deployment '$PREFIX' in $REGION"

# --- the deployment's shape ---
case "$(status_of frontend)" in *_COMPLETE) ok "it has a CloudFront distribution" ;; *) fail "no readable $PREFIX-frontend stack: not a cloudfront deployment (or no read access)" ;; esac
case "$(status_of apigw-ingress)" in *_COMPLETE) ok "its CloudFront origin is API Gateway" ;; *) fail "no readable $PREFIX-apigw-ingress stack: move the origin to apigw first, as its own deploy" ;; esac
leg="$(status_of private-link)"
case "$leg" in
  "") ok "no PrivateLink leg yet" ;;
  UNREADABLE) fail "cannot tell whether $PREFIX-private-link exists" ;;
  *) fail "$PREFIX-private-link already exists ($leg)" ;;
esac
for s in network alb ecs frontend apigw-ingress; do
  st="$(status_of "$s")"
  case "$st" in *_COMPLETE|"") : ;; *) fail "stack $PREFIX-$s is $st: finish or roll back that first" ;; esac
done

# --- the variables of the run ---
[ "${STRATOCLAVE_ENTRY:-}" = both ] && ok "STRATOCLAVE_ENTRY=both" || fail "STRATOCLAVE_ENTRY must be 'both'"
[ "${STRATOCLAVE_ENTRY_MIGRATION:-}" = add-private-link ] && ok "STRATOCLAVE_ENTRY_MIGRATION=add-private-link" || fail "STRATOCLAVE_ENTRY_MIGRATION must be 'add-private-link'"
[ "${STRATOCLAVE_CLOUDFRONT_ORIGIN:-}" = apigw ] && ok "STRATOCLAVE_CLOUDFRONT_ORIGIN=apigw" || fail "STRATOCLAVE_CLOUDFRONT_ORIGIN must be 'apigw', on this and every later deploy"
for v in STRATOCLAVE_PRIVATE_CERTIFICATE_ARN STRATOCLAVE_PRIVATE_DOMAIN STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS; do
  [ -n "${!v:-}" ] && ok "$v is set" || fail "$v is not set"
done

# --- what the running service has, which a deploy from this shell would replace ---
cluster="$(q cloudformation describe-stacks --stack-name "$PREFIX-ecs" --query "Stacks[0].Outputs[?OutputKey=='ClusterName']|[0].OutputValue")"
service="$(q ecs list-services --cluster "$cluster" --query 'serviceArns[0]')"
task="$(q ecs describe-services --cluster "$cluster" --services "$service" --query 'services[0].taskDefinition')"
if [ -z "$task" ] || [ "$task" = None ]; then
  fail "cannot read the running backend service"
else
  image="$(q ecs describe-task-definition --task-definition "$task" --query 'taskDefinition.containerDefinitions[0].image')"
  running_tag="${image##*:}"
  [ "${IMAGE_TAG:-latest}" = "$running_tag" ] && ok "IMAGE_TAG is the running image ($running_tag)" \
    || fail "IMAGE_TAG is '${IMAGE_TAG:-unset (latest)}' but the service runs '$running_tag': the deploy would change the backend"
fi

# --- the resource tier: ENVIRONMENT decides deletion protection and point-in-time recovery ---
# The backend's own ENVIRONMENT is always "production", so the tier is read from the internal ALB's protection.
alb="$(q cloudformation list-stack-resources --stack-name "$PREFIX-alb" --query "StackResourceSummaries[?ResourceType=='AWS::ElasticLoadBalancingV2::LoadBalancer']|[0].PhysicalResourceId")"
protected="$(q elbv2 describe-load-balancer-attributes --load-balancer-arn "$alb" --query "Attributes[?Key=='deletion_protection.enabled']|[0].Value")"
wanted=development; [ "${ENVIRONMENT:-development}" = production ] && wanted=production
case "$protected" in
  true) [ "$wanted" = production ] && ok "ENVIRONMENT=production, as deployed" \
          || fail "deletion protection is on but ENVIRONMENT is not 'production': the deploy would turn protection off" ;;
  false) [ "$wanted" = development ] && ok "ENVIRONMENT is not 'production', as deployed" \
          || fail "deletion protection is off but ENVIRONMENT=production: the deploy would change the resource tier" ;;
  *) fail "cannot read the internal ALB's deletion protection, so the resource tier is unknown" ;;
esac
# The WAF stack lives in us-east-1; its name carries the body's region only when that is another one.
waf_stack="$PREFIX-waf"; [ "$REGION" = us-east-1 ] || waf_stack="$PREFIX-waf-$REGION"
waf_there="$(stack_status "$waf_stack" us-east-1)"
waf_wanted="$(echo "${ENABLE_WAF:-true}" | tr '[:upper:]' '[:lower:]')"
if [ "$waf_wanted" != false ]; then ok "ENABLE_WAF is on"
elif [ -z "$waf_there" ]; then ok "ENABLE_WAF=false and there is no WAF stack"
else fail "ENABLE_WAF=false but $waf_stack is there or unreadable"; fi

# --- the origin secret, compared and never printed ---
dist="$(q cloudformation describe-stacks --stack-name "$PREFIX-frontend" --query "Stacks[0].Outputs[?OutputKey=='CloudFrontDistributionId']|[0].OutputValue")"
live="$(q cloudfront get-distribution-config --id "$dist" --query "DistributionConfig.Origins.Items[].CustomHeaders.Items[?HeaderName=='X-Stratoclave-Origin-Verify'].HeaderValue|[]|[0]")"
if [ -z "$live" ] || [ "$live" = None ]; then
  fail "could not read the origin secret from the distribution"
elif [ "${STRATOCLAVE_ORIGIN_VERIFY_SECRET:-}" = "$live" ]; then
  ok "STRATOCLAVE_ORIGIN_VERIFY_SECRET is the one in use"
else
  fail "STRATOCLAVE_ORIGIN_VERIFY_SECRET differs from the one in use (or is unset)"
fi
unset live

# --- the certificate ---
arn="${STRATOCLAVE_PRIVATE_CERTIFICATE_ARN:-}"
if [ -n "$arn" ]; then
  cert="$(q acm describe-certificate --certificate-arn "$arn" --query "Certificate.[Status,join(' ',SubjectAlternativeNames)]")"
  case "$arn" in *":acm:$REGION:"*) : ;; *) fail "the certificate is not in $REGION" ;; esac
  case "$cert" in
    ISSUED*) ok "the certificate is issued" ;;
    "") fail "the certificate cannot be read" ;;
    *) fail "the certificate is not ISSUED" ;;
  esac
  domain="${STRATOCLAVE_PRIVATE_DOMAIN:-}"
  wild="*.${domain#*.}"
  case " ${cert#*	} " in
    *" $domain "*|*" $wild "*) ok "it names $domain" ;;
    *) fail "it does not name $domain" ;;
  esac
fi

# --- recovery, if something goes wrong with data this run does not touch ---
off=""
if ! tables="$(q dynamodb list-tables --query "TableNames[?starts_with(@,'$PREFIX-')]")" || [ -z "$tables" ] || [ "$tables" = None ]; then
  warn "cannot list the tables: point-in-time recovery not checked"
else
  for t in $tables; do
    s="$(q dynamodb describe-continuous-backups --table-name "$t" --query 'ContinuousBackupsDescription.PointInTimeRecoveryDescription.PointInTimeRecoveryStatus')"
    [ "$s" = ENABLED ] || off="$off ${t#"$PREFIX"-}"
  done
  [ -z "$off" ] && ok "point-in-time recovery is on for every table" || warn "point-in-time recovery is off or unreadable for:$off"
fi

echo
if [ "$FAILS" -gt 0 ]; then echo "$FAILS check(s) failed. Do not deploy."; exit 1; fi
echo "All checks passed. Next: (cd iac && npx cdk diff --all) and read it: nothing may be destroyed, and only the backend task definition may say 'replace'."
