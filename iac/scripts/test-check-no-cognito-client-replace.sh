#!/bin/bash
# Regression guard for check-no-cognito-client-replace.sh itself: exercises
# it against fixture scripts in an isolated fake repo root (a copy of
# check-no-cognito-client-replace.sh at <tmp>/iac/scripts/ and hand-written
# fixture .sh files), not the real repo tree -- so each case below is
# independent of whatever the real scripts currently say.
#
# Covers the cases the checker has to get right: a bad call on an
# executable line, the exact shape #383's two now-deleted scripts used
# (the whole subcommand on one physical line, continued with backslashes
# for its arguments), the subcommand name split across its OWN
# continuation line (`aws cognito-idp \` then `update-user-pool-client \`
# on the next line -- a shape a same-line "cognito-idp ... update-user-
# pool-client" match would miss), a bad call mentioned only inside a
# comment (must NOT be reported), a bad call in cli/scripts specifically
# (not just iac/scripts), a test-*.sh fixture file itself (must be
# excluded), and a missing scan directory (must fail loudly, not report
# a false "0 files scanned" pass).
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

# --- Case 3: the real shape #383's two deleted scripts used (the whole
#     subcommand on one physical line, its arguments continued with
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

# --- Case 3b: the subcommand name itself split across a continuation line
#     (`aws cognito-idp \` then `update-user-pool-client \` on the NEXT
#     line) -- a shape a same-line "cognito-idp + update-user-pool-client"
#     match would have missed entirely, since neither token alone was
#     enough to prove this was the banned call on either individual line.
cat > "$W/iac/scripts/bad-split-subcommand.sh" <<'EOF'
#!/bin/bash
aws cognito-idp \
  update-user-pool-client \
  --user-pool-id "$POOL_ID"
EOF
out="$(run_checker)"
rc=$?
assert_rc "subcommand split across its own continuation line still fails" 1 "$rc"
assert_contains "split-subcommand call is reported on the line the subcommand name is actually on" "$out" "bad-split-subcommand.sh:3"
rm -f "$W/iac/scripts/bad-split-subcommand.sh"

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

# --- Case 6: cli/scripts is actually scanned, not just iac/scripts --------
# SCRIPT_DIRS lists both directories; a bad fixture placed ONLY under
# cli/scripts, with iac/scripts left clean, must still be caught. Without
# this case, removing cli/scripts from SCRIPT_DIRS entirely would leave
# every other case in this file green.
cat > "$W/iac/scripts/clean.sh" <<'EOF'
#!/bin/bash
echo "nothing banned here"
EOF
cat > "$W/cli/scripts/bad-cli.sh" <<'EOF'
#!/bin/bash
aws cognito-idp update-user-pool-client --user-pool-id x --client-id y
EOF
out="$(run_checker)"
rc=$?
assert_rc "a bad call under cli/scripts (not iac/scripts) still fails" 1 "$rc"
assert_contains "cli/scripts call is reported with its own path" "$out" "cli/scripts/bad-cli.sh:2"
rm -f "$W/cli/scripts/bad-cli.sh" "$W/iac/scripts/clean.sh"

# --- Case 7: a missing scan directory must fail loudly, not silently pass
#     as "0 files scanned happened to be >0 because the other directory
#     still had files" -- rmdir cli/scripts entirely and confirm the
#     checker refuses to run rather than scanning iac/scripts alone and
#     reporting a clean [OK]. ----------------------------------------------
cat > "$W/iac/scripts/clean.sh" <<'EOF'
#!/bin/bash
echo "nothing banned here"
EOF
rmdir "$W/cli/scripts"
out="$(run_checker)"
rc=$?
assert_rc "a missing scan directory fails rather than silently passing" 1 "$rc"
assert_contains "the missing-directory error names the missing path" "$out" "cli/scripts"
mkdir -p "$W/cli/scripts"
rm -f "$W/iac/scripts/clean.sh"

echo ""
echo "test-check-no-cognito-client-replace.sh: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
