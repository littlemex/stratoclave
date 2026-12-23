#!/bin/bash
# Regression guard for check-no-cognito-client-replace.sh itself: exercises
# it against fixture scripts in an isolated fake repo root (a copy of
# check-no-cognito-client-replace.sh at <tmp>/iac/scripts/ and hand-written
# fixture .sh files), not the real repo tree -- so each case below is
# independent of whatever the real scripts currently say.
#
# Covers the cases the checker has to get right: a bad call on an
# executable line, the same bad call split across continuation lines (the
# exact shape #383's two now-deleted scripts used), a bad call mentioned
# only inside a comment (must NOT be reported), and a clean script with no
# such call at all (must pass with rc 0).
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="$HERE/check-no-cognito-client-replace.sh"

PASS=0
FAIL=0
assert_rc() {
  local desc="$1" expected="$2" actual="$3"
  if [ "$expected" = "$actual" ]; then
    PASS=$((PASS + 1))
  else
    FAIL=$((FAIL + 1))
    echo "[FAIL] $desc (expected rc $expected, got $actual)"
  fi
}
assert_contains() {
  local desc="$1" haystack="$2" needle="$3"
  case "$haystack" in
    *"$needle"*) PASS=$((PASS + 1)) ;;
    *)
      FAIL=$((FAIL + 1))
      echo "[FAIL] $desc"
      echo "        expected to contain: $needle"
      echo "        actual output:"
      echo "${haystack//$'\n'/$'\n'          }" | sed -e '1s/^/          /'
      ;;
  esac
}
assert_not_contains() {
  local desc="$1" haystack="$2" needle="$3"
  case "$haystack" in
    *"$needle"*)
      FAIL=$((FAIL + 1))
      echo "[FAIL] $desc (unexpectedly found: $needle)"
      ;;
    *) PASS=$((PASS + 1)) ;;
  esac
}

W="$(mktemp -d)"
trap 'rm -rf "$W"' EXIT
mkdir -p "$W/iac/scripts" "$W/cli/scripts"
cp "$TARGET" "$W/iac/scripts/check-no-cognito-client-replace.sh"

run_checker() {
  (cd "$W" && bash iac/scripts/check-no-cognito-client-replace.sh) 2>&1
}

# --- Case 1: a clean tree with no banned call at all must pass ------------
cat > "$W/iac/scripts/deploy-all.sh" <<'EOF'
#!/bin/bash
echo "deploys everything via cdk deploy --all"
EOF
out="$(run_checker)"
rc=$?
assert_rc "clean tree exits 0" 0 "$rc"
assert_contains "clean tree reports OK" "$out" "[OK]"
rm -f "$W/iac/scripts/deploy-all.sh"

# --- Case 2: a single-line call must be caught -----------------------------
cat > "$W/iac/scripts/bad-one-line.sh" <<'EOF'
#!/bin/bash
aws cognito-idp update-user-pool-client --user-pool-id "$POOL_ID" --client-id "$CLIENT_ID" --callback-urls "$URL"
EOF
out="$(run_checker)"
rc=$?
assert_rc "single-line call fails" 1 "$rc"
assert_contains "single-line call is reported with its file:line" "$out" "bad-one-line.sh:2"
rm -f "$W/iac/scripts/bad-one-line.sh"

# --- Case 3: the real shape (command name on its own line, continued with
#     backslashes) must be caught too, not just a one-liner -----------------
cat > "$W/iac/scripts/bad-continuation.sh" <<'EOF'
#!/bin/bash
aws cognito-idp update-user-pool-client \
  --user-pool-id "$POOL_ID" \
  --client-id "$CLIENT_ID" \
  --callback-urls "$URL"
EOF
out="$(run_checker)"
rc=$?
assert_rc "continuation-line call fails" 1 "$rc"
assert_contains "continuation-line call is reported on its own line number" "$out" "bad-continuation.sh:2"
rm -f "$W/iac/scripts/bad-continuation.sh"

# --- Case 4: the call named only in a comment must NOT be reported ---------
cat > "$W/iac/scripts/comment-only.sh" <<'EOF'
#!/bin/bash
# CAUTION: do not call aws cognito-idp update-user-pool-client here -- see #383
echo "nothing to see"
EOF
out="$(run_checker)"
rc=$?
assert_rc "comment-only mention passes" 0 "$rc"
assert_not_contains "comment-only mention is not reported as a FAIL" "$out" "comment-only.sh:2"
rm -f "$W/iac/scripts/comment-only.sh"

# --- Case 5: a fixture in a test-*.sh file itself must be ignored (the
#     same exclusion check-stack-names.sh applies to its own tests). A
#     harmless accompanying script is kept alongside it so the checker
#     still has something non-excluded to scan -- otherwise "0 files
#     scanned" would fail the run for an unrelated reason and this case
#     would not actually exercise the exclusion.
cat > "$W/iac/scripts/clean.sh" <<'EOF'
#!/bin/bash
echo "nothing banned here"
EOF
cat > "$W/iac/scripts/test-something-else.sh" <<'EOF'
#!/bin/bash
aws cognito-idp update-user-pool-client --user-pool-id x --client-id y
EOF
out="$(run_checker)"
rc=$?
assert_rc "a test-*.sh fixture file is excluded from scanning" 0 "$rc"
rm -f "$W/iac/scripts/test-something-else.sh" "$W/iac/scripts/clean.sh"

echo ""
echo "test-check-no-cognito-client-replace.sh: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
