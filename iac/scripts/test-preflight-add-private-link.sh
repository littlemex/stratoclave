#!/bin/bash
# The pre-flight against a stubbed `aws`: what it passes, what stops it, that it only reads and prints no secret.
set -uo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STUB="$(mktemp -d)"; trap 'rm -rf "$STUB"' EXIT
PASS=0; FAIL=0
check() { if [ "$2" = "$3" ]; then PASS=$((PASS + 1)); else FAIL=$((FAIL + 1)); echo "[FAIL] $1: expected $2, got $3"; echo "$OUT"; fi; }

cat > "$STUB/aws" <<'STUBEOF'
#!/bin/bash
echo "$1 $2" >> "$CALLS"
args="$*"
case "$1 $2" in
  "cloudformation describe-stacks")
    case "$args" in
      *ClusterName*) echo c ;;
      *CloudFrontDistributionId*) echo D1 ;;
      *-private-link*) [ -n "${THROTTLED:-}" ] && { echo "Throttling: Rate exceeded" >&2; exit 254; }
                       [ -n "${HAS_PRIVATE:-}" ] && echo CREATE_COMPLETE || { echo "Stack does not exist" >&2; exit 254; } ;;
      *-waf*) case "$args" in *"--stack-name t-waf "*|*"--stack-name t-waf-eu-west-1 "*) echo CREATE_COMPLETE ;; *) echo "Stack does not exist" >&2; exit 254 ;; esac ;;
      *-apigw-ingress*) [ -n "${NO_APIGW:-}" ] && { echo "Stack does not exist" >&2; exit 254; } || echo CREATE_COMPLETE ;;
      *) echo UPDATE_COMPLETE ;;
    esac ;;
  "ecs list-services") echo svc ;;
  "ecs describe-services") echo td:1 ;;
  "ecs describe-task-definition") echo registry/backend:v7 ;;
  "cloudformation list-stack-resources") echo alb-arn ;;
  "elbv2 describe-load-balancer-attributes") echo "${PROTECTED:-true}" ;;
  "cloudfront get-distribution-config") echo the-live-secret ;;
  "acm describe-certificate") printf 'ISSUED\tgw.example.com\n' ;;
  "dynamodb list-tables") [ -n "${DENIED:-}" ] && exit 254; printf 't-users\tt-tags\n' ;;
  "dynamodb describe-continuous-backups") case "$args" in *t-tags*) echo DISABLED ;; *) echo ENABLED ;; esac ;;
  *) echo "unexpected: $args" >&2; exit 1 ;;
esac
STUBEOF
chmod +x "$STUB/aws"
export PATH="$STUB:$PATH" CALLS="$STUB/calls"
export STRATOCLAVE_PREFIX=t STRATOCLAVE_REGION=us-east-1 STRATOCLAVE_ENTRY=both STRATOCLAVE_ENTRY_MIGRATION=add-private-link \
  STRATOCLAVE_CLOUDFRONT_ORIGIN=apigw ENVIRONMENT=production IMAGE_TAG=v7 STRATOCLAVE_ORIGIN_VERIFY_SECRET=the-live-secret \
  STRATOCLAVE_PRIVATE_CERTIFICATE_ARN=arn:aws:acm:us-east-1:111111111111:certificate/a STRATOCLAVE_PRIVATE_DOMAIN=gw.example.com \
  STRATOCLAVE_PRIVATE_ALLOWED_PRINCIPALS=arn:aws:iam::111111111111:root
run() { OUT="$(env "$@" bash "$DIR/preflight-add-private-link.sh" 2>&1)"; RC=$?; }

run; check "everything as it should be" 0 "$RC"
case "$OUT" in *"recovery is off or unreadable for: tags"*) PASS=$((PASS + 1)) ;; *) FAIL=$((FAIL + 1)); echo "[FAIL] the table without recovery is not named" ;; esac
case "$OUT" in *the-live-secret*) FAIL=$((FAIL + 1)); echo "[FAIL] the secret was printed" ;; *) PASS=$((PASS + 1)) ;; esac
run IMAGE_TAG=latest; check "another image tag" 1 "$RC"
run ENVIRONMENT=development; check "a protected deployment deployed as development" 1 "$RC"
run PROTECTED=false ENVIRONMENT=development; check "a development deployment" 0 "$RC"
run PROTECTED=false; check "a development deployment deployed as production" 1 "$RC"
run PROTECTED=None; check "protection unreadable" 1 "$RC"
run THROTTLED=1; check "a lookup that failed is not 'no stack'" 1 "$RC"
run ENABLE_WAF=false; check "WAF stack in us-east-1 and ENABLE_WAF=false" 1 "$RC"
run ENABLE_WAF=false STRATOCLAVE_REGION=eu-west-1; case "$OUT" in *"t-waf-eu-west-1 is there"*) PASS=$((PASS + 1)) ;; *) FAIL=$((FAIL + 1)); echo "[FAIL] the WAF stack of another region is not found" ;; esac
run DENIED=1; case "$OUT" in *"recovery not checked"*) PASS=$((PASS + 1)) ;; *) FAIL=$((FAIL + 1)); echo "[FAIL] unlisted tables read as covered" ;; esac
run STRATOCLAVE_ORIGIN_VERIFY_SECRET=other; check "another origin secret" 1 "$RC"
run STRATOCLAVE_PRIVATE_DOMAIN=elsewhere.example.net; check "a certificate that does not name the domain" 1 "$RC"
run STRATOCLAVE_ENTRY=cloudfront; check "entry not both" 1 "$RC"
run HAS_PRIVATE=1; check "the leg already there" 1 "$RC"
run NO_APIGW=1; check "another origin" 1 "$RC"
if grep -vE '^(cloudformation describe-stacks|cloudformation list-stack-resources|elbv2 describe-load-balancer-attributes|ecs (list-services|describe-services|describe-task-definition)|cloudfront get-distribution-config|acm describe-certificate|dynamodb (list-tables|describe-continuous-backups))$' "$CALLS"; then
  FAIL=$((FAIL + 1)); echo "[FAIL] a call that is not a read"
else PASS=$((PASS + 1)); fi

echo "$PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
