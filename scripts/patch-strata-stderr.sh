#!/usr/bin/env bash
# Apply patches/strata-engine-stderr.patch to a Strata checkout: the engine's conversation save/restore lines
# (its stderr, written to the config's "log" file) are re-stated on the server's stdout, which the switchboard
# tees into ~/.switchboard/<model>.log. Without this an operator cannot tell from that log whether a restore
# happened, whether a save was cut off, or whether an old-format set was refused (FU-2).
#
# What the patch adds to a Strata checkout (serve/):
#   - engine_status.py: follows the engine's log file and prints the persistence lines behind "[strata] "
#   - server.py: StrataEngine starts that follower where it opens the engine's log (one per log file, the same
#     rule echo_requests uses)
#   - test_engine_status.py: the filter and the follower, no GPU or engine needed
# The engine's stdin/stdout token protocol is untouched: this reads a file and writes to the server's own stdout.
#
# Base: Niko1221/Strata at c62d5e3 (the pin in install-manifest.yaml; setup.sh installs it into
# <data>/strata-v0.2.9). On another base `git apply --check` fails and the patch must be ported.
#
# Idempotent: a checkout that already has the change (committed or not) is left alone.
#   bash scripts/patch-strata-stderr.sh [STRATA_DIR]        # or set STRATA_DIR
# STRATA_DIR defaults to $DATA_ROOT/qwen4-35b-q4e/strata-v0.2.9 (where setup.sh puts the q4e server).
# No build: Strata is Python. The server picks the change up when it is started again (a switch does that).
set -euo pipefail

DATA_ROOT="${DATA_ROOT:-/data}"
STRATA="${STRATA_DIR:-${1:-$DATA_ROOT/qwen4-35b-q4e/strata-v0.2.9}}"
PATCH="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/patches/strata-engine-stderr.patch"

if [[ ! -f "$STRATA/serve/server.py" ]]; then
  echo "error: no Strata checkout at $STRATA (set STRATA_DIR, or pass the directory as the first argument)"
  exit 1
fi
if [[ ! -f "$PATCH" ]]; then
  echo "error: patch not found at $PATCH"
  exit 1
fi

if git -C "$STRATA" apply --reverse --check "$PATCH" 2>/dev/null; then
  echo "engine status lines already patched in $STRATA — skipping"
elif git -C "$STRATA" apply --check "$PATCH" 2>/dev/null; then
  git -C "$STRATA" apply "$PATCH"
  echo "engine status lines applied to $STRATA (working tree; not committed)"
  echo "restart the model for it to take effect: switchboard stop <id> && switchboard switch <id>"
else
  echo "error: the patch does not apply to $STRATA (HEAD $(git -C "$STRATA" rev-parse --short HEAD 2>/dev/null || echo 'not a git checkout'))."
  echo "       It was made against c62d5e3; this checkout has diverged, so the patch needs porting."
  git -C "$STRATA" apply --check "$PATCH" || true
  exit 1
fi
