#!/usr/bin/env bash
# Apply patches/engine-32g-ssd.patch to the Scream-P100 checkout: `build.sh --32g` copies engine/ into
# build-32g/engine-32g and runs engine-32g/'s four patch scripts (ssd_patch, ssd3_patch, ssd3f_patch,
# ssd3g_patch) over that copy. They are lists of find-and-replace edits, and upstream refactored the
# engine's arena refill loop (FNX_ARENA_ALL) and arena_set's pool walk after engine-32g/ was written, so
# two of the patterns no longer match and the build stops at section 3 with:
#
#   ssd_patch.py: engine.cu: 0 matches, want 1:
#       for (int k = 0; k < n; ++k) { const int i = out[(size_t) k], s = to + k;
#   build.sh: engine-32g/'s patches did not apply to engine/
#
# The patch moves those two anchors (and only the anchors):
#   engine-32g/ssd_patch.py: the anchor is the refill loop's own table copy above the loop instead of the
#     loop's first line, so the FNX_ARENA_ALL comment and index upstream inserted stay untouched
#   engine-32g/ssd3f_patch.py: the anchor carries arena_set's pool argument (it walks ec.n_pools now) and
#     the injected block binds the loop variable p instead of ec.arena_pool - same work, the right pool
# Everything the reps write is byte-for-byte what they wrote before: no SSD offload logic changes.
#
# Base: Megla123/Scream-P100 at bdb2f60 (the pin in install-manifest.yaml). On another base
# `git apply --check` fails and the patch must be ported.
#
# Idempotent: a checkout that already has the change (committed or not) is left alone.
#   bash scripts/patch-engine-32g-ssd.sh [SCREAM_DIR]        # or set SCREAM_DIR
# Run it before `build.sh --32g`: the scripts it fixes are read by that build (install.sh section 3 does).
set -euo pipefail

SCREAM="${SCREAM_DIR:-${1:-$HOME/Scream-P100}}"
PATCH="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/patches/engine-32g-ssd.patch"

if [[ ! -f "$SCREAM/build.sh" || ! -d "$SCREAM/engine-32g" ]]; then
  echo "error: no Scream-P100 checkout at $SCREAM (set SCREAM_DIR, or pass the directory as the first argument)"
  exit 1
fi
if [[ ! -f "$PATCH" ]]; then
  echo "error: patch not found at $PATCH"
  exit 1
fi

if git -C "$SCREAM" apply --reverse --check "$PATCH" 2>/dev/null; then
  echo "engine-32g SSD patch already applied in $SCREAM — skipping"
elif git -C "$SCREAM" apply --check "$PATCH" 2>/dev/null; then
  git -C "$SCREAM" apply "$PATCH"
  echo "engine-32g SSD patch applied to $SCREAM (working tree; not committed)"
  echo "build.sh --32g re-runs engine-32g/'s scripts, so nothing else is needed before it"
else
  echo "error: the patch does not apply to $SCREAM (HEAD $(git -C "$SCREAM" rev-parse --short HEAD 2>/dev/null || echo 'not a git checkout'))."
  echo "       It was made against bdb2f60; this checkout has diverged, so the patch needs porting."
  git -C "$SCREAM" apply --check "$PATCH" || true
  exit 1
fi
